"""Офлайн-проверка обработки входящего звонка на реальных скриншотах.

Внешние библиотеки (mss, pyautogui, pyperclip, pytesseract) подменяются
заглушками: вместо экрана подаётся картинка-скриншот, вместо окна — фейковое
окно с нужным размером. Клик по кнопке звонка по сценарию меняет «экран»
(как это делает настоящий Viber) — так проверяется полный поток
«отклонил → закрыл экран завершения → вернул размер окна».

Соответствие координат (см. viber_config): screen = win + (CORRECTION_X,
CORRECTION_Y) + (left, top) окна; на скриншоте win = img - (16, 31),
т.е. img = screen - (left - 7, top).

Запуск (из папки проекта): python check_call_flow.py
Выходной код 0 — все проверки прошли, 1 — есть расхождения.
"""
import glob
import sys
import types

from PIL import Image, ImageDraw

# ---------------------------------------------------------------------------
# Загрузка картинки и фейкового окна (общее состояние для заглушек)
# ---------------------------------------------------------------------------
STATE = {"img": None, "win": None, "clicks": [], "keys": [], "script": [],
         "full": False}


class FakeWindow:
    """Объект окна в духе pygetwindow (то, что отдаёт find_window)."""

    def __init__(self, left: int, top: int, width: int, height: int) -> None:
        self.left, self.top = left, top
        self.width, self.height = width, height
        self.isMinimized = False
        self.isMaximized = False
        self.resized = None  # что передали в resizeTo

    def restore(self) -> None:
        self.isMinimized = False
        self.isMaximized = False

    def activate(self) -> None:
        pass

    def resizeTo(self, width: int, height: int) -> None:
        self.width, self.height = width, height
        self.resized = (width, height)


class _Shot:
    def __init__(self, size, rgb):
        self.size, self.rgb = size, rgb


def _grab(region: dict) -> _Shot:
    """Срез скриншота под запрошенную область экрана (вне снимка — белое).

    Для полноэкранных скриншотов (STATE["full"]) координаты экрана совпадают
    с координатами картинки; для скриншотов окна действует соответствие
    screen -> img: x0 = region.left - win.left + 7, y0 = region.top - win.top.
    """
    img, win = STATE["img"], STATE["win"]
    if STATE["full"]:
        x0, y0 = region["left"], region["top"]
    else:
        x0 = region["left"] - win.left + 7     # screen -> img
        y0 = region["top"] - win.top
    w, h = region["width"], region["height"]
    out = Image.new("RGB", (w, h), (255, 255, 255))
    sx0, sy0 = max(0, x0), max(0, y0)
    sx1, sy1 = min(img.width, x0 + w), min(img.height, y0 + h)
    if sx1 > sx0 and sy1 > sy0:
        out.paste(img.crop((sx0, sy0, sx1, sy1)), (sx0 - x0, sy0 - y0))
    return _Shot((w, h), out.tobytes())


class _MSS:
    monitors = [{"left": 0, "top": 0, "width": 10000, "height": 10000}]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def grab(self, region):
        return _grab(region)


# ---------------------------------------------------------------------------
# Загушки внешних библиотек (до импорта модулей бота)
# ---------------------------------------------------------------------------
mss_mod = types.ModuleType("mss")
mss_mod.mss = _MSS
sys.modules["mss"] = mss_mod


def _click(x=None, y=None, button="left", clicks=1, interval=0.0):
    STATE["clicks"].append((x, y, button))
    # сценарий: клик в известную точку меняет экран (Viber закрыл диалог)
    for i, (point, action) in enumerate(STATE["script"]):
        if point == (x, y):
            del STATE["script"][i]
            action()
            break


pa = types.ModuleType("pyautogui")
pa.FAILSAFE = True
pa.click = _click
pa.moveTo = lambda x=None, y=None, duration=0.0: None
pa.press = lambda key: STATE["keys"].append(key)
pa.hotkey = lambda *keys: STATE["keys"].append("+".join(keys))
pa.typewrite = lambda text, interval=0.0: STATE["keys"].append(f"type:{text}")
pa.scroll = lambda amount: STATE["keys"].append(f"scroll:{amount}")
pa.getWindowsWithTitle = lambda title: [STATE["win"]] if STATE["win"] else []
pa.size = lambda: (1920, 1080)   # размер экрана для зоны поиска звонка
sys.modules["pyautogui"] = pa

pc = types.ModuleType("pyperclip")
pc.copy = lambda text: None
pc.paste = lambda: ""
sys.modules["pyperclip"] = pc

