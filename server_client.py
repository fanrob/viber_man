"""HTTP-клиент сервера chat-multip (API интеграции, см. INTEGRATION.md).

Два направления:

    send_incoming()   — входящее сообщение клиента из Viber на сервер
                        (POST /v1/integration/messages, заявка создаётся сама);
    send_attachment() — входящий файл/фото клиента (POST /v1/integration/
                        attachments, multipart/form-data);
    download_attachment() — скачать вложение ответа мастера (GET /v1/
                        integration/attachments/{id}, байты файла);
    fetch_outbox()    — забрать ответы мастеров, ждущие отправки клиенту
                        (GET /v1/integration/outbox, long-poll);
    ack_sent()/ack_failed() — подтвердить доставку (или сбой), иначе через
                       120 секунд сообщение вернётся в очередь.

Только стандартная библиотека (urllib), как в telegram_bot.py.
"""

import hashlib
import json
import logging
import mimetypes
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Настройки сервера
# ---------------------------------------------------------------------------

SERVER_HOST = "178.124.207.83"  #"192.168.1.6"  
SERVER_PORT = 20124            # CHAT_MULTI_API_PORT на сервере
SERVER_BASE_URL = f"http://{SERVER_HOST}:{SERVER_PORT}/v1/integration"

# Токен из таблицы settings сервера (ключ integration_token). Пустая строка —
# доступ открыт (режим локальной сети).
INTEGRATION_TOKEN = ""

CHANNEL = "viber"              # имя канала на сервере

HTTP_TIMEOUT = 15              # таймаут обычного запроса, сек
ATTACHMENT_TIMEOUT = 60         # таймаут загрузки файла (до 20 МБ), сек
OUTBOX_WAIT = 25               # long-poll очереди исходящих, сек
# таймаут запроса к outbox должен быть больше wait, иначе упрёмся в 504
OUTBOX_TIMEOUT = OUTBOX_WAIT + 15


class ServerError(RuntimeError):
    """Сетевая ошибка либо HTTP-ответ не 2xx.

    status — HTTP-код ответа; None — сетевая ошибка (временный сбой).
    Коды 413/415/422 — постоянный отказ сервера, повторять бессмысленно.
    """

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Низкоуровневый запрос
# ---------------------------------------------------------------------------

def _headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if INTEGRATION_TOKEN:
        headers["X-Integration-Token"] = INTEGRATION_TOKEN
    return headers


def _request(method: str, path: str,
             payload: Optional[Union[Dict[str, Any], bytes]] = None,
             timeout: int = HTTP_TIMEOUT,
             content_type: Optional[str] = None):
    """Выполнить запрос к SERVER_BASE_URL + path.

    Args:
        payload: dict — тело JSON; bytes — готовое тело как есть
            (для multipart, content_type задаётся отдельным аргументом).
        content_type: Content-Type для bytes-тела (иначе — application/json).

    Returns:
        (status, data): data — разобранный JSON или None (пустое тело, 204).

    Raises:
        ServerError: сеть недоступна, HTTP != 2xx или тело не JSON;
            у ошибки есть .status (HTTP-код или None для сетевых сбоев).
    """
    url = SERVER_BASE_URL + path
    headers = _headers()
    data = None
    if isinstance(payload, bytes):
        data = payload
        headers["Content-Type"] = content_type or "application/octet-stream"
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if content_type:
            headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        raise ServerError(
            f"{method} {path} -> HTTP {exc.code}: "
            f"{body.decode('utf-8', 'replace')[:300]}",
            status=exc.code,
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ServerError(f"{method} {path}: {exc}") from exc

    if status == 204 or not body:
        return status, None
    try:
        return status, json.loads(body)
    except ValueError as exc:
        raise ServerError(f"{method} {path}: тело ответа не JSON") from exc


# ---------------------------------------------------------------------------
# Входящие сообщения (клиент -> сервер)
# ---------------------------------------------------------------------------

def make_msg_id(chat: str, text: str, when: Any = None) -> str:
    """Стабильный ключ идемпотентности сообщения (работает между запусками).

    Сервер по нему отсеивает дубли: повторная отправка одного и того же
    сообщения (например, при перечитывании чата) ничего не изменит.
    """
    raw = f"{chat}\x00{when}\x00{text}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def send_incoming(peer: str, text: str, sender_name: str = "",
                  client_name: str = "", msg_id: Optional[str] = None,
                  sent_at: Optional[str] = None) -> bool:
    """Отправить входящее сообщение клиента на сервер.

    Args:
        peer: адресат во внешнем мессенджере (пока — имя чата, viber_id позже);
        text: текст сообщения (нельзя пустой);
        sender_name: кто написал (для групповых чатов);
        client_name: отображаемое имя клиента в списке заявок;
        msg_id: ключ идемпотентности (см. make_msg_id);
        sent_at: время сообщения в мессенджере, ISO 8601 до секунды
            (см. INTEGRATION.md, «Время сообщений»); None — время сервера.

    Returns:
        True — сервер принял сообщение (в т.ч. как дубль).
    """
    payload: Dict[str, Any] = {"peer": peer, "text": text, "channel": CHANNEL}
    if sender_name:
        payload["sender_name"] = sender_name
    if client_name:
        payload["client_name"] = client_name
    if msg_id:
        payload["msg_id"] = msg_id
    if sent_at:
        payload["sent_at"] = sent_at

    try:
        _, data = _request("POST", "/messages", payload)
    except ServerError as exc:
        logger.error("send_incoming: %s", exc)
        return False

    if data and data.get("duplicate"):
        logger.info("send_incoming: дубль msg_id=%s — пропущен", msg_id)
    elif data and data.get("message") is None:
        # Заявку закрыли параллельно, сообщение записать не удалось — стоит повторить
        logger.warning("send_incoming: сообщение не записано (заявка закрыта?), peer=%r", peer)
        return False
    return True


