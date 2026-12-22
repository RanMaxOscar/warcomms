# -*- coding: utf-8 -*-
"""自動血量回報檢查。

用真實戰鬥截圖的左下角（tests/fixtures）改色，模擬綠血、黃血、紅血，確認：
  - 判斷：顏色正確、各種介面縮放都找得到、沒有血條的畫面不會誤判
  - 規則：變嚴重才回報、不重複、短暫閃爍與切出遊戲不誤報
  - 擷取：把圖片顯示在螢幕上，真的從螢幕讀回來（Windows 用 GDI，Linux 用 Pillow）

黃血、紅血的顏色取自遊戲其他介面的橘黃與紅色，不是真實的黃血／紅血截圖。
用法：python tests/hp_smoke.py（需要顯示器）
"""
import os
import sys
import tempfile
import time

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'companion'))
import hpwatch as hp  # noqa: E402

TARGET = {hp.YELLOW: (255, 172, 0), hp.RED: (250, 77, 42)}


def fixture(name):
    return Image.open(os.path.join(ROOT, 'tests', 'fixtures', name + '.png')).convert('RGB')


def recolor(image, level, remain):
    """把血量圖示與數字改成黃／紅，並讓右側（失去的血量）變暗。"""
    out, px = image.copy(), None
    px = out.load()
    for y in range(30, 95):
        for x in range(30, 470):
            r, g, b = px[x, y]
            if hp.color_class(r, g, b) == hp.GREEN:
                shade = g / 228.0
                lost = y < 72 and x > 45 + 155 * remain
                color = (50, 55, 60) if lost else TARGET[level]
                px[x, y] = tuple(min(255, int(c * shade)) for c in color)
    return out


def screen(image, size, scale=1.0):
    """把左下角截圖貼到指定大小的畫面上。"""
    full = Image.new('RGB', size, (60, 80, 100))
    part = image.resize((int(image.width * scale), int(image.height * scale)), Image.BILINEAR)
    full.paste(part, (0, size[1] - part.height))
    return full


class ImageGrabber:
    """從圖片（而不是螢幕）擷取，給判斷邏輯的測試用。"""

    def __init__(self, image):
        self.show(image)

    def show(self, image):
        self.image = image
        self.raw = image.convert('RGBA')

    def client_rect(self, window):
        return (0, 0) + self.image.size

    def grab(self, x, y, w, h):
        return hp.Frame(w, h, self.raw.crop((x, y, x + w, y + h)).tobytes('raw', 'BGRA'))


def play(grabber, frames, scale='auto'):
    """依序播放 [(畫面或 None=切出遊戲, 秒數)]，回傳 (回報清單, watcher)。"""
    reports, state = [], {'window': 1}
    watcher = hp.HpWatcher(lambda: state['window'], reports.append, scale=scale)
    now = 100.0
    for image, seconds in frames:
        state['window'] = 1 if image else None
        if image:
            grabber.show(image)
        end = now + seconds
        while now < end:
            watcher.step(grabber, now)
            now += watcher.TRACK_INTERVAL if watcher.level else watcher.SCAN_INTERVAL
    return reports, watcher


