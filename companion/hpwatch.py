# -*- coding: utf-8 -*-
"""從遊戲畫面判斷「自己」的血量顏色（綠／黃／紅）。

只擷取畫面左下角自己船隻的血量圖示那一小塊，看它是什麼顏色；
不讀遊戲記憶體、不看敵方資訊，也不對遊戲做任何操作。影像只在本機處理。
"""
import os
import sys
import threading
import time

GREEN, YELLOW, RED = 'green', 'yellow', 'red'
SEVERITY = {GREEN: 0, YELLOW: 1, RED: 2}

# 遊戲介面 100% 時的位置，以遊戲視窗「左下角」為原點（左, 上, 右, 下），上下為離底部的距離
SILHOUETTE = (30, 290, 222, 249)   # 船隻側影，血量顏色就是側影的顏色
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

    def dominant(self, box, step=1):
        """box 內數量最多的介面顏色，回傳 (顏色, 像素數, 最左, 最右)；沒有則 (None, 0, 0, 0)。

        介面的顏色幾乎是單一色，火光、夕陽等背景則很雜，所以只計算和中位色相近的像素。"""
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
                    found[kind].append((r, g, b, x))
        best = (None, 0, 0, 0)
        for kind, pixels in found.items():
            if len(pixels) <= best[1]:
                continue
            mid = [sorted(p[c] for p in pixels)[len(pixels) // 2] for c in range(3)]
            near = [p[3] for p in pixels if all(abs(p[c] - mid[c]) <= 24 for c in range(3))]
            # 真正的血條幾乎整塊同色；分散就是背景，寧可這次不判斷
            if len(near) * 2 >= len(pixels) and len(near) > best[1]:
                best = (kind, len(near), min(near), max(near))
        return best


def region(scale):
    """縮放為 scale 時要擷取的範圍（離左下角的距離），涵蓋側影與數字。"""
    return tuple(int(round(v * scale)) for v in (SILHOUETTE[0], SILHOUETTE[1], DIGITS[2], DIGITS[3]))


def _box(area, scale):
    """把 SILHOUETTE／DIGITS 換算成擷取範圍內的座標。"""
    ox, oy, _, _ = region(scale)
    left, top, right, bottom = [int(round(v * scale)) for v in area]
    return left - ox, oy - top, right - ox, oy - bottom


def read_level(frame, scale):
    """回傳 (側影顏色或 None, 是否確定在戰鬥中)。

    側影與數字同時是綠色才算確定在戰鬥中，避免把港口或讀取畫面誤認成血量。"""
    step = max(1, int(scale))
    unit = scale * scale / (step * step)
    kind, count, left, right = frame.dominant(_box(SILHOUETTE, scale), step)
    if count < 40 * unit:
        # 血量極低時側影幾乎沒有顏色，改看數字
        kind, count, _, _ = frame.dominant(_box(DIGITS, scale), step)
        return (kind, False) if count >= 60 * unit else (None, False)
    confirmed = False
    if kind == GREEN and count >= 500 * unit and right - left >= 60 * scale:
        digit_kind, digits, _, _ = frame.dominant(_box(DIGITS, scale), step)
        confirmed = digit_kind == GREEN and digits >= 60 * unit
    return kind, confirmed


class HpTracker:
    """把每次讀到的顏色變成「該不該回報」。

    顏色要穩定一段時間才算數；只有變嚴重才回報，補血回綠不回報；
    在黃綠之間來回跳動時，同一種顏色短時間內不重複回報。"""
    STABLE = 1.2
    GONE = 5.0
    COOLDOWN = 30.0

    def __init__(self):
        self.reset()

    def reset(self):
        self.level = None         # None 表示不在戰鬥中
        self._candidate = None    # (顏色, 開始時間)
        self._last_seen = None
        self._reported = {}

    def pause(self, now):
        """遊戲不在前景時看不到血條，保留目前狀態。"""
        self._last_seen = now
        self._candidate = None

    def update(self, now, kind, confirmed):
        """回傳需要回報的顏色（YELLOW／RED）或 None。"""
        if kind is None:
            self._candidate = None
            if self.level and now - self._last_seen >= self.GONE:
                self.reset()      # 戰鬥結束或被擊沉
            return None
        self._last_seen = now
        if self.level is None and not confirmed:
            self._candidate = None
            return None
        if kind == self.level:
            self._candidate = None
            return None
        if self._candidate is None or self._candidate[0] != kind:
            self._candidate = (kind, now)
        if now - self._candidate[1] < self.STABLE:
            return None
        previous, self.level, self._candidate = self.level, kind, None
        if previous is None or SEVERITY[kind] < SEVERITY[previous]:
            return None
        if now - self._reported.get(kind, -self.COOLDOWN) < self.COOLDOWN:
            return None
        self._reported[kind] = now
        return kind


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
    """背景執行緒：定時看一次血條，變黃或變紅時呼叫 on_report(顏色)。"""
    SCAN_INTERVAL = 1.0     # 還沒找到血條
    TRACK_INTERVAL = 0.4    # 戰鬥中

    def __init__(self, get_window, on_report, scale='auto', snapshot_dir=None, grabber_factory=ScreenGrabber):
        """get_window()：遊戲在前景時回傳視窗代碼，否則 None。"""
        self.get_window, self.on_report = get_window, on_report
        self.snapshot_dir, self.grabber_factory = snapshot_dir, grabber_factory
        try:
            self.fixed_scale = float(scale)
        except ValueError:
            self.fixed_scale = None
        self.scale = None
        self.tracker = HpTracker()
        self.failed = False

    @property
    def level(self):
        return self.tracker.level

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
            time.sleep(self.TRACK_INTERVAL if self.level else self.SCAN_INTERVAL)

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
        window = self.get_window()
        rect = grabber.client_rect(window) if window else None
        if not rect:
            self.tracker.pause(now)
            return
        if self.level is None:
            # 還不在戰鬥中：逐一嘗試介面縮放，找到側影與數字都是綠色的那個
            candidates = [self.scale] if self.scale and self.tracker._candidate else self.scales(rect[3])
        else:
            candidates = [self.scale]
        for scale in candidates:
            frame = self._capture(grabber, rect, scale)
            if frame is None:
                continue
            kind, confirmed = read_level(frame, scale)
            if self.level is not None or confirmed:
                self.scale = scale
                break
        else:
            frame, kind, confirmed = None, None, False
        before = self.level
        report = self.tracker.update(now, kind, confirmed)
        if self.level and self.level != before:
            self._snapshot(frame)
        if report:
            self.on_report(report)

    def _snapshot(self, frame):
        """顏色改變時存下那一小塊畫面，方便事後核對判斷是否正確；只留最近 20 張。"""
        if not self.snapshot_dir or frame is None:
            return
        try:
            from PIL import Image
            os.makedirs(self.snapshot_dir, exist_ok=True)
            image = Image.frombytes('RGB', (frame.width, frame.height), frame.data, 'raw', 'BGRX')
            image.save(os.path.join(self.snapshot_dir, '%s_%s.png' % (time.strftime('%Y%m%d-%H%M%S'), self.level)))
            names = sorted(n for n in os.listdir(self.snapshot_dir) if n.endswith('.png'))
            for name in names[:-20]:
                os.remove(os.path.join(self.snapshot_dir, name))
        except Exception:
            pass


SUPPORTED = sys.platform == 'win32'
