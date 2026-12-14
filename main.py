import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import server_client
import viber_config as cfg
import viber_window
from ocr_screen import dbg_read
from retry import log_failure


viber = viber_window.ViberWindow()
logger = logging.getLogger(__name__)
DB_PATH = Path(__file__).with_name("viber_messages.sqlite3")
POLL_INTERVAL = 0.1
# «Проверка новых сообщений...» пишется в лог не чаще раза в 5 секунд,
# иначе при темпе главного цикла строка заливает лог
CHECK_LOG_INTERVAL = 5.0

# Экраном Viber одновременно управляет только один поток: главный цикл
# (чтение входящих) и поток outbox (отправка ответов) иначе начнут
# двигать мышь/клавиатуру друг другу под рукой.
ui_lock = threading.Lock()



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
    # миграция старых БД: колонки для файлов и времени сообщения
    for ddl in (
        "ALTER TABLE pending_server_messages "
        "ADD COLUMN is_file INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE pending_server_messages ADD COLUMN sent_at TEXT",
    ):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass  # колонка уже есть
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


def format_sent_at(message_time: datetime | None) -> str | None:
    """Время сообщения в формате sent_at сервера (ISO 8601 до секунды).

    None, если время не распознано — тогда сервер возьмёт своё.
    """
    if message_time is None:
        return None
    return message_time.isoformat(timespec="seconds")


