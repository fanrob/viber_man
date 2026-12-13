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

При ПЕРВОЙ ошибке внутри одного вызова функции дополнительно снимается
скриншот ВСЕГО экрана в папку errors/ рядом с этим файлом, и путь к нему
указывается в строке лога:

    ... capture_region — попытка 1: PermissionError: ... — скриншот: ...errors\\capture_region_29112026_140312.png

Если у функции известны координаты области (аргументы x, y [width, height]),
на скрин дорисовывается красная рамка этой области — сразу видно, с чем
работала функция. Повторные попытки того же вызова и вызовы,
повторяющиеся чаще ERROR_SCREENSHOT_INTERVAL секунд с той же функцией и
той же ошибкой, — только текстовый лог (иначе папка забьётся кадрами).

Настройки логов (формат с временем по Минску) применяются здесь же, чтобы
все точки входа (main.py, telegram_bot.py, ocr_screen.py) логировали
одинаково: модуль импортируется раньше остальных.
"""

import inspect
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Callable, TypeVar, cast

import viber_config as cfg

# Минск: постоянный UTC+3 (Беларусь не переводит часы с 2011 года).
MINSK_TZ = timezone(timedelta(hours=3))

RETRY_DELAY = 0.5  # секунд между попытками (вне зависимости от их количества)

# Файл логов рядом с модулем — его же читает отладочный log_bot.py
LOG_FILE = Path(__file__).with_name("viber.log")

# Скриншоты ошибок сканирования/поиска по экрану — в отдельной папке
ERRORS_FOLDER = Path(__file__).with_name("errors")

# Минимальная пауза между скриншотами одной функции с одной и той же ошибкой:
# чаще — только текстовый лог (главный цикл опрашивает экран каждые доли
# секунды, иначе при длительном сбое папка забьётся кадрами).
ERROR_SCREENSHOT_INTERVAL = 60.0  # секунд

_screenshot_lock = threading.Lock()
_last_screenshots: dict[tuple[str, str], float] = {}


def _region_from_args(func: Callable, args: tuple, kwargs: dict) -> tuple[int, int, int, int] | None:
    """Область экрана (x, y, w, h), с которой работала функция — по её аргументам.

    Считаем, что координаты названы как обычно: x, y (+ width/height либо
    w/h) — прямоугольник; только x, y — квадрат 60×60 вокруг точки (клик,
    скролл). Нужных аргументов нет — None (рамку рисовать не на чем).
    """
    try:
        params = inspect.signature(func).bind(*args, **kwargs).arguments
    except (TypeError, ValueError):
        return None
    x, y = params.get("x"), params.get("y")
    if not (isinstance(x, int) and isinstance(y, int)):
        return None
    w = params.get("width", params.get("w"))
    h = params.get("height", params.get("h"))
    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
        return (x, y, w, h)
    return (x - 30, y - 30, 60, 60)


def save_error_screenshot(func_name: str, kind: str,
                          region: tuple[int, int, int, int] | None = None) -> Path | None:
    """Скриншот ВСЕГО экрана при ошибке (см. ERROR_SCREENSHOT_INTERVAL).

    Args:
        func_name: имя функции — попадает в имя файла.
        kind: тип ошибки/события — участвует в ключе ограничителя частоты.
        region: (x, y, w, h) область в координатах экрана — обводится
            красной рамкой на скриншоте; None — без рамки.

    Returns:
        Путь к сохранённому файлу, либо None — скриншот не понадобился
        (такой же был недавно) или экран снять не удалось.
    """
    key = (func_name, kind)
    now = time.monotonic()
    with _screenshot_lock:
        last = _last_screenshots.get(key)
        if last is not None and now - last < ERROR_SCREENSHOT_INTERVAL:
            return None
        _last_screenshots[key] = now
    try:
        import mss
        from PIL import Image, ImageDraw

        stamp = datetime.now().strftime("%d%m%Y_%H%M%S_%f")[:-3]
        safe_name = "".join(
            c if c.isalnum() or c in "._-" else "_" for c in func_name
        )
        path = ERRORS_FOLDER / f"{safe_name}_{stamp}.png"
        ERRORS_FOLDER.mkdir(exist_ok=True)
        with mss.mss() as sct:
            mon = sct.monitors[0]  # 0 = объединённая область всех мониторов
            shot = sct.grab(mon)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
            if region is not None:
                # координаты аргументов — в системе экрана (основной монитор
                # в нуле), а скрин покрывает весь виртуальный стол: сдвигаем
                # рамку на левый верхний угол снимка
                x0, y0 = region[0] - mon["left"], region[1] - mon["top"]
                x1, y1 = x0 + region[2] - 1, y0 + region[3] - 1
                x0, y0 = max(0, x0), max(0, y0)
                x1 = min(img.width - 1, x1)
                y1 = min(img.height - 1, y1)
                if x1 > x0 and y1 > y0:
                    ImageDraw.Draw(img).rectangle(
                        (x0, y0, x1, y1), outline=(255, 0, 0), width=3
                    )
            img.save(path)
        return path
    except Exception:  # noqa: BLE001 — сбой экрана не должен ронять повтор
        return None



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

# Расширенная отладка чтения сообщений (cfg.DEBUG_READ_MESSAGES): поднимаем
# уровень до DEBUG только у модулей проекта, чтобы строки отладки цепочки
# чтения (префикс READ-DEBUG, см. ocr_screen.dbg_read) попадали в лог.
# Сторонние библиотеки остаются на INFO и не заливают лог своими строками.
if cfg.DEBUG_READ_MESSAGES:
    for _dbg_name in ("ocr_screen", "viber_window", "main"):
        logging.getLogger(_dbg_name).setLevel(logging.DEBUG)

F = TypeVar("F", bound=Callable)


def retry_forever(func: F) -> F:
    """Повторять вызов func без ограничения числа попыток, пока не пройдёт.

    Перехватывается любая Exception (ошибки доступа к экрану, мыши,
    клавиатуры, окнам и т.д.), кроме KeyboardInterrupt/SystemExit — по ним
    выход работает как обычно.

    Каждая неудачная попытка логируется строкой
    «время по Минску — имя функции — текст ошибки». На первой ошибке
    одного вызова дополнительно снимается скриншот ВСЕГО экрана в errors/
    с рамкой области действия функции (путь указывается в строке лога);
    повторы того же вызова и слишком частые ошибки — только текст
    (см. ERROR_SCREENSHOT_INTERVAL).
    """
    log = logging.getLogger(getattr(func, "__module__", __name__))

    @wraps(func)
    def wrapper(*args, **kwargs):
        attempt = 0
        shot_taken = False  # скриншот в ЭТОМ вызове уже пробовали снять
        while True:
            try:
                return func(*args, **kwargs)
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:  # noqa: BLE001 — временный сбой, повторяем
                attempt += 1
                name = getattr(func, "__qualname__", func.__name__)
                shot = None
                if not shot_taken:
                    shot_taken = True
                    # весь экран + рамка области действия (по аргументам)
                    shot = save_error_screenshot(
                        name, type(exc).__name__,
                        _region_from_args(func, args, kwargs),
                    )
                if shot is not None:
                    log.error(
                        "%s — попытка %d: %s: %s — скриншот: %s",
                        name, attempt, type(exc).__name__, exc, shot,
                    )
                else:
                    log.error(
                        "%s — попытка %d: %s: %s",
                        name, attempt, type(exc).__name__, exc,
                    )
                time.sleep(RETRY_DELAY)

    return cast(F, wrapper)
