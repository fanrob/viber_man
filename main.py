from datetime import datetime
import threading
import time

import ocr_screen
import server_client
import viber_window
import logging


viber = viber_window.ViberWindow()
logger = logging.getLogger(__name__)

#TODO: в главном цикле сделать проверку на окно обновлений. Если появилось, то нажать "да" и ждать пока обновится
#В идеале, после обновления сделать расширенный скан окна, с корректировкой констант расположения элементов


# ---------------------------------------------------------------------------
# Очередь ответов мастеров (фоновый опрос сервера)
# ---------------------------------------------------------------------------

def deliver_to_viber(message: dict) -> bool:
    """Отправить ответ мастера в чат Viber по адресату message['peer'].

    ЗАГЛУШКА: отправка в правильный чат пока не работает — нужно найти чат
    в списке, открыть его, ввести display_text и отправить (см. план в
    комментарии внизу файла). Доработаем позже.

    Returns:
        True — сообщение доставлено клиенту.
    """
    logger.warning(
        "ЗАГЛУШКА: сообщение outbox_id=%s для %r не отправлено в Viber: %r",
        message.get("outbox_id"), message.get("peer"),
        message.get("display_text") or message.get("text"),
    )
    return False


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
                    "заглушка: отправка в чат Viber не реализована",
                )
        # пустой ответ — fetch уже подождал wait секунд, повторяем сразу


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logger.info("Запуск основного цикла...")

    threading.Thread(target=outbox_poll_loop, daemon=True).start()

    while True:
        # приводим окно к базовому состоянию
        viber.activate()
        viber.scroll_chats_to_up()
        viber.close_holiday()
        logger.info("Проверка новых сообщений...")
        if viber.has_new_messages():
            logger.info("Новые сообщения обнаружены.")
            lines = viber.get_chat_list()   #получаем список чатов на экране вместе с фиолетовыми кружками

            for line in lines:
                if line.has_new_message:
                    #проверяем, что имя чата корректно и узнаем точное имя чата
                    viber.click_chat_at(line.position)

                    cchat_name = viber.get_opened_chat_name()       #точное имя чата, которое будем писать в БД
                    logger.info(f"Найден чат с новым сообщением: {line.name}")
                    logger.info(f"Открыт чат: {cchat_name}")
                    viber.scroll_messages_to_bottom()
                    #TODO: тут будет сначала получение даты-времени последнего сообщения из БД, а потом получение сообщений с момента последнего сообщения
                    new_messages = viber.get_messages(datetime.datetime.now() - datetime.timedelta(minutes=3600))

                    for message in new_messages:
                        logger.info(f"Новое сообщение: {message}")
                        if message.is_mine:
                            continue  # это ответ отсюда, а не реплика клиента
                        if not message.text.strip():
                            # TODO: картинки/файлы через этот API пока не передаются
                            logger.warning("Пустое сообщение (файл/картинка?) — пропускаем")
                            continue
                        # отправляем реплику клиента на сервер (заявка создастся сама);
                        # peer — имя чата, позже заменим на viber_id
                        server_client.send_incoming(
                            peer=cchat_name,
                            text=message.text,
                            client_name=cchat_name,
                            msg_id=server_client.make_msg_id(
                                cchat_name, message.text, message.time),
                        )




'''
главный цикл: 
    проверяем новые сообщения, появился ли фиолетовый кружок - если да, то
        проверяем, на какой строке кружок
        кликаем по чату
        копируем имя чата
        крутим в самый низ
        копируем текст сообщение снизу вверх, пока не дойдем до времени уже существующих
        отправляем на сервер новый
    проверяем, есть ли на сервере новые для отправки - если да, то
        получаем имя чата и текст сообщения с сервера
        в списке чатов сканируем распознаванием нужный чат. если не находим, то
            крутим вверх, открываем каждый чат, копируем имя чата, сверяем с нужным
            если не находим, то сообщаем админу об ошибку и выходим с этой итерации
        кликаем по чату
        вбиваем текст с помощью клавиатуры или вставляем из буфера обмена (рандомно, или можно что-то придумать лучше). 
        копируем набранный текст, сверяем с тем, что должно уйти
        отправляем
        TODO проверка статуса отправленого сообщения



'''
