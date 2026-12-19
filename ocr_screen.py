"""Утилиты экрана: скриншоты, OCR, поиск цвета, мышь и клавиатура.

Класс ScreenAnalyzer содержит переиспользуемые утилиты:
- снимки областей экрана и OCR;
- поиск пикселей нужного цвета;
- анализ рядов пикселей по уже полученному скрину (отрезки и группы
  одного цвета, границы участков в строке);
- клики, скролл колёсиком, ввод текста, нажатие клавиш (перед ними
  выполняется проверка входящего звонка, см. set_call_guard);
- поиск и активация окна по заголовку.

main() — фоновый цикл: каждые 5 секунд снимает весь экран, распознавает текст
(русский + английский) и записывает его в output.txt (перезаписывая файл целиком).
"""

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Sequence, Tuple

import mss
import pyautogui
import pyperclip
import pytesseract
from PIL import Image, ImageChops

import viber_config as cfg
from retry import retry_forever, record_scan, record_scan_attempt

DEBUG_SAVE_REGION = False  # сохранять снимки распознаваемых областей в region_*.png (отладка OCR)



TESSERACT_PATH = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
TESSERACT_PATH2 = r"C:\Users\56\AppData\Local\Tesseract-OCR\tesseract.exe"
OUTPUT_FILE = Path(__file__).with_name("output.txt")
INTERVAL = 5  # секунд
LANG = "rus+eng"

SCROLL_UP = 1
SCROLL_DOWN = -1


# ---------------------------------------------------------------------------
# Расширенная отладка чтения сообщений (флаг cfg.DEBUG_READ_MESSAGES)
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)


def dbg_read(msg: str, *args) -> None:
    """Строка отладки цепочки чтения входящих сообщений.

    Пишется в лог ТОЛЬКО при включённом флаге cfg.DEBUG_READ_MESSAGES,
    с префиксом READ-DEBUG — чтобы отладочные строки легко отфильтровать
    (grep READ-DEBUG viber.log). При включённом флаге уровень логирования
    модулей проекта поднимается до DEBUG в retry.py.

    Args:
        msg: формат сообщения (заполнители %s/%d — в args, как в logger).
        *args: значения подстановки.
    """
    if cfg.DEBUG_READ_MESSAGES:
        logger.debug("READ-DEBUG " + msg, *args)


# ---------------------------------------------------------------------------
# Проверка входящего звонка перед действиями мышью/клавиатурой
# ---------------------------------------------------------------------------

# Регистрирует ViberWindow (см. ViberWindow.ensure_no_call): перед каждым
# кликом/вводом/скроллом вызывается эта функция, и пока звонок не обработан,
# действие не выполняется — иначе клик мог бы попасть на кнопку «Принять
# вызов». None — проверки нет (ViberWindow ещё не создан).
# Рекурсия исключена: сама проверка работает без кликов мышью/клавиатурой,
# а её собственные клики выполняются при выставленном флаге обработки.
_call_guard: Callable[[], None] | None = None


def set_call_guard(guard: Callable[[], None] | None) -> None:
    """Зарегистрировать проверку звонка, выполняемую перед действиями с экраном.

    Args:
        guard: функция без аргументов (обычно ViberWindow.ensure_no_call)
            либо None, чтобы проверку снять.
    """
    global _call_guard
    _call_guard = guard


def _guard_call_before_action() -> None:
    """Выполнить зарегистрированную проверку звонка (если она есть)."""
    if _call_guard is not None:
        _call_guard()


def _ensure_tesseract() -> None:
    """Проверить наличие Tesseract и настроить путь к нему (лениво, при OCR)."""
    k = None
    if Path(TESSERACT_PATH).exists():
        k = TESSERACT_PATH
    if Path(TESSERACT_PATH2).exists():
        k = TESSERACT_PATH2
    if k is None:
        raise FileNotFoundError(
            f"Tesseract не найден\n"
            "Проверьте, что приложение установлено в C:\\Users\\56\\AppData\\Local\\Tesseract-OCR или C:\\Program Files\\Tesseract-OCR"
        )
    pytesseract.pytesseract.tesseract_cmd = k