def queue_incoming(
    conn: sqlite3.Connection,
    peer: str,
    text: str,
    message_time: datetime | None,
    is_file: bool = False,
) -> None:
    """Надёжно сохранить прочитанное сообщение до отправки на сервер.

    Args:
        is_file: True — text это путь к файлу, строка уйдёт через
            POST /attachments (см. queue_files).
    """
    msg_id = server_client.make_msg_id(peer, text, message_time)
    conn.execute(
        """INSERT OR IGNORE INTO pending_server_messages
           (msg_id, peer, text, client_name, is_file, sent_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (msg_id, peer, text, peer, int(is_file),
         format_sent_at(message_time)),
    )
    conn.commit()


def queue_files(
    conn: sqlite3.Connection,
    peer: str,
    paths: list[str],
    message_time: datetime | None,
) -> None:
    """Поставить в очередь все файлы одного сообщения клиента.

    В одном сообщении Viber может быть несколько фото: каждому — своя
    строка очереди со своим file_id (INTEGRATION.md: «Несколько файлов
    одного сообщения» — несколько запросов с одним sent_at). Сейчас
    читается только одно фото на сообщение, поэтому paths обычно с одним
    элементом; когда чтение начнёт возвращать несколько — список только
    расширится, код не меняется.
    """
    for path in paths:
        queue_incoming(conn, peer, path, message_time, is_file=True)


def flush_incoming(conn: sqlite3.Connection) -> None:
    """Отправлять очередь по порядку; удалять только после подтверждения API.

    Строки с is_file=1 уходят через POST /attachments (файл клиента).
    Постоянный отказ сервера (413/415/422) или неразборчивый файл — строка
    убирается, чтобы очередь не встала намертво; временные сбои оставляют
    строку и прерывают рассылку до следующего цикла.
    """
    rows = conn.execute(
        """SELECT msg_id, peer, text, client_name, is_file, sent_at
           FROM pending_server_messages ORDER BY rowid"""
    ).fetchall()
    for msg_id, peer, text, client_name, is_file, sent_at in rows:
        try:
            if is_file:
                if not Path(text).is_file():
                    log_failure(logger, "flush_incoming", "queued_file_missing",
                                "файл %r пропал — строка %s убрана из очереди",
                                text, msg_id)
                else:
                    server_client.send_attachment(
                        path=text,
                        peer=peer,
                        file_id=msg_id,
                        sent_at=sent_at or "",
                        client_name=client_name,
                    )
            elif not server_client.send_incoming(
                peer=peer,
                text=text,
                client_name=client_name,
                msg_id=msg_id,
                sent_at=sent_at,
            ):
                logger.warning(
                    "Сообщение %s оставлено в локальной очереди для повтора",
                    msg_id,
                )
                break
        except server_client.ServerError as exc:
            if exc.status in (413, 415, 422):
                # постоянный отказ (слишком большой / чужой тип / невалидные
                # поля): повтор бессмысленен, иначе очередь встанет намертво
                logger.error(
                    "Сервер отклонил строку %s (HTTP %s) — убрана из очереди: %s",
                    msg_id, exc.status, exc,
                )
            else:
                logger.warning(
                    "Строка %s оставлена в локальной очереди для повтора: %s",
                    msg_id, exc,
                )
                break
        except OSError as exc:
            # файл не читается с диска — повтор не поможет
            log_failure(logger, "flush_incoming", "file_unreadable",
                        "строка %s: файл не читается — убрана из очереди: %s: %s",
                        msg_id, type(exc).__name__, exc, exc=exc)
        conn.execute(
            "DELETE FROM pending_server_messages WHERE msg_id = ?", (msg_id,)
        )
        conn.commit()
        


def deliver_to_viber(message: dict) -> bool:
    """Отправить ответ мастера в чат Viber: текст и/или вложения.

    Порядок (INTEGRATION.md, «Порядок работы с файлом»): скачать каждый
    attachment_id на диск → открыть чат по peer → текст (если есть) →
    файлы по одному (см. ViberWindow.send_file). Скачивание выполняется
    ДО ui_lock: HTTP может быть долгим, экраном Viber управляет один поток.

    Если скачать вложение не удалось — ничего не отправляем и возвращаем
    False: повтор уйдёт целиком, без дублей уже отправленного текста.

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
    if not text.strip() and not attachments:
        logger.error("deliver_to_viber: пустое сообщение без вложений "
                     "(outbox_id=%s)", message.get("outbox_id"))
        return False

    # 1) скачать все вложения заранее (вне ui_lock)
    files: list[tuple[Path, bool]] = []
    for att in attachments:
        attachment_id = str(att.get("attachment_id") or "")
        try:
            dest = server_client.download_attachment(
                attachment_id, cfg.OUTBOX_FOLDER,
                filename=str(att.get("filename") or ""),
            )
        except server_client.ServerError as exc:
            logger.error("deliver_to_viber: вложение %s не скачано: %s",
                         attachment_id, exc)
            return False
        # kind: "photo" — картинка (нужен подтверждающий Enter),
        # "file" — видео и всё остальное; без kind — send_file сам
        # определит по расширению
        kind = att.get("kind")
        is_photo = (kind == "photo") if kind else None
        files.append((dest, is_photo))

    # 2) отправка в чат (экран — под lock)
    with ui_lock:  # экраном Viber одновременно управляет один поток
        if not viber.find_and_open_chat(peer):
            return False  # «чат не найден» уже записан в лог
        if text.strip():
            viber.send_message(text)
        for dest, is_photo in files:
            if not viber.send_file(dest, is_photo=is_photo):
                return False
        viber.scroll_messages(1)        #прокрутка вверх, чтобы автоматом не отмечались новые сообщ прочитанными
    logger.info("Отправлено сообщение в чат %s", peer)
    return True

def outbox_poll_loop() -> None:
    """Фоновый поток: long-poll GET /outbox и подтверждение доставки.

    Сюда приходят только ответы мастеров клиенту; уведомления о принятии/
    закрытии заявок через этот API не приходят (см. INTEGRATION.md).
    """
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
                log_failure(
                    logger, "outbox_poll_loop", "send_interrupted",
                    "отправка outbox_id=%s прервана: %s: %s",
                    message.get("outbox_id"), type(exc).__name__, exc, exc=exc,
                )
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

    conn = init_db()
    threading.Thread(target=outbox_poll_loop, daemon=True).start()
    next_check_log = 0.0  # момент следующей записи «Проверка новых сообщений...»

    while True:
        try:
            with ui_lock:
                viber.activate()
                viber.handle_update()  # полоса «Доступно обновление!» → клик и ожидание перезапуска окна
                viber.scroll_chats_to_up()
                viber.close_holiday()
                now = time.monotonic()
                if now >= next_check_log:
                    next_check_log = now + CHECK_LOG_INTERVAL
                    logger.info("Проверка новых сообщений...")
                if viber.has_new_messages():
                    logger.info("Обнаружено новые сообщения")
                    unread = [
                        chat for chat in viber.get_chat_list()
                        if chat.has_new_message
                    ]
                    for chat in unread:
                        if not viber.click_chat_at(chat.position):
                            log_failure(
                                logger, "main.click_chat_at", "chat_click_failed",
                                "не удалось открыть чат по позиции %s "
                                "(имя из списка: %r)",
                                chat.position, chat.name,
                            )
                            continue

                        chat_name = (
                            viber.get_opened_chat_name().strip()
                            or chat.name.strip()
                        )
                        if not chat_name:
                            log_failure(
                                logger, "main.get_opened_chat_name",
                                "chat_name_unknown",
                                "не удалось определить имя чата (позиция %s, "
                                "имя из списка: %r) — сообщения не отправлены",
                                chat.position, chat.name,
                            )
                            continue
                        dbg_read("Обнаружено новое в чате %s", chat_name)

                        # читаем снизу вверх все новые сообщения (их может быть
                        # 2 и больше подряд), пока не упрёмся в моё сообщение
                        # или уже прочитанное ранее (текст из seen_messages)
                        known_texts = load_known_texts(conn, chat_name)
                        dbg_read("чтение чата %r: известных текстов %d",
                                 chat_name, len(known_texts))
                        messages = viber.get_messages(
                            since=None,
                            known_texts=known_texts,
                        )
                        dbg_read("чат %r: прочитано сообщений %d",
                                 chat_name, len(messages))
                        for message in messages:
                            if message.is_mine:
                                # моё сообщение — граница новых: запоминаем,
                                # чтобы следующий опрос остановился на нём
                                if message.text.strip():
                                    remember(conn, chat_name, message.text)
                                continue
                            if message.is_file:
                                # фото/файл клиента: get_messages уже скачал
                                # его на диск и пометил is_file — на сервер
                                # уходит файлом (POST /attachments), путём
                                # по серверу текст не ездит
                                file_path = Path(message.text)
                                if not file_path.is_file():
                                    log_failure(
                                        logger, "main.get_messages",
                                        "chat_file_missing",
                                        "файл из чата %s не найден на диске "
                                        "— в очередь не поставлен: %s",
                                        chat_name, message.text,
                                    )
                                    continue
                                dbg_read(
                                    "Сохранено фото/видео/файл из чата %s "
                                    "в файл %s",
                                    chat_name, file_path.name,
                                )
                                queue_files(
                                    conn, chat_name, [message.text],
                                    message.time,
                                )
                                remember(conn, chat_name, message.text)
                                continue
                            if not message.text.strip():
                                log_failure(
                                    logger, "main.get_messages",
                                    "empty_message",
                                    "пустое сообщение из чата %r пропущено "
                                    "(вложения API не принимает; время %s, "
                                    "is_mine=%s, is_file=%s)",
                                    chat_name, message.time, message.is_mine,
                                    message.is_file,
                                )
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
            conn.close()
            break
        except Exception as exc:  # noqa: BLE001 — цикл не должен умирать
            log_failure(logger, "main", "iteration_failed",
                        "ошибка итерации главного цикла: %s: %s",
                        type(exc).__name__, exc, exc=exc)

        try:
            time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            conn.close()
            break
