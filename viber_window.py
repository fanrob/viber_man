"""Взаимодействие с окном Viber.

Публичный API — функции, необходимые для алгоритма бота (см. main.py):

    Окно:
        activate()                   — развернуть окно на передний план (вызов при старте)

    1. has_new_messages()            — есть ли кружок новых сообщений
      
    2. get_chat_list()               — чаты, видимые на экране (имя + позиция строки)
       find_chat()                   — найти чат по имени среди видимых
       get_opened_chat_name()        — имя открытого чата
    3. scroll_chats()                — прокрутить список чатов
    4. scroll_messages()             — прокрутить ленту сообщений
       scroll_messages_to_bottom()   — нажать кнопку «вниз до конца»
    5. get_messages()                — сообщения открытого чата (текст + время)
    6. send_message()                — отправить текст
       type_message()                — ввести текст без отправки (для проверки)
       submit_message()              — нажать Enter (отправить)
       get_input_text()              — прочитать набранный текст (проверка)
       is_message_sent()             — проверить, что сообщение дошло
    7. click_chat() / click_chat_at() — кликнуть по чату (по имени / по позиции)

    Входящий звонок (звонок может прийти в любой момент):
        ensure_no_call()          — проверить экран и обработать звонок (ставить
                                    перед ключевыми действиями с окном)
        handle_incoming_call()    — отклонить звонок, закрыть экран
                                    «Вызов завершён», вернуть размер окна
        has_incoming_call()       — висит ли диалог входящего звонка
        has_call_ended_screen()   — висит ли экран «Вызов завершён»
        restore_window_size()     — вернуть окну стандартный размер

Низкоуровневые утилиты (снимки экрана, поиск цвета, анализ рядов пикселей,
скролл, клики, ввод, буфер обмена) — в модуле ocr_screen; координаты, цвета и
задержки — в viber_config.
"""

import ctypes
import ctypes.wintypes
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, NamedTuple, Sequence, Tuple
import os

import pyautogui
import pytesseract

import viber_config as cfg
from ocr_screen import LANG, ScreenAnalyzer, _ensure_tesseract, dbg_read, set_call_guard
from retry import log_failure, retry_forever
from viber_config import CHAT_LIST_HOLIDAY_FIELD, CORRECTION_X, CORRECTION_Y, MESSAGES_SCROLL_BUTTON_ZONE, NEW_MESSAGES_ZONE, Point

import logging

# настройка логов (время по Минску, см. retry.py) выполняется при импорте retry
logger = logging.getLogger(__name__)

# Расширения фото: при отправке в чат требуют подтверждающего Enter (превью)
_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}

class ViberWindowError(RuntimeError):
    """Базовая ошибка взаимодействия с окном Viber."""


class ViberWindowNotFoundError(ViberWindowError):
    """Окно Viber не найдено."""


class ChatEntry(NamedTuple):
    """Чат в списке на экране."""

    name: str        # имя чата (распознано или скопировано)
    position: Point  # левый верхний угол строки чата в координатах окна
    has_new_message: bool  # есть ли кружок новых сообщений у чата


class Message(NamedTuple):
    """Сообщение в ленте открытого чата."""

    text: str                # текст сообщения или путь к скачанному файлу
    time: datetime | None    # разобранное время (None, если не распознано)
    is_mine: bool = False    # True — моё сообщение, False — сообщение собеседника
    is_file: bool = False    # True — text это путь к фото/файлу на диске,
                             # отправлять его на сервер нужно файлом, не текстом


class _MessageSegment(NamedTuple):
    """Отрезок-пузырь в ленте (координаты экрана)."""

    top: int        # верх отрезка
    bottom: int     # низ отрезка (не включая)
    scan_x: int     # X вертикальной линии сканирования
    is_mine: bool   # True — моё сообщение, False — сообщение собеседника


def _levenshtein(a: str, b: str) -> int:
    """Расстояние Левенштейна между строками (замена/вставка/удаление символа)."""
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _match_known_path(file_name: str, known_paths: Sequence[str]) -> str:
    """Путь из known_paths, которому соответствует имя из окна сохранения.

    Имя из окна может прийти без расширения (в буфер копируется имя поля,
    а файл записывается с расширением), поэтому сравниваются и полные имена,
    и имена без расширения (регистр не важен).

    Args:
        file_name: имя файла из окна сохранения (может быть без расширения).
        known_paths: уже сохранённые пути.

    Returns:
        Совпавший путь либо "" (такого имени среди сохранённых нет).
    """
    if not file_name:
        return ""
    wanted = Path(file_name).name.lower()
    wanted_stem = Path(file_name).stem.lower()
    for path in known_paths:
        name = Path(path).name.lower()
        if name == wanted or Path(path).stem.lower() in (wanted, wanted_stem):
            return path
    return ""


def names_match(candidate: str, wanted: str,
                max_errors: int = cfg.CHAT_NAME_MAX_ERRORS) -> bool:
    """Совпадает ли имя чата из списка (OCR) с искомым: полное или частичное.

    Полное — строки равны (регистр и лишние пробелы не важны) либо расстояние
    Левенштейна не больше max_errors (ошибки OCR: замена, вставка, выпадение
    символа). Частичное — короткое имя содержится в длинном (OCR мог прочитать
    не всё имя), в том числе с ошибками: окно той же длины скользит по
    длинной строке и считаются несовпадающие символы.

    Дополнительно считаются совпадением:
      * совпадение первых cfg.CHAT_NAME_PREFIX_LEN символов — конец имени OCR
        мог прочитать с ошибками, а ложное открытие исключает find_chat
        (проверка по скопированному названию открытого чата);
      * пустое имя кандидата — OCR ничего не распознал, строку всё равно
        пробуем открыть (та же проверка в find_chat).

    Строки короче max_errors сравниваются только точно — иначе любое окно
    «подошло бы» и поиск ловил бы случайные чаты.
    """
    a = " ".join((candidate or "").lower().split())
    b = " ".join((wanted or "").lower().split())
    if not a:
        return True   # OCR не распознал имя — строку проверяем кликом
    if not b:
        return False  # искомое имя пустое — сопоставлять нечего
    if a == b:
        return True
    if (len(a) >= cfg.CHAT_NAME_PREFIX_LEN and len(b) >= cfg.CHAT_NAME_PREFIX_LEN
            and a[:cfg.CHAT_NAME_PREFIX_LEN] == b[:cfg.CHAT_NAME_PREFIX_LEN]):
        return True   # совпали первые CHAT_NAME_PREFIX_LEN символов
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) <= max_errors:
        return False
    if shorter in longer:
        return True
    # частичное совпадение с ошибками: окно скользит по длинной строке
    for i in range(len(longer) - len(shorter) + 1):
        window = longer[i:i + len(shorter)]
        mismatches = sum(1 for x, y in zip(window, shorter) if x != y)
        if mismatches <= max_errors:
            return True
    # полное совпадение с опечатками (вставки/выпадения символов)
    return _levenshtein(a, b) <= max_errors


