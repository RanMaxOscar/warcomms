# -*- coding: utf-8 -*-
"""從遊戲畫面算出「自己」的剩餘血量百分比。

只擷取畫面左下角自己船隻的血量圖示那一小塊。船隻側影從船尾（左）往船頭（右）填色，
填色的長度占整艘船的比例就是剩餘血量；
不讀遊戲記憶體、不看敵方資訊，也不對遊戲做任何操作。影像只在本機處理。
"""
import re
import sys
import threading
import time

GREEN, YELLOW, RED = 'green', 'yellow', 'red'
DEFAULT_THRESHOLDS = (75, 50, 25)

# 遊戲介面 100% 時的位置，以遊戲視窗「左下角」為原點（左, 上, 右, 下），上下為離底部的距離
SILHOUETTE = (30, 290, 222, 249)   # 船隻側影
HULL = (30, 267, 222, 250)         # 側影的船身部分，用來找船尾
KEEL = (30, 259, 222, 250)         # 船身最下緣，著火等圖示不會蓋到，用來找填色的盡頭
CENTER = 124.5                     # 每艘船的側影都以這裡為中心左右對稱擺放
NAME = (48, 243, 200, 229)          # 側影下方的船名（白字）；被擊沉後觀戰隊友時會換成隊友的船
DIGITS = (110, 243, 460, 229)      # 側影下方的目前血量數字


def color_class(r, g, b):
    """介面用的鮮豔綠／黃（橘）／紅，其他（海面、天空、灰白字）回傳 None。"""
    hi, lo = max(r, g, b), min(r, g, b)
    span = hi - lo
    if hi < 150 or span * 2 < hi:
        return None
    if hi == r:
        hue = 60.0 * (g - b) / span
    elif hi == g:
        hue = 120 + 60.0 * (b - r) / span
    else:
        hue = 240 + 60.0 * (r - g) / span
    if hue < 0:
        hue += 360
    if hue <= 22 or hue >= 345:
        return RED
    if 25 <= hue <= 70:
        return YELLOW
    if 90 <= hue <= 185:
        return GREEN
    return None


