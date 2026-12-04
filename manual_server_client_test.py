"""Ручная проверка API-клиента.

Перед запуском проверьте настройки сервера в server_client.py.

Примеры:
    python manual_server_client_test.py send
    python manual_server_client_test.py poll

Режим send создаёт реальное входящее сообщение/заявку на сервере.
Режим poll только печатает ответы и не подтверждает доставку. Полученное
сообщение остаётся в аренде и вернётся в очередь через 120 секунд.
"""

import argparse
import json
import time
import uuid

import server_client


def send_test_message() -> int:
    """Запросить у пользователя данные и отправить тестовое сообщение."""
    peer = input("Peer/имя чата: ").strip()
    text = input("Текст тестового сообщения: ").strip()
    if not peer or not text:
        print("Peer и текст не должны быть пустыми.")
        return 2

    client_name = input("Имя клиента (Enter — использовать peer): ").strip()
    msg_id = f"manual-test-{uuid.uuid4().hex}"
    accepted = server_client.send_incoming(
        peer=peer,
        text=text,
        client_name=client_name or peer,
        msg_id=msg_id,
    )
    if accepted:
        print(f"Сервер принял сообщение. msg_id={msg_id}")
        return 0

    print(f"Сервер не подтвердил сообщение. msg_id={msg_id}")
    return 1


def poll_outbox() -> None:
    """Опросить очередь сервера в цикле и печатать каждый ответ."""
    print(
        f"Опрос канала {server_client.CHANNEL!r}; "
        f"long-poll до {server_client.OUTBOX_WAIT} секунд. Ctrl+C — выход."
    )
    print("Ответы не подтверждаются и вернутся в очередь по истечении аренды.")

    while True:
        try:
            messages = server_client.fetch_outbox()
        except server_client.ServerError as exc:
            print(f"Ошибка API: {exc}; повтор через 5 секунд.")
            time.sleep(5)
            continue

        if not messages:
            print("Новых ответов нет.")
            continue

        for message in messages:
            print("\nПолучен ответ мастера:")
            print(json.dumps(message, ensure_ascii=False, indent=2))


def main() -> int:
    # parser = argparse.ArgumentParser(
    #     description="Ручная проверка отправки сообщений и опроса outbox."
    # )
    # parser.add_argument(
    #     "mode",
    #     choices=("send", "poll"),
    #     help="'send' отправляет тестовое сообщение; 'poll' печатает ответы",
    # )
    # args = parser.parse_args()
    #if args.mode == "send":
    
    #return send_test_message()

    try:
        poll_outbox()
    except KeyboardInterrupt:
        print("\nОпрос остановлен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
