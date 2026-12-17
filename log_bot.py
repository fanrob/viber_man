"""Отладочный Telegram-бот: стримит новые строки файла логов в чат.

Команды (принимаются только из чата tokens.TELEGRAM_CHAT_ID):
    log     — начать читать файл логов и слать в чат все новые строки
    stoplog — прекратить
    screen  — снять скриншот экрана и прислать картинкой в чат
    sendlog — прислать весь файл viber.log целиком как документ
    start   — запустить main.py (если ещё не запущен)
    stop    — убить процесс main.py
    restartbot — перезапустить сам бот (log_bot.py)
    cmd <команда> — выполнить команду в cmd и прислать вывод консоли

Принимаются и «log», и «/log», и «/log@ИмяБота» — как удобнее.

Запуск: python log_bot.py  (выход — Ctrl+C)

Файл логов (viber.log рядом с модулем) пишет сам проект: retry.py при
настройке логирования добавляет FileHandler — логи идут и в файл, и в
консоль. Путь задаётся константой LOG_FILE (должен совпадать с
retry.LOG_FILE).
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Tuple

from tokens import TELEGRAM_TOKEN, TELEGRAM_CHAT_ID

API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
HERE: Path = Path(__file__).resolve().parent
LOG_FILE: Path = Path(__file__).with_name("viber.log")
MAIN_SCRIPT: Path = HERE / "main.py"
OFFSET_FILE: Path = HERE / "log_bot.offset"     # состояние getUpdates (файл)
MAIN_ERR_LOG: Path = HERE / "main_console.log"  # stderr main.py (трейсбеки)

POLL_TIMEOUT = 10   # сек — long-poll getUpdates (успеваем поймать stoplog)
IDLE_SLEEP = 1.0    # сек — пауза после ошибки сети
CHUNK_LIMIT = 3800  # символов в одном сообщении (лимит Telegram — 4096)
DOC_LIMIT = 50 * 1024 * 1024  # байт — лимит документа в Telegram
CMD_TIMEOUT = 30     # сек — предел выполнения команды cmd
CMD_MAX_CHARS = 3800  # символов вывода в одном ответе (лимит — 4096)

# без окна консоли, чтобы фоновые powershell/taskkill не мигали
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# PowerShell ищет python-процессы с main.py в командной строке
_PS_FIND_MAIN = (
    'Get-CimInstance Win32_Process -Filter "Name LIKE \'python%\'" | '
    "Where-Object { $_.CommandLine -like '*main.py*' } | "
    "ForEach-Object { $_.ProcessId }"
)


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


def send_photo(data: bytes, filename: str, caption: str = "") -> None:
    """Отправить картинку в свой чат (multipart/form-data POST)."""
    mime = f'image/{"jpeg" if filename.endswith(".jpg") else "png"}'
    _send_upload("sendPhoto", "photo", data, filename, mime, caption)


def send_document(
    data: bytes, filename: str, caption: str = "", mime: str = "text/plain"
) -> None:
    """Отправить файл в свой чат как документ (multipart/form-data POST)."""
    _send_upload("sendDocument", "document", data, filename, mime, caption)


def _send_upload(
    method: str, field: str, data: bytes, filename: str, mime: str, caption: str
) -> None:
    """Общий multipart-POST для sendPhoto / sendDocument."""
    boundary = "logbot7f3a9c"
    parts: List[bytes] = []
    fields = {"chat_id": str(TELEGRAM_CHAT_ID)}
    if caption:
        fields["caption"] = caption[:1024]  # лимит подписи в Telegram
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; '
            f'name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
        f'filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + data
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    request = urllib.request.Request(
        f"{API}/{method}",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        response.read()


def capture_screen() -> Tuple[bytes, str]:
    """Снять все экраны; вернуть (байты картинки, расширение).

    По умолчанию PNG, но если файл вышел больше 9 МБ (лимит Telegram —
    10 МБ), перекодируется в JPEG с качеством 85.
    """
    from PIL import ImageGrab  # импорт здесь: старт бота не ждёт PIL

    shot = ImageGrab.grab(all_screens=True)
    buf = io.BytesIO()
    shot.save(buf, format="PNG")
    data = buf.getvalue()
    ext = "png"
    if len(data) > 9 * 1024 * 1024:
        buf = io.BytesIO()
        shot.save(buf, format="JPEG", quality=85)
        data, ext = buf.getvalue(), "jpg"
    return data, ext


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


def load_offset() -> int:
    """Позиция getUpdates из файла (чтобы после перезапуска бот не
    переигрывал старые апдейты — иначе команда restartbot зациклится)."""
    try:
        return int(OFFSET_FILE.read_text().strip())
    except (OSError, ValueError):
        return 0


def save_offset(offset: int) -> None:
    try:
        OFFSET_FILE.write_text(str(offset), encoding="utf-8")
    except OSError:
        pass  # не критично: худший случай — переигровка апдейта


def find_main_pids() -> List[int]:
    """PID всех python-процессов, запущенных с main.py в командной строке."""
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", _PS_FIND_MAIN],
            capture_output=True, text=True, timeout=30,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for token in out.stdout.split():
        if token.isdigit() and int(token) != os.getpid():
            pids.append(int(token))
    return pids


def start_main() -> str:
    """Запустить main.py, если он ещё не запущен; вернуть ответ в чат."""
    pids = find_main_pids()
    if pids:
        return f"main.py уже запущен (PID {', '.join(map(str, pids))})"
    with open(MAIN_ERR_LOG, "ab") as err:  # трейсбеки пишем в файл
        proc = subprocess.Popen(
            [sys.executable, str(MAIN_SCRIPT)],
            cwd=str(HERE),
            stdout=subprocess.DEVNULL,
            stderr=err,
        )
    time.sleep(1.5)  # даём упасть сразу, если старт не удался
    if proc.poll() is not None:
        return f"main.py завершился сразу (код {proc.returncode}), см. {MAIN_ERR_LOG.name}"
    return f"main.py запущен (PID {proc.pid})"


def stop_main() -> str:
    """Убить все процессы main.py; вернуть ответ в чат."""
    pids = find_main_pids()
    if not pids:
        return "main.py не запущен"
    for pid in pids:
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True, text=True, timeout=30,
            creationflags=_NO_WINDOW,
        )
    time.sleep(0.5)
    alive = [pid for pid in pids if pid in find_main_pids()]
    if alive:
        return f"не остановился: PID {', '.join(map(str, alive))}"
    return f"main.py остановлен (PID {', '.join(map(str, pids))})"


def run_cmd(command_line: str) -> str:
    """Выполнить строку в cmd и вернуть её вывод (плюс код возврата).

    Команда пишется во временный .cmd в UTF-8 с `chcp 65001` — так
    кириллица и кавычки доходят до консоли целыми (прямой `cmd /c`
    ломает и то, и другое: командная строка проходит через OEM-кодировку).
    stderr сворачивается в stdout.
    """
    if not command_line:
        return "использование: cmd <команда>, например: cmd tasklist"
    script = Path(tempfile.gettempdir()) / f"log_bot_cmd_{os.getpid()}.cmd"
    try:
        script.write_text(
            "@echo off\r\nchcp 65001 >nul\r\n" + command_line + "\r\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            ["cmd.exe", "/d", "/c", str(script)],
            cwd=str(HERE),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=_NO_WINDOW,
        )
    except OSError as exc:
        script.unlink(missing_ok=True)
        return f"$ {command_line}\nне выполнить: {exc}"
    try:
        out, _ = proc.communicate(timeout=CMD_TIMEOUT)
        body = out.decode("utf-8", errors="replace").rstrip()
        result = f"$ {command_line}\nкод {proc.returncode}\n{body}"
    except subprocess.TimeoutExpired:
        # /T — убить ДЕРЕВО: дочерний процесс иначе переживает cmd
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True, timeout=30, creationflags=_NO_WINDOW,
        )
        out, _ = proc.communicate(timeout=10)
        partial = (out or b"").decode("utf-8", errors="replace").rstrip()
        result = (
            f"$ {command_line}\nтаймаут {CMD_TIMEOUT} с, процесс убит\n{partial}"
        )
    finally:
        script.unlink(missing_ok=True)
    result = result.rstrip() or "$ (пустой вывод)"
    if len(result) > CMD_MAX_CHARS:
        result = result[:CMD_MAX_CHARS] + "\n… (вывод обрезан)"
    return result


def restart_bot() -> None:
    """Поднять копию log_bot.py и завершить текущий процесс."""
    send("перезапускаюсь...")
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve())],
        cwd=str(HERE),
    )  # без DETACHED_PROCESS: наследуем консоль, вывод останется виден
    os._exit(0)  # без обработки KeyboardInterrupt и atexit


def main() -> None:
    print(
        f"log_bot: лог-файл {LOG_FILE}; "
        "команды: log / stoplog / screen / sendlog / start / stop / "
        "restartbot / cmd"
    )
    offset = load_offset()  # не переигрываем апдейты после перезапуска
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
                save_offset(offset)  # до обработки: restartbot не повторит команду
                message = update.get("message") or {}
                if message.get("chat", {}).get("id") != TELEGRAM_CHAT_ID:
                    continue  # команды принимаем только из своего чата
                text = (message.get("text") or "").strip()
                parts = text.split(None, 1)
                # первое слово — команда (без «/» и «@Бот»), остальное — аргументы
                command = (
                    parts[0].lstrip("/").split("@")[0].lower() if parts else ""
                )
                args = parts[1].strip() if len(parts) > 1 else ""
                if command == "log":
                    streaming = True
                    pos = LOG_FILE.stat().st_size if LOG_FILE.exists() else 0
                    pending = ""
                    send(f"читаю {LOG_FILE.name} (с текущего конца файла)")
                elif command == "stoplog":
                    streaming = False
                    send("остановлено")
                elif command in ("screen", "screenshot"):
                    data, ext = capture_screen()
                    send_photo(
                        data,
                        f"screen.{ext}",
                        caption=f"экран {time.strftime('%d.%m.%Y %H:%M:%S')}",
                    )
                elif command in ("sendlog", "logfile"):
                    if not LOG_FILE.exists():
                        send(f"нет файла {LOG_FILE.name}")
                    elif LOG_FILE.stat().st_size > DOC_LIMIT:
                        size_mb = LOG_FILE.stat().st_size / 1024 / 1024
                        send(
                            f"{LOG_FILE.name} слишком большой "
                            f"({size_mb:.1f} МБ, лимит Telegram — 50 МБ)"
                        )
                    else:
                        send_document(
                            LOG_FILE.read_bytes(),
                            LOG_FILE.name,
                            caption=(
                                f"{LOG_FILE.name}, "
                                f"{LOG_FILE.stat().st_size} байт, "
                                f"{time.strftime('%d.%m.%Y %H:%M:%S')}"
                            ),
                        )
                elif command == "start":
                    send(start_main())
                elif command == "stop":
                    send(stop_main())
                elif command in ("restartbot", "reboot"):
                    restart_bot()  # не возвращаемся: процесс завершается
                elif command in ("cmd", "shell"):
                    send(run_cmd(args))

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