pt = types.ModuleType("pytesseract")
pt.image_to_string = lambda image, lang=None: ""
pt.pytesseract = types.SimpleNamespace(tesseract_cmd="")
sys.modules["pytesseract"] = pt

# ---------------------------------------------------------------------------
# Импорт бота + ускорение пауз для теста
# ---------------------------------------------------------------------------
import viber_config as cfg  # noqa: E402

cfg.CALL_ENDED_WAIT = 0.2          # ждать экран «Вызов завершён» максимум 0.2 с
cfg.CALL_ENDED_POLL_INTERVAL = 0.05
cfg.CALL_DECLINE_DELAY = 0.01
cfg.CALL_CLICK_DELAY = 0.01
cfg.WINDOW_ACTIVATE_DELAY = 0
cfg.CLICK_SETTLE_DELAY = 0
cfg.SCROLL_SETTLE_DELAY = 0

from ocr_screen import ScreenAnalyzer  # noqa: E402
from viber_window import ViberWindow  # noqa: E402

FAILURES = []


def check(label, actual, expected):
    ok = actual == expected
    if not ok:
        FAILURES.append(f"{label}: ожидалось {expected!r}, получено {actual!r}")
    print(f"  [{'OK ' if ok else 'FAIL'}] {label}: {actual!r}")


def set_screen(name: str, width: int, height: int):
    """Сменить «экран»: другой скриншот и другой размер окна (Viber изменился)."""
    STATE["img"] = Image.open(name).convert("RGB")
    STATE["win"].width = width
    STATE["win"].height = height
    STATE["win"].resized = None


def load(name: str, width: int, height: int, left: int = 100, top: int = 50,
         full: bool = False):
    """Начальное состояние: скриншот + окно, сброс записей и сценария.

    full=True — скриншот всего экрана: координаты экрана совпадают с
    координатами картинки, а left/top/width/height — положение и размер
    окна Viber на этом снимке.
    """
    STATE["img"] = Image.open(name).convert("RGB")
    STATE["win"] = FakeWindow(left, top, width, height)
    STATE["full"] = full
    STATE["clicks"].clear()
    STATE["keys"].clear()
    STATE["script"].clear()


def script_click(point, action):
    """По клику в point выполнить action (имитация смены экрана в Viber)."""
    STATE["script"].append((point, action))


def win_to_screen(point):
    """Координаты окна -> экран (то, что должно уйти в клик)."""
    win = STATE["win"]
    return (win.left + cfg.CORRECTION_X + point[0],
            win.top + cfg.CORRECTION_Y + point[1])


viber = ViberWindow()

# ---------------------------------------------------------------------------
# 1. Полный сценарий: звонок -> «Отклонить» -> «Вызов завершён» -> крестик
#    -> возврат размера окна
# ---------------------------------------------------------------------------
print("1. полный сценарий: входящий звонок -> отклонил -> закрыл -> вернул размер")
load("вайбер вхоядщий звонок.png", 787, 612)
check("has_incoming_call", viber.has_incoming_call(), True)
check("has_call_ended_screen", viber.has_call_ended_screen(), False)

decline_pt = win_to_screen((264, 421))          # центр красной кнопки (окно 787)
ended_pt = win_to_screen((1079 - cfg.CORRECTION_X - 26, 67))  # центр крестика
script_click(decline_pt, lambda: set_screen(
    "вайбер после входящего звонка.png", 1079, 612))
script_click(ended_pt, lambda: set_screen("вайбер, после звонка.png", 1079, 612))

handled = viber.handle_incoming_call()
check("handle_incoming_call -> handled", handled, True)
check("клики: 1x «Отклонить» + 1x крестик", STATE["clicks"],
      [decline_pt + ("left",), ended_pt + ("left",)])
check("крестик на скриншоте (1060, 98)",
      (ended_pt[0] - 100 + 7, ended_pt[1] - 50), (1060, 98))
check("resizeTo(787, 612) — вернули стандартный размер",
      STATE["win"].resized, (787, 612))

# ---------------------------------------------------------------------------
# 2. Только экран «Вызов завершён» (окно уже расширено до 1079x612)
# ---------------------------------------------------------------------------
print("2. только экран «Вызов завершён» (1079x612)")
load("вайбер после входящего звонка.png", 1079, 612)
check("has_incoming_call", viber.has_incoming_call(), False)
check("has_call_ended_screen", viber.has_call_ended_screen(), True)
ended_pt = win_to_screen((1079 - cfg.CORRECTION_X - 26, 67))
script_click(ended_pt, lambda: set_screen("вайбер, после звонка.png", 1079, 612))
handled = viber.handle_incoming_call()
check("handle_incoming_call -> handled", handled, True)
check("клики (1x крестик)", STATE["clicks"], [ended_pt + ("left",)])
check("resizeTo(787, 612)", STATE["win"].resized, (787, 612))

