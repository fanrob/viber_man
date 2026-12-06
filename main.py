import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import server_client
import viber_window


viber = viber_window.ViberWindow()
logger = logging.getLogger(__name__)
DB_PATH = Path(__file__).with_name("viber_messages.sqlite3")
POLL_INTERVAL = 5

# Экраном Viber одновременно управляет только один поток: главный цикл
# (чтение входящих) и поток outbox (отправка ответов) иначе начнут
# двигать мышь/клавиатуру друг другу под рукой.
ui_lock = threading.Lock()

#TODO: в главном цикле сделать проверку на окно обновлений. Если появилось, то нажать "да" и ждать пока обновится
#В идеале, после обновления сделать расширенный скан окна, с корректировкой констант расположения элементов


# ---------------------------------------------------------------------------
# Очередь ответов мастеров (фоновый опрос сервера)
# ---------------------------------------------------------------------------

def init_db() -> sqlite3.Connection:
    """Создать локальную очередь входящих и таблицу прочитанных сообщений."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pending_server_messages (
               msg_id TEXT PRIMARY KEY,
               peer TEXT NOT NULL,
               text TEXT NOT NULL,
               client_name TEXT NOT NULL
           )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS seen_messages (
               chat TEXT NOT NULL,
               content TEXT NOT NULL,
               PRIMARY KEY (chat, content)
           )"""
    )
    conn.commit()
    return conn


def load_known_texts(conn: sqlite3.Connection, chat: str) -> set[str]:
    """Тексты уже прочитанных сообщений чата (граница чтения в get_messages)."""
    return {
        row[0]
        for row in conn.execute(
            "SELECT content FROM seen_messages WHERE chat = ?", (chat,)
        )
    }


def remember(conn: sqlite3.Connection, chat: str, content: str) -> None:
    """Запомнить прочитанное сообщение (повтор не создаст дубль)."""
    conn.execute(
        "INSERT OR IGNORE INTO seen_messages (chat, content) VALUES (?, ?)",
        (chat, content),
    )
    conn.commit()


def queue_incoming(
    conn: sqlite3.Connection,
    peer: str,
    text: str,
    message_time: datetime | None,
) -> None:
    """Надёжно сохранить прочитанное сообщение до отправки на сервер."""
    msg_id = server_client.make_msg_id(peer, text, message_time)
    conn.execute(
        """INSERT OR IGNORE INTO pending_server_messages
           (msg_id, peer, text, client_name) VALUES (?, ?, ?, ?)""",
        (msg_id, peer, text, peer),
    )
    conn.commit()


def flush_incoming(conn: sqlite3.Connection) -> None:
    """Отправлять очередь по порядку; удалять только после подтверждения API."""
    rows = conn.execute(
        """SELECT msg_id, peer, text, client_name
           FROM pending_server_messages ORDER BY rowid"""
    ).fetchall()
    for msg_id, peer, text, client_name in rows:
        if not server_client.send_incoming(
            peer=peer,
            text=text,
            client_name=client_name,
            msg_id=msg_id,
        ):
            logger.warning("Сообщение %s оставлено в локальной очереди для повтора",
                           msg_id)
            break
        conn.execute(
            "DELETE FROM pending_server_messages WHERE msg_id = ?", (msg_id,)
        )
        conn.commit()
        


def deliver_to_viber(message: dict) -> bool:
    """Отправить ответ мастера в нужный чат Viber (ищем по имени, peer).

    Чат ищется в левой панели по имени (peer) с листанием списка страницами;
    если не найден — в лог пишется предупреждение, сообщение вернётся в
    очередь (см. ack_failed ниже).

    Returns:
        True — сообщение доставлено клиенту.
    """
    peer = (message.get("peer") or "").strip()
    text = message.get("display_text") or message.get("text") or ""
    attachments = message.get("attachments") or []
    if not peer:
        logger.error("deliver_to_viber: нет адресата (peer) у outbox_id=%s",
                     message.get("outbox_id"))
        return False
    if attachments:
        logger.error(
            "deliver_to_viber: вложения не поддерживаются (outbox_id=%s)",      #TODO добавить поддержку вложений
            message.get("outbox_id"),
        )
        return False
    with ui_lock:  # экраном Viber одновременно управляет один поток
        k = viber.send_text_to_chat(peer, text)
        viber.scroll_messages(1)        #прокрутка вверх, чтобы автоматом не отмечались новые сообщ прочитанными
        return k