class ViberWindow:
    """Высокоуровневые действия с окном Viber."""

    def __init__(self, title: str = cfg.WINDOW_TITLE) -> None:
        self.title = title
        # True — внутри обработки входящего звонка (защита от рекурсии:
        # клики обработки не должны снова вызывать проверку звонка)
        self._handling_call = False
        # Каждый клик/ввод/скролл через ScreenAnalyzer сначала спрашивает
        # про звонок (см. ensure_no_call) — действие не выполнится, пока
        # звонок висит на экране
        set_call_guard(self.ensure_no_call)

    # ------------------------------------------------------------------
    # Окно
    # ------------------------------------------------------------------

    @retry_forever
    def activate(self) -> None:
        """Вывести окно Viber на передний план (развернув, если свёрнуто)."""
        window = self._window()
        ScreenAnalyzer.activate_window(window)
        time.sleep(cfg.WINDOW_ACTIVATE_DELAY)
        # окно уже на переднем плане — диалог звонка видно точно
        self.ensure_no_call()

    @retry_forever
    def _window(self):
        """Найти окно Viber (и развернуть, если свёрнуто)."""
        window = ScreenAnalyzer.find_window(self.title)
        if window is None:
            raise ViberWindowNotFoundError(
                f"Окно '{self.title}' не найдено. Откройте Viber или измените "
                "cfg.WINDOW_TITLE в viber_config.py"
            )
        if window.isMinimized:
            window.restore()
            time.sleep(cfg.WINDOW_ACTIVATE_DELAY)
        return window

    @retry_forever
    def _window_rect(self) -> Tuple[int, int, int, int]:
        """Прямоугольник окна: (left, top, width, height) в координатах экрана."""
        window = self._window()
        return window.left, window.top, window.width, window.height

    @retry_forever
    def _absolute_zone(self, zone: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
        """Перевести зону из координат окна в координаты экрана."""
        left, top, _, _ = self._window_rect()
        x, y, width, height = zone
        #корректировка в 30 для строки заголовка окна
        return left + CORRECTION_X + x, top + CORRECTION_Y + y, width, height

    @retry_forever
    def _abs_pnt(self, point: Point) -> Point:
        """Перевести точку из координат окна в координаты экрана."""
        left, top, _, _ = self._window_rect()
        #корректировка в 30 для строки заголовка окна
        return left + CORRECTION_X + point[0], top + CORRECTION_Y + point[1]

    _absolute_point = _abs_pnt

    @retry_forever
    def close_holiday(self):
        #проверяем что есть полоска с днюхой и кликаем по закрытию
        self.ensure_no_call()  # звонок мог прийти в любой момент
        color_matches = ScreenAnalyzer.has_color_in_region(
            *self._absolute_zone(CHAT_LIST_HOLIDAY_FIELD),
            cfg.HOLIDAY_COLOR,
            cfg.HOLIDAY_COLOR_TOLERANCE,
            cfg.HOLIDAY_MIN_PIXELS
        )
        if color_matches:
            x, y = self._abs_pnt(cfg.BUTTON_CLOSE_HOLIDAY_FIELD)
            ScreenAnalyzer.click_in_place(x, y)
            time.sleep(cfg.CLICK_SETTLE_DELAY)

    @retry_forever
    def close_not_in_contacts(self):
        """Закрыть уведомление «собеседник не в контактах», если оно висит.

        Индикатор уведомления — пиксели цвета NOT_IN_CONTACTS_COLOR в зоне
        NOT_IN_CONTACTS_ZONE (в координатах окна). Если найдены — кликаем
        по кнопке закрытия BUTTON_CLOSE_NOT_IN_CONTACTS и ждём стандартную
        паузу NOT_IN_CONTACTS_CLOSE_DELAY, чтобы уведомление исчезло.
        """
        dbg_read("close_not_in_contacts(): вход")
        self.ensure_no_call()  # звонок мог прийти в любой момент
        color_matches = ScreenAnalyzer.has_color_in_region(
            *self._absolute_zone(cfg.NOT_IN_CONTACTS_ZONE),
            cfg.NOT_IN_CONTACTS_COLOR,
            cfg.NOT_IN_CONTACTS_COLOR_TOLERANCE,
            cfg.NOT_IN_CONTACTS_MIN_PIXELS
        )
        if color_matches:
            x, y = self._abs_pnt(cfg.BUTTON_CLOSE_NOT_IN_CONTACTS)
            ScreenAnalyzer.click_in_place(x, y)
            time.sleep(cfg.NOT_IN_CONTACTS_CLOSE_DELAY)

    # ------------------------------------------------------------------
    # Входящий звонок (звонок может прийти в любой момент)
    # ------------------------------------------------------------------

    def _call_zone(self) -> Tuple[int, int, int, int]:
        """Зона поиска диалога звонка в координатах окна (СТАРЫЙ вариант).

        Старый диалог лежит поверх списка чатов и ленты сообщений и может
        сдвигаться при изменении ширины окна, поэтому зона тянется от
        CALL_ZONE_X почти до правого края окна (правая и нижняя границы
        считаются по текущему размеру окна и не выходят за него).

        Сейчас звонок приходит отдельной карточкой по центру экрана (см.
        _screen_call_zone) — эта зона осталась запасным вариантом.
        """
        _, _, win_w, win_h = self._window_rect()
        right = win_w - cfg.CORRECTION_X    # правый край содержимого окна
        bottom = win_h - cfg.CORRECTION_Y   # низ содержимого окна
        x0 = min(cfg.CALL_ZONE_X, right - 1)
        y0 = min(cfg.CALL_ZONE_TOP, bottom - 1)
        return (x0, y0,
                max(1, right - x0),
                max(1, min(cfg.CALL_ZONE_BOTTOM, bottom) - y0))

    def _screen_call_zone(self) -> Tuple[int, int, int, int]:
        """Зона поиска карточки звонка по центру ЭКРАНА (координаты экрана).

        Viber показывает входящий звонок отдельной карточкой-попапом строго
        по центру экрана (проверено на скриншоте «вайбер звонок на весь
        экран.png»: карточка 250x370 px с центром в центре экрана), окно
        же Viber может стоять в любой точке — поэтому искать карточку
        нужно по центру экрана, а не в окне. Зона квадратная
        (CALL_SCREEN_ZONE_WIDTH x CALL_SCREEN_ZONE_HEIGHT) и не выходит
        за границы экрана.
        """
        screen_w, screen_h = pyautogui.size()
        width = min(cfg.CALL_SCREEN_ZONE_WIDTH, screen_w)
        height = min(cfg.CALL_SCREEN_ZONE_HEIGHT, screen_h)
        return ((screen_w - width) // 2, (screen_h - height) // 2,
                width, height)

    @retry_forever
    def _decline_button(self) -> Point | None:
        """Экранные координаты центра красной кнопки «Отклонить», если она есть.

        Проверяются две зоны (диалог звонка распознаётся в каждой по двум
        признакам: крупная заливка тёмно-серым — фон карточки, и красная
        кнопка нужного размера ~44x44 px — именно по ней кликаем,
        «принять» нажать нельзя):
            1) квадрат по центру экрана — основной вариант (отдельная
               карточка-попап по центру экрана);
            2) зона поверх окна Viber — запасной вариант (старый диалог).

        Returns:
            (x, y) центра кнопки в координатах экрана либо None, если звонка
            нет.
        """
        for zone in (self._screen_call_zone(),
                     self._absolute_zone(self._call_zone())):
            point = self._decline_button_in_zone(*zone)
            if point is not None:
                return point
        return None

    def _decline_button_in_zone(self, x: int, y: int, w: int, h: int) -> Point | None:
        """Кнопка «Отклонить» внутри зоны экрана (x, y, w, h) — либо None.

        Оба признака обязательны: тёмный фон (иначе сработали бы красные
        картинки/логотипы) и красная кнопка нужного размера (иначе —
        любое красное пятно).
        """
        if ScreenAnalyzer.count_color_pixels_in_region(
            x, y, w, h, cfg.CALL_BG_COLOR, cfg.CALL_BG_COLOR_TOLERANCE
        ) < cfg.CALL_BG_MIN_PIXELS:
            return None
        bbox = ScreenAnalyzer.find_color_bbox_in_region(
            x, y, w, h, cfg.CALL_DECLINE_COLOR,
            cfg.CALL_DECLINE_COLOR_TOLERANCE, cfg.CALL_DECLINE_MIN_PIXELS,
        )
        if bbox is None:
            return None
        bx, by, bw, bh = bbox
        if not (cfg.CALL_DECLINE_MIN_SIZE <= bw <= cfg.CALL_DECLINE_MAX_SIZE
                and cfg.CALL_DECLINE_MIN_SIZE <= bh <= cfg.CALL_DECLINE_MAX_SIZE):
            dbg_read("Звонок: красная область %dx%d в зоне диалога — не кнопка",
                     bw, bh)
            return None
        return x + bx + bw // 2, y + by + bh // 2

    @retry_forever
    def has_incoming_call(self) -> bool:
        """Висит ли диалог входящего звонка (тёмное окно с красной кнопкой)."""
        return self._decline_button() is not None

    @retry_forever
    def _call_ended_zone(self) -> Tuple[int, int, int, int]:
        """Зона чёрной панели экрана «Вызов завершён» в координатах окна.

        Панель занимает почти всю ленту сообщений и упирается в правый край
        окна, поэтому зона — прямоугольник шириной CALL_ENDED_BOX_WIDTH у
        правого края; границы считаются по текущему размеру окна и не выходят
        за него.
        """
        _, _, win_w, win_h = self._window_rect()
        right = win_w - cfg.CORRECTION_X    # правый край содержимого окна
        bottom = win_h - cfg.CORRECTION_Y   # низ содержимого окна
        x0 = max(0, right - cfg.CALL_ENDED_BOX_WIDTH)
        y0 = cfg.CALL_ENDED_BOX_TOP
        return (x0, y0,
                right - x0,
                max(1, min(y0 + cfg.CALL_ENDED_BOX_HEIGHT, bottom) - y0))

    @retry_forever
    def _call_ended_circle_zone(self) -> Tuple[int, int, int, int]:
        """Бокс вокруг центра крестика экрана «Вызов завершён» (координаты окна)."""
        _, _, win_w, win_h = self._window_rect()
        cx = win_w - cfg.CORRECTION_X - cfg.CALL_ENDED_CLOSE_OFFSET_X
        cy = cfg.CALL_ENDED_CLOSE_Y
        half = cfg.CALL_ENDED_CIRCLE_HALF
        x0, y0 = max(0, cx - half), max(0, cy - half)
        x1 = min(win_w - cfg.CORRECTION_X, cx + half)
        y1 = min(win_h - cfg.CORRECTION_Y, cy + half)
        return (x0, y0, max(1, x1 - x0), max(1, y1 - y0))

    @retry_forever
    def _call_ended_close_point(self) -> Point:
        """Точка клика по крестику экрана «Вызов завершён» (координаты окна)."""
        _, _, win_w, _ = self._window_rect()
        return (win_w - cfg.CORRECTION_X - cfg.CALL_ENDED_CLOSE_OFFSET_X,
                cfg.CALL_ENDED_CLOSE_Y)

    @retry_forever
    def _call_ended_area_zone(self) -> Tuple[int, int, int, int]:
        """Вся область ленты сообщений в координатах окна (для признака 1).

        Второй вариант зоны чёрной панели: если чёрная панель закрывает не
        только правый верх, а почти всю ленту («область чата в основном
        чёрная»), ловим и его. Границы считаются по текущему размеру окна
        и не выходят за него.
        """
        _, _, win_w, win_h = self._window_rect()
        right = win_w - cfg.CORRECTION_X    # правый край содержимого окна
        bottom = win_h - cfg.CORRECTION_Y   # низ содержимого окна
        x0 = min(cfg.CALL_ENDED_AREA_LEFT, right - 1)
        y0 = min(cfg.CALL_ENDED_AREA_TOP, bottom - 1)
        return (x0, y0, right - x0, bottom - y0)

    @retry_forever
    def _call_ended_black(self) -> bool:
        """Признак 1 экрана «Вызов завершён»: лента сообщений почти вся чёрная.

        Два варианта зоны (достаточно одного):
            * узкая панель у правого края окна (как на скриншотах
              «Вызов завершён»);
            * вся область ленты сообщений (если чёрная панель закрывает
              почти весь чат).
        В обычном чате обе области светлые, поэтому на чат не срабатываем.
        """
        for zone, ratio in (
            (self._call_ended_zone(), cfg.CALL_ENDED_MIN_BLACK_RATIO),
            (self._call_ended_area_zone(), cfg.CALL_ENDED_AREA_MIN_BLACK_RATIO),
        ):
            x, y, w, h = self._absolute_zone(zone)
            black = ScreenAnalyzer.count_color_pixels_in_region(
                x, y, w, h,
                cfg.CALL_ENDED_BLACK_COLOR, cfg.CALL_ENDED_BLACK_TOLERANCE,
            )
            if black >= w * h * ratio:
                return True
        return False

    @retry_forever
    def has_call_ended_screen(self) -> bool:
        """Висит ли экран «Вызов завершён» (чёрная лента + крестик справа сверху).

        Оба признака обязательны (см. cfg.CALL_ENDED_*):
            1) лента сообщений почти вся чёрная (узкая панель у правого
               края либо вся область ленты — см. _call_ended_black) — в
               обычном чате эти области светлые, поэтому на чат не
               срабатываем;
            2) в боксе вокруг крестика много тёмного фона и видны светлые
               пиксели самого крестика — кликнуть есть куда (иначе клик по
               светлой шапке мог бы уйти в пустоту или на кнопку звонка).

        Returns:
            True — экран «Вызов завершён» висит на окне.
        """
        # 1) лента почти вся чёрная (одна из двух зон)
        if not self._call_ended_black():
            return False
        # 2) крестик в кружке: тёмный фон вокруг и светлые пиксели крестика
        x, y, w, h = self._absolute_zone(self._call_ended_circle_zone())
        image = ScreenAnalyzer.capture_region(x, y, w, h)
        dark = ScreenAnalyzer.color_mask(
            image, cfg.CALL_ENDED_BLACK_COLOR, cfg.CALL_ENDED_BLACK_TOLERANCE
        ).histogram()[255]
        if dark < w * h * cfg.CALL_ENDED_MIN_DARK_RATIO:
            return False
        bright = ScreenAnalyzer.color_mask(
            image, (255, 255, 255), 255 - cfg.CALL_ENDED_BRIGHT_LEVEL
        ).histogram()[255]
        return bright >= cfg.CALL_ENDED_MIN_BRIGHT

    @retry_forever
    def restore_window_size(self) -> bool:
        """Вернуть окну стандартный размер (cfg.WINDOW_WIDTH x WINDOW_HEIGHT).

        Во время звонка Viber может изменить размер окна — тогда координаты
        из конфига перестают совпадать с экраном, поэтому после обработки
        звонка размер восстанавливается.

        Returns:
            True — размер был нестандартный и окно перестало; False — размер
            и так подходил.
        """
        window = self._window()
        if window.isMaximized:
            window.restore()
            time.sleep(cfg.WINDOW_ACTIVATE_DELAY)
            window = self._window()
        if (abs(window.width - cfg.WINDOW_WIDTH) <= cfg.WINDOW_SIZE_TOLERANCE
                and abs(window.height - cfg.WINDOW_HEIGHT) <= cfg.WINDOW_SIZE_TOLERANCE):
            return False
        dbg_read("Окно Viber %dx%d — возвращаю стандартный размер %dx%d",
                 window.width, window.height,
                 cfg.WINDOW_WIDTH, cfg.WINDOW_HEIGHT)
        window.resizeTo(cfg.WINDOW_WIDTH, cfg.WINDOW_HEIGHT)
        time.sleep(cfg.CLICK_SETTLE_DELAY)
        return True

    def handle_incoming_call(self) -> bool:
        """Отклонить входящий звонок и убрать его следы с экрана.

        Алгоритм:
            1) нажать красную кнопку «Отклонить» (клик всегда приходится в
               центр именно красной кнопки — «принять» нажать нельзя);
            2) дождаться экрана «Вызов завершён» и нажать крестик в кружке
               справа сверху — снова будет виден чат;
            3) вернуть окну стандартный размер (см. restore_window_size).

        Пока идёт обработка, флаг _handling_call запрещает вложенные вызовы:
        клики обработки не должны снова запускать проверку звонка.

        Returns:
            True — звонок (или его остатки) был обработан;
            False — обработка уже идёт (повторный вызов) либо делать нечего.
        """
        if self._handling_call:  # уже внутри обработки — рекурсии быть не должно
            return False
        self._handling_call = True
        try:
            return self._handle_call_impl()
        finally:
            self._handling_call = False

    def _handle_call_impl(self) -> bool:
        """Тело обработки звонка (см. handle_incoming_call)."""
        handled = False

        # 1) отклоняем звонок
        for attempt in range(1, cfg.CALL_MAX_DECLINE_ATTEMPTS + 1):
            point = self._decline_button()
            if point is None:
                break
            dbg_read("Входящий звонок — нажимаю красную кнопку «Отклонить» "
                     "(попытка %d)", attempt)
            ScreenAnalyzer.click_in_place(*point)
            time.sleep(cfg.CALL_DECLINE_DELAY)
            handled = True

        # 2) экран «Вызов завершён»: ждём его появления, потом закрываем крестиком
        deadline = time.time() + cfg.CALL_ENDED_WAIT
        while not self.has_call_ended_screen():
            if time.time() >= deadline:
                break
            time.sleep(cfg.CALL_ENDED_POLL_INTERVAL)
        for attempt in range(1, cfg.CALL_MAX_CLOSE_ATTEMPTS + 1):
            if not self.has_call_ended_screen():
                break
            dbg_read("Экран «Вызов завершён» — нажимаю крестик (попытка %d)",
                     attempt)
            ScreenAnalyzer.click_in_place(
                *self._abs_pnt(self._call_ended_close_point())
            )
            time.sleep(cfg.CALL_CLICK_DELAY)
            ScreenAnalyzer.press_key(cfg.PAGE_UP_KEY)  #прокрутить область сообщений немного вверх кнопкной page up
            handled = True

        # 3) возвращаем размер окна
        if self.restore_window_size():
            handled = True
        return handled

    def ensure_no_call(self) -> bool:
        """Проверить экран на входящий звонок и обработать его, если он есть.

        Ставится перед ключевыми действиями с окном (клик, ввод, скролл):
        звонок может прийти в любой момент, и без проверки клик ушёл бы в
        пустоту либо мог попасть на кнопку «Принять вызов» — экран в это
        время занят диалогом звонка.

        Returns:
            True — звонок был обработан; False — звонка не было (обработка
            уже идёт — вложенный вызов).
        """
        if self._handling_call:  # уже внутри обработки — рекурсии быть не должно
            return False
        if not (self.has_incoming_call() or self.has_call_ended_screen()):
            return False
        return self.handle_incoming_call()

    # ------------------------------------------------------------------
    # Обновление Viber (фиолетовая полоса «Доступно обновление!» сверху)
    # ------------------------------------------------------------------

    @retry_forever
    def has_update_button(self) -> bool:
        """Есть ли вверху окна фиолетовая полоса «Доступно обновление!»."""
        return ScreenAnalyzer.has_color_in_region(
            *self._absolute_zone(cfg.UPDATE_BAR_ZONE),
            cfg.UPDATE_BAR_COLOR,
            cfg.UPDATE_BAR_COLOR_TOLERANCE,
            cfg.UPDATE_BAR_MIN_PIXELS,
        )

    def _wait_window_gone(self, timeout: float) -> bool:
        """Ждать, пока окно Viber исчезнет (установка обновления).

        Returns:
            True — окно исчезло; False — не исчезло за timeout секунд.
        """
        deadline = time.time() + timeout
        while ScreenAnalyzer.find_window(self.title) is not None:
            if time.time() >= deadline:
                return False
            time.sleep(cfg.UPDATE_POLL_INTERVAL)
        return True

    def _wait_window_present(self, timeout: float) -> bool:
        """Ждать, пока окно Viber появится снова (после обновления).

        Returns:
            True — окно появилось; False — не появилось за timeout секунд.
        """
        deadline = time.time() + timeout
        while ScreenAnalyzer.find_window(self.title) is None:
            if time.time() >= deadline:
                return False
            time.sleep(cfg.UPDATE_POLL_INTERVAL)
        return True

    def handle_update(self) -> bool:
        """Обработать кнопку обновления Viber, если она есть.

        Алгоритм: клик по кнопке BUTTON_UPDATE (правый конец полосы) →
        пауза UPDATE_CLICK_DELAY, чтобы обновление успело отреагировать
        (окно закрывается) → ждём, пока окно исчезнет (установка) → ждём,
        пока окно появится снова → пауза UPDATE_LOAD_DELAY (полная
        прогрузка) → активация окна. О факте обновления пишется в лог.

        Returns:
            True — полоса обновления была и по ней кликнули;
            False — полосы не было, работаем как обычно.
        """
        self.ensure_no_call()  # звонок мог прийти в любой момент
        if not self.has_update_button():
            return False
        dbg_read("Обновление Viber: найдена полоса «Доступно обновление!» — "
                 "нажимаю")
        x, y = self._abs_pnt(cfg.BUTTON_UPDATE)
        ScreenAnalyzer.click_in_place(x, y)
        time.sleep(cfg.UPDATE_CLICK_DELAY)  # ждём реакции на клик

        if not self._wait_window_gone(cfg.UPDATE_GONE_TIMEOUT):
            log_failure(
                logger, "ViberWindow.handle_update", "update_window_not_gone",
                "окно не закрылось за %.0f с — обновление не запустилось?",
                cfg.UPDATE_GONE_TIMEOUT,
            )
            return True
        if not self._wait_window_present(cfg.UPDATE_RESTART_TIMEOUT):
            log_failure(
                logger, "ViberWindow.handle_update", "update_window_missing",
                "окно не появилось за %.0f с после установки обновления",
                cfg.UPDATE_RESTART_TIMEOUT,
            )
            return True
        time.sleep(cfg.UPDATE_LOAD_DELAY)  # полная прогрузка окна
        self.activate()
        dbg_read("Обновление Viber установлено — продолжаю работу как обычно")
        return True

    # ------------------------------------------------------------------
    # 1. Новые сообщения
    # ------------------------------------------------------------------

    @retry_forever
    def has_new_messages(self) -> bool:
        """Проверить, есть ли новые сообщения (пиксели цвета бейджа в зоне)."""
        dbg_read("has_new_messages(): вход")
        x, y, width, height = self._absolute_zone(cfg.FULL_NEW_MESSAGES_ZONE)
        result = ScreenAnalyzer.has_color_in_region(
            x,
            y,
            width,
            height,
            cfg.NEW_MESSAGE_COLOR,
            cfg.NEW_MESSAGE_COLOR_TOLERANCE,
            cfg.NEW_MESSAGE_MIN_PIXELS,
        )
        dbg_read("has_new_messages() -> зона экрана (%d, %d, %d, %d): %s",
                 x, y, width, height, result)
        return result

    @retry_forever
    def check_has_new_messages(self, position: Point) -> bool:
        """Проверить, есть ли новые сообщения в указанной зоне. 
            На вход подаётся координата левого верхнего угла строки чата (относительно окна Viber)."""
        dbg_read("check_has_new_messages(позиция окна %s): вход", position)
        x, y, width, height = self._absolute_zone((position[0]+NEW_MESSAGES_ZONE[0], 
                                                   position[1]+NEW_MESSAGES_ZONE[1], 
                                                   NEW_MESSAGES_ZONE[2], 
                                                   NEW_MESSAGES_ZONE[3]))
        result = ScreenAnalyzer.has_color_in_region(
            x,
            y,
            width,
            height,
            cfg.NEW_MESSAGE_COLOR,
            cfg.NEW_MESSAGE_COLOR_TOLERANCE,
            cfg.NEW_MESSAGE_MIN_PIXELS,
        )
        dbg_read("check_has_new_messages(%s) -> зона экрана (%d, %d, %d, %d): %s",
                 position, x, y, width, height, result)
        return result

    # ------------------------------------------------------------------
    # 2. Список чатов
    # ------------------------------------------------------------------

    @retry_forever
    def get_chat_list(self) -> List[ChatEntry]:
        """Получить список чатов на текущем экране.
        Возвращает список имён чатов (распознанных или скопированных), сверху вниз.
        Массив чатов с полями name и has_new_message (наличие кружка новых сообщений).

        Учесть в списки чатов поле с днюхами, поле с рекламой
        Высота строчки чата - 72 пикс
        вначале списка чатов может быть поле с днюхами(не обязательно), потом список чатов, потом реклама(тоже не обязательно)
        поле с днюхами 40 px, цвет 115, 96, 242
        Смещение первой строки определяется по переходу от фона (белый либо
        color2 — фон открытого чата) к аватару.

        """
        dbg_read("get_chat_list(): вход")
        self.ensure_no_call()  # звонок мог прийти в любой момент
        self.close_holiday()  #закрыть поле с днюхами, если оно есть

        #сдвинуть мышку вправо, чтобы не мешала сканированию списка чатов
        x, y, width, height = self._absolute_zone(cfg.CHAT_LIST_ZONE)
        ScreenAnalyzer.move_mouse_to(x + width + 130, y + height // 2, duration=0.4)

        # Найти верх первой полностью видимой строки по переходу от фонового
        # цвета (белый либо color2 — фон открытого чата) к аватару
        # на вертикальной линии слева от списка.
        scan_x = cfg.CHAT_LIST_ZONE[0] + cfg.CHAT_LIST_BOUNDARY_SCAN_X
        scan_left, scan_top, _, scan_height = self._absolute_zone(
            (scan_x, cfg.CHAT_LIST_ZONE[1], 1, cfg.CHAT_LIST_ZONE[3])
        )
        scan_image = ScreenAnalyzer.capture_region(scan_left, scan_top, 1, scan_height)
        white_color = cfg.CHAT_LIST_BOUNDARY_WHITE_COLOR
        color2 = cfg.CHAT_LIST_BOUNDARY_HIGHL_COLOR

        def is_bg(pixel: Tuple[int, int, int]) -> bool:
            """Фон строки списка: белый либо фон открытого (подсвеченного) чата."""
            return pixel == white_color or pixel == color2

        first_white_y = next(
            (row for row in range(scan_image.height)
             if is_bg(scan_image.getpixel((0, row)))),
            None,
        )
        if first_white_y is None:
            raise ViberWindowError(
                "Не найден фоновый пиксель (белый или color2) на линии определения границы списка чатов"
            )

        avatar_y = next(
            (row for row in range(first_white_y + 1, scan_image.height)
             if not is_bg(scan_image.getpixel((0, row)))),
            None,
        )
        if avatar_y is None:
            raise ViberWindowError("Не найден край аватара на линии определения границы списка чатов")

        cury = avatar_y - cfg.CHAT_LIST_AVATAR_TOP_OFFSET
        while cury < 0:
            cury += cfg.CHAT_RECORD_HEIGHT

        # Сканируем строки чатов сверху вниз до конца зоны списка.
        chat_list = []
        while cury < cfg.CHAT_LIST_ZONE[3]:
            # 1. получаем зону с названием чата
            # 2. получаем число новых сообщений в чате (если есть)

            # распознать текст в зоне названия чата (OCR)
            chat_name = ScreenAnalyzer.get_text_in_region(
                *self._absolute_zone((cfg.CHAT_LIST_ZONE[0]+cfg.CHAT_HEADER_COORD[0], 
                                      cfg.CHAT_LIST_ZONE[1] + cury + cfg.CHAT_HEADER_COORD[1], 
                                      cfg.CHAT_HEADER_COORD[2], 
                                      cfg.CHAT_HEADER_COORD[3]))
            )
            has_new_message = self.check_has_new_messages((cfg.CHAT_LIST_ZONE[0], 
                                                           cfg.CHAT_LIST_ZONE[1] + cury))
            chat_list.append(ChatEntry(name=chat_name, 
                                       position=(cfg.CHAT_LIST_ZONE[0]+cfg.CHAT_HEADER_COORD[0], cfg.CHAT_LIST_ZONE[1] + cury + cfg.CHAT_HEADER_COORD[1]),
                                       has_new_message=has_new_message))

            
            cury += cfg.CHAT_RECORD_HEIGHT  # переходим к следующей строке чата
        dbg_read("get_chat_list() -> %d чатов: %s",
                 len(chat_list), [entry.name for entry in chat_list])
        return chat_list

    def find_chat(self, name: str,
                  lines: List[ChatEntry] | None = None) -> ChatEntry | None:
        """Найти чат с указанным именем среди видимых на экране и открыть его.

        Имена из OCR сверяются с искомым через names_match (полное или
        частичное совпадение с допуском CHAT_NAME_MAX_ERRORS ошибочных
        символов, совпадение первых CHAT_NAME_PREFIX_LEN символов, а пустое
        имя из OCR считается подходящим). При совпадении кликаем по строке,
        копируем точное имя
        открытого чата (get_opened_chat_name) и убеждаемся, что это искомый
        чат — OCR в списке мог совпасть ошибочно; если не совпало —
        продолжаем перебор строк.

        Args:
            name: искомое имя чата.
            lines: уже полученный список чатов (чтобы не распознавать страницу
                дважды); None — получить через get_chat_list().

        Returns:
            Найденный чат (уже открыт) или None, если на экране его нет.
        """
        if lines is None:
            lines = self.get_chat_list()
        
        for line in lines:
            if not names_match(line.name, name):    # примерная проверка, похоже ли имя на наш вариант
                continue
            
            if not self.click_chat_at(line.position):
                continue
                                               
            opened = self.get_opened_chat_name()
            if opened == name:              # точное совпадение имени
                return line
        return None

    def find_and_open_chat(self, name: str) -> bool:
        """Найти чат с именем в списке, листая его страницами, и открыть.

        Алгоритм: список прокручивается в самый верх кнопкой интерфейса,
        каждая «страница» сверяется через find_chat; если чат не найден —
        страница листается колесиком (CHAT_SEARCH_SCROLL_AMOUNT) и поиск
        продолжается. Поиск прекращается, когда страница перестаёт
        меняться (конец списка) либо после CHAT_SEARCH_MAX_PAGES страниц.

        Returns:
            True — чат найден и открыт; False — чат не найден (пишется в лог).
        """
        x, y, width, height = self._absolute_zone(cfg.CHAT_LIST_ZONE)
        ScreenAnalyzer.move_mouse_to(x + width + 50, y + height // 2 - 10, duration=0.1) #сдвигаем мышку для корректной работы прокрутки
        self.scroll_chats_to_up()
        prev_signature = None
        pages = 0            # сколько страниц списка просмотрели
        end_of_list = False  # список кончился (страница перестала меняться)
        seen_names: List[str] = []  # все распознанные названия чатов по страницам
        for _ in range(cfg.CHAT_SEARCH_MAX_PAGES):
            lines = self.get_chat_list()
            signature = tuple(line.name for line in lines)
            if signature == prev_signature:
                end_of_list = True
                break
            pages += 1
            prev_signature = signature

            for line in lines:
                nm = (line.name or "").strip()
                if nm and nm not in seen_names:
                    seen_names.append(nm)

            if self.find_chat(name, lines=lines) is not None:
                return True

            self.scroll_chats(cfg.SCROLL_DOWN, cfg.CHAT_SEARCH_SCROLL_AMOUNT)
        log_failure(logger, "ViberWindow.find_and_open_chat", "chat_not_found",
                    "чат %r не найден: просмотрено страниц %d из %d (%s); "
                    "распознано названий чатов %d: %s",
                    name, pages, cfg.CHAT_SEARCH_MAX_PAGES,
                    "конец списка" if end_of_list else "достигнут лимит страниц",
                    len(seen_names), ", ".join(repr(nm) for nm in seen_names) or "нет")
        
        return False

    def send_text_to_chat(self, name: str, text: str) -> bool:
        """Найти чат по имени, открыть его и отправить ему текст.

        Отправка — send_message(): клик в область ввода, ввод текста из
        буфера обмена (Ctrl+V, кириллица работает), Enter.

        Returns:
            True — чат найден и текст отправлен; False — чат не найден
            (пишется в лог) либо текст пустой.
        """
        if not text.strip():
            logger.warning("send_text_to_chat: пустой текст для чата %r", name)
            return False
        if not self.find_and_open_chat(name):
            return False  # «чат не найден» уже записан в лог
        self.send_message(text)
        return True

    @retry_forever
    def get_opened_chat_name(self) -> str:
        """Имя открытого чата (заголовок переписки).

        Используется в обходном пути «открыть каждый чат и проверить имя».

        Returns:
            Имя открытого чата или "", если получить не удалось.
        """
        dbg_read("get_opened_chat_name(): вход (правый клик по заголовку чата)")
        self.ensure_no_call()  # звонок мог прийти в любой момент
        #ScreenAnalyzer.move_mouse_to(*self._abs_pnt(cfg.OPENED_CHAT_NAME_POINT), duration=0.2)
        ScreenAnalyzer.click_in_place(*self._abs_pnt((cfg.OPENED_CHAT_NAME_POINT[0]-1,
                                                            cfg.OPENED_CHAT_NAME_POINT[1]-1)), button="right")
        time.sleep(cfg.CLICK_SETTLE_DELAY)
        ScreenAnalyzer.click_in_place(*self._abs_pnt((cfg.OPENED_CHAT_NAME_POINT[0]+12,
                                                            cfg.OPENED_CHAT_NAME_POINT[1]+12)))
        time.sleep(cfg.CLICK_SETTLE_DELAY)
        #получаем текст из буфера обмена
        text = ScreenAnalyzer.get_clipboard_text()
        
        dbg_read("get_opened_chat_name() -> %r", text)
        return text

    # ------------------------------------------------------------------
    # 3. Скролл списка чатов
    # ------------------------------------------------------------------

    @retry_forever
    def scroll_chats(self, direction: int, amount: int = cfg.SCROLL_AMOUNT) -> None:
        """Прокрутить список чатов вверх/вниз (колёсико над списком чатов)."""
        self.ensure_no_call()  # звонок мог прийти в любой момент
        self._scroll(cfg.CHATS_SCROLL_POINT, direction, amount)

    @retry_forever
    def scroll_chats_to_up(self):
        #проверить, что кнопка вверх списка чатов видна (т.е. список не прокручен до верха)
        self.ensure_no_call()  # звонок мог прийти в любой момент
        x, y, width, height = self._absolute_zone(cfg.BUTTON_UP_ZONE)
        if ScreenAnalyzer.has_color_in_region(
            x, y, width, height,
            cfg.BUTTON_UP_COLOR,
            cfg.NEW_MESSAGE_COLOR_TOLERANCE,
            cfg.BUTTON_UP_MIN_PIXELS,
        ):
            #for _ in range(3):  # если кнопки вверх нет, то просто прокрутим вверх немного на всякий случай
            #    self._scroll(cfg.CHATS_SCROLL_POINT, cfg.SCROLL_UP, cfg.SCROLL_AMOUNT)

            #нажать мышкой на кнопку вверх списка чатов, чтобы прокрутить наверх
            x, y = self._abs_pnt(cfg.BUTTON_UP)
            ScreenAnalyzer.click_in_place(x, y)

    # ------------------------------------------------------------------
    # 4. Скролл ленты сообщений
    # ------------------------------------------------------------------

    @retry_forever
    def scroll_messages(self, direction: int, amount: int = cfg.SCROLL_AMOUNT) -> None:
        """Прокрутить ленту сообщений вверх/вниз (колёсико над лентой).
        direction: 1 — прокрутить вверх, -1 — вниз."""
        self.ensure_no_call()  # звонок мог прийти в любой момент
        self._scroll(cfg.MESSAGES_SCROLL_POINT, direction, amount)

    @retry_forever
    def scroll_messages_to_bottom(self) -> None:
        """Поставить ленту в самый конец нажатием кнопки «вниз до конца»."""

        dbg_read("scroll_messages_to_bottom(): вход")
        self.ensure_no_call()  # звонок мог прийти в любой момент
        x, y, width, height = self._absolute_zone(cfg.MESSAGES_SCROLL_BUTTON_ZONE)
        if ScreenAnalyzer.has_color_in_region(
            x, y, width, height,
            cfg.DEFAULT_VIOL_COLOR,
            0,
            cfg.BUTTON_DOWN_MIN_PIXELS,
        ):
            ScreenAnalyzer.click_in_place(*self._abs_pnt(cfg.MESSAGES_SCROLL_POINT))

    # ------------------------------------------------------------------
    # 5. Текст сообщений
    # ------------------------------------------------------------------

    @retry_forever
    def get_messages(self, since: datetime | None = None,
                     num_mess: int | None = None,
                     known_texts: set[str] | None = None) -> List[Message]:
        """Сообщения открытого чата, от старых к новым.

        Чтение идёт снизу вверх (от новых к старым) и останавливается на
        первой встреченной границе, чтобы не читать обработанное ранее:
            * `since` — распознано время не новее since; (пока не используется)
            * текст совпал с known_texts (сообщение уже читалось ранее);
            * встретилось моё сообщение (оно включается в результат, чтение
              старше — прекращается);
            * num_mess (если задан) — набран максимум сообщений.

        Args:
            since: если задан — возвращаются только сообщения новее этого
                времени; None — без границы по времени.
            num_mess: максимум сообщений; None — без лимита (читаем до
                границы).
            known_texts: тексты ранее прочитанных сообщений этого чата —
                чтение останавливается на первом совпадении (снизу вверх).
        Returns:
            Список сообщений (text + time + от кого + is_file), от старых к
            новым. У файловых сообщений (фото/видео/файл) text — путь к
            скачанному файлу на диске, is_file=True: отправлять его на сервер
            нужно файлом (см. main.queue_files), а не текстом.
        """

        '''
        крутим чат вниз до конца
        пока в буффере нет сообщений или флага, что достигнуто собщение с временем старше указанного цикл:
            делаем скан зоны сообщений
            сканируем чат снизу вверх по вертикальной линии, где сообщения собеседника ещё нет, а фон сообщений уже есть
            записываем в массив сегменты, где был фон сообщений
            сканируем чат вверх по вертикальной линии, со стороны моих сообщений, записываем в другой массив аналогичные сегменты
            объединяем 2 массива с сортировкой по координатам снизу вверх, но с признаком, из какого именно массива отрезок
            обрабатываем каждый отрезок, снизу вверх:
            беру нижнюю границу отрезка, прибавляю координаты (разные для разных авторов (от меня или мне)),
                        получаю прямоугольник, где находится время
            распознаю время, если оно не корректно распозналось, то считаю, что оно ещё входит в нужный временной промежуток
            если время уже ранее, чем на входе функции, то прерываю цикл
            если текст совпал с ранее прочитанным (known_texts) — прерываю цикл
            если встретил моё сообщение — включаю его и прерываю цикл
            копирую правой кнопкой сообщение; если пункт меню файловый
            («Сохранить как»/«Загрузить») — скачиваю файл на диск, проверяю,
            что он реально сохранился, и помечаю сообщение is_file
            записываю известные данные в буффер
            программно нажимаю pageup
        '''


        dbg_read("get_messages(since=%s, num_mess=%s, known_texts=%s): вход",
                 since, num_mess,
                 len(known_texts) if known_texts is not None else None)
        # 1. активируем окно, держим фокус в ленте, прокручиваем в самый низ
        self.activate()
        self.close_not_in_contacts()  # закрыть уведомление «нет в контактах», если висит
        self.scroll_messages_to_bottom()
        time.sleep(cfg.CLICK_DEFAULT_DELAY)
        found: List[Message] = []   # порядок сбора: снизу вверх (новые -> старые)
        seen: set = set()           # уже прочитанные (защита от дублей после PageUp)
        prev_signature = None

        num = 0     # количество прочитанных сообщений
        for page in range(cfg.MESSAGES_MAX_PAGES):
            dbg_read("Страница %d -----------------------------------", page)
            segments, signature = self._scan_message_segments()
            dbg_read("сегментов: %d", len(segments))
            dbg_read("get_messages: страница %d, сегментов %d", page, len(segments))
            
            if signature == prev_signature:
                dbg_read("get_messages: сигнатура страницы не изменилась — дальше прокрутить некуда")
                break
            prev_signature = signature

            if not segments:
                dbg_read("get_messages: на странице нет отрезков — стоп")
                continue

            # дошли ли до границы чтения на этой странице (см. docstring)
            reached_boundary = False
            for seg in segments:  # снизу вверх: сначала новые сообщения
                dbg_read("сегмент y=%d..%d, scan_x=%d, mine=%s",
                         seg.top, seg.bottom, seg.scan_x, seg.is_mine)

                msg_time = None     #пока отключаю, лишние чтения экрана self._read_message_time(seg)
                # Время не распознано -> считаем, что сообщение ещё в нужном
                # интервале (см. план). Распознано и не новее since -> хватит.
                if since is not None and msg_time is not None and msg_time <= since:
                    dbg_read("граница чтения: время %s <= since %s (сегмент y=%d..%d)",
                             msg_time, since, seg.top, seg.bottom)
                    reached_boundary = True
                    break

                text, is_file = self._copy_message_text(seg)
                dbg_read("сегмент y=%d..%d -> время=%s, is_file=%s, текст=%r",
                         seg.top, seg.bottom, msg_time, is_file, text[:120])

                if is_file:
                    # фото/файл: путь из окна сохранения нужно подтвердить на
                    # диске — файл мог ещё записываться или сохраниться под
                    # другим именем. Не готов — сообщение НЕ включаем и НЕ
                    # запоминаем, чтобы прочитать его повторно в следующем цикле
                    text, fail_reason = self._wait_for_saved_file(text)
                    if not text:
                        log_failure(
                            logger, "ViberWindow.get_messages", "file_not_saved",
                            "файл из чата не удалось сохранить (%s) — "
                            "сообщение будет прочитано повторно; "
                            "отрезок y=%d..%d, scan_x=%d, mine=%s",
                            fail_reason, seg.top, seg.bottom, seg.scan_x,
                            seg.is_mine,
                        )
                        continue

                # Граница «уже прочитано»: текст совпал с ранее прочитанным
                # сообщением этого чата — старше читать не нужно
                if text and known_texts is not None and text in known_texts:
                    dbg_read("граница чтения: текст уже известен (сегмент y=%d..%d): %r",
                             seg.top, seg.bottom, text[:80])
                    reached_boundary = True
                    break

                # Многофото: одно сообщение = сетка фото, основной клик мог
                # прийтись на шов — сохраняем фото из всех ячеек блока
                # (см. _save_sibling_photos). Пропускается для моих сообщений
                # (main.py их не отправляет файлом) и когда основное фото
                # уже прочитано (граница выше) — иначе каждый цикл опроса
                # тратил бы ~30 с на повторное открытие окон сохранения.
                sibling_paths: List[str] = []
                if not seg.is_mine and (is_file or not text):
                    # что уже известно: основной путь + прочитанные ранее файлы
                    known_files = [p for p in (known_texts or ())
                                   if p and Path(p).is_file()]
                    if text:
                        known_files.append(text)
                    sibling_paths, fail_reason = self._save_sibling_photos(
                        seg, known_files,
                        skip_point=self._copy_click_point(seg) if is_file else None,
                    )
                    if fail_reason:
                        log_failure(
                            logger, "ViberWindow.get_messages",
                            "sibling_photo_failed",
                            "не удалось сохранить фото из того же сообщения "
                            "(%s) — сообщение будет прочитано повторно; "
                            "отрезок y=%d..%d, scan_x=%d",
                            fail_reason, seg.top, seg.bottom, seg.scan_x,
                        )
                        continue
                    fresh = [p for p in sibling_paths
                             if known_texts is None or p not in known_texts]
                    if sibling_paths and not fresh and not text:
                        # основной клик не дал файла, а все фото блока уже
                        # прочитаны в прошлый раз — сообщение обработано
                        dbg_read("граница чтения: все фото уже известны "
                                 "(сегмент y=%d..%d): %s",
                                 seg.top, seg.bottom, sibling_paths)
                        reached_boundary = True
                        break
                    sibling_paths = fresh

                if text:
                    key = (text, msg_time, seg.is_mine)
                    if key not in seen:
                        seen.add(key)
                        found.append(Message(text=text, time=msg_time,
                                             is_mine=seg.is_mine,
                                             is_file=is_file))
                        num += 1

                # остальные фото того же сообщения (один путь = одно фото,
                # дубли внутри вызова отсекает seen, между циклами — known_texts)
                for path in sibling_paths:
                    key = (path, msg_time, seg.is_mine)
                    if key not in seen:
                        seen.add(key)
                        found.append(Message(text=path, time=msg_time,
                                             is_mine=seg.is_mine,
                                             is_file=True))
                        num += 1

                # Граница «моё сообщение»: включаем его в результат и
                # останавливаемся — всё старше уже обработано
                if seg.is_mine:
                    dbg_read("граница чтения: моё сообщение (сегмент y=%d..%d)",
                             seg.top, seg.bottom)
                    reached_boundary = True
                    break

                # Страховочный лимит количества (num_mess=None — без лимита)
                if num_mess is not None and num >= num_mess:
                    dbg_read("граница чтения: набран максимум сообщений (%d)", num)
                    reached_boundary = True
                    break

            if reached_boundary:
                break

            # на страницу назад — читаем более старые сообщения
            ScreenAnalyzer.press_key(cfg.PAGE_UP_KEY)
            time.sleep(cfg.MESSAGES_PAGE_DELAY)

        found.reverse()  # от старых к новым
        dbg_read("get_messages() -> %d сообщений", len(found))
        return found

    # ------------------------------------------------------------------
    # 5. Внутренности чтения ленты: сканирование, время, копирование
    # ------------------------------------------------------------------

    @retry_forever
    def _scan_message_segments(self) -> Tuple[List[_MessageSegment], tuple]:
        """Просканировать ленту по двум вертикальным линиям (см. план).

        Линия чужих сообщений выбирается по результату _anoth_scan_x: для
        группового чата (слева аватарки, белых пикселей в полосе 0..
        ANOTH_MESS_SCAN_X мало) берётся ANOTH_MESSGR_SCAN_X.

        Допуск сравнения с фоном разный по высоте (см.
        cfg.MESSAGES_TOLERANCE_ZONE_Y): ниже границы —
        MESSAGES_SCAN_TOLERANCE (у кнопки «вниз до конца» фон чата
        меняется), выше — 0 (иначе допуск «съедает» картинки и одно
        сообщение режется на несколько отрезков). Отрезки, разделённые
        шумом в MESSAGES_SEGMENT_MERGE_GAP пикселей и меньше, сливаются
        в один пузырь (см. ocr_screen.merge_runs).

        Returns:
            (отрезки-пузыри, сигнатура страницы). Отрезки отсортированы снизу
            вверх; сигнатура нужна, чтобы понять, изменилась ли лента после
            PageUp (совпадает — дальше прокрутить некуда).
        """
        ax, ay, aw, ah = self._absolute_zone(cfg.MESSAGES_LIST_ZONE)
        dbg_read("_scan_message_segments(): вход, зона экрана (x=%d, y=%d, w=%d, h=%d)",
                 ax, ay, aw, ah)
        segments: List[_MessageSegment] = []
        signature = []

        # Закрепленное сообщение! Может перекрывать верх ленты белой полосой.
        pinned_scan = ScreenAnalyzer.capture_region(
            ax + cfg.MESSAGES_PINNED_SCAN_X, ay, 1, ah
        )
        if pinned_scan.getpixel((0, 1)) == cfg.BACKGROUND_ANOTH_MESS:
            chat_top = next(
                (row for row in range(1, pinned_scan.height)
                 if pinned_scan.getpixel((0, row)) != cfg.BACKGROUND_ANOTH_MESS),
                None,
            )
            if chat_top is None:
                log_failure(
                    logger, "ViberWindow._scan_message_segments",
                    "pinned_boundary",
                    "не найдена граница белой полосы закреплённого сообщения "
                    "(зона экрана x=%d, y=%d, %dx%d, строк %d)",
                    ax, ay, aw, ah, pinned_scan.height,
                )
                return [], ()
            ay += chat_top
            ah -= chat_top

        anoth_scan_x = self._anoth_scan_x(ax, ay, ah)

        # Граница зон допуска в координатах экрана: строки выше неё (окно
        # y < MESSAGES_TOLERANCE_ZONE_Y) сравниваются с фоном без допуска,
        # ниже — с допуском MESSAGES_SCAN_TOLERANCE. Считается от текущего
        # верха ленты ay: закреплённое сообщение могло сместить его вниз.
        _, win_top, _, _ = self._window_rect()
        tol_split = min(
            max(win_top + cfg.CORRECTION_Y + cfg.MESSAGES_TOLERANCE_ZONE_Y - ay, 0),
            ah,
        )
        dbg_read("_scan_message_segments: граница зон допуска — строка %d "
                 "(допуск 0 выше, %d ниже, окно y=%d)",
                 tol_split, cfg.MESSAGES_SCAN_TOLERANCE,
                 cfg.MESSAGES_TOLERANCE_ZONE_Y)

        backgrounds = (cfg.BACKGROUND_CHAT, cfg.CHAT_LINE_NEW)

        for offset, is_mine in ((anoth_scan_x, False), (cfg.MY_MESS_SCAN_X, True)):
            x = ax + offset
            colors = ScreenAnalyzer.get_pixels_colors_in_region(x, ay, 1, ah)
            signature.append(tuple(colors))

            # Oтрезки непрерывных пикселей, отличных от фона чата
            #    (сам анализ ряда пикселей — в ocr_screen.find_foreign_color_runs)
            runs: List[Tuple[int, int]] = []
            if tol_split > 0:  # выше границы: без допуска, чтобы не резать картинки
                runs.extend(
                    ScreenAnalyzer.find_foreign_color_runs(
                        colors[:tol_split], backgrounds, 0
                    )
                )
            if tol_split < ah:  # ниже границы: там фон чата у кнопки «вниз» другой
                runs.extend(
                    (top + tol_split, bottom + tol_split)
                    for top, bottom in ScreenAnalyzer.find_foreign_color_runs(
                        colors[tol_split:], backgrounds, cfg.MESSAGES_SCAN_TOLERANCE
                    )
                )
            # шум в 1..3 пикселя не должен резать один пузырь на части
            runs = ScreenAnalyzer.merge_runs(runs, cfg.MESSAGES_SEGMENT_MERGE_GAP)

            for top, bottom in runs:
                segments.append(
                    _MessageSegment(top=ay + top, bottom=ay + bottom, scan_x=x, is_mine=is_mine)
                )

        segments.sort(key=lambda seg: seg.top, reverse=True)  # снизу вверх
        dbg_read("_scan_message_segments() -> %d отрезков: %s", len(segments),
                 [(s.top, s.bottom, s.scan_x, s.is_mine) for s in segments])
        return segments, tuple(signature)

    @staticmethod
    @retry_forever
    def _anoth_scan_x(ax: int, ay: int, ah: int) -> int:
        """Вычисление линия сканирования чужих сообщений для текущей страницы. При групповом чате она в другом месте

        Считает белые пиксели в левой полосе (0..ANOTH_MESS_SCAN_X от края
        MESSAGES_LIST_ZONE на всю высоту ленты). Если их меньше порога
        ANOTH_MESS_WHITE_MIN_PIXELS — чужие пузыри сдвинуты вправо (слева
        аватарки, т.е. это групповой чат) и линия берётся по
        ANOTH_MESSGR_SCAN_X, иначе — обычная ANOTH_MESS_SCAN_X.

        Args:
            ax, ay, ah: левый верхний угол и высота MESSAGES_LIST_ZONE
                в координатах экрана.

        Returns:
            X линии сканирования чужих сообщений (в координатах окна ленты).
        """
        dbg_read("_anoth_scan_x(ax=%d, ay=%d, ah=%d): вход", ax, ay, ah)
        white = ScreenAnalyzer.count_color_pixels_in_region(
            ax,
            ay,
            cfg.ANOTH_MESS_SCAN_X,
            ah,
            cfg.BACKGROUND_ANOTH_MESS,
            cfg.ANOTH_MESS_WHITE_TOLERANCE,
        )
        is_group = white < cfg.ANOTH_MESS_WHITE_MIN_PIXELS
        result = cfg.ANOTH_MESSGR_SCAN_X if is_group else cfg.ANOTH_MESS_SCAN_X
        dbg_read("_anoth_scan_x() -> %d (белых пикселей %d, групповой чат: %s)",
                 result, white, is_group)
        return result

    @retry_forever
    def _read_message_time(self, seg: _MessageSegment) -> datetime | None:
        """Распознать время сообщения (часы:минуты) в правом нижнем углу его прямоугольника.

        Время всегда стоит в правом нижнем углу прямоугольника (пузыря)
        сообщения и состоит только из часов и минут — даты рядом нет, она
        пока игнорируется. Алгоритм:
            1) правый край прямоугольника — горизонтальный скан вправо от
               линии сканирования по цвету пузыря (допуск
               MESS_TIME_SCAN_TOLERANCE); фон до первого пикселя пузыря
               пропускается — линия сканирования может начаться левее края;
               скан идёт по нескольким строкам у самого низа отрезка
               (чуть выше дна — скругление углов, ещё выше — текст
               времени), берётся самый правый край;
            2) зона OCR = правый нижний угол + сдвиг из конфига
               (ANOTH/MY_MESS_TIME_ZONE: dx влево, dy вверх, ширина, высота);
            3) OCR зоны в режиме одной строки (--psm 7) и разбор времени;
               если не вышло — запасной распознавание общим режимом.

        Args:
            seg: отрезок-пузырь (координаты экрана).

        Returns:
            datetime (сегодняшняя дата — рядом с временем её нет) или None,
            если время распознать не удалось.
        """
        dbg_read("_read_message_time(сегмент y=%d..%d, scan_x=%d, mine=%s): вход",
                 seg.top, seg.bottom, seg.scan_x, seg.is_mine)
        # 1. правый край прямоугольника сообщения (скан вправо по цвету пузыря)
        own_color = cfg.BACKGROUND_MY_MESS if seg.is_mine else cfg.BACKGROUND_ANOTH_MESS
        left, top, win_w, win_h = self._window_rect()
        y0 = max(seg.top, seg.bottom - cfg.MESS_TIME_SCAN_ROWS)
        # скан не должен выйти за правую границу окна
        width = min(cfg.MESS_TIME_SCAN_WIDTH, left + win_w - seg.scan_x)
        if seg.bottom <= y0 or width <= 0:
            log_failure(
                logger, "ViberWindow._read_message_time", "bad_segment",
                "некорректный отрезок для скана времени: (top=%d, bottom=%d, "
                "scan_x=%d, mine=%s), строк скана %d, ширина %d",
                seg.top, seg.bottom, seg.scan_x, seg.is_mine,
                cfg.MESS_TIME_SCAN_ROWS, width,
            )
            return None

        strip = ScreenAnalyzer.capture_region(seg.scan_x, y0, width, seg.bottom - y0)
        pixels = strip.load()
        right = seg.scan_x  # первый пиксель за правым краем пузыря
        for row in range(strip.height):
            gap = 0  # чужих пикселей подряд (шум/сглаживание края)
            seen_own = False  # встречен ли уже пиксель пузыря в этой строке
            for x in range(strip.width):
                if ScreenAnalyzer.color_matches(pixels[x, row], own_color,
                                                cfg.MESS_TIME_SCAN_TOLERANCE):
                    seen_own = True
                    gap = 0
                    right = max(right, seg.scan_x + x + 1)
                elif seen_own:
                    # фон до первого пикселя пузыря не считаем: линия
                    # сканирования может начаться левее края (скругление)
                    gap += 1
                    if gap >= cfg.MESS_TIME_SCAN_GAP:
                        break  # край пузыря в этой строке

        # 2. зона времени = правый нижний угол прямоугольника + сдвиг
        dx, dy, w, h = (cfg.MY_MESS_TIME_ZONE if seg.is_mine
                        else cfg.ANOTH_MESS_TIME_ZONE)
        x, y = right + dx, seg.bottom + dy
        # зона не должна выйти за границы окна
        x, y = max(x, left), max(y, top)
        w, h = min(w, left + win_w - x), min(h, top + win_h - y)
        if w <= 0 or h <= 0:
            log_failure(
                logger, "ViberWindow._read_message_time", "time_zone_outside",
                "зона времени вне окна: правый край %d, отрезок y=%d..%d "
                "(mine=%s), зона времени x=%d, y=%d, %dx%d, окно (%d, %d, %dx%d)",
                right, seg.top, seg.bottom, seg.is_mine, x, y, w, h,
                left, top, win_w, win_h,
            )
            return None

        # 3. OCR: время — одна строка, режим одной строки надёжнее обычного
        text = ScreenAnalyzer.get_string_from_region(x,y,w,h)
        parsed = self._parse_message_time(text)
        
        dbg_read("Время отрезка y=%d..%d (правый край %d, зона %d,%d %dx%d): %r -> %s",
                 seg.top, seg.bottom, right, x, y, w, h, text, parsed)
        return parsed

    @staticmethod
    def _parse_message_time(text: str) -> datetime | None:
        """Разобрать время из OCR-строки: «14:35», «вчера 14:35», «12.11.2026 14:35».

        Returns:
            datetime или None, если время распознать не удалось.
        """
        if not text:
            return None
        normalized = " ".join(text.lower().split())

        m_time = re.search(r"(\d{1,2}):(\d{2})", normalized)
        if not m_time:
            return None
        hour, minute = int(m_time.group(1)), int(m_time.group(2))
        if hour > 23 or minute > 59:
            return None

        now = datetime.now()
        if "вчера" in normalized:
            day = now.date() - timedelta(days=1)
        else:
            m_date = re.search(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", normalized)
            if m_date:
                day_num, month = int(m_date.group(1)), int(m_date.group(2))
                year = int(m_date.group(3)) if m_date.group(3) else now.year
                if m_date.group(3) and len(m_date.group(3)) == 2:
                    year += 2000
                try:
                    day = date(year, month, day_num)
                except ValueError:
                    day = now.date()
            else:
                day = now.date()  # только время без даты — считаем сегодня

        return datetime(day.year, day.month, day.day, hour, minute)

    @retry_forever
    def _find_button_copy(self, click_x: int, click_y: int,
                          is_mine: bool,
                          log_missing: bool = True) -> Tuple[int, int, int, int] | None:
        """Найти пункт «Скопировать сообщение» в уже открытом контекстном меню.

        Меню уже показано правым кликом — здесь только поиск его координат.

        Алгоритм:
            1) получаем картинку всей части окна с диалогом;
            2) ищем вдоль оси Y (X правее/левее клика на 10px), когда цвет
               пикселей (может быть любым) сменится на цвет фона меню — так
               найдём верхнюю границу меню; дальше ищем вдоль оси Y, когда фон
               меню обратно сменится на другой фон чата — так найдём нижнюю
               границу; нижняя граница может совпасть с границей окна,
               предусмотреть (отрезок обрывается на краю снимка);
            3) затем вдоль оси X ищем начало и конец меню по фону
               (Y на 10px ниже точки клика) — получаем X,Y начала и конца;
            4) в полученных координатах распознаём текст, убираем пустые
               строки и знаки препинания — получаем точное меню на экране;
            5) ищем текст «Копировать сообщение» (как подстроку), узнаём
               номер строки. Если подстрока не найдена — проверяем строки
               «Копировать ссылку», «Сохранить как», «Копировать фото»;
               если не найдена ни одна — описываем в логах все строки и берём
               пункт №2 (для не-моих сообщений) или №3 (для моих);
            6) умножаем номер строки на высоту строки (константа) и получаем
               Y нужной строки.

        Меню может выскочить в любом месте по оси Y (но всегда внутри окна),
        слева или справа от точки клика: слева — для моих пузырей, справа —
        для чужих. Стороны и зонды пробуются по очереди, сначала ожидаемая.
        Пункт «Копировать сообщение» может отсутствовать (например, если в
        сообщении картинка или файл) — поэтому возможны фолбэки.

        Args:
            click_x, click_y: экранные координаты правого клика по сообщению.
            is_mine: клик пришёлся на моё сообщение.
            log_missing: False — «меню не найдено» писать только в отладку
                (READ-DEBUG), без ERROR и скриншотов: так ведут себя пробные
                клики по точкам, где меню и не должно быть (см.
                ViberWindow._save_sibling_photos).

        Returns:
            (Xmin, Ymax, width, height, текст пункта): Xmin и width —
            горизонтальные границы меню, Ymax — низ искомой строки, height —
            высота одного пункта, текст пункта — распознанный текст выбранной
            строки (нужен, чтобы отличить «Сохранить как» от «Копировать»).
            Клик по центру пункта: (Xmin + width // 2, Ymax - height // 2).
            None, если меню не найдено.
        """
        dbg_read("_find_button_copy(точка (%d, %d), mine=%s): вход — ищу контекстное меню",
                 click_x, click_y, is_mine)
        left, top, win_w, win_h = self._absolute_zone(cfg.FULL_MESSAGES_LIST_ZONE)
        
        image = ScreenAnalyzer.capture_region(left, top, win_w, win_h)
        cy = click_y - top  # координата клика внутри снимка
        item_h = cfg.MESSAGE_MENU_ITEM_HEIGHT

        def is_menu(pixel: Tuple[int, int, int]) -> bool:
            return ScreenAnalyzer.color_matches(pixel, cfg.MESSAGE_MENU_BG,
                                               cfg.MESSAGE_MENU_BG_TOLERANCE) \
                or ScreenAnalyzer.color_matches(pixel, cfg.MESSAGE_MENU_HIGHL_BG,
                                                cfg.MESSAGE_MENU_BG_TOLERANCE)
            

        def column_runs(col: int) -> List[Tuple[int, int]]:
            """Отрезки фона меню в столбце; низ может упираться в край окна.
                один из отрезков - меню.
                Сам анализ столбца — ocr_screen (column_pixels + find_runs)."""
            return ScreenAnalyzer.find_runs(ScreenAnalyzer.column_pixels(image, col), is_menu)

        def row_bounds(col: int, row: int) -> Tuple[int, int] | None:
            """Границы меню по фону в строке row: (лево, право) не включая право.

            Ищем в 2 подхода (см. cfg.MENU_CORRECT_FOR_DOUBLE_SCAN_X): сначала
            по расчитанному Y, потом на N пкс ниже. Какие границы шире - то и
            нужно брать: в более узком попали на буквы. Сам поиск границ
            участка одного цвета — ocr_screen.row_bounds.
            """
            def bounds_at(y: int, require_center: bool = True) -> Tuple[int, int] | None:
                if not 0 <= y < image.height:
                    return None
                return ScreenAnalyzer.row_bounds(
                    ScreenAnalyzer.row_pixels(image, y), col, is_menu, require_center
                )

            # первый подход: в колонке row обязан быть фон меню
            near = bounds_at(row)
            if near is None:
                return None

            # второй подход чуть ниже (там фон не обязателен: колонка могла
            # попасть на букву, границы всё равно расширяются в обе стороны)
            far = bounds_at(row + cfg.MENU_CORRECT_FOR_DOUBLE_SCAN_X, require_center=False)
            if far is None:
                return near

            if near[1] - near[0] > far[1] - far[0]:
                return near
            else:
                return far

        def find_rects(dx: int) -> List[Tuple[int, int, int, int]]:
            """Прямоугольники меню на зонде X = клик + dx (ближние к клику первые).
                Некоторые прямоугольники могут быть ошибочными, точнее покажет уже распознание текста"""
            col = click_x + dx - left
            if not 0 <= col < image.width:
                return []
            min_h = item_h * cfg.MESSAGE_MENU_MIN_ITEMS
            max_h = item_h * cfg.MESSAGE_MENU_MAX_ITEMS
            found = []
            for y0, y1 in column_runs(col):
                if not min_h <= y1 - y0 <= max_h:
                    continue
                # строка для границ по оси X: Y клика + 10, иначе середина меню
                                                    #row = cy + cfg.MESSAGE_OFFSET_MENU_SCAN_X
                bounds = row_bounds(col, y0 + 15)  #row_bounds(col, row) or row_bounds(col, y0 + 3)
                if bounds is None:
                    continue
                x0, x1 = bounds
                x0 += cfg.MESSAGES_MENU_ICONS_ZONE_W
                # меню открывается от точки клика — клик у самого края меню,
                # тогда как клик в центр пузыря далеко от его краёв
                edge = min(abs(cy - y0), abs(cy - y1))
                found.append((edge, left + x0, top + y0, left + x1, top + y1))
            found.sort()
            return [(x0, y0, x1, y1) for _, x0, y0, x1, y1 in found]

        
        if is_mine:
            dx = cfg.MESSAGE_MENU_MY_OFFSET
        else:
            dx = cfg.MESSAGE_MENU_AN_OFFSET

        dx0, dy0, dx1, dy1 = 0, 0, 0, 0
        for x0, y0, x1, y1 in find_rects(dx):
            dx0, dy0, dx1, dy1 = x0, y0, x1, y1
            text = ScreenAnalyzer.get_text_in_region(x0, y0, x1 - x0, y1 - y0)
            rows = self._menu_rows(text)
            target = self._menu_copy_row(rows)
            if target is not None:
                # Y нужной строки = верх меню + номер строки * высота пункта
                row_bottom = min(y0 + (target + 1) * item_h, y1)
                row_bottom = max(row_bottom, y0 + 1)
                dbg_read("Меню (%d,%d)-(%d,%d), строк %d, пункт %d",
                         x0, y0, x1, y1, len(rows), target)
                dbg_read("_find_button_copy() -> меню (%d,%d)-(%d,%d), пункт %r",
                         x0, y0, x1, y1, rows[target])
                return x0, row_bottom, x1 - x0, item_h, rows[target]
        # ни пунктов копирования, ни похожего на меню текста —
        # похоже на текст сообщения, а не на меню
        # if not rows or not all(len(r) <= cfg.MESSAGE_MENU_MAX_ITEM_TEXT_LEN
        #                         for r in rows):
        #     logger.debug("Прямоугольник (%d,%d)-(%d,%d) отклонён, строки: %s",
        #                     x0, y0, x1, y1, rows)
    
        # row_no = (cfg.MESSAGE_COPY_FALLBACK_ROW_MY if is_mine
        #             else cfg.MESSAGE_COPY_FALLBACK_ROW_ANOTH)
        # logger.warning("Пункт копирования не найден, строки меню: %s — берём №%d",
        #                 rows, row_no)
        # target = None #min(max(row_no - 1, 0), len(rows) - 1)
    

        # Внештатная ситуация: меню не показалось (или не похоже на меню).
        # В лог уходят максимум подробностей + два изображения из errors/:
        # снимок последней сканированной области (последний проверенный
        # прямоугольник меню либо вся лента, если прямоугольников не было)
        # и снимок всего экрана с рамкой этой области.
        if not log_missing:
            # пробный клик: отсутствие меню — ожидаемый исход, а не сбой
            dbg_read("_find_button_copy: меню не найдено рядом с точкой (%d, %d), "
                     "mine=%s — точка пропущена", click_x, click_y, is_mine)
            return None
        log_failure(
            logger, "ViberWindow._find_button_copy", "menu_not_found",
            "контекстное меню не найдено рядом с точкой (%d, %d), mine=%s: "
            "последний проверенный прямоугольник (%d, %d)-(%d, %d), "
            "зона ленты сообщений (x=%d, y=%d, %dx%d)",
            click_x, click_y, is_mine, dx0, dy0, dx1, dy1,
            left, top, win_w, win_h,
        )
        return None

    @staticmethod
    def _menu_rows(text: str) -> List[str]:
        """Строки меню из OCR-текста: без пустых строк и знаков препинания."""
        rows: List[str] = []
        for line in text.splitlines():
            cleaned = re.sub(r"[^\w\s-]", "", line)  # убрать знаки препинания
            cleaned = " ".join(cleaned.split())      # схлопнуть пробелы
            if cleaned:
                rows.append(cleaned)
        return rows

    @staticmethod
    def _menu_copy_row(rows: List[str]) -> int | None:
        """Номер строки меню с пунктом копирования (None, если такого нет)."""
        lowered = [row.lower() for row in rows]
        for i, row in enumerate(lowered):
            if cfg.MESSAGE_COPY_SEARCH_TEXT.lower() in row:
                return i
        for fallback in cfg.MESSAGE_COPY_FALLBACK_TEXTS:
            for i, row in enumerate(lowered):
                if fallback.lower() in row:
                    return i
        return None

    @retry_forever
    def _copy_message_text(self, seg: _MessageSegment) -> Tuple[str, bool]:
        """Скопировать сообщение: правый клик -> пункт меню -> результат.

        Обрабатываются все пункты контекстного меню:
            «Копировать сообщение» / «Копировать ссылку» — клик кладёт
                результат (текст или ссылку) в буфер обмена, он же читается;
            «Сохранить как» — окно сохранения Windows, возвращается путь
                к сохранённому файлу (см. _save_file_via_dialog);
            «Загрузить» — файл скачивается без окна, возвращается путь
                к новому файлу в папке загрузок (см. _find_downloaded_file).

        Returns:
            (текст, is_file): is_file=True — пункт меню был файловым
            («Сохранить как» / «Загрузить»), первое значение это путь
            к скачанному фото/файлу, а не текст сообщения.
        """
        dbg_read("_copy_message_text(сегмент y=%d..%d, scan_x=%d, mine=%s): вход",
                 seg.top, seg.bottom, seg.scan_x, seg.is_mine)
        self.ensure_no_call()  # звонок мог прийти в любой момент
        x, y = self._copy_click_point(seg)
        dbg_read("_copy_message_text: точка правого клика (%d, %d)", x, y)

        ScreenAnalyzer.set_clipboard_text("")  # чтобы отличить неудачу от старого содержимого
        ScreenAnalyzer.move_mouse_to(x, y, duration=0.2)
        ScreenAnalyzer.click_in_place(x, y, button="right")
        
        time.sleep(cfg.CLICK_SETTLE_DELAY)

        found = self._find_button_copy(x, y, seg.is_mine)
        if found is None:
            ScreenAnalyzer.press_key("esc")  # закрыть меню
            # причина и изображения уже записаны в _find_button_copy
            dbg_read("_copy_message_text() -> пункт меню не найден в точке "
                     "(%d, %d), возврат \"\"", x, y)
            return "", False

        menu_xmin, menu_ymax, menu_width, item_height, item_text = found
        # «Загрузить»: имя файла неизвестно — результат ищем среди файлов,
        # которых НЕ было в снимке папок, сделанном ДО клика (по дате файла
        # нельзя: Viber пишет ему дату из медиа, см. _find_downloaded_file)
        baseline = None
        if cfg.MESSAGE_DOWNLOAD_TEXT.lower() in item_text.lower():
            baseline = self._snapshot_folders(
                self._download_folders(), cfg.DOWNLOAD_SCAN_MAX_DEPTH)
        ScreenAnalyzer.click_in_place(menu_xmin + menu_width // 2,
                                      menu_ymax - item_height // 2)

        # файловое сообщение: «Сохранить как» -> окно сохранения Windows
        if cfg.MESSAGE_SAVE_AS_TEXT.lower() in item_text.lower():
            path = self._save_file_via_dialog()
            dbg_read("_copy_message_text() -> «Сохранить как», путь %r", path)
            return path, True

        # «Загрузить» -> файл появится в папке загрузок Viber без окна сохранения
        if cfg.MESSAGE_DOWNLOAD_TEXT.lower() in item_text.lower():
            path = self._find_downloaded_file(baseline)
            dbg_read("_copy_message_text() -> «Загрузить», путь %r", path)
            return path, True

        # «Копировать сообщение» и «Копировать ссылку»: пункт уже нажат,
        # результат (текст или ссылка) уже лежит в буфере обмена
        ScreenAnalyzer.press_key("esc")  # закрыть меню, если пункт не совпал
        time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)

        text = ScreenAnalyzer.get_clipboard_text().strip()
        if not text:
            log_failure(
                logger, "ViberWindow._copy_message_text", "clipboard_empty",
                "пункт %r нажат в точке (%d, %d), но буфер обмена пуст — "
                "текст сообщения не получен (отрезок y=%d..%d, scan_x=%d, mine=%s)",
                item_text, x, y, seg.top, seg.bottom, seg.scan_x, seg.is_mine,
            )
        dbg_read("_copy_message_text() -> пункт %r, текст %r", item_text, text[:120])
        return text, False

    # ------------------------------------------------------------------
    # Многофото: сохранение остальных фото одного сообщения
    # ------------------------------------------------------------------
    #
    # Сообщение может содержать несколько фото (сетка 2x2 и т.п.): белые
    # швы между фото фоном чата не считаются, поэтому весь блок читается
    # одним отрезком ленты, а основной клик (_copy_message_text) приходится
    # на шов — меню фото не показывается, и сохраняется только фото из-под
    # клика (либо ни одного). Поэтому после основного сохранения блок
    # распаковывается: кликается центр каждой из 4 ячеек и фото сохраняется
    # оттуда (см. _save_sibling_photos).

    @staticmethod
    def _copy_click_point(seg: _MessageSegment) -> Tuple[int, int]:
        """Возвращает экранные координаты основного правого клика по отрезку.

        Точка держится ближе к центру отрезка, но внутри него (см.
        _copy_message_text и _save_sibling_photos: та же формула нужна, чтобы
        пропустить ячейку блока, фото которой уже сохранено основным кликом).
        """
        offset = cfg.MY_MESS_COPY_OFFSET if seg.is_mine else cfg.ANOTH_MESS_COPY_OFFSET
        x = seg.scan_x + offset[0]
        y = (seg.top + seg.bottom) // 2 + offset[1]
        y = min(max(y, seg.top + 2), seg.bottom - 2)
        return x, y

    def _message_block_box(
        self, seg: _MessageSegment,
    ) -> Tuple[int, int, int, int] | None:
        """Границы блока сообщения в координатах экрана: (x0, y0, x1, y1).

        Один отрезок ленты может покрывать сетку из нескольких фото: белые
        швы между фото фоном чата не считаются, поэтому весь блок — один
        отрезок. Границы ищутся от линии сканирования влево и вправо: край
        блока — первый прогон из 4 подряд пикселей фона чата
        (BACKGROUND_CHAT / CHAT_LINE_NEW, допуск MESSAGES_SCAN_TOLERANCE).

        Проверяются три строки блока (верх + 2, середина, низ - 2); результат
        — объединение найденных границ (минимум x0, максимум x1). Если ни
        одна строка не показала край — возвращается None (расширять блок не
        по чему, пробные клики делать бессмысленно).

        Args:
            seg: отрезок-пузырь (координаты экрана).

        Returns:
            (x0, y0, x1, y1) — прямоугольник блока сообщения либо None.
        """
        left, top, win_w, win_h = self._absolute_zone(cfg.FULL_MESSAGES_LIST_ZONE)
        backgrounds = (cfg.BACKGROUND_CHAT, cfg.CHAT_LINE_NEW)

        def is_background(pixel: Tuple[int, int, int]) -> bool:
            return any(
                ScreenAnalyzer.color_matches(pixel, bg, cfg.MESSAGES_SCAN_TOLERANCE)
                for bg in backgrounds
            )

        rows = sorted({seg.top + 2, (seg.top + seg.bottom) // 2, seg.bottom - 2})
        x0_min: int | None = None
        x1_max: int | None = None
        for y in rows:
            if y < top or y >= top + win_h or not (seg.top <= y < seg.bottom):
                continue
            pixels = ScreenAnalyzer.get_pixels_colors_in_region(
                left, y, win_w, 1, as_2d=True
            )[0]
            idx = seg.scan_x - left
            if not 0 <= idx < win_w:
                continue

            # влево от линии сканирования: 4 подряд фоновых -> край блока
            run = 0
            for i in range(idx, -1, -1):
                run = run + 1 if is_background(pixels[i]) else 0
                if run >= 4:
                    # фон занимает i..i+3, первый пиксель блока — i + 4;
                    # i — индекс внутри снимка зоны, поэтому в экранные
                    # координаты переводится прибавлением left
                    x0_min = left + i + 4 if x0_min is None else min(x0_min,
                                                                     left + i + 4)
                    break

            # вправо от линии сканирования: 4 подряд фоновых -> край блока
            run = 0
            for i in range(idx, win_w):
                run = run + 1 if is_background(pixels[i]) else 0
                if run >= 4:
                    # фон занимает i-3..i, последний пиксель блока — i - 4
                    x1_max = left + i - 4 if x1_max is None else max(x1_max,
                                                                     left + i - 4)
                    break

        if x0_min is None or x1_max is None or x1_max <= x0_min:
            dbg_read("_message_block_box(сегмент y=%d..%d, scan_x=%d): границы "
                     "блока не найдены", seg.top, seg.bottom, seg.scan_x)
            return None
        box = (x0_min, seg.top, x1_max, seg.bottom)
        dbg_read("_message_block_box(сегмент y=%d..%d, scan_x=%d) -> блок "
                 "(%d, %d)-(%d, %d)", seg.top, seg.bottom, seg.scan_x, *box)
        return box

    def _save_photo_at(self, x: int, y: int, is_mine: bool,
                       known_paths: Sequence[str] = ()) -> Tuple[str, str]:
        """Сохранить фото правым кликом в точке (x, y) блока сообщения.

        Работает как _copy_message_text, но только для файловых пунктов меню
        и без лога «меню не найдено»: в пробной ячейке может не оказаться
        ни сообщения, ни фото — это ожидаемый исход, а не сбой.

        Args:
            x, y: экранные координаты пробного клика (центр ячейки блока).
            is_mine: клик пришёлся на моё сообщение.
            known_paths: уже сохранённые пути — имя из окна сохранения
                совпало -> дубль, файл повторно не сохраняется.

        Returns:
            (путь, причина сбоя): путь непустой — фото сохранено; оба пусты —
            в точке не оказалось фото/файлового пункта (не сбой); путь пуст
            и причина непустая — сохранение не удалось (сбой всей группы).
        """
        dbg_read("_save_photo_at(%d, %d, mine=%s): пробный клик", x, y, is_mine)
        self.ensure_no_call()  # звонок мог прийти в любой момент
        ScreenAnalyzer.move_mouse_to(x, y, duration=0.2)
        ScreenAnalyzer.click_in_place(x, y, button="right")
        time.sleep(cfg.CLICK_SETTLE_DELAY)

        found = self._find_button_copy(x, y, is_mine, log_missing=False)
        if found is None:
            ScreenAnalyzer.press_key("esc")  # на всякий случай закрыть меню
            time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)
            dbg_read("_save_photo_at(%d, %d) -> меню не показалось, точка пропущена",
                     x, y)
            return "", ""

        menu_xmin, menu_ymax, menu_width, item_height, item_text = found
        item_l = item_text.lower()

        def click_item() -> None:
            ScreenAnalyzer.click_in_place(menu_xmin + menu_width // 2,
                                          menu_ymax - item_height // 2)

        # «Сохранить как» -> окно сохранения Windows
        if cfg.MESSAGE_SAVE_AS_TEXT.lower() in item_l:
            click_item()
            path = self._save_file_via_dialog(known_paths)
            if not path:
                return "", (f"«Сохранить как» в точке ({x}, {y}) не дал файла")
            dbg_read("_save_photo_at(%d, %d) -> «Сохранить как», путь %r", x, y, path)
            return path, ""

        # «Загрузить» -> файл появится в папке загрузок Viber без окна сохранения
        if cfg.MESSAGE_DOWNLOAD_TEXT.lower() in item_l:
            baseline = self._snapshot_folders(
                self._download_folders(), cfg.DOWNLOAD_SCAN_MAX_DEPTH)
            click_item()
            path = self._find_downloaded_file(baseline)
            if not path:
                return "", (f"«Загрузить» в точке ({x}, {y}) не дал файла")
            dbg_read("_save_photo_at(%d, %d) -> «Загрузить», путь %r", x, y, path)
            return path, ""

        # меню есть, но файловых пунктов нет (текстовое сообщение) — не сбой
        ScreenAnalyzer.press_key("esc")
        time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)
        dbg_read("_save_photo_at(%d, %d) -> пункт %r не файловый, точка пропущена",
                 x, y, item_text)
        return "", ""

    def _probe_points(
        self,
        seg: _MessageSegment,
        skip_point: Tuple[int, int] | None = None,
    ) -> List[Tuple[int, int, int, int]]:
        """Точки пробных кликов по ячейкам блока: список (row, col, x, y).

        Блок сообщения делится на 4 ячейки 2x2 — «будто там 4 фото» (сетка
        может быть 2x2, 1x4, 4x1 — ячейки всё равно считаются по 4; лишние
        дают дубликаты, которые отсекает _save_file_via_dialog по имени файла
        из окна сохранения). В каждую ячейку кликается её центр со сдвигом
        влево (меню ищется правее клика на MESSAGE_MENU_AN_OFFSET — точка не
        должна выйти за правый край зоны ленты).

        Ячейка, где фото уже сохранено основным кликом (skip_point), не
        включается — это экономит одно окно сохранения.

        Args:
            seg: отрезок-пузырь (координаты экрана).
            skip_point: точка основного клика, чью ячейку пропускать
                (None — все 4 ячейки).

        Returns:
            Список точек (row, col, x, y) в экранных координатах; пустой
            список — границы блока определить не удалось.
        """
        box = self._message_block_box(seg)
        if box is None:
            return []
        x0, y0, x1, y1 = box
        width = x1 - x0 + 1
        height = y1 - y0 + 1

        # Правая граница пробного клика: меню ищется в колонке
        # клик + MESSAGE_MENU_AN_OFFSET, а колонка обязана остаться внутри
        # зоны ленты (см. _find_button_copy.find_rects) — иначе широкий блок
        # у правого края зоны дал бы фото, которому меню «не видно».
        zone_left, _, zone_w, _ = self._absolute_zone(cfg.FULL_MESSAGES_LIST_ZONE)
        x_max = zone_left + zone_w - 1 - cfg.MESSAGE_MENU_AN_OFFSET

        # ячейка основного клика (если фото уже сохранено там) — пропускаем
        skip_cell: Tuple[int, int] | None = None
        if skip_point is not None:
            sx, sy = skip_point
            col = 0 if sx < x0 + width // 2 else 1
            row = 0 if sy < y0 + height // 2 else 1
            skip_cell = (row, col)

        points: List[Tuple[int, int, int, int]] = []
        for row in (0, 1):
            cell_y0 = y0 + row * height // 2
            cell_y1 = y0 + (row + 1) * height // 2
            for col in (0, 1):
                if skip_cell == (row, col):
                    dbg_read("_probe_points: ячейка (%d, %d) пропущена "
                             "(фото сохранено основным кликом)", row, col)
                    continue
                cell_x0 = x0 + col * width // 2
                cell_x1 = x0 + (col + 1) * width // 2
                # центр ячейки со сдвигом влево: меню ищется правее клика
                x = cell_x0 + (cell_x1 - cell_x0) // 2 - 8
                y = (cell_y0 + cell_y1) // 2
                upper = max(min(cell_x1 - 4, x_max), cell_x0 + 4)
                x = min(max(x, cell_x0 + 4), upper)
                y = min(max(y, cell_y0 + 4), cell_y1 - 4)
                points.append((row, col, x, y))
        return points

    def _save_sibling_photos(
        self,
        seg: _MessageSegment,
        known_paths: Sequence[str] = (),
        skip_point: Tuple[int, int] | None = None,
    ) -> Tuple[List[str], str]:
        """Сохранить фото из всех ячеек блока сообщения (см. план многофото).

        Точки кликов считает _probe_points (блок -> 4 ячейки 2x2). В каждую
        ячейку сохраняется своё фото; ячейка, где фото уже сохранено
        основным кликом (skip_point), не проверяется.

        Args:
            seg: отрезок-пузырь (координаты экрана).
            known_paths: уже сохранённые пути (основной фото + прочитанные
                ранее) — для отсечения дублей.
            skip_point: точка основного клика, чью ячейку пропускать
                (None — проверяются все 4 ячейки).

        Returns:
            (пути, причина сбоя): пути — сохранённые здесь файлы (без
            дублей); причина пуста — либо всё сохранилось, либо в ячейках не
            оказалось фото (это не сбой). Непустая причина — сбой: группа
            не должна попасть в результат и будет прочитана повторно.
        """
        points = self._probe_points(seg, skip_point)
        if not points:
            return [], ""

        paths: List[str] = list(known_paths)
        saved: List[str] = []
        for row, col, x, y in points:
            path, fail_reason = self._save_photo_at(x, y, seg.is_mine, paths)
            if fail_reason:
                return [], fail_reason
            if not path:
                continue
            path, wait_reason = self._wait_for_saved_file(path)
            if not path:
                return [], (f"ячейка ({row}, {col}) клик ({x}, {y}): "
                            f"{wait_reason}")
            if path in paths:
                dbg_read("_save_sibling_photos: ячейка (%d, %d) -> дубль %s",
                         row, col, path)
                # фото уже сохранено (основным кликом либо в прошлый
                # раз) — путь всё равно отдаём вызывающему, чтобы тот
                # отличил «фото были и раньше» от «фото не нашлись»
                if path not in saved:
                    saved.append(path)
                continue
            paths.append(path)
            saved.append(path)
            dbg_read("_save_sibling_photos: ячейка (%d, %d) -> %s", row, col, path)
        return saved, ""

    @staticmethod
    def _wait_for_saved_file(path: str, timeout: float = 3.0) -> Tuple[str, str]:
        """Последняя проверка: файл после «Сохранить как»/«Загрузить» на диске.

        _resolve_saved_file уже ждёт появления файла в папке, но путь может
        оказаться негодным и по другой причине (нет расширения, файл удалили
        между операциями) — отдавать дальше нельзя: сообщение уехало бы на
        сервер текстом с путём вместо файла.

        Args:
            path: путь из _save_file_via_dialog / _find_downloaded_file.
            timeout: сколько секунд ждать появления файла на диске.

        Returns:
            (путь, "") — файл на диске и с расширением, его можно отдавать
            дальше; ("", причина) — файл не готов, сообщение надо прочитать
            повторно.
        """
        if not path:
            return "", "путь из окна сохранения пуст (файл не найден)"
        file_path = Path(path)
        deadline = time.monotonic() + timeout
        while True:
            if file_path.is_file():
                if file_path.suffix:
                    return str(file_path), ""
                return "", f"у файла нет расширения ({file_path.name})"
            if time.monotonic() >= deadline:
                return "", f"файл не появился на диске ({path})"
            time.sleep(0.2)

    @staticmethod
    def _save_window():
        """Открытое окно сохранения/подтверждения замены (или None)."""
        for title in (*cfg.SAVE_CONFIRM_TITLES, *cfg.SAVE_DIALOG_TITLES):
            windows = pyautogui.getWindowsWithTitle(title)
            if windows:
                return windows[0]
        return None

    @staticmethod
    def _save_window_titles() -> str:
        """Заголовки открытых окон сохранения (для строк диагностики)."""
        titles = []
        for title in (*cfg.SAVE_CONFIRM_TITLES, *cfg.SAVE_DIALOG_TITLES):
            for window in pyautogui.getWindowsWithTitle(title):
                try:
                    titles.append(window.title)
                except Exception:  # noqa: BLE001 - окно закрылось при чтении
                    continue
        return ", ".join(repr(t) for t in titles) if titles else "нет"

    @staticmethod
    def _dialog_controls(hwnd: int) -> List[Tuple[int, str, str,
                                                  Tuple[int, int, int, int]]]:
        """Дочерние контролы окна: список (hwnd, класс, текст, rect экрана).

        Читает текст сообщением WM_GETTEXT — работает из другого процесса
        (окно сохранения принадлежит Viber). rect — экранные координаты
        (GetWindowRect), по ним кликаются кнопки.
        """
        user32 = ctypes.windll.user32
        WM_GETTEXT = 0x000D
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND,
                                       ctypes.wintypes.LPARAM)
        out: List[Tuple[int, str, str, Tuple[int, int, int, int]]] = []

        def _on_child(child, _lparam):  # noqa: ANN001 - сигнатура Win32
            cls_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(child, cls_buf, 256)
            text_buf = ctypes.create_unicode_buffer(1024)
            user32.SendMessageW(child, WM_GETTEXT, 1024, text_buf)
            rect = ctypes.wintypes.RECT()
            user32.GetWindowRect(child, ctypes.byref(rect))
            out.append((child, cls_buf.value, text_buf.value,
                        (rect.left, rect.top, rect.right, rect.bottom)))
            return True

        try:
            user32.EnumChildWindows(hwnd, proc_type(_on_child), 0)
        except Exception:  # noqa: BLE001 - окно могло закрыться
            return []
        return out

    @staticmethod
    def _read_save_dialog_name(window) -> str:
        """Прочитать имя сохраняемого файла из окна сохранения через Win32.

        На части систем Ctrl+C в окне сохранения не кладёт имя в буфер
        обмена, поэтому имя читается напрямую из дочернего Edit-контрола
        окна сообщением WM_GETTEXT (работает и из другого процесса).

        Среди Edit-контролов берётся поле имени: оно всегда непустое
        (окно предлагает имя) и расположено ниже строки поиска.

        Args:
            window: окно сохранения (pygetwindow-объект с атрибутом _hWnd).

        Returns:
            Имя файла (как его предлагает окно, без расширения) либо "",
            если прочитать не удалось.
        """
        hwnd = getattr(window, "_hWnd", None)
        if not hwnd:
            return ""
        edits = [(child, text, rect) for child, cls, text, rect
                 in ViberWindow._dialog_controls(hwnd)
                 if cls == "Edit" and text]
        if not edits:
            return ""
        # поле имени — самое нижнее из заполненных (строка поиска выше)
        _child, name, _rect = max(edits, key=lambda e: e[2][1])
        dbg_read("_read_save_dialog_name: имя из Edit-контрола окна %r", name)
        return name

    @staticmethod
    def _set_save_dialog_path(window, target: str) -> bool:
        """Вписать полный путь сохранения в поле имени окна (Win32).

        Окно сохранения решает, куда писать файл, по своему внутреннему
        состоянию: один лишь WM_SETTEXT меняет текст контрола, но окно его
        игнорирует (проверено: файл уходил в «Документы»). Поэтому после
        WM_SETTEXT досылается нотификация WM_COMMAND/EN_CHANGE — окно
        перечитывает поле и принимает путь (проверено: файл лёг в цель).

        Клавиатура не используется: фокус внутри окна сохранения не
        гарантирован (окно может быть неактивным, ввод уходит не туда).

        Args:
            window: окно сохранения (pygetwindow-объект с _hWnd).
            target: полный путь файла (папка + имя); расширение окно
                добавит само по своему типу файла (JPG/PNG у фото).

        Returns:
            True — путь принят окном (поле содержит target).
        """
        hwnd = getattr(window, "_hWnd", None)
        if not hwnd:
            return False
        user32 = ctypes.windll.user32
        WM_SETTEXT = 0x000C
        WM_GETTEXT = 0x000D
        WM_COMMAND = 0x0111
        EN_CHANGE = 0x0300
        CBN_EDITCHANGE = 5

        controls = ViberWindow._dialog_controls(hwnd)
        edits = [(child, text, rect) for child, cls, text, rect in controls
                 if cls == "Edit" and text]
        if not edits:
            dbg_read("_set_save_dialog_path: поле имени не найдено")
            return False
        edit_hwnd, _text, _rect = max(edits, key=lambda e: e[2][1])

        # ComboBox этого же поля (его нотификацию окно тоже ждёт)
        combo_hwnd = None
        edit_top = _rect[1]
        for child, cls, text, rect in controls:
            if cls == "ComboBox" and text and abs(rect[1] - edit_top) < 10:
                combo_hwnd = child
                break

        user32.SendMessageW(edit_hwnd, WM_SETTEXT, len(target) + 1, target)
        time.sleep(cfg.SEND_KEY_DELAY)
        # окно перечитывает поле только по нотификации об изменении текста
        parent = user32.GetParent(edit_hwnd) or hwnd
        user32.SendMessageW(parent, WM_COMMAND,
                            (EN_CHANGE << 16) |
                            (user32.GetDlgCtrlID(edit_hwnd) & 0xFFFF),
                            edit_hwnd)
        if combo_hwnd is not None:
            user32.SendMessageW(parent, WM_COMMAND,
                                (CBN_EDITCHANGE << 16) |
                                (user32.GetDlgCtrlID(combo_hwnd) & 0xFFFF),
                                combo_hwnd)
        time.sleep(cfg.SEND_KEY_DELAY)

        back = ctypes.create_unicode_buffer(1024)
        user32.SendMessageW(edit_hwnd, WM_GETTEXT, 1024, back)
        if back.value != target:
            log_failure(
                logger, "ViberWindow._set_save_dialog_path", "save_path_not_set",
                "полный путь %r не вписался в поле имени окна сохранения "
                "(в поле осталось %r)", target, back.value,
            )
            return False
        dbg_read("_set_save_dialog_path: путь %r принят окном", target)
        return True

    @staticmethod
    def _click_dialog_button(window, *names: str) -> bool:
        """Кликнуть кнопку окна сохранения/подтверждения по её тексту.

        Текст кнопки может содержать символ mnemonic («Со&хранить»,
        «&Да») — перед сравнением он отбрасывается. Клик идёт по
        прямоугольнику кнопки (GetWindowRect), поэтому фокус и активность
        окна не важны: мышь работает всегда.

        Args:
            window: окно (pygetwindow-объект с _hWnd).
            *names: возможные подписи кнопки (рус./англ.).

        Returns:
            True — кнопка найдена и по ней кликнули.
        """
        hwnd = getattr(window, "_hWnd", None)
        if not hwnd:
            return False
        user32 = ctypes.windll.user32
        wanted = {name.lower() for name in names}
        for child, cls, text, rect in ViberWindow._dialog_controls(hwnd):
            if cls != "Button":
                continue
            normalized = text.replace("&", "").strip().lower()
            if normalized in wanted:
                cx = (rect[0] + rect[2]) // 2
                cy = (rect[1] + rect[3]) // 2
                dbg_read("_click_dialog_button: кнопка %r -> клик (%d, %d)",
                         text, cx, cy)
                pyautogui.click(cx, cy)
                return True
        dbg_read("_click_dialog_button: кнопка %s не найдена в окне %r",
                 "/".join(names), getattr(window, "title", "?"))
        return False

    @retry_forever
    def _save_file_via_dialog(self, known_paths: Sequence[str] = ()) -> str:
        """Сохранить файл через окно Windows, вызванное пунктом «Сохранить как».

        Алгоритм:
            0) берём SAVE_FOLDER (папка создаётся заранее, при настройке
               среды — окно сохранения всегда найдёт путь);
            1) ждём появления окна сохранения (константа SAVE_DIALOG_WAIT);
            2) читаем имя сохраняемого файла из поля окна: напрямую через
               Win32 WM_GETTEXT (см. _read_save_dialog_name — Ctrl+C на
               части систем не кладёт имя в буфер), запасной способ —
               Ctrl+C по выделенному полю;
            2а) ЕСЛИ ТАКОЕ ИМЯ УЖЕ ЕСТЬ в known_paths — это дубль (то же фото
               уже сохранялось): окно закрывается кнопкой «Отмена» и
               возвращается ранее сохранённый путь, файл повторно не пишется;
            3) делаем снимок папок SAVE_FOLDER + SAVE_FALLBACK_FOLDERS — по нему
               _resolve_saved_file отличит появившийся файл от существовавшего
               (по дате файла нельзя: Viber записывает ему дату из медиа);
            4) вписываем полный путь SAVE_FOLDER/имя в поле имени окна
               (см. _set_save_dialog_path: WM_SETTEXT + нотификация — окно
               помнит «Документы» и путь надо задать явно) и кликаем кнопку
               «Сохранить» по её прямоугольнику (см. _click_dialog_button);
            5) если файл с таким именем уже есть — подтверждаем замену
               (см. _confirm_save_replace: клик по кнопке «Да»);
            6) возвращаем полный путь к файлу (см. _resolve_saved_file).

        Клавиатура в этом потоке не используется: фокус внутри окна
        сохранения не гарантирован (ввод уходит в другое окно). Работают
        только Win32-сообщения (чтение/запись поля) и клики мышью по
        прямоугольникам кнопок.

        Args:
            known_paths: пути, уже сохранённые для этого же сообщения —
                совпавшее с ними имя из окна означает дубль.

        Returns:
            Путь к сохранённому файлу (для дубля — путь, сохранённый ранее)
            либо "", если файл сохранить/найти не удалось.
        """
        folder = cfg.SAVE_FOLDER

        # ждём появления окна сохранения; если окно уже найдено по заголовку,
        # ожидание обрывается раньше SAVE_DIALOG_WAIT
        window = None
        wait_until = time.monotonic() + cfg.SAVE_DIALOG_WAIT
        while time.monotonic() < wait_until:
            window = self._save_window()
            if window is not None:
                break
            time.sleep(0.2)
        if window is None:
            # без найденного окна им управлять нечем (кнопки — по координатам
            # окна): логируем и закрываем на всякий случай Esc, сохранение
            # повторится в следующем цикле
            log_failure(
                logger, "ViberWindow._save_file_via_dialog", "save_window_missing",
                "окно сохранения не найдено по заголовку за %.0f с — "
                "открытые окна: %s",
                cfg.SAVE_DIALOG_WAIT, self._save_window_titles(),
            )
            ScreenAnalyzer.press_key("esc")
            time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)
            return ""
        time.sleep(cfg.SEND_KEY_DELAY)  # поле имени заполняется не мгновенно

        # имя файла: напрямую из Edit-контрола окна (Win32 WM_GETTEXT) —
        # Ctrl+C на части систем не кладёт имя в буфер; запасной способ —
        # Ctrl+C по выделенному полю; "" — прочитать не удалось
        file_name = self._read_save_dialog_name(window).strip()
        if not file_name:
            for _attempt in (1, 2):
                ScreenAnalyzer.press_key("ctrl+c")        # имя файла (поле выделено)
                time.sleep(cfg.SEND_KEY_DELAY)
                file_name = ScreenAnalyzer.get_clipboard_text().strip()  # "" — не скопировалось
                if file_name:
                    break
                time.sleep(0.5)
        if file_name == "":
            log_failure(
                logger, "ViberWindow._save_file_via_dialog", "name_not_copied",
                "имя файла из окна сохранения не прочиталось (Win32 и Ctrl+C) — "
                "открытые окна сохранения: %s",
                self._save_window_titles(),
            )
            # окно закрываем: без имени файл нельзя отличить от чужого и
            # нельзя вернуть — сохранение повторится в следующем цикле
            self._click_dialog_button(window, "Отмена", "Cancel")
            time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)
            return ""
        dbg_read("_save_file_via_dialog: имя из окна сохранения %r (папка %s)",
                 file_name, folder)

        # дубль: такое имя уже сохраняли для этого сообщения — окно закрываем
        # и возвращаем ранее сохранённый путь (файл на диске уже есть)
        duplicate = _match_known_path(file_name, known_paths) if file_name else ""
        if duplicate:
            dbg_read("_save_file_via_dialog: имя %r уже сохранено (%s) — дубль, "
                     "окно закрыто", file_name, duplicate)
            self._click_dialog_button(window, "Отмена", "Cancel")
            time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)
            return duplicate

        # снимок папок ДО сохранения: по нему _resolve_saved_file отличит
        # появившийся файл от существовавшего (дата файла для этого
        # непригодна — Viber записывает ему дату из медиа)
        baseline = self._snapshot_folders(
            [cfg.SAVE_FOLDER, *cfg.SAVE_FALLBACK_FOLDERS])

        # полный путь в поле имени: окно открывается в «Документах», а файл
        # обязан попасть в SAVE_FOLDER; затем — кнопка «Сохранить» мышью
        target = str(folder / file_name)
        if not self._set_save_dialog_path(window, target):
            self._click_dialog_button(window, "Отмена", "Cancel")
            time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)
            return ""
        if not self._click_dialog_button(window, "Сохранить", "Save"):
            log_failure(
                logger, "ViberWindow._save_file_via_dialog", "save_button_missing",
                "кнопка «Сохранить» не найдена в окне сохранения %r — "
                "открытые окна: %s",
                getattr(window, "title", "?"), self._save_window_titles(),
            )
            self._click_dialog_button(window, "Отмена", "Cancel")
            time.sleep(cfg.PAUSE_AFTER_CLOSE_MENU)
            return ""

        self._confirm_save_replace()              # вдруг файл уже существует
        return self._resolve_saved_file(file_name, baseline)

    @staticmethod
    def _snapshot_folders(folders: Sequence[Path],
                          max_depth: int = 0) -> Dict[str, float]:
        """Снимок папок до операции: набор путей, которые уже существуют.

        Общий случай для «Сохранить как» (имя файла известно) и «Загрузить»
        (имя неизвестно, несколько папок с подпапками): результат операции —
        файл, которого в снимке НЕ БЫЛО (появился), либо файл, который был
        и теперь перезаписан подтверждением замены (тогда он берётся по имени).

        ВАЖНО: по dtime/ctime файла результат определить нельзя — Viber
        записывает файлу дату из медиа (время версии файла автора), а не
        момент операции, поэтому в снимке важен только САМ ПУТЬ (значение
        mtime хранится справочно, в решениях не используется).

        Args:
            folders: папки для снимка (несуществующие дают пустой вклад).
            max_depth: глубина подпапок (0 — только файлы корня папки).

        Returns:
            {путь файла (str): mtime на момент снимка} — наличие ключа и
            есть признак «файл существовал до операции».
        """
        snapshot: Dict[str, float] = {}
        for folder in folders:
            for path in ViberWindow._scan_folder_files(folder, max_depth):
                try:
                    snapshot[str(path)] = path.stat().st_mtime
                except OSError:  # noqa: BLE001 - файл исчел при снимке:
                    # путь всё равно помечаем как существовавший, иначе он
                    # выдался бы за «появившийся» результат операции
                    snapshot[str(path)] = 0.0
        return snapshot

    @staticmethod
    def _download_folders() -> List[Path]:
        """Папки, в которых ищется файл, скачанный пунктом «Загрузить»."""
        return [cfg.DOWNLOAD_FOLDER, *cfg.DOWNLOAD_FALLBACK_FOLDERS]

    @staticmethod
    def _scan_folder_files(folder: Path, max_depth: int) -> List[Path]:
        """Файлы в папке, включая подпапки (глубина max_depth, 0 — только корень).

        Ошибки чтения отдельных записей не прерывают обход: папка могла
        закрыться/удалиться во время сканирования.
        """
        if not folder.is_dir():
            return []
        try:
            entries = list(folder.iterdir())
        except OSError:  # noqa: BLE001 - папка недоступна
            return []
        files: List[Path] = []
        for entry in entries:
            try:
                if entry.is_file():
                    files.append(entry)
                elif entry.is_dir() and max_depth > 0:
                    files.extend(ViberWindow._scan_folder_files(
                        entry, max_depth - 1))
            except OSError:  # noqa: BLE001 - запись исчезла при обходе
                continue
        return files

    @retry_forever
    def _confirm_save_replace(self) -> None:
        """Подтвердить замену, если файл с таким именем уже существует.

        В течение SAVE_CONFIRM_WAIT секунд проверяем, не появилось ли окно
        подтверждения (по заголовку из SAVE_CONFIRM_TITLES); если появилось —
        кликаем кнопку «Да» по её прямоугольнику (см. _click_dialog_button:
        фокус и активность окна не гарантированы, поэтому только мышь) и
        ждём закрытия окна: пока оно открыто, файл не записан. Окно не
        закрылось — повторяем ещё раз, затем фиксируем сбой в логе.
        """
        deadline = time.time() + cfg.SAVE_CONFIRM_WAIT
        while True:
            window = None
            title = ""
            for candidate in cfg.SAVE_CONFIRM_TITLES:
                windows = pyautogui.getWindowsWithTitle(candidate)
                if windows:
                    window = windows[0]
                    title = candidate
                    break
            if window is not None:
                dbg_read("_confirm_save_replace: окно подтверждения найдено (%s)", title)
                for attempt in range(1, 4):
                    if not self._click_dialog_button(window, "Да", "Yes",
                                                    "Заменить", "Replace"):
                        log_failure(
                            logger, "ViberWindow._confirm_save_replace",
                            "save_confirm_no_button",
                            "кнопка «Да» не найдена в окне подтверждения %r — "
                            "замена не подтверждена, файл, вероятно, не записан",
                            title,
                        )
                        return
                    # окно обязано закрыться — иначе файл не записан
                    gone_by = time.monotonic() + 1.5
                    while time.monotonic() < gone_by:
                        if not pyautogui.getWindowsWithTitle(title):
                            dbg_read("_confirm_save_replace: окно закрылось "
                                     "(попытка %d)", attempt)
                            return
                        time.sleep(0.2)
                    dbg_read("_confirm_save_replace: окно %r всё ещё открыто "
                             "(попытка %d)", title, attempt)
                log_failure(
                    logger, "ViberWindow._confirm_save_replace", "save_confirm_stuck",
                    "окно подтверждения %r не закрывается после 3 кликов "
                    "по кнопке «Да» — файл, вероятно, не записан", title,
                )
                return
            if time.time() >= deadline:
                return  # окна подтверждения не было — файл уникален
            time.sleep(0.2)

    def _resolve_saved_file(self, file_name: str,
                                baseline: dict[str, float]) -> str:
        """Путь файла, который только что сохранили в SAVE_FOLDER.

        Имя из окна сохранения может прийти БЕЗ расширения (в буфер обмена
        копируется имя, а файл записывается с расширением), поэтому файл
        ищем и по полному имени, и по имени без расширения (path.stem).

        ВАЖНО: по дате файла результат НЕ определяется — Viber записывает
        файлу дату из медиа (время версии файла автора), а не момент
        сохранения. Отбор только по существованию относительно baseline
        (снимок папок ДО нажатия Enter):
            * файла не было — он появился: это и есть сохранённый файл;
            * файл уже был — значит, сработало подтверждение замены (см.
              _confirm_save_replace) и файл перезаписан: берём его по имени,
              но только когда окна сохранения уже закрылись (запись на диск
              закончена).

        Если в SAVE_FOLDER ничего не найдено, файл ищется по имени в
        SAVE_FALLBACK_FOLDERS (окно сохранения Windows помнит свою папку
        и могло сохранить файл не туда).

        Args:
            file_name: имя из окна сохранения (может быть без расширения).
            baseline: снимок папок до Enter (см. _snapshot_folders).

        Returns:
            Путь к СУЩЕСТВУЮЩЕМУ файлу либо "" (причина пишется в лог).
        """
        if not file_name:
            log_failure(
                logger, "ViberWindow._resolve_saved_file", "name_empty",
                "имя из окна сохранения пустое — файл искать не по чему "
                "(открытые окна: %s)", self._save_window_titles(),
            )
            return ""

        search_path = Path(cfg.SAVE_FOLDER).resolve()
        name_path = Path(file_name)
        has_ext = name_path.suffix != ""

        def _matches(name: str) -> bool:
            """Имя файла из папки совпадает с именем из окна сохранения."""
            if has_ext:
                return name == file_name
            return Path(name).stem == file_name or name == file_name

        def _collect() -> List[Path]:
            candidates = []
            for root, _, files in os.walk(search_path):
                for f in files:
                    if _matches(f):
                        candidates.append(Path(root) / f)
            return candidates

        deadline = time.monotonic() + cfg.SAVE_RESOLVE_WAIT
        poll_interval = 0.5  # как часто перепроверять

        while True:
            matched = [p for p in _collect() if p.is_file()]
            # файл, которого НЕ было в снимке до Enter — он и есть результат;
            # файл, который уже был, — результат только если замена подтверждена
            # и окна сохранения закрылись (запись на диск закончена)
            appeared = [p for p in matched if str(p) not in baseline]
            if appeared:
                return str(appeared[0])
            if matched and self._save_window() is None:
                time.sleep(0.5)  # запись перезаписанного файла должна закончиться
                return str(matched[0])

            if time.monotonic() >= deadline:
                break

            time.sleep(poll_interval)

        # в SAVE_FOLDER не нашли — окно сохранения могло сохранить не туда
        elsewhere = self._find_saved_elsewhere(file_name, baseline)
        if elsewhere:
            return elsewhere

        files_count, listing, appeared_count = self._folder_digest(
            search_path, baseline)
        log_failure(
            logger, "ViberWindow._resolve_saved_file", "file_not_found",
            "сохранённый файл не найден за %.0f с (имя из диалога: %r): в %s "
            "%d файлов, появившихся после Enter — %d, файлы: %s; открытые "
            "окна сохранения: %s",
            cfg.SAVE_RESOLVE_WAIT, file_name, search_path, files_count,
            appeared_count, listing, self._save_window_titles(),
        )
        return ""

        

    @staticmethod
    def _folder_digest(folder: Path,
                       baseline: dict[str, float]) -> Tuple[int, str, int]:
        """Диагностика папки для строки лога о неудачном сохранении.

        Returns:
            (число файлов, «файлы: имя (дата файла), …», сколько файлов
            ПОЯВИЛОСЬ относительно baseline). По дате файла результат не
            определяется — Viber записывает файлу дату из медиа, поэтому
            здесь она только для справки.
        """
        try:
            files = [p for p in folder.iterdir() if p.is_file()]
        except OSError as exc:  # noqa: BLE001 - папку могли удалить/закрыть
            return 0, f"папка не читается: {exc}", 0
        names: List[str] = []
        for path in sorted(files, key=lambda p: p.name)[:5]:
            try:
                stamp = datetime.fromtimestamp(path.stat().st_mtime)
            except OSError:  # noqa: BLE001 - файл исчез при чтении
                names.append(path.name)
                continue
            names.append(f"{path.name} ({stamp:%H:%M:%S})")
        listing = ", ".join(names) or "пуста"
        appeared = sum(1 for p in files if str(p) not in baseline)
        return len(files), listing, appeared

    @staticmethod
    def _find_saved_elsewhere(wanted: str,
                              baseline: dict[str, float] | None = None) -> str:
        """Найти только что сохранённый файл в других типовых папках.

        Окно сохранения Windows помнит свою последнюю папку и сохраняет файл
        не в SAVE_FOLDER — тогда в SAVE_FOLDER ничего не появляется. Ищем по
        имени из диалога в SAVE_FALLBACK_FOLDERS.

        По дате файла НЕ отбираем (Viber пишет файлу дату из медиа): если
        в снимке до операции файла не было — это наш файл; если был — файл
        перезаписан подтверждением замены, берём его по имени.

        Args:
            wanted: имя из окна сохранения (может быть без расширения).
            baseline: снимок папок до сохранения (None — любое совпадение).

        Returns:
            Путь к найденному файлу либо "".
        """
        if not wanted:
            return ""
        wanted_l = wanted.lower()
        matched: List[Path] = []
        for folder in cfg.SAVE_FALLBACK_FOLDERS:
            if not folder.is_dir():
                continue
            try:
                candidates = [p for p in folder.iterdir() if p.is_file()]
            except OSError:  # noqa: BLE001 - папка недоступна
                continue
            for path in candidates:
                try:
                    if (path.name.lower() != wanted_l
                            and path.stem.lower() != wanted_l):
                        continue
                except OSError:  # noqa: BLE001 - файл исчез/заблокирован
                    continue
                matched.append(path)
        if not matched:
            return ""
        appeared = [p for p in matched
                    if baseline is None or str(p) not in baseline]
        path = appeared[0] if appeared else matched[0]
        log_failure(
            logger, "ViberWindow._resolve_saved_file", "saved_outside_folder",
            "файл сохранён не в %s, а в %s: %s (имя из диалога %r) — окно "
            "сохранения Windows использовало свою папку",
            cfg.SAVE_FOLDER, path.parent, path, wanted,
        )
        return str(path)

    @retry_forever
    def _find_downloaded_file(self,
                              baseline: Dict[str, float] | None = None) -> str:
        """Найти файл, появившийся после пункта «Загрузить», в папках загрузок.

        Viber складывает файлы пункта «Загрузить» в DOWNLOAD_FOLDER (папка
        из настроек Viber), а не в SAVE_FOLDER, и имя файла неизвестно.

        ВАЖНО: по дате файла (mtime/ctime) файл НЕ отбирается — Viber
        записывает файлу дату из медиа (время версии файла автора), а не
        момент скачивания. Единственный признак результата — файл ПОЯВИЛСЯ:
        его не было в снимке папок, сделанном ДО клика (см.
        _snapshot_folders). Если же файл уже существовал и был перезаписан —
        здесь это не отличимо (имя неизвестно), но пункт «Загрузить»
        перезаписи не делает.

        Проверяются DOWNLOAD_FOLDER и DOWNLOAD_FALLBACK_FOLDERS, включая
        подпапки (до DOWNLOAD_SCAN_MAX_DEPTH уровней); папки сканируются
        повторно, пока не появится новый файл либо не выйдет
        DOWNLOAD_RESOLVE_WAIT.

        Args:
            baseline: снимок папок загрузок до клика (см. _snapshot_folders);
                None — отбор невозможен, возвращается "".

        Returns:
            Путь к новому файлу или "", если файла нет.
        """
        time.sleep(cfg.DOWNLOAD_WAIT)
        ScreenAnalyzer.press_key("esc")  # закрыть меню, если пункт не совпал

        if baseline is None:
            log_failure(logger, "ViberWindow._find_downloaded_file",
                        "download_no_baseline",
                        "нет снимка папок до клика — определить новый файл "
                        "нельзя (по дате файла он не определяется)")
            return ""

        folders = self._download_folders()
        existing = [f for f in folders if f.is_dir()]
        if not existing:
            log_failure(logger, "ViberWindow._find_downloaded_file",
                        "download_folder_missing",
                        "папки загрузок не найдены: %s",
                        ", ".join(str(f) for f in folders))
            return ""

        deadline = time.monotonic() + cfg.DOWNLOAD_RESOLVE_WAIT
        total = 0
        appeared: List[Tuple[int, int, Path]] = []  # (папка, размер, путь)
        while True:
            appeared = []
            total = 0
            for folder in existing:
                for path in self._scan_folder_files(folder,
                                                    cfg.DOWNLOAD_SCAN_MAX_DEPTH):
                    total += 1
                    if str(path) in baseline:
                        continue  # файл был и до клика — не наш результат
                    try:
                        size = path.stat().st_size
                    except OSError:  # noqa: BLE001 - файл исчез/заблокирован
                        continue
                    # основная папка загрузок важнее резервных
                    appeared.append((0 if folder == cfg.DOWNLOAD_FOLDER else 1,
                                     size, path))
            if appeared or time.monotonic() >= deadline:
                break
            time.sleep(0.5)

        if not appeared:
            log_failure(
                logger, "ViberWindow._find_downloaded_file",
                "file_not_downloaded",
                "после «Загрузить» не появился новый файл за %.0f с (папки: %s, "
                "проверено файлов: %d, снимок до клика: есть)",
                cfg.DOWNLOAD_RESOLVE_WAIT,
                ", ".join(str(f) for f in existing), total,
            )
            return ""
        if len(appeared) > 1:
            # новых файлов несколько — однозначно выбрать нельзя, берётся
            # первый из основной папки загрузок (список пишется в лог)
            log_failure(
                logger, "ViberWindow._find_downloaded_file",
                "download_few_new_files",
                "после «Загрузить» появилось новых файлов: %d (%s) — берётся "
                "первый из %s",
                len(appeared), ", ".join(str(p) for _, _, p in appeared),
                cfg.DOWNLOAD_FOLDER,
            )
        appeared.sort(key=lambda item: (item[0], -item[1], str(item[2])))
        path = appeared[0][2]
        if cfg.DOWNLOAD_FOLDER not in path.parents:
            # файл нашли не в основной папке загрузок — повод присмотреться
            log_failure(
                logger, "ViberWindow._find_downloaded_file",
                "download_outside_folder",
                "файл «Загрузить» найден не в %s, а в %s (папка из настроек "
                "Viber, вероятно, изменена) — стоит обновить DOWNLOAD_FOLDER",
                cfg.DOWNLOAD_FOLDER, path,
            )
        return str(path)

    # ------------------------------------------------------------------
    # 6. Отправка сообщения
    # ------------------------------------------------------------------

    @retry_forever
    def send_message(self, text: str, debug: bool = False) -> None:
        """Отправить текст в поле ввода открытого чата.

        Клик по полю ввода -> ввод текста (буфер обмена + Ctrl+V) -> Enter.
        """
        if not text:
            return

        self.activate()
        self.ensure_no_call()  # звонок мог прийти в любой момент — клик не должен уйти в пустоту

        # Клик по полю ввода, чтобы перевести фокус в него
        x, y = self._abs_pnt(cfg.MESSAGE_INPUT_POINT)
        ScreenAnalyzer.click_in_place(x, y)
        time.sleep(cfg.CLICK_SETTLE_DELAY)

        ScreenAnalyzer.type_text_clipboard(text)
        time.sleep(cfg.SEND_KEY_DELAY)

        if not debug:
            ScreenAnalyzer.press_key(cfg.SUBMIT_KEY)

    def send_file(self, path, is_photo: bool | None = None) -> bool:
        """Отправить файл в УЖЕ открытый чат (outbox: мастер -> клиент).

        Алгоритм:
            1) клик по BUTTON_ATTACH_FILE (кнопка прикрепления у поля ввода);
            2) полный путь файла кладётся в буфер обмена;
            3) Ctrl+V — вставка пути;
            4) Enter — файл уходит в чат;
            5) для фото — ещё один Enter после PHOTO_CONFIRM_DELAY
               (подтверждение превью).

        Args:
            path: путь к файлу на диске (сначала скачать с сервера!);
            is_photo: True — нужен подтверждающий Enter после паузы;
                None — определить по расширению файла.

        Returns:
            True — файл отправлен; False — файла нет на диске.
        """
        file_path = Path(path)
        if not file_path.is_file():
            log_failure(logger, "ViberWindow.send_file", "file_missing",
                        "файла нет на диске: %s — отправка прервана", path)
            return False
        if is_photo is None:
            is_photo = file_path.suffix.lower() in _PHOTO_EXTS

        self.activate()
        self.ensure_no_call()  # звонок мог прийти в любой момент — клик не должен уйти в пустоту

        # 1) кнопка прикрепления файла
        x, y = self._abs_pnt(cfg.BUTTON_ATTACH_FILE)
        ScreenAnalyzer.click_in_place(x, y)
        time.sleep(cfg.CLICK_SETTLE_DELAY)

        # 2) полный путь файла — в буфер обмена
        ScreenAnalyzer.set_clipboard_text(str(file_path))
        time.sleep(cfg.CLICK_SETTLE_DELAY)

        # 3) вставка пути и отправка
        ScreenAnalyzer.press_key("ctrl+v")
        time.sleep(cfg.SEND_KEY_DELAY)
        ScreenAnalyzer.press_key(cfg.SUBMIT_KEY)

        # 4) фото: после первого Enter появляется превью — подтверждаем вторым
        if is_photo:
            time.sleep(cfg.PHOTO_CONFIRM_DELAY)
            ScreenAnalyzer.press_key(cfg.SUBMIT_KEY)

        return True

 
    def is_message_sent(self, text: str) -> bool:
        """Проверить, что сообщение с таким текстом появилось в ленте.
            TODO: проверка статуса отправленного сообщения.
            прочитать последнее сообщение ленты и сравнить
        Returns:
            True, если последнее сообщение в ленте совпадает с `text`.
        """
        return False 

    # ------------------------------------------------------------------
    # 7. Клик по чату
    # ------------------------------------------------------------------

    def click_chat_at(self, position: Point) -> bool:
        """Кликнуть по строке чата в указанной позиции, чтобы открыть его.

        Args:
            position: левый верхний угол заголовка строки чата в координатах
                окна (как в ChatEntry.position — уже со сдвигом
                CHAT_HEADER_COORD).

        Returns:
            True, если позиция внутри зоны списка чатов и клик выполнен.
        """
        dbg_read("click_chat_at(позиция окна %s): вход", position)
        self.ensure_no_call()  # звонок мог прийти в любой момент
        x0, y0, w, h = cfg.CHAT_LIST_ZONE
        # границы проверяем по верху СТРОКИ, а не заголовка: у нижних строк
        # заголовок (сдвиг CHAT_HEADER_COORD[1]) может вылезать за зону
        row_top = position[1] - cfg.CHAT_HEADER_COORD[1]
        if not (x0 <= position[0] < x0 + w and y0 <= row_top < y0 + h):
            log_failure(
                logger, "ViberWindow.click_chat_at", "position_out_of_zone",
                "позиция %s (строка с верхом %d) вне зоны списка чатов "
                "(зона %d, %d, %dx%d) — клика не было",
                position, row_top, x0, y0, w, h,
            )
            dbg_read("click_chat_at() -> позиция вне зоны списка чатов, клика не было")
            return False
        # кликаем в центр заголовка строки
        x = position[0] + cfg.CHAT_HEADER_COORD[2] // 2
        y = position[1] + cfg.CHAT_HEADER_COORD[3] // 2
        dbg_read("click_chat_at() -> клик по чату в точке окна (%d, %d)", x, y)
        ScreenAnalyzer.click_in_place(*self._abs_pnt((x, y)))
        time.sleep(cfg.CHAT_OPEN_DELAY)
        return True

    # ------------------------------------------------------------------
    # Приватные помощники
    # ------------------------------------------------------------------

    @retry_forever
    def _scroll(self, point: Point, direction: int, amount: int) -> None:
        """Прокрутить колёсиком над точкой окна и дать списку перерисоваться."""
        self.ensure_no_call()  # звонок мог прийти в любой момент
        x, y = self._abs_pnt(point)
        ScreenAnalyzer.scroll_at(x, y, direction, amount)
        time.sleep(cfg.SCROLL_SETTLE_DELAY)