# ---------------------------------------------------------------------------
# 3. Прочие скриншоты: обычные — без звонка, экран после звонка — с крестиком
# ---------------------------------------------------------------------------
print("3. прочие скриншоты (ложные срабатывания)")
call_imgs = {"вайбер вхоядщий звонок.png", "вайбер после входящего звонка.png"}
expected_states = {
    "вайбер, звонок.png": (False, True),  # экран «Вызов завершён» после звонка
    # карточка звонка — отдельный попап по центру экрана (полноэкранный снимок)
    "вайбер звонок на весь экран.png": (True, False),
}
for path in sorted(glob.glob("*.png")):
    name = path.replace("\\", "/").split("/")[-1]
    if name.startswith("_tmp") or name in call_imgs:
        continue
    im = Image.open(path)
    # размер окна, выведенный из смещения картинки (см. шапку файла)
    load(name, im.width - 26, im.height - 27)
    want = expected_states.get(name, (False, False))
    check(name, (viber.has_incoming_call(), viber.has_call_ended_screen()), want)

# ---------------------------------------------------------------------------
# 4. Клик «в пустоту» во время звонка: проверка внутри click_in_place
# ---------------------------------------------------------------------------
print("4. проверка звонка внутри ScreenAnalyzer.click_in_place")
load("вайбер вхоядщий звонок.png", 787, 612)
decline_pt = win_to_screen((264, 421))
script_click(decline_pt, lambda: set_screen("вайбер, после звонка.png", 787, 612))
ScreenAnalyzer.click_in_place(500, 500)   # обычный клик во время звонка
check("сначала «Отклонить», потом исходный клик", STATE["clicks"],
      [decline_pt + ("left",), (500, 500, "left")])
check("рекурсии не было (ровно два клика)", len(STATE["clicks"]), 2)

# ---------------------------------------------------------------------------
# 5. Обычный экран: клик уходит сразу, без обработки звонка
# ---------------------------------------------------------------------------
print("5. обычный экран — клик без обработки звонка")
name = "окно вайбер с рекламой.png"
im = Image.open(name)
load(name, im.width - 26, im.height - 27)
ScreenAnalyzer.click_in_place(300, 300)
check("ровно один клик", STATE["clicks"], [(300, 300, "left")])

# ---------------------------------------------------------------------------
# 6. Карточка звонка — отдельный попап ПО ЦЕНТРУ ЭКРАНА (полноэкранный
#    скриншот 1920x1080): окно Viber её не видит, искать надо по центру экрана
# ---------------------------------------------------------------------------
print("6. карточка звонка по центру экрана (полноэкранный скриншот)")
# реальное окно Viber на снимке: x 31..813, y 295..900 -> 782x605
load("вайбер звонок на весь экран.png", 782, 605, left=31, top=295, full=True)
check("has_incoming_call (карточка в центре экрана)", viber.has_incoming_call(), True)
check("has_call_ended_screen", viber.has_call_ended_screen(), False)
check("окно Viber карточку не видит (зона окна пуста)",
      viber._decline_button_in_zone(*viber._absolute_zone(viber._call_zone())),
      None)

popup_pt = (930, 667)   # центр красной кнопки «Отклонить» на скриншоте


def close_popup():
    """Имитация: клик закрыл карточку звонка (область попапа исчезла)."""
    ImageDraw.Draw(STATE["img"]).rectangle((830, 350, 1090, 730),
                                           fill=(255, 255, 255))


script_click(popup_pt, close_popup)
ScreenAnalyzer.click_in_place(500, 500)   # обычный клик во время звонка
check("сначала «Отклонить» по центру экрана, потом исходный клик",
      STATE["clicks"], [popup_pt + ("left",), (500, 500, "left")])
check("рекурсии не было (ровно два клика)", len(STATE["clicks"]), 2)
check("resizeTo(787, 612) — вернули стандартный размер окна",
      STATE["win"].resized, (787, 612))

print()
if FAILURES:
    print("ПРОВАЛОВ:", len(FAILURES))
    for f in FAILURES:
        print(" -", f)
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОШЛИ")
