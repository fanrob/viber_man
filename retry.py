"""Повторение действий с экраном/мышью/клавиатурой до успеха + настройка логов.

При работе через RDP (и особенно после отключения от виртуалки командой
``tscon <id> /dest:console``) часть операций с экраном начинает отдавать
«Отказано в доступе» (PermissionError, mss ScreenShotError «BitBlt» и т.п.).
Сбой временный, поэтому каждая функция, которая читает экран или двигает
курсор/мышь/клавиатуру, оборачивается декоратором @retry_forever: действие
повторяется БЕЗ ограничения числа попыток, пока не пройдёт успешно.

Каждая неудачная попытка пишется в лог одной строкой вида:

    29.11.2026 14:03:12 [ERROR] ocr_screen: capture_region — попытка 1: PermissionError: ...

то есть «время по Минску (человеческое) — функция — текст ошибки».

Настройки логов (формат с временем по Минску) применяются здесь же, чтобы
все точки входа (main.py, telegram_bot.py, ocr_screen.py) логировали
одинаково: модуль импортируется раньше остальных.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Callable, TypeVar, cast

# Минск: постоянный UTC+3 (Беларусь не переводит часы с 2011 года).
MINSK_TZ = timezone(timedelta(hours=3))

RETRY_DELAY = 0.5  # секунд между попытками (вне зависимости от их количества)

# Файл логов рядом с модулем — его же читает отладочный log_bot.py
LOG_FILE = Path(__file__).with_name("viber.log")


def _minsk_converter(ts: float | None = None) -> time.struct_time:
    """Конвертер времени для logging (вместо time.gmtime): часы по Минску."""
    moment = time.time() if ts is None else ts
    return datetime.fromtimestamp(moment, MINSK_TZ).timetuple()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%d.%m.%Y %H:%M:%S",
    # в файл (append, utf-8 — кириллица) + по-прежнему в консоль
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
# staticmethod: logging вызывает converter как self.converter(ts) через класс
logging.Formatter.converter = staticmethod(_minsk_converter)  # type: ignore[assignment]

F = TypeVar("F", bound=Callable)


def retry_forever(func: F) -> F:
    """Повторять вызов func без ограничения числа попыток, пока не пройдёт.

    Перехватывается любая Exception (ошибки доступа к экрану, мыши,
    клавиатуры, окнам и т.д.), кроме KeyboardInterrupt/SystemExit — по ним
    выход работает как обычно.

    Каждая неудачная попытка логируется строкой
    «время по Минску — имя функции — текст ошибки».
    """
    log = logging.getLogger(getattr(func, "__module__", __name__))

    @wraps(func)
    def wrapper(*args, **kwargs):
        attempt = 0
        while True:
            try:
                return func(*args, **kwargs)
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:  # noqa: BLE001 — временный сбой, повторяем
                attempt += 1
                log.error(
                    "%s — попытка %d: %s: %s",
                    getattr(func, "__qualname__", func.__name__),
                    attempt,
                    type(exc).__name__,
                    exc,
                )
                time.sleep(RETRY_DELAY)

    return cast(F, wrapper)