if __name__ == "__main__":
    pyautogui.FAILSAFE = False
    logger.setLevel(logging.DEBUG)
    TEST = 3

    if TEST == 0:   #тест координат скрина экрана
        viber = ViberWindow()
        viber.activate()
        time.sleep(cfg.SCROLL_SETTLE_DELAY)
        x,y,w,h = viber._absolute_zone((0, 0, 300, 300))
        ScreenAnalyzer.capture_region(x, y, w, h).save(f"test_{time.time()}.png")
        pass

    if TEST == 0.1:   #тест сканирования текста в зоне меню чата
        viber = ViberWindow()
        viber.activate()
        time.sleep(5)   #за это время нужно открыть меню нижнего сообщения собеседника на первой букве
        x,y,w,h = viber._absolute_zone((374,310,178,261))
        text = ScreenAnalyzer.get_text_in_region(x, y, w, h)
        print(f"Текст в зоне: \n{text}") 

    if TEST == 0.2:
        time.sleep(1)  
        viber = ViberWindow()
        x,y = ScreenAnalyzer.get_mouse_pos()
        r = viber._find_button_copy(x,y,False)
        print(r)

    if TEST == 1:   #тест сканирования списка чатов и получения их имён
        logger.info("Тестирование ViberWindow...")
        viber = ViberWindow()
        viber.activate()
        print(f"Окно '{viber.title}': {viber._window_rect()}")
        print(f"Есть новые сообщения: {viber.has_new_messages()}")
        print(f"Чаты на экране : {viber.get_chat_list()}")
        #print(f"Сообщения: {viber.get_messages()}")
        quit()

        #тестовый цикл сканирования чатов и получения их имён
        while True:
            try:
                viber.activate()
                chat_list = viber.get_chat_list()
                print(f"Чаты на экране: {chat_list}")
                time.sleep(5)
                #прокуртить список чатов вниз
                viber.scroll_chats(ViberWindow.SCROLL_DOWN, 50)
                #сделать скрин списка чатов и сохранить в файл
                x, y, width, height = viber._absolute_zone(cfg.CHAT_LIST_ZONE)
                ScreenAnalyzer.capture_region(x, y, width, height).save(f"chat_list_{time.time()}.png")
            except: 
                pass

    if TEST == 2:   #тест чтения названия открытого чата
        viber = ViberWindow()
        viber.activate()
        cchat_name = viber.get_opened_chat_name()   
        print(f"Имя открытого чата: {cchat_name}")
        viber.scroll_messages_to_bottom()

    if TEST == 3:   #тест чтения сообщений открытого чата
        viber = ViberWindow()
        viber.activate()
        messages = viber.get_messages(since=None, num_mess=10)
        for msg in messages:
            print(f"{msg.time} {'(мое)' if msg.is_mine else '(чужое)'}: {msg.text}")

    if TEST == 3.1:
        viber = ViberWindow()
        viber.activate()
        k = viber._scan_message_segments()
        for s in k[0]:
            print(f"{s.top} - {s.bottom}, X: {s.scan_x}")
        #print(k)
        
    if TEST == 4:   #тест поиска нужного чата и отправка текста
        viber = ViberWindow()
        viber.activate()
        viber.find_and_open_chat("Роберт Петрович Гердт")
        viber.send_message("test")

    if TEST == 5:   #тест обнаружения входящего звонка (позвонить и смотреть на вывод)
        viber = ViberWindow()
        # проверяем экран напрямую: activate() сам отклоняет звонок, а здесь
        # нужно как раз увидеть, что диалог звонка распознан
        print("Жду звонок... (Ctrl+C — выход). Окно Viber — на переднем плане.")
        while True:
            call = viber.has_incoming_call()
            ended = viber.has_call_ended_screen()
            rect = viber._window_rect()
            print(f"Звонок: {call} | экран «Вызов завершён»: {ended} | "
                  f"размер окна: {rect[2]}x{rect[3]}")
            if not call and not ended:
                viber.restore_window_size()  # звонок мог изменить размер окна
            time.sleep(1)
    if TEST == 6:
        viber = ViberWindow()
        print(viber._resolve_saved_file("изображение_viber_2026-12-15_23-08-31-226",[]))


