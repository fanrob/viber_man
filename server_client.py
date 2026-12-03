"""HTTP-клиент сервера chat-multip (API интеграции, см. INTEGRATION.md).

Два направления:

    send_incoming()  — входящее сообщение клиента из Viber на сервер
                       (POST /v1/integration/messages, заявка создаётся сама);
    fetch_outbox()   — забрать ответы мастеров, ждущие отправки клиенту
                       (GET /v1/integration/outbox, long-poll);
    ack_sent()/ack_failed() — подтвердить доставку (или сбой), иначе через
                       120 секунд сообщение вернётся в очередь.

Только стандартная библиотека (urllib), как в telegram_bot.py.
"""

import hashlib
import json
import logging
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Настройки сервера (ПОМЕНЯТЬ на боевые)
# ---------------------------------------------------------------------------

SERVER_HOST = "192.168.1.100"  # TODO: боевой адрес сервера chat-multip
SERVER_PORT = 21000            # CHAT_MULTI_API_PORT на сервере
SERVER_BASE_URL = f"http://{SERVER_HOST}:{SERVER_PORT}/v1/integration"

# Токен из таблицы settings сервера (ключ integration_token). Пустая строка —
# доступ открыт (режим локальной сети).
INTEGRATION_TOKEN = ""

CHANNEL = "viber"              # имя канала на сервере

HTTP_TIMEOUT = 15              # таймаут обычного запроса, сек
OUTBOX_WAIT = 25               # long-poll очереди исходящих, сек
# таймаут запроса к outbox должен быть больше wait, иначе упрёмся в 504
OUTBOX_TIMEOUT = OUTBOX_WAIT + 15


class ServerError(RuntimeError):
    """Сетевая ошибка либо HTTP-ответ не 2xx."""


# ---------------------------------------------------------------------------
# Низкоуровневый запрос
# ---------------------------------------------------------------------------

def _headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if INTEGRATION_TOKEN:
        headers["X-Integration-Token"] = INTEGRATION_TOKEN
    return headers


def _request(method: str, path: str, payload: Optional[Dict[str, Any]] = None,
             timeout: int = HTTP_TIMEOUT):
    """Выполнить запрос к SERVER_BASE_URL + path.

    Returns:
        (status, data): data — разобранный JSON или None (пустое тело, 204).

    Raises:
        ServerError: сеть недоступна, HTTP != 2xx или тело не JSON.
    """
    url = SERVER_BASE_URL + path
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=_headers(), method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        raise ServerError(
            f"{method} {path} -> HTTP {exc.code}: "
            f"{body.decode('utf-8', 'replace')[:300]}"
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
                  client_name: str = "", msg_id: Optional[str] = None) -> bool:
    """Отправить входящее сообщение клиента на сервер.

    Args:
        peer: адресат во внешнем мессенджере (пока — имя чата, viber_id позже);
        text: текст сообщения (нельзя пустой);
        sender_name: кто написал (для групповых чатов);
        client_name: отображаемое имя клиента в списке заявок;
        msg_id: ключ идемпотентности (см. make_msg_id).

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
# Исходящие сообщения (сервер -> клиент)
# ---------------------------------------------------------------------------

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