# ---------------------------------------------------------------------------
# Входящие файлы (клиент -> сервер), см. INTEGRATION.md, раздел 3
# ---------------------------------------------------------------------------

# MIME-типы из белого списка сервера (jpg/png/webp/gif, mp4, mp3/ogg/m4a,
# pdf, txt, doc/xls + docx/xlsx, zip); чужой тип сервер отклонит кодом 415.
_MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4",
    ".pdf": "application/pdf", ".txt": "text/plain",
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".zip": "application/zip",
}


def _guess_mime(filename: str) -> str:
    """Content-Type файла по расширению (fallback — mimetypes/бинарный)."""
    ext = Path(filename).suffix.lower()
    if ext in _MIME_BY_EXT:
        return _MIME_BY_EXT[ext]
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def _encode_multipart(fields: Dict[str, str], file_field: str,
                      filename: str, content: bytes,
                      mime: str) -> Tuple[bytes, str]:
    """Собрать тело multipart/form-data (стандартная библиотека).

    Returns:
        (тело, Content-Type с boundary).
    """
    boundary = "----viberbot" + uuid.uuid4().hex
    crlf = "\r\n"
    parts: List[bytes] = []
    for name, value in fields.items():
        parts.append(f"--{boundary}{crlf}".encode("utf-8"))
        parts.append(f'Content-Disposition: form-data; name="{name}"{crlf}{crlf}'.encode("utf-8"))
        parts.append(str(value).encode("utf-8"))
        parts.append(crlf.encode("utf-8"))
    # имя файла: кавычки/разделители убираем, не-ASCII дублируем в filename*
    safe_name = (filename.replace('"', "").replace("\\", "_")
                 .replace("/", "_").strip() or "file")
    disposition = f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"'
    if not safe_name.isascii():
        disposition += f"; filename*=UTF-8''{urllib.parse.quote(safe_name, safe='')}"
    parts.append(f"--{boundary}{crlf}".encode("utf-8"))
    parts.append(f"{disposition}{crlf}".encode("utf-8"))
    parts.append(f"Content-Type: {mime}{crlf}{crlf}".encode("utf-8"))
    parts.append(content)
    parts.append(crlf.encode("utf-8"))
    parts.append(f"--{boundary}--{crlf}".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def send_attachment(path: str, peer: str, file_id: str = "",
                    sent_at: str = "", client_name: str = "",
                    sender_name: str = "", text: str = "") -> bool:
    """Отправить файл клиента на сервер (POST /attachments, multipart).

    Файл сразу становится сообщением в истории заявки — заявка заводится
    или находится сама, как для текстовой реплики. Несколько файлов одного
    сообщения — несколько запросов с одним sent_at и разными file_id
    (INTEGRATION.md, «Несколько файлов одного сообщения»).

    Args:
        path: путь к файлу на диске;
        peer: чат, из которого пришёл файл;
        file_id: ключ идемпотентности, уникален на файл; повтор того же
            file_id вернёт duplicate=true и ничего не изменит;
        sent_at: время сообщения, ISO 8601 до секунды; "" — время сервера;
        client_name: отображаемое имя клиента;
        sender_name: кто прислал (в групповом чате);
        text: подпись к файлу (становится текстом сообщения).

    Returns:
        True — сервер принял файл (в т.ч. как дубль).

    Raises:
        ServerError: сетевая ошибка (status=None, повторить позже) либо
            отказ сервера; status 413/415/422 — постоянный, файл не
            загрузить никогда, повторять бессмысленно.
        OSError: файл не читается с диска.
    """
    file_path = Path(path)
    content = file_path.read_bytes()
    fields: Dict[str, str] = {"peer": peer, "channel": CHANNEL}
    if sent_at:
        fields["sent_at"] = sent_at
    if file_id:
        fields["file_id"] = file_id
    if client_name:
        fields["client_name"] = client_name
    if sender_name:
        fields["sender_name"] = sender_name
    if text:
        fields["text"] = text
    body, content_type = _encode_multipart(
        fields, "file", file_path.name, content, _guess_mime(file_path.name)
    )
    # ошибки НЕ скрываем: вызывающий код решает, повторить или списать строку
    _, data = _request("POST", "/attachments", payload=body,
                       timeout=ATTACHMENT_TIMEOUT, content_type=content_type)
    if data and data.get("duplicate"):
        logger.info("send_attachment: дубль file_id=%s — пропущен", file_id)
    else:
        logger.info("send_attachment: %s (%d байт) отправлен, peer=%r",
                    file_path.name, len(content), peer)
    return True


# ---------------------------------------------------------------------------
# Исходящие сообщения (сервер -> клиент)
# ---------------------------------------------------------------------------

def download_attachment(attachment_id: str, dest_dir: Path,
                        filename: str = "") -> Path:
    """Скачать вложение ответа мастера на диск (GET /attachments/{id}).

    Используется перед отправкой файла в Viber: файл сначала сохраняется
    локально, затем его полный путь кладётся в буфер обмена (см.
    INTEGRATION.md, «Вложения ответов мастеров»).

    Args:
        attachment_id: идентификатор вложения из outbox;
        dest_dir: папка, куда сохранить (создаётся при необходимости);
        filename: имя файла; "" — возьмётся из Content-Disposition
            (fallback — attachment_id).

    Returns:
        Путь к сохранённому файлу.

    Raises:
        ServerError: сетевая ошибка либо HTTP != 2xx (у ошибки есть .status).
    """
    url = f"{SERVER_BASE_URL}/attachments/{urllib.parse.quote(str(attachment_id))}"
    request = urllib.request.Request(url, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=ATTACHMENT_TIMEOUT) as response:
            content = response.read()
            disposition = response.headers.get("Content-Disposition", "")
    except urllib.error.HTTPError as exc:
        body = exc.read()
        raise ServerError(
            f"GET /attachments/{attachment_id} -> HTTP {exc.code}: "
            f"{body.decode('utf-8', 'replace')[:300]}",
            status=exc.code,
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ServerError(f"GET /attachments/{attachment_id}: {exc}") from exc

    name = filename or _filename_from_disposition(disposition) or str(attachment_id)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / Path(name).name  # basename: имя из заголовка не выходит наружу
    dest.write_bytes(content)
    logger.info("download_attachment: %s -> %s (%d байт)",
                attachment_id, dest, len(content))
    return dest


def _filename_from_disposition(disposition: str) -> str:
    """Имя файла из Content-Disposition: form-data; filename="..."."""
    if not disposition:
        return ""
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposition,
                      re.IGNORECASE)
    if not match:
        return ""
    value = match.group(1).strip()
    try:
        return urllib.parse.unquote(value) if "%" in value else value
    except (ValueError, UnicodeDecodeError):
        return value


def fetch_outbox(wait: int = OUTBOX_WAIT, limit: int = 1) -> List[Dict[str, Any]]:
    """Забрать ответы мастеров из очереди (long-poll).

    Returns:
        Список сообщений; пустой — за `wait` секунд ответов не было (204).

    Raises:
        ServerError: сеть/HTTP-ошибка — вызывающий код должен сделать паузу
        и повторить опрос.
    """
    path = f"/outbox?channel={CHANNEL}&wait={wait}&limit={limit}"
    _, data = _request("GET", path, timeout=wait + 15)
    if not data:
        return []
    return data.get("messages") or []


def ack_sent(outbox_id: int) -> bool:
    """Подтвердить, что сообщение доставлено клиенту (delivery = sent)."""
    try:
        _request("POST", f"/outbox/{outbox_id}/sent?channel={CHANNEL}")
        return True
    except ServerError as exc:
        logger.error("ack_sent(%s): %s", outbox_id, exc)
        return False


def ack_failed(outbox_id: int, error: str) -> bool:
    """Сообщить о сбое отправки: сообщение вернётся в очередь (до 5 попыток)."""
    try:
        _request("POST", f"/outbox/{outbox_id}/failed?channel={CHANNEL}",
                 {"error": error[:500]})
        return True
    except ServerError as exc:
        logger.error("ack_failed(%s): %s", outbox_id, exc)
        return False