class Frame:
    """一塊擷取下來的畫面（BGRA）。"""

    def __init__(self, width, height, data):
        self.width, self.height, self.data = width, height, data

    def dominant(self, box, step=1, share=0.5):
        """box 內數量最多的介面顏色，回傳 (顏色, [(x, y), ...])；沒有則 (None, [])。

        介面的顏色幾乎是單一色，火光、夕陽等背景則很雜，所以只留下和中位色相近的像素，
        而且要占同類顏色的 share 以上才採用。"""
        left, top, right, bottom = box
        found = {GREEN: [], YELLOW: [], RED: []}
        data, width = self.data, self.width
        for y in range(max(top, 0), min(bottom, self.height), step):
            row = y * width
            for x in range(max(left, 0), min(right, width), step):
                i = (row + x) * 4
                b, g, r = data[i], data[i + 1], data[i + 2]
                kind = color_class(r, g, b)
                if kind:
                    found[kind].append((r, g, b, x, y))
        best = (None, [])
        for kind, pixels in found.items():
            if len(pixels) <= len(best[1]):
                continue
            mid = [sorted(p[c] for p in pixels)[len(pixels) // 2] for c in range(3)]
            near = [p[3:] for p in pixels if all(abs(p[c] - mid[c]) <= 24 for c in range(3))]
            if len(near) >= len(pixels) * share and len(near) > len(best[1]):
                best = (kind, near)
        return best


def is_blank(frame, scale):
    """側影的位置完全沒有填色，也沒有火光之類的雜色。"""
    left, top, right, bottom = _box(SILHOUETTE, scale)
    data, count = frame.data, 0
    for y in range(max(top, 0), min(bottom, frame.height)):
        for x in range(max(left, 0), min(right, frame.width)):
            i = (y * frame.width + x) * 4
            count += color_class(data[i + 2], data[i + 1], data[i]) is not None
    return count < 12 * scale * scale


def region(scale):
    """縮放為 scale 時要擷取的範圍（離左下角的距離），涵蓋側影與數字。"""
    return tuple(int(round(v * scale)) for v in (SILHOUETTE[0], SILHOUETTE[1], DIGITS[2], DIGITS[3]))


def _box(area, scale):
    """把 SILHOUETTE／DIGITS 換算成擷取範圍內的座標。"""
    ox, oy, _, _ = region(scale)
    left, top, right, bottom = [int(round(v * scale)) for v in area]
    return left - ox, oy - top, right - ox, oy - bottom


def _columns(pixels, box, least):
    """box 內，至少有 least 個像素的直排。"""
    _, top, _, bottom = box
    counts = {}
    for x, y in pixels:
        if top <= y < bottom:
            counts[x] = counts.get(x, 0) + 1
    return sorted(x for x, n in counts.items() if n >= least)


class Reading:
    """一次判讀：percent 剩餘血量、stern 船尾位置、confirmed 是否確定是戰鬥中的血條。"""

    def __init__(self, percent, stern, confirmed):
        self.percent, self.stern, self.confirmed = percent, stern, confirmed


def read_hp(frame, scale):
    """算出剩餘血量；看不到血條時回傳 None。

    側影和下方數字是同一種顏色、長度也合理才算 confirmed，避免把港口或讀取畫面誤認成血條。"""
    step = max(1, int(scale))
    unit = scale * scale / (step * step)
    kind, pixels = frame.dominant(_box(SILHOUETTE, scale), step)
    if len(pixels) < 12 * unit:
        return None
    rows = scale / step      # 介面 100% 時的 1 個像素，在這裡是幾個取樣點
    hull = _columns(pixels, _box(HULL, scale), max(2 * rows, 1))
    if not hull:
        return None
    stern = hull[0]
    keel = _columns(pixels, _box(KEEL, scale), max(3 * rows, 1)) or hull
    filled = keel[-1] + step - stern
    length = 2 * (CENTER - SILHOUETTE[0]) * scale - 2 * stern
    if filled > 0.85 * length:   # 船頭是斜的，接近滿血時下緣比甲板短
        filled = hull[-1] + step - stern
    if length < 100 * scale or filled <= 0:
        return None
    percent = min(100, max(1, int(round(100.0 * filled / length))))
    solid = sum(1 for x in hull if x <= keel[-1]) * step >= 0.8 * filled
    confirmed = False
    if solid and len(pixels) >= 100 * unit:
        digit_kind, digits = frame.dominant(_box(DIGITS, scale), step, share=0.33)  # 筆畫細，邊緣混色多
        confirmed = digit_kind == kind and len(digits) >= 60 * unit
    return Reading(percent, stern, confirmed)


def read_name(frame, scale):
    """船名白字的像素位置。"""
    left, top, right, bottom = _box(NAME, scale)
    data, found = frame.data, set()
    for y in range(max(top, 0), min(bottom, frame.height)):
        for x in range(max(left, 0), min(right, frame.width)):
            i = (y * frame.width + x) * 4
            b, g, r = data[i], data[i + 1], data[i + 2]
            if min(r, g, b) >= 200 and max(r, g, b) - min(r, g, b) <= 30:
                found.add((x, y))
    return found


class ShipName:
    """記住自己的船名長什麼樣子（不辨識文字），用來分辨畫面上是不是別人的船。

    白浪、雲也是白的，所以連看幾次，只留下每次都亮著的像素。"""
    SAMPLES = 20

    def __init__(self, pixels, scale):
        self.pixels, self.scale, self.seen = pixels, scale, 1

    def learn(self, pixels):
        if self.seen < self.SAMPLES:
            self.pixels, self.seen = self.pixels & pixels, self.seen + 1

    def matches(self, pixels, scale):
        """True 同一艘、False 不同、None 看不出來。"""
        if len(self.pixels) < 40 * self.scale * self.scale:
            return None
        if abs(scale - self.scale) > 0.02:
            return False
        return len(self.pixels & pixels) >= 0.75 * len(self.pixels)

    def sight(self, frame):
        """讀不到血量時，畫面是什麼情況：
        'empty' 自己的船名還在、血條全空（已被擊沉）；'absent' 船名也不見了；'noisy' 只是被火光等干擾。"""
        pixels = read_name(frame, self.scale)
        if not self.matches(pixels, self.scale):
            return 'absent'
        # 整片都是白色時，船名對得上不代表真的看到船名
        if len(pixels) <= 3 * len(self.pixels) and is_blank(frame, self.scale):
            return 'empty'
        return 'noisy'


class HpTracker:
    """把每次讀到的百分比變成「該不該回報」。

    血量掉進「門檻 ± BAND」就回報門檻值，例如 70%～80% 都回報 75%；
    一次重傷直接跳過某個範圍時，改報當下的實際百分比，免得完全沒有通知。
    每個範圍只回報一次，要補血離開範圍一截之後再掉下來才會重新回報。

    被擊沉後，遊戲會在同一個位置顯示觀戰中隊友的血條，而隊友可能和自己開同一艘船。
    有下列任一情況就當成自己已被擊沉，停止回報直到下一場開始：
      - 換成別艘船
      - 自己的血條全空
      - 血量突然變多
      - 血條消失過，再出現時少了一大截（活著的人不會剛好在看不到時掉這麼多）
    同一艘船、血量又剛好接近時無法只靠畫面分辨，這時 unsure 為 True，由呼叫端再和
    隊友的回報核對。"""
    BAND = 5
    STABLE = 0.6    # 掉進範圍後維持這麼久才算數，濾掉瞬間誤讀
    ADOPT = 1.2     # 剛找到血條時的確認時間
    GONE = 5.0
    COOLDOWN = 30.0
    JUMP = 8            # 一瞬間增加超過這麼多，不可能是補血
    HEAL = 0.6          # 看不到的期間，每秒最多補血多少
    NEXT_SAME = 30.0    # 血條消失這麼久後又出現滿血，才當成下一場（同一艘船）
    NEXT_OTHER = 45.0   # 換了船時要更久，免得把滿血的隊友當成自己
    FULL = 95
    SURE = 90.0         # 隔這麼久才出現的滿血，一定是下一場
    BLIND = 0.5         # 血條消失超過這麼久，就要懷疑是不是換人了
    REARM = 5       # 補血到「門檻 + BAND + REARM」以上才重新啟用

    def __init__(self, thresholds=DEFAULT_THRESHOLDS):
        self.thresholds = sorted(thresholds, reverse=True)
        self.reset()

    def reset(self):
        self.percent = None       # None 表示沒有在追蹤自己的血量
        self.battle = 0           # 第幾場，換場時加一
        self.dead = False         # 已被擊沉（正在觀戰）
        self.unsure = False       # 可能是開同一艘船的隊友
        self._empty_since = None
        self._blind_since = None  # 血條（連同船名）從何時起消失
        self._blind = 0           # 消失了多久
        self._last = None         # 看不到血條前的血量
        self._recent = []         # 最近 2 秒的 (時間, 血量)
        self._seen_since = self._below_since = self._other_since = None
        self._last_seen = None
        self._bar_seen = None     # 最後一次看到血條的時間，不論是誰的
        self._gap = (0, 0)        # 最近一次長時間沒有血條：(多久, 何時結束)
        self._fired = {}          # 已回報的門檻 → 時間

    def pause(self, now):
        """遊戲不在前景時看不到血條，保留目前狀態。"""
        self._last_seen = now
        self._seen_since = self._below_since = self._other_since = None

    def watching(self, now):
        """正在觀戰隊友。"""
        return self.dead and self._bar_seen is not None and now - self._bar_seen < self.GONE

    def _stop(self, dead):
        self._last, self.percent, self.dead = self.percent, None, dead
        self._seen_since = self._below_since = self._other_since = None

    def _find(self, now, percent, own):
        """沒有在追蹤時看到血條：回傳是否為自己的。"""
        if self._seen_since is None:
            self._seen_since = now
        if now - self._seen_since < self.ADOPT:
            return False
        gap, ended = self._gap
        fresh = percent >= self.FULL and now - ended < 10 and gap >= (self.NEXT_SAME if own else self.NEXT_OTHER)
        if self.battle == 0 or fresh:
            self.unsure = self.battle > 0 and gap < self.SURE
            self.battle += 1
            # 已經到達的門檻不補報，避免中途開啟程式時誤報
            self._fired = {t: now for t in self._reached(percent)}
        elif self.dead:
            return False
        elif not own or not self._last - 15 <= percent <= self._last + self.JUMP:
            self.dead = True
            return False
        else:   # 自己的血條被擋住一陣子後又出現，接著追蹤
            self.unsure = True
        self.dead, self._gap, self._recent = False, (0, 0), []
        return True

    def _nothing(self, now, sight):
        """讀不到血量：依畫面情況判斷是不是被擊沉。"""
        if sight == 'noisy':
            self._empty_since = None
            return
        if self._blind_since is None:
            self._blind_since = now
        self._blind = now - self._blind_since
        if sight != 'empty':
            self._empty_since = None
            return
        self._bar_seen = now       # 還在同一場
        if self._empty_since is None:
            self._empty_since = now
        if now - self._empty_since >= self.BLIND and not self.dead:
            self.sunk()

    def sunk(self):
        """確定自己已被擊沉。"""
        if self.percent is not None:
            self._stop(dead=True)
        self.dead = self.battle > 0

    def update(self, now, percent, confirmed, own=True, sight='noisy'):
        """own：畫面上是不是自己的船；sight：讀不到血量時的情況。回傳需要回報的百分比，或 None。"""
        if percent is None:
            self._nothing(now, sight)
            self._seen_since = self._below_since = self._other_since = None
            if self.percent is not None and now - self._last_seen >= self.GONE:
                self._stop(dead=False)      # 戰鬥結束、被擊沉或暫時被擋住
            return None
        self._empty_since = None
        if confirmed:
            if self._bar_seen is not None and now - self._bar_seen >= self.NEXT_SAME:
                self._gap = (now - self._bar_seen, now)
            self._bar_seen = now
        if self.percent is None:
            if not confirmed:
                self._seen_since = None
                return None
            if not self._find(now, percent, own):
                return None
        elif not own or percent > self._most(now) or percent < self._least(now):
            self._below_since = None
            if self._other_since is None:
                self._other_since = now
            if now - self._other_since >= self.ADOPT:
                self._stop(dead=True)
            return None
        if self._recent:
            lately, last = self._recent[-1]
            if self._blind >= self.BLIND or (now - lately >= 3 and percent < last - 5):
                self.unsure = True
        self._other_since = self._blind_since = None
        self._blind = 0
        self.percent, self._last_seen = percent, now
        self._recent = [p for p in self._recent if now - p[0] <= 2] + [(now, percent)]
        for t in [t for t in self._fired if percent >= t + self.BAND + self.REARM]:
            if now - self._fired[t] >= self.COOLDOWN:
                del self._fired[t]
        reached = self._reached(percent)
        if all(t in self._fired for t in reached):
            self._below_since = None
            return None
        if self._below_since is None:
            self._below_since = now
        if now - self._below_since < self.STABLE:
            return None
        self._below_since = None
        for t in reached:
            self._fired[t] = now
        return reached[-1] if percent >= reached[-1] - self.BAND else percent

    def _most(self, now):
        """自己的血量現在最多可能是多少；用最近 2 秒的最大值，不受瞬間誤讀影響。"""
        gap = now - self._recent[-1][0]
        return max(p[1] for p in self._recent) + self.JUMP + min(self.HEAL * gap, 32)

    def _least(self, now):
        """自己的血量最少可能是多少；只有血條消失過才限制，平常一次掉再多都算數。"""
        if self._blind < self.BLIND:
            return 0
        return min(p[1] for p in self._recent) - min(5 + now - self._recent[-1][0], 15)

    def _reached(self, percent):
        """已經掉進或掉過的門檻，由高到低。"""
        return [t for t in self.thresholds if percent <= t + self.BAND]


class ScreenGrabber:
    """用 Windows GDI 擷取螢幕上的一小塊。必須在使用它的執行緒裡建立。"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as wt
        self.ct, self.wt = ctypes, wt
        self.u32, self.g32 = ctypes.WinDLL('user32'), ctypes.WinDLL('gdi32')
        try:  # 用實際像素計算，避免 Windows 顯示比例（125%、150%）造成位移
            self.u32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            self.u32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            self.u32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except AttributeError:
            pass
        u, g = self.u32, self.g32
        u.GetDC.argtypes, u.GetDC.restype = [wt.HWND], wt.HDC
        u.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        u.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
        g.CreateCompatibleDC.argtypes, g.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
        g.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
        g.CreateCompatibleBitmap.restype = wt.HBITMAP
        g.SelectObject.argtypes, g.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
        g.BitBlt.argtypes = [wt.HDC] + [ctypes.c_int] * 4 + [wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
        g.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
        g.DeleteObject.argtypes, g.DeleteDC.argtypes = [wt.HGDIOBJ], [wt.HDC]

    def client_rect(self, hwnd):
        """視窗內容區在螢幕上的 (x, y, 寬, 高)。"""
        rect, point = self.wt.RECT(), self.wt.POINT(0, 0)
        if not self.u32.GetClientRect(hwnd, self.ct.byref(rect)):
            return None
        self.u32.ClientToScreen(hwnd, self.ct.byref(point))
        if rect.right < 640 or rect.bottom < 480:
            return None
        return point.x, point.y, rect.right, rect.bottom

    def grab(self, x, y, width, height):
        screen = self.u32.GetDC(None)
        memory = self.g32.CreateCompatibleDC(screen)
        bitmap = self.g32.CreateCompatibleBitmap(screen, width, height)
        try:
            old = self.g32.SelectObject(memory, bitmap)
            ok = self.g32.BitBlt(memory, 0, 0, width, height, screen, x, y, 0x00CC0020)  # SRCCOPY
            self.g32.SelectObject(memory, old)
            if not ok:
                return None
            # BITMAPINFOHEADER：32 位元、由上到下
            header = (self.ct.c_uint32 * 10)(40, width, (-height) & 0xFFFFFFFF, 1 | (32 << 16))
            data = (self.ct.c_ubyte * (width * height * 4))()
            if self.g32.GetDIBits(memory, bitmap, 0, height, data, header, 0) != height:
                return None
            return Frame(width, height, bytes(data))
        finally:
            self.g32.DeleteObject(bitmap)
            self.g32.DeleteDC(memory)
            self.u32.ReleaseDC(None, screen)


class HpWatcher:
    """背景執行緒：定時看一次血條，到達門檻時呼叫 on_report(百分比, 是否存疑)。

    存疑表示畫面上可能是開同一艘船的隊友；呼叫端確認是隊友後要呼叫 sunk()。"""
    SCAN_INTERVAL = 1.0     # 還沒找到血條
    TRACK_INTERVAL = 0.3    # 戰鬥中

    def __init__(self, get_window, on_report, thresholds=DEFAULT_THRESHOLDS, scale='auto',
                 grabber_factory=ScreenGrabber):
        """get_window()：遊戲在前景時回傳視窗代碼，否則 None。"""
        self.get_window, self.on_report = get_window, on_report
        self.grabber_factory = grabber_factory
        try:
            self.fixed_scale = float(scale)
        except ValueError:
            self.fixed_scale = None
        self.scale = None
        self.stern = None     # 這場的船尾位置，用來排除背景雜訊
        self.name = None      # 這場的船名
        self.tracker = HpTracker(thresholds)
        self.failed = False
        self._sunk = False

    @property
    def percent(self):
        """目前剩餘血量；不在戰鬥中為 None。"""
        return self.tracker.percent

    @property
    def watching(self):
        """被擊沉後正在觀戰隊友。"""
        return self.tracker.watching(time.monotonic())

    def sunk(self):
        """從別的線索（隊友同時送出一樣的回報）得知自己其實在觀戰。可從其他執行緒呼叫。"""
        self._sunk = True

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        try:
            grabber = self.grabber_factory()
        except Exception:
            self.failed = True
            return
        while True:
            try:
                self.step(grabber, time.monotonic())
            except Exception:  # 擷取失敗不影響其他功能，下次再試
                pass
            time.sleep(self.TRACK_INTERVAL if self.percent is not None else self.SCAN_INTERVAL)

    def scales(self, height):
        if self.fixed_scale:
            return [self.fixed_scale]
        out = []
        for s in (1.0, height / 1080.0, 1.25, 1.5, 1.75, 2.0):
            if 0.5 <= s <= 3 and all(abs(s - o) > 0.02 for o in out):
                out.append(s)
        return out

    def _capture(self, grabber, rect, scale):
        x, y, width, height = rect
        left, top, right, bottom = region(scale)
        if right > width or top > height:
            return None
        return grabber.grab(x + left, y + height - top, right - left, top - bottom)

    def step(self, grabber, now):
        if self._sunk:
            self._sunk = False
            self.tracker.sunk()
        window = self.get_window()
        rect = grabber.client_rect(window) if window else None
        if not rect:
            self.tracker.pause(now)
            return
        searching = self.percent is None
        percent = pixels = None
        confirmed, own = False, True
        # 還不在戰鬥中：逐一嘗試介面縮放，找到血條與數字都符合的那個
        for scale in (self.scales(rect[3]) if searching else [self.scale]):
            frame = self._capture(grabber, rect, scale)
            reading = read_hp(frame, scale) if frame else None
            if reading is None or (searching and not reading.confirmed):
                continue
            pixels = read_name(frame, scale)
            same = self.name.matches(pixels, scale) if self.name else None
            moved = self.stern is not None and abs(reading.stern - self.stern) > 4 * scale
            if not searching and moved and (same or not reading.confirmed):
                continue     # 船名沒變，只是背景雜訊讓船尾看起來移動了
            own = not moved if same is None else same
            percent, confirmed = reading.percent, reading.confirmed
            break
        sight = 'noisy'
        if percent is None and self.name:
            frame = self._capture(grabber, rect, self.scale)
            sight = self.name.sight(frame) if frame else 'noisy'
        battle = self.tracker.battle
        report = self.tracker.update(now, percent, confirmed, own, sight)
        if self.tracker.battle != battle:
            self.scale, self.stern, self.name = scale, reading.stern, ShipName(pixels, scale)
        elif self.percent is not None and percent is not None and own:
            self.name.learn(pixels)
        if report is not None:
            self.on_report(report, self.tracker.unsure)


def parse_thresholds(text):
    """'75, 50, 25' → [75, 50, 25]；看不懂的項目略過，全部無效時用預設值。"""
    found = {int(n) for n in re.findall(r'\d+', text)}
    return sorted((n for n in found if 1 <= n <= 99), reverse=True) or list(DEFAULT_THRESHOLDS)


SUPPORTED = sys.platform == 'win32'