class ScreenAnalyzer:
    """Класс для захвата экрана, OCR и анализа пикселей."""

    @staticmethod
    @retry_forever
    def capture_screen() -> Image.Image:
        """Снимок всего экрана (все мониторы складываются в одно изображение)."""
        dbg_read("capture_screen(): чтение всего экрана")
        with mss.mss() as sct:
            monitor = sct.monitors[0]  # 0 = объединённая область всех мониторов
            shot = sct.grab(monitor)
            return Image.frombytes("RGB", shot.size, shot.rgb)

    @staticmethod
    @retry_forever
    def capture_region(x: int, y: int, width: int, height: int) -> Image.Image:
        """Снимок прямоугольной области экрана по координатам x, y, width, height."""
        dbg_read("capture_region(x=%d, y=%d, w=%d, h=%d): чтение области экрана",
                 x, y, width, height)
        region = {
            "left": max(0, x),
            "top": max(0, y),
            "width": max(1, width),
            "height": max(1, height),
        }
        # координаты — ДО захвата: если снимок не удался, по ним можно
        # повторить кадр при логировании сбоя (см. retry.log_failure)
        record_scan_attempt(region["left"], region["top"],
                            region["width"], region["height"])
        with mss.mss() as sct:
            shot = sct.grab(region)
            img = Image.frombytes("RGB", shot.size, shot.rgb)
        # удачный кадр — «последнее изображение сканирования» для лога сбоев
        record_scan(region["left"], region["top"],
                    region["width"], region["height"], img)
        if DEBUG_SAVE_REGION or cfg.DEBUG_READ_MESSAGES:
            img.save(f"captregion_{int(time.time() * 1000)}.png")    
        return img

    @staticmethod
    @retry_forever
    def get_text_in_region(x: int, y: int, width: int, height: int, lang: str = LANG) -> str:
        """Получить текст из области экрана по координатам."""
        #для отладки можно сохранить снимок области в файл:
        
        dbg_read("get_text_in_region(x=%d, y=%d, w=%d, h=%d): OCR текста",
                 x, y, width, height)
        _ensure_tesseract()
        image = ScreenAnalyzer.capture_region(x, y, width, height)
        text = pytesseract.image_to_string(image, lang=lang)
        if DEBUG_SAVE_REGION:
            image.save(f"gettext____{int(time.time() * 1000)}.png")
        text = text.strip()
        dbg_read("get_text_in_region(x=%d, y=%d, w=%d, h=%d) -> %r",
                 x, y, width, height, text)
        return text

    @staticmethod
    @retry_forever
    def get_string_from_region(x: int, y: int, width: int, height: int, lang: str = LANG) -> str:
        dbg_read("get_string_from_region(x=%d, y=%d, w=%d, h=%d): OCR одной строки",
                 x, y, width, height)
        _ensure_tesseract()
        image = ScreenAnalyzer.capture_region(x, y, width, height)
        text = pytesseract.image_to_string(
            image, lang=lang, config="--psm 7"
        ).strip()
        dbg_read("get_string_from_region(x=%d, y=%d, w=%d, h=%d) -> %r",
                 x, y, width, height, text)
        return text

    @staticmethod
    @retry_forever
    def get_pixels_colors_in_region(
        x: int,
        y: int,
        width: int,
        height: int,
        as_2d: bool = False,
    ) -> List[Tuple[int, int, int]] | List[List[Tuple[int, int, int]]]:
        """Получить массив цветов RGB точек в области экрана.

        По умолчанию возвращается плоский список из width * height элементов.
        Если as_2d=True, возвращается двумерный массив по строкам.
        """
        dbg_read("get_pixels_colors_in_region(x=%d, y=%d, w=%d, h=%d): чтение пикселей",
                 x, y, width, height)
        image = ScreenAnalyzer.capture_region(x, y, width, height)
        if DEBUG_SAVE_REGION:
            image.save(f"getpixls____{int(time.time() * 1000)}.png")
        pixels: List[Tuple[int, int, int]] = []

        for row in range(height):
            row_pixels: List[Tuple[int, int, int]] = []
            for col in range(width):
                pixel = image.getpixel((col, row))
                if as_2d:
                    row_pixels.append(pixel)
                else:
                    pixels.append(pixel)
            if as_2d:
                pixels.append(row_pixels)

        return pixels

    @staticmethod
    def color_matches(pixel: Tuple[int, int, int], target_color: Tuple[int, int, int], tolerance: int = 0) -> bool:
        """Проверить, совпадает ли цвет пикселя с target_color с допустимым отклонением."""
        return all(abs(pixel[i] - target_color[i]) <= tolerance for i in range(3))

    @staticmethod
    def color_mask(image: Image.Image,
                   target_color: Tuple[int, int, int],
                   tolerance: int = 0) -> Image.Image:
        """Бинарная маска совпадения цвета: 255 — пиксель подходит, 0 — нет.

        Считается таблицами преобразования по каждому каналу (PIL делает их
        на C), поэтому на порядки быстрее поэлементного сравнения в Python.
        Нужно для частых проверок экрана (например, обнаружения входящего
        звонка перед каждым действием с окном).

        Args:
            image: картинка (обычно RGB-снимок области экрана).
            target_color: искомый цвет RGB.
            tolerance: допуск по каждому каналу (0..255).

        Returns:
            Картинка режима L того же размера: 255 — пиксель совпал.
        """
        mask = None
        for channel, target in zip(image.split(), target_color):
            lut = [255 if abs(value - target) <= tolerance else 0
                   for value in range(256)]
            part = channel.point(lut)
            mask = part if mask is None else ImageChops.multiply(mask, part)
        return mask

    @staticmethod
    @retry_forever
    def count_color_pixels_in_region(
        x: int,
        y: int,
        width: int,
        height: int,
        target_color: Tuple[int, int, int],
        tolerance: int = 0,
    ) -> int:
        """Сколько пикселей области совпадают с target_color (с допуском)."""
        dbg_read("count_color_pixels_in_region(x=%d, y=%d, w=%d, h=%d, цвет=%s, допуск=%d)",
                 x, y, width, height, target_color, tolerance)
        image = ScreenAnalyzer.capture_region(x, y, width, height)
        if DEBUG_SAVE_REGION:
            image.save(f"region_{int(time.time() * 1000)}.png")  # для отладки
        count = ScreenAnalyzer.color_mask(image, target_color, tolerance).histogram()[255]
        dbg_read("count_color_pixels_in_region(x=%d, y=%d, w=%d, h=%d) -> %d",
                 x, y, width, height, count)
        return count

    @staticmethod
    @retry_forever
    def find_color_bbox_in_region(
        x: int,
        y: int,
        width: int,
        height: int,
        target_color: Tuple[int, int, int],
        tolerance: int = 0,
        min_pixels: int = 1,
    ) -> Tuple[int, int, int, int] | None:
        """Границы (x, y, ширина, высота) пикселей нужного цвета в области экрана.

        Координаты — внутри области (отсчёт от её левого верхнего угла), т.е.
        к ним нужно прибавить x, y области, чтобы получить координаты экрана.

        Returns:
            Прямоугольник вокруг всех совпавших пикселей либо None, если их
            меньше min_pixels (в области ничего подходящего нет).
        """
        dbg_read("find_color_bbox_in_region(x=%d, y=%d, w=%d, h=%d, цвет=%s, мин=%d)",
                 x, y, width, height, target_color, min_pixels)
        image = ScreenAnalyzer.capture_region(x, y, width, height)
        if DEBUG_SAVE_REGION:
            image.save(f"bbox_{int(time.time() * 1000)}.png")  # для отладки
        mask = ScreenAnalyzer.color_mask(image, target_color, tolerance)
        if mask.histogram()[255] < min_pixels:
            return None
        bbox = mask.getbbox()  # (left, top, right, bottom) — right/bottom не включая
        if bbox is None:  # совпавших пикселей нет (min_pixels <= 0)
            return None
        left, top, right, bottom = bbox
        return left, top, right - left, bottom - top

    @staticmethod
    @retry_forever
    def has_color_in_region(
        x: int,
        y: int,
        width: int,
        height: int,
        target_color: Tuple[int, int, int],
        tolerance: int = 0,
        min_pixels: int = 1,
    ) -> bool:
        """Есть ли в области хотя бы min_pixels пикселей нужного цвета."""
        dbg_read("has_color_in_region(x=%d, y=%d, w=%d, h=%d, цвет=%s, мин=%d)",
                 x, y, width, height, target_color, min_pixels)
        count = ScreenAnalyzer.count_color_pixels_in_region(
            x, y, width, height, target_color, tolerance
        )
        #image = ScreenAnalyzer.capture_region(x, y, width, height)        
        #image.save(f"has_color_in_region_{int(time.time() * 1000)}.png")  # для отладки
        dbg_read("has_color_in_region(x=%d, y=%d, w=%d, h=%d) -> %s (пикселей %d)",
                 x, y, width, height, count >= min_pixels, count)
        return count >= min_pixels

    @staticmethod
    @retry_forever
    def get_first_non_color_y_in_region(
        x: int,
        y: int,
        width: int,
        height: int,
        target_color: Tuple[int, int, int],
        tolerance: int = 0,
    ) -> int | None:
        """Вернуть Y координату первого пикселя в прямоугольнике, который отличается от target_color.

        Поиск идёт сверху вниз и слева направо. Если все пиксели совпадают, возвращается None.
        """
        dbg_read("get_first_non_color_y_in_region(x=%d, y=%d, w=%d, h=%d, цвет=%s)",
                 x, y, width, height, target_color)
        image = ScreenAnalyzer.capture_region(x, y, width, height)

        for row in range(height):
            for col in range(width):
                pixel = image.getpixel((col, row))
                if not ScreenAnalyzer.color_matches(pixel, target_color, tolerance):
                    dbg_read("get_first_non_color_y_in_region() -> %d", y + row)
                    return y + row

        dbg_read("get_first_non_color_y_in_region() -> None (вся область цвета %s)",
                 target_color)
        return None

    # ------------------------------------------------------------------
    # Анализ рядов пикселей (по уже полученному скрину, без нового захвата)
    # ------------------------------------------------------------------

    @staticmethod
    def column_pixels(image: Image.Image, x: int) -> List[Tuple[int, int, int]]:
        """Вертикальный ряд пикселей (столбец x) из уже полученного скрина.

        Индекс элемента списка — это Y внутри изображения (сверху вниз).
        """
        if not 0 <= x < image.width:
            raise ValueError(f"x={x} вне границ изображения (0..{image.width - 1})")
        px = image.load()
        return [px[x, y] for y in range(image.height)]

    @staticmethod
    def row_pixels(image: Image.Image, y: int) -> List[Tuple[int, int, int]]:
        """Горизонтальный ряд пикселей (строка y) из уже полученного скрина.

        Индекс элемента списка — это X внутри изображения (слева направо).
        """
        if not 0 <= y < image.height:
            raise ValueError(f"y={y} вне границ изображения (0..{image.height - 1})")
        px = image.load()
        return [px[x, y] for x in range(image.width)]

    @staticmethod
    def find_runs(
        pixels: Sequence[Tuple[int, int, int]],
        is_match: Callable[[Tuple[int, int, int]], bool],
    ) -> List[Tuple[int, int]]:
        """Найти в ряду пикселей отрезки подряд идущих пикселей, где is_match() истинно.

        Args:
            pixels: ряд пикселей (обычно вертикальный: индекс = Y, сверху вниз).
            is_match: предикат «пиксель того, что ищем» (цвет, фон, меню...).

        Returns:
            Список (start, end), сверху вниз: end — индекс первого пикселя,
            не прошедшего проверку (не включается); если такие пиксели
            отсутствуют до конца ряда — end == len(pixels).
        """
        runs: List[Tuple[int, int]] = []
        start: int | None = None
        for i, pixel in enumerate(pixels):
            if is_match(pixel):
                if start is None:
                    start = i
            elif start is not None:
                runs.append((start, i))
                start = None
        if start is not None:
            runs.append((start, len(pixels)))
        return runs

    @staticmethod
    def find_color_runs(
        pixels: Sequence[Tuple[int, int, int]],
        target_color: Tuple[int, int, int],
        tolerance: int = 0,
    ) -> List[Tuple[int, int]]:
        """Непрерывные отрезки пикселей одного цвета (сверху вниз)."""
        return ScreenAnalyzer.find_runs(
            pixels,
            lambda pixel: ScreenAnalyzer.color_matches(pixel, target_color, tolerance),
        )

    @staticmethod
    def find_foreign_color_runs(
        pixels: Sequence[Tuple[int, int, int]],
        background_colors: Sequence[Tuple[int, int, int]],
        tolerance: int = 0,
    ) -> List[Tuple[int, int]]:
        """Отрезки пикселей, отличных от фона (сверху вниз).

        Args:
            pixels: ряд пикселей (обычно вертикальный: индекс = Y, сверху вниз).
            background_colors: список цветов фона — пиксель, совпадающий с
                любым из них (с учётом tolerance), считается фоновым.
                Пустой список — фона нет, весь ряд одним отрезком.
            tolerance: допуск сравнения (см. color_matches).

        Участок прерывается на первом фоновом пикселе — даже одиночный шум
        его разрывает. Если промежутки нужно схлопывать, результат
        передавайте в merge_runs (см. также find_color_groups с merge_gap).
        """
        return ScreenAnalyzer.find_runs(
            pixels,
            lambda pixel: not any(
                ScreenAnalyzer.color_matches(pixel, background_color, tolerance)
                for background_color in background_colors
            ),
        )

    @staticmethod
    def merge_runs(
        runs: Sequence[Tuple[int, int]],
        max_gap: int,
    ) -> List[Tuple[int, int]]:
        """Слить отрезки, между которыми промежуток не больше max_gap пикселей.

        Нужно, чтобы шум в 1..3 пикселя (сглаживание, граница картинки,
        одиночный фоновый пиксель) не резал один пузырь на несколько
        отрезков.

        Args:
            runs: отрезки (start, end), отсортированные по start по возрастанию
                (как их отдаёт find_runs); end не включается.
            max_gap: максимум пикселей «не нашего» между отрезками,
                которые ещё сливаются (0 — ничего не сливается).

        Returns:
            Список отрезков того же формата, без пересечений и по возрастанию.
        """
        if max_gap <= 0 or not runs:
            return list(runs)
        merged: List[Tuple[int, int]] = [runs[0]]
        for start, end in runs[1:]:
            if start - merged[-1][1] <= max_gap:
                merged[-1] = (merged[-1][0], end)
            else:
                merged.append((start, end))
        return merged

    @staticmethod
    def find_color_groups(
        pixels: Sequence[Tuple[int, int, int]],
        target_color: Tuple[int, int, int],
        tolerance: int = 0,
        merge_gap: int = 0,
    ) -> List[Tuple[int, int]]:
        """Группы пикселей одного цвета в вертикальном ряду.

        Две группы, разделённые промежутком «не того» цвета длиной не больше
        merge_gap, объединяются в одну (шум/сглаживание/прочерк между
        участками одного цвета не должны резать группу на части).

        Args:
            pixels: вертикальный ряд пикселей из уже полученного скрина
                (см. column_pixels); индекс = Y, сверху вниз.
            target_color: искомый цвет.
            tolerance: допуск сравнения (см. color_matches).
            merge_gap: сколько пикселей другого цвета допускается между
                группами (0 — группы не объединяются).

        Returns:
            Список (y_start, y_end), отсортированный сверху вниз, где
            y_start — Y первого пикселя группы, y_end — Y первого пикселя
            после группы (не включается, как и в find_runs).
        """
        groups = ScreenAnalyzer.find_color_runs(pixels, target_color, tolerance)
        if merge_gap <= 0:
            return groups
        return ScreenAnalyzer.merge_runs(groups, merge_gap)

    @staticmethod
    def row_bounds(
        pixels_row: Sequence[Tuple[int, int, int]],
        col: int,
        is_match: Callable[[Tuple[int, int, int]], bool],
        require_center: bool = True,
    ) -> Tuple[int, int] | None:
        """Границы участка одного цвета в горизонтальном ряду, содержащем col.

        Участок ищется в обе стороны от col, пока пиксели проходят is_match.

        Args:
            pixels_row: горизонтальный ряд пикселей (см. row_pixels).
            col: колонка, внутри которой должен находиться участок.
            is_match: предикат «пиксель того, что ищем».
            require_center: True — пиксель col обязан проходить по is_match,
                иначе None; False — цвет самого col не проверяется, зато
                границы всё равно расширяются в обе стороны (нужно, если
                колонка попала на «букву» внутри участка).

        Returns:
            (x0, x1) — не включая x1, либо None, если col вне ряда или
            (при require_center) пиксель col не проходит по is_match.
        """
        if not 0 <= col < len(pixels_row):
            return None
        if require_center and not is_match(pixels_row[col]):
            return None
        x0 = col
        while x0 > 0 and is_match(pixels_row[x0 - 1]):
            x0 -= 1
        x1 = col + 1
        while x1 < len(pixels_row) and is_match(pixels_row[x1]):
            x1 += 1
        return x0, x1

    @staticmethod
    @retry_forever
    def click_in_place(x: int, y: int, button: str = "left", clicks: int = 1, interval: float = 0.0) -> None:
        """Кликнуть левой/правой кнопкой мыши в указанное место."""
        dbg_read("CLICK: клик %r (x%d) в точке экрана (%d, %d)",
                 button, clicks, x, y)
        _guard_call_before_action()  # звонок: клик не должен попасть на «Принять»
        ScreenAnalyzer.move_mouse_to(x,y,duration=0.2)
        pyautogui.click(x=x, y=y, button=button, clicks=clicks, interval=interval)
        return



    @staticmethod
    @retry_forever
    def move_mouse_to(x: int, y: int, duration: float = 0.0) -> None:
        """Переместить мышь в указанное место за duration секунд."""
        dbg_read("move_mouse_to(%d, %d, duration=%.2f)", x, y, duration)
        pyautogui.moveTo(x=x, y=y, duration=duration)

    @staticmethod
    @retry_forever
    def type_text(text: str, interval: float = 0.0) -> None:
        """Имитировать ввод текста с клавиатуры (только ASCII-символы)."""
        if not text:
            return
        _guard_call_before_action()  # звонок: ввод идёт не в то окно
        pyautogui.typewrite(text, interval=interval)

    @staticmethod
    @retry_forever
    def type_text_clipboard(text: str) -> None:
        """Ввести текст через буфер обмена (Ctrl+V) — поддерживает кириллицу."""
        if not text:
            return
        _guard_call_before_action()  # звонок: ввод идёт не в то окно
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")

    @staticmethod
    @retry_forever
    def get_clipboard_text() -> str:
        """Прочитать текстовый содержимое буфера обмена ("" если буфер пуст/не текст)."""
        text = pyperclip.paste() or ""
        dbg_read("get_clipboard_text() -> %r", text)
        return text

    @staticmethod
    @retry_forever
    def set_clipboard_text(text: str) -> None:
        """Положить текст в буфер обмена (без ввода с клавиатуры)."""
        dbg_read("set_clipboard_text(%r)", text)
        pyperclip.copy(text)

    @staticmethod
    @retry_forever
    def press_key(key: str) -> None:
        """Нажать клавишу (например, 'enter') или комбинацию (например, 'ctrl+c')."""
        dbg_read("нажатие клавиши %r", key)
        _guard_call_before_action()  # звонок: нажатие ушло бы не туда
        if "+" in key:
            pyautogui.hotkey(*key.split("+"))
        else:
            pyautogui.press(key)

    @staticmethod
    def scroll_at(x: int, y: int, direction: int, amount: int = 5) -> None:
        """Повернуть колёсико мыши над точкой (x, y).

        direction: 1 — прокрутить вверх, -1 — вниз. amount — щелчки колёсика.
        """
        if direction not in (SCROLL_UP, SCROLL_DOWN):
            # ошибка параметров (программная), не временный сбой экрана —
            # не повторяем, иначе вызов завис бы навсегда
            raise ValueError(
                f"direction должен быть {SCROLL_UP} (вверх) или {SCROLL_DOWN} (вниз), получено: {direction}"
            )
        _guard_call_before_action()  # звонок: прокрутка идёт не по тому окну
        dbg_read("SCROLL: колёсико %d щелчков (направление %d) в точке экрана (%d, %d)",
                 amount, direction, x, y)
        ScreenAnalyzer._do_scroll(x, y, direction, amount)

    @staticmethod
    @retry_forever
    def _do_scroll(x: int, y: int, direction: int, amount: int) -> None:
        """Колёсико над точкой (x, y) — повторяется до успеха (см. retry)."""
        pyautogui.moveTo(x, y)
        pyautogui.scroll(direction * amount)

    @staticmethod
    @retry_forever
    def find_window(title: str):
        """Найти окно по заголовку. Вернуть объект окна или None."""
        windows = pyautogui.getWindowsWithTitle(title)
        return windows[0] if windows else None

    @staticmethod
    @retry_forever
    def activate_window(window) -> None:
        """Активировать окно: развернуть, если свёрнуто, и вывести на передний план."""
        if window.isMinimized:
            window.restore()
        try:
            window.activate()
        except Exception:  # noqa: BLE001 - Windows может запретить поднятие окна
            # Запасной путь: кликнуть по заголовку окна
            click_x, click_y = window.left + window.width // 2, window.top + 10
            dbg_read("activate_window: клик по заголовку окна (%d, %d)", click_x, click_y)
            pyautogui.click(click_x, click_y)

    @staticmethod
    @retry_forever
    def ocr_image(image: Image.Image) -> str:
        _ensure_tesseract()
        text = pytesseract.image_to_string(image, lang=LANG)
        return text.strip()

    
    @staticmethod
    @retry_forever
    def get_mouse_pos() -> Tuple[int,int]:
        x,y = pyautogui.position()
        return (x,y)

    def main(self) -> None:
        print(f"Запуск. Интервал {INTERVAL} с, вывод в {OUTPUT_FILE}")
        while True:
            started = time.monotonic()
            try:
                text = self.ocr_image(self.capture_screen())
                stamp = datetime.now().strftime("%H:%M:%S")
                OUTPUT_FILE.write_text(f"[{stamp}] распознано {len(text)} символов", encoding="utf-8")
                print(f"[{stamp}] распознано {len(text)} символов")
            except Exception as exc:  # noqa: BLE001 - не роняем цикл из-за сбоя кадра
                print(f"[{datetime.now().strftime('%H:%M:%S')}] ошибка: {exc}")

            elapsed = time.monotonic() - started
            time.sleep(max(0.0, INTERVAL - elapsed))


if __name__ == "__main__":
    ScreenAnalyzer().main()