def outbox_poll_loop() -> None:
    """Фоновый поток: long-poll GET /outbox и подтверждение доставки.

    Сюда приходят только ответы мастеров клиенту; уведомления о принятии/
    закрытии заявок через этот API не приходят (см. INTEGRATION.md).
    """
    logger.info("Опрос очереди ответов мастеров запущен (wait=%d с)",
                server_client.OUTBOX_WAIT)
    while True:
        try:
            messages = server_client.fetch_outbox()
        except server_client.ServerError as exc:
            logger.error("Опрос outbox: %s — повтор через 5 с", exc)
            time.sleep(5)
            continue

        for message in messages:
            try:
                delivered = deliver_to_viber(message)
            except Exception as exc:  # noqa: BLE001 — поток не должен умирать
                logger.error("Отправка outbox_id=%s прервана: %s: %s",
                             message.get("outbox_id"), type(exc).__name__, exc)
                delivered = False
            if delivered:
                server_client.ack_sent(message["outbox_id"])
            else:
                # сервер вернёт сообщение в очередь (до 5 попыток), потом
                # пометит failed — мастер увидит «не доставлено»
                server_client.ack_failed(
                    message["outbox_id"],
                    "не удалось доставить в чат Viber (чат не найден или ошибка ввода)",
                )
        # пустой ответ — fetch уже подождал wait секунд, повторяем сразу


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logger.info("Запуск основного цикла...")

    conn = init_db()
    threading.Thread(target=outbox_poll_loop, daemon=True).start()

    while True:
        try:
            with ui_lock:
                viber.activate()
                viber.scroll_chats_to_up()
                viber.close_holiday()
                logger.info("Проверка новых сообщений...")
                if viber.has_new_messages():
                    unread = [
                        chat for chat in viber.get_chat_list()
                        if chat.has_new_message
                    ]
                    for chat in unread:
                        if not viber.click_chat_at(chat.position):
                            logger.warning(
                                "Не удалось открыть чат по позиции %s",
                                chat.position,
                            )
                            continue

                        chat_name = (
                            viber.get_opened_chat_name().strip()
                            or chat.name.strip()
                        )
                        if not chat_name:
                            logger.error(
                                "Не удалось определить имя чата; "
                                "сообщения не отправлены"
                            )
                            continue
                        logger.info("Чтение новых сообщений из чата %r", chat_name)

                        # читаем снизу вверх все новые сообщения (их может быть
                        # 2 и больше подряд), пока не упрёмся в моё сообщение
                        # или уже прочитанное ранее (текст из seen_messages)
                        messages = viber.get_messages(
                            since=None,
                            known_texts=load_known_texts(conn, chat_name),
                        )
                        for message in messages:
                            if message.is_mine:
                                # моё сообщение — граница новых: запоминаем,
                                # чтобы следующий опрос остановился на нём
                                if message.text.strip():
                                    remember(conn, chat_name, message.text)
                                continue
                            if not message.text.strip():
                                logger.warning(
                                    "Пустое сообщение из чата %r пропущено "
                                    "(вложения API не принимает)",
                                    chat_name,
                                )
                                continue
                            if Path(message.text).is_file():
                                logger.warning(
                                    "Файл из чата %r не отправлен: "
                                    "API принимает только текст",           #TODO: сделать отправку файлов и фото(видео) через API
                                    chat_name,
                                )
                                remember(conn, chat_name, message.text)
                                continue
                            queue_incoming(
                                conn, chat_name, message.text, message.time
                            )
                            remember(conn, chat_name, message.text)
                        viber.scroll_messages(1)        #прокрутка вверх, чтобы автоматом не отмечались новые сообщ прочитанными

            # HTTP выполняется вне ui_lock, чтобы не блокировать доставку
            # ответов мастеров, пока сервер недоступен.
            flush_incoming(conn)
        except KeyboardInterrupt:
            logger.info("Остановка основного цикла.")
            conn.close()
            break
        except Exception:
            logger.exception("Ошибка итерации главного цикла")

        try:
            time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            logger.info("Остановка основного цикла.")
            conn.close()
            break