def test_logic():
    for name in ('hud_dd', 'hud_ca'):
        green = fixture(name)
        yellow, red = recolor(green, hp.YELLOW, 0.55), recolor(green, hp.RED, 0.2)
        for size, scale in (((1920, 1080), 1.0), ((2560, 1440), 1.0), ((2560, 1440), 4 / 3.0),
                            ((3840, 2160), 2.0), ((1600, 900), 900 / 1080.0), ((1920, 1200), 1.25)):
            g, y, r = [screen(i, size, scale) for i in (green, yellow, red)]
            got, w = play(ImageGrabber(g), [(g, 5), (y, 4), (r, 4)])
            assert got == [hp.YELLOW, hp.RED], (name, size, scale, got, w.scale)
            assert abs(w.scale - scale) < 0.03, (name, size, scale, w.scale)

    full = (1920, 1080)
    g, y, r = [screen(i, full) for i in (green, yellow, red)]
    sea = screen(Image.new('RGB', (480, 320), (60, 80, 100)), full)
    fire = sea.copy()   # 火光、夕陽：鮮豔但顏色很雜
    noise = Image.effect_noise((480, 320), 90)
    fire.paste(Image.merge('RGB', (noise.point(lambda v: 255), noise, noise.point(lambda v: v // 4))), (0, 760))
    grab = ImageGrabber(g)
    assert play(grab, [(sea, 5), (fire, 5)])[1].level is None, '沒有血條不該進入戰鬥狀態'
    assert play(grab, [(y, 5)])[0] == [], '沒先看過綠血時不回報'
    assert play(grab, [(g, 5), (fire, 3), (g, 3)])[0] == [], '火光蓋住血條不該誤報'
    assert play(grab, [(g, 5), (r, 0.8), (g, 3)])[0] == [], '短暫閃紅不該回報'
    assert play(grab, [(g, 5), (r, 4)])[0] == [hp.RED], '直接掉到紅血只回報紅血'
    dying = screen(recolor(green, hp.RED, 0.03), full)
    assert play(grab, [(g, 5), (dying, 4)])[0] == [hp.RED], '血量極低也要回報'
    assert play(grab, [(g, 5), (y, 4), (g, 4), (y, 4)])[0] == [hp.YELLOW], '補血後短時間再變黃不重複'
    assert play(grab, [(g, 5), (y, 4), (g, 40), (y, 4)])[0] == [hp.YELLOW] * 2
    assert play(grab, [(g, 5), (y, 4), (None, 60), (y, 4)])[0] == [hp.YELLOW], '切出再切回不重複回報'
    got, w = play(grab, [(g, 5), (y, 4), (sea, 10), (g, 5), (y, 4)])
    assert got == [hp.YELLOW] * 2, '下一場要重新開始'
    print('判斷與規則：通過')


class PillowGrabber:
    def grab(self, x, y, w, h):
        from PIL import ImageGrab
        image = ImageGrab.grab(bbox=(x, y, x + w, y + h)).convert('RGBA')
        return hp.Frame(w, h, image.tobytes('raw', 'BGRA'))


def test_screen():
    """真的從螢幕擷取：全螢幕視窗依序顯示綠、黃、紅。"""
    import tkinter as tk
    import io
    grabber = hp.ScreenGrabber() if hp.SUPPORTED else PillowGrabber()
    root = tk.Tk()
    size = root.winfo_screenwidth(), root.winfo_screenheight()
    root.overrideredirect(True)
    root.geometry('%dx%d+0+0' % size)
    root.attributes('-topmost', True)
    label = tk.Label(root, bd=0, highlightthickness=0)
    label.place(x=0, y=0)
    root.update()
    if hp.SUPPORTED:
        import ctypes
        window = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        print('視窗範圍：', grabber.client_rect(window))
    else:
        window = 1
        grabber.client_rect = lambda _: (0, 0) + size
    reports, folder = [], tempfile.mkdtemp()
    watcher = hp.HpWatcher(lambda: window, reports.append, snapshot_dir=folder)
    green = fixture('hud_ca')
    spent = []
    for image in (green, recolor(green, hp.YELLOW, 0.6), recolor(green, hp.RED, 0.25)):
        png = io.BytesIO()
        screen(image, size).save(png, 'PNG')
        photo = tk.PhotoImage(data=png.getvalue())
        label.config(image=photo)
        end = time.time() + 3.5
        while time.time() < end:
            root.update()
            started = time.perf_counter()
            watcher.step(grabber, time.monotonic())
            spent.append(time.perf_counter() - started)
            time.sleep(0.2)
    root.destroy()
    print('單次擷取＋判斷：平均 %.0f ms、最久 %.0f ms' % (1000 * sum(spent) / len(spent), 1000 * max(spent)))
    assert reports == [hp.YELLOW, hp.RED], reports
    assert len(os.listdir(folder)) == 3, '應該存下綠、黃、紅各一張紀錄'
    print('螢幕擷取：通過')


if __name__ == '__main__':
    test_logic()
    test_screen()
