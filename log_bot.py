"""Отладочный Telegram-бот: стримит новые строки файла логов в чат.

Команды (принимаются только из чата tokens.TELEGRAM_CHAT_ID):
    log     — начать читать файл логов и слать в чат все новые строки
    stoplog — прекратить

Принимаются и «log», и «/log», и «/log@ИмяБота» — как удобнее.

Запуск: python log_bot.py  (выход — Ctrl+C)

Файл логов (viber.log рядом с модулем) пишет сам проект: retry.py при
настройке логирования добавляет FileHandler — логи идут и в файл, и в
консоль. Путь задаётся константой LOG_FILE (должен совпадать с
retry.LOG_FILE).
"""

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Tuple

from tokens import TELEGRAM_TOKEN, TELEGRAM_CHAT_ID

API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
LOG_FILE: Path = Path(__file__).with_name("viber.log")

POLL_TIMEOUT = 10   # сек — long-poll getUpdates (успеваем поймать stoplog)
IDLE_SLEEP = 1.0    # сек — пауза после ошибки сети
CHUNK_LIMIT = 3800  # символов в одном сообщении (лимит Telegram — 4096)


def api_get(method: str, **params) -> dict:
    """GET-вызов Telegram API (для коротких запросов вроде getUpdates)."""
    url = f"{API}/{method}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=POLL_TIMEOUT + 10) as response:
        return json.loads(response.read())


def send(text: str) -> None:
    """Отправить текст в свой чат (POST: длинный текст не влезает в URL)."""
    payload = json.dumps(
        {"chat_id": TELEGRAM_CHAT_ID, "text": text[:4096]},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{API}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        response.read()


def tail_lines(pos: int, pending: str) -> Tuple[List[str], int, str]:
    """Прочитать новые строки файла начиная с позиции pos.

    Неполная последняя строка (в файле ещё нет \\n) откладывается в
    `pending` и отправляется, когда строка допишется — чтобы не рвать
    лог-строку на куски.

    Returns:
        (целые новые строки, новая позиция в файле, хвост без переводa строки).
    """
    if not LOG_FILE.exists():
        return [], pos, pending
    size = LOG_FILE.stat().st_size
    if size < pos:
        pos, pending = 0, ""  # файл усечён/перезаписан — начинаем заново
    if size == pos:
        return [], pos, pending
    with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
        f.seek(pos)
        data = pending + f.read()
        pos = f.tell()
    if "\n" in data:
        cut = data.rfind("\n")
        complete, pending = data[:cut + 1], data[cut + 1:]
    else:
        complete, pending = "", data
    return [line for line in complete.splitlines() if line.strip()], pos, pending


def send_lines(lines: List[str]) -> None:
    """Отправить строки, склеивая их в сообщения не длиннее CHUNK_LIMIT."""
    buf = ""
    for line in lines:
        if buf and len(buf) + len(line) + 1 > CHUNK_LIMIT:
            send(buf)
            buf = ""
        buf = f"{buf}\n{line}" if buf else line
    if buf:
        send(buf)


def main() -> None:
    print(f"log_bot: лог-файл {LOG_FILE}; команды: log / stoplog")
    offset = 0          # update_id последнего обработанного апдейта
    streaming = False   # включён ли стрим лога
    pos = 0             # позиция чтения в файле логов
    pending = ""        # недописанная строка (без \n)

    while True:
        try:
            # 1. команды (long-poll блокируется до POLL_TIMEOUT секунд)
            updates = api_get(
                "getUpdates", offset=offset, timeout=POLL_TIMEOUT
            ).get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                if message.get("chat", {}).get("id") != TELEGRAM_CHAT_ID:
                    continue  # команды принимаем только из своего чата
                command = (message.get("text") or "").strip().lower()
                command = command.lstrip("/").split("@")[0]
                if command == "log":
                    streaming = True
                    pos = LOG_FILE.stat().st_size if LOG_FILE.exists() else 0
                    pending = ""
                    send(f"читаю {LOG_FILE.name} (с текущего конца файла)")
                elif command == "stoplog":
                    streaming = False
                    send("остановлено")

            # 2. новые строки лога (позицию двигаем ТОЛЬКО после успешной
            #    отправки — при сбое строки не теряются, повторим)
            if streaming:
                lines, new_pos, new_pending = tail_lines(pos, pending)
                if lines:
                    send_lines(lines)
                pos, pending = new_pos, new_pending
        except Exception as exc:  # noqa: BLE001 — отладочный бот не должен падать
            print(f"log_bot: {type(exc).__name__}: {exc}")
            time.sleep(IDLE_SLEEP)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nlog_bot: выход")
