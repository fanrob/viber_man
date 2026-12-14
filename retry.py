"""Повторение действий с экраном/мышью/клавиатурой до успеха + настройка логов.

При работе через RDP (и особенно после отключения от виртуалки командой
``tscon <id> /dest:console``) часть операций с экраном начинает отдавать
«Отказано в доступе» (PermissionError, mss ScreenShotError «BitBlt» и т.п.).
Сбой временный, поэтому каждая функция, которая читает экран или двигает
курсор/мышь/клавиатуру, оборачивается декоратором @retry_forever: действие
повторяется БЕЗ ограничения числа попыток, пока не пройдёт успешно.

Каждая неудачная попытка пишется в лог одной строкой вида:

    29.11.2026 14:03:12 [ERROR] ocr_screen: capture_region: попытка 1: PermissionError: ... — область действия: x=100, y=200, 300x300 — снимок области скана (x=100, y=200, 300x300): ...errors\\scan_capture_region_29112026_140312.png — весь экран: ...errors\\capture_region_29112026_140312.png

то есть «время по Минску — имя функции — попытка и текст ошибки — область
действия по аргументам функции — имена изображений в errors/». На ПЕРВОЙ
ошибке одного вызова к строке добавляется ещё и полный стек вызовов
(traceback); повторы того же вызова — только текст.

ВНЕШТАТНЫЕ СИТУАЦИИ (меню не найдено, файл не сохранился, ошибка
сканирования и т.п.) логируются одной функцией log_failure — её же
использует retry_forever. В строку ERROR попадает максимум информации о
сбое плюс имена двух изображений в папке errors/:

    * снимок последней сканированной области — тот кадр, с которым работала
      функция; если кадра нет (скана ещё не было либо захват не удался) —
      новый снимок тех же координат;
    * снимок ВСЕГО экрана — снимается всегда, даже когда сканирования не
      было (сбой мог произойти вне скана), рамкой на нём обводится область
      последнего сканирования.

Оба снимаются не чаще ERROR_SCREENSHOT_INTERVAL секунд на пару
«функция / тип события» — иначе при затянувшемся сбое папка забьётся
кадрами (в строке лога это тоже отмечается).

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


def _safe_name(func_name: str) -> str:
    """Имя функции, пригодное для имени файла."""
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in func_name)


def _throttle(key: tuple[str, str]) -> bool:
    """Разрешён ли снимок экрана для пары (функция, тип события).

    False — такой же снимок уже делался меньше ERROR_SCREENSHOT_INTERVAL
    секунд назад (главный цикл опрашивает экран каждые доли секунды, иначе
    при длительном сбое папка errors/ забьётся кадрами).
    """
    now = time.monotonic()
    with _screenshot_lock:
        last = _last_screenshots.get(key)
        if last is not None and now - last < ERROR_SCREENSHOT_INTERVAL:
            return False
        _last_screenshots[key] = now
    return True


def _grab_full_screen(func_name: str,
                      region: tuple[int, int, int, int] | None = None) -> Path | None:
    """Снимок ВСЕГО экрана в errors/ (частоту проверяет _throttle).

    Args:
        func_name: имя функции — попадает в имя файла.
        region: (x, y, w, h) область в координатах экрана — обводится
            красной рамкой на скриншоте; None — без рамки.

    Returns:
        Путь к файлу либо None, если экран снять не удалось.
    """
    try:
        import mss
        from PIL import Image, ImageDraw

        stamp = datetime.now().strftime("%d%m%Y_%H%M%S_%f")[:-3]
        path = ERRORS_FOLDER / f"{_safe_name(func_name)}_{stamp}.png"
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
    except Exception:  # noqa: BLE001 — сбой экрана не должен ронять лог
        return None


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
    if not _throttle((func_name, kind)):
        return None
    return _grab_full_screen(func_name, region)


# ---------------------------------------------------------------------------
# Последний кадр сканирования экрана (для лога внештатных ситуаций)
# ---------------------------------------------------------------------------

# Обновляется ocr_screen.ScreenAnalyzer.capture_region:
#   * _last_scan      — последний УДАЧНЫЙ кадр области (x, y, w, h, изображение);
#   * _scan_attempt   — координаты области, которую сканируют прямо сейчас
#                       (запоминаются ДО захвата, чтобы при сбое захвата
#                       можно было повторить снимок с теми же координатами).
_scan_lock = threading.Lock()
_last_scan: tuple[int, int, int, int, object] | None = None
_scan_attempt: tuple[int, int, int, int] | None = None


def record_scan_attempt(x: int, y: int, width: int, height: int) -> None:
    """Запомнить координаты области, которую начинают сканировать."""
    global _scan_attempt
    with _scan_lock:
        _scan_attempt = (x, y, width, height)


def record_scan(x: int, y: int, width: int, height: int, image) -> None:
    """Запомнить удачный кадр области экрана — «последнее изображение скана».

    Args:
        x, y, width, height: координаты области в системе экрана.
        image: изображение области (PIL.Image) либо None.
    """
    global _last_scan
    with _scan_lock:
        _last_scan = (x, y, width, height, image)


def _save_last_scan_image(func_name: str) -> tuple[tuple[int, int, int, int] | None, Path | None]:
    """Сохранить в errors/ снимок последней сканированной области экрана.

    Берётся последний удачный кадр скана; если его нет (скана ещё не было
    либо захват не удался) — делается новый снимок тех же координат, что
    сканировались в последний раз.

    Returns:
        ((x, y, w, h), путь) — область и файл снимка;
        (None, None) — сканирования не было вовсе;
        (область, None) — кадр снять не удалось (координаты всё равно
        пригодятся, чтобы обвести область на скриншоте всего экрана).
    """
    with _scan_lock:
        scan, attempt = _last_scan, _scan_attempt
    if scan is not None:
        x, y, width, height, image = scan
    elif attempt is not None:
        x, y, width, height = attempt
        image = None
    else:
        return None, None
    region = (x, y, width, height)
    try:
        if image is None:
            import mss
            from PIL import Image

            with mss.mss() as sct:
                shot = sct.grab({"left": x, "top": y,
                                 "width": width, "height": height})
                image = Image.frombytes("RGB", shot.size, shot.rgb)
        stamp = datetime.now().strftime("%d%m%Y_%H%M%S_%f")[:-3]
        path = ERRORS_FOLDER / f"scan_{_safe_name(func_name)}_{stamp}.png"
        ERRORS_FOLDER.mkdir(exist_ok=True)
        image.save(path)
        return region, path
    except Exception:  # noqa: BLE001 — сбой экрана не должен ронять лог
        return region, None


def log_failure(log: logging.Logger, func_name: str, kind: str,
                message: str, *args, exc: BaseException | None = None) -> None:
    """Лог внештатной ситуации: максимум информации о сбое + изображения.

    В одну строку ERROR пишется:

        <имя функции>: <сообщение с подстановкой args> —
        снимок области скана (x, y, WxH): <файл> — весь экран: <файл>

    и, если передан exc, полный стек вызовов (traceback) этой ошибки.

    Изображения (оба в errors/):
        * снимок последней сканированной области — тот кадр, с которым
          работала функция; если кадра нет — новый снимок тех же координат;
        * снимок ВСЕГО экрана — снимается всегда, даже когда сканирования
          не было (сбой мог произойти вне скана).

    Снимки делаются не чаще ERROR_SCREENSHOT_INTERVAL секунд на пару
    (func_name, kind); при пропуске об этом пишется в той же строке.

    Args:
        log: логгер (обычно logging.getLogger(__name__) вызывающего модуля).
        func_name: имя функции/события — префикс строки и имя файлов.
        kind: тип события — участвует в ключе ограничителя частоты.
        message: текст сообщения (заполнители %s/%d — в args).
        *args: значения подстановки в message.
        exc: исключение — если задан, к строке добавляется traceback.
    """
    throttled = not _throttle((func_name, kind))
    region: tuple[int, int, int, int] | None = None
    region_path: Path | None = None
    screen_path: Path | None = None
    if not throttled:
        region, region_path = _save_last_scan_image(func_name)
        screen_path = _grab_full_screen(func_name, region)

    text = message % args if args else message
    parts = [f"{func_name}: {text}"]
    if throttled:
        parts.append(
            "скриншоты не снимались (не чаще одного раза в "
            f"{int(ERROR_SCREENSHOT_INTERVAL)} с на пару «функция / тип события»)"
        )
    else:
        if region is None:
            parts.append("сканирования экрана не было")
        elif region_path is not None:
            parts.append(
                f"снимок области скана (x={region[0]}, y={region[1]}, "
                f"{region[2]}x{region[3]}): {region_path}"
            )
        else:
            parts.append(
                f"область скана (x={region[0]}, y={region[1]}, "
                f"{region[2]}x{region[3]}): снимок не снят"
            )
        if screen_path is not None:
            parts.append(f"весь экран: {screen_path}")
        else:
            parts.append("снимок всего экрана не снят")
    log.error(" — ".join(parts), exc_info=exc)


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

    Каждая неудачная попытка логируется через log_failure строкой
    «время по Минску — имя функции — попытка N — тип и текст ошибки», к
    которой добавляются имена изображений в errors/ (снимок последней
    сканированной области и снимок всего экрана) и область действия функции
    по её аргументам. На ПЕРВОЙ ошибке одного вызова к строке добавляется
    ещё и полный стек вызовов (traceback); повторы того же вызова и слишком
    частые ошибки — только текст (см. ERROR_SCREENSHOT_INTERVAL).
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
                name = getattr(func, "__qualname__", func.__name__)
                # область действия функции по её аргументам (x, y [, w, h])
                hint = _region_from_args(func, args, kwargs)
                where = ("" if hint is None else
                         " — область действия: x=%d, y=%d, %dx%d" % hint)
                log_failure(
                    log, name, type(exc).__name__,
                    "попытка %d: %s: %s%s",
                    attempt, type(exc).__name__, exc, where,
                    # traceback — только на первой ошибке вызова, иначе при
                    # затянувшемся сбое лог заливался бы стеками
                    exc=exc if attempt == 1 else None,
                )
                time.sleep(RETRY_DELAY)

    return cast(F, wrapper)
