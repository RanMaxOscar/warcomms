# -*- coding: utf-8 -*-
"""自動血量回報檢查。

用真實戰鬥截圖的左下角（tests/fixtures）確認：
  - 判讀：兩張滿血、一張 23535/34150（68.9%，船上著火）的真實截圖，百分比誤差不超過 2；
    再用滿血圖模擬各種血量與介面縮放
  - 規則：進入門檻 ±5% 回報門檻值、不重複、短暫跳動與切出遊戲不誤報
  - 觀戰：被擊沉後看到隊友的血條不回報，下一場恢復；隊友開同一艘船時也一樣
  - 擷取：把圖片顯示在螢幕上，真的從螢幕讀回來（Windows 用 GDI，Linux 用 Pillow）

紅血的顏色取自遊戲其他介面的紅色，不是真實的紅血截圖。
用法：python tests/hp_smoke.py（需要顯示器）
"""
import os
import sys
import time

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'companion'))
import hpwatch as hp  # noqa: E402

TARGET = {hp.YELLOW: (255, 172, 0), hp.RED: (250, 77, 42)}


def fixture(name):
    return Image.open(os.path.join(ROOT, 'tests', 'fixtures', name + '.png')).convert('RGB')


def damaged(image, percent):
    """把滿血圖改成剩下 percent%：依血量換色，並讓右側失去的部分變暗。"""
    level = hp.GREEN if percent >= 75 else hp.YELLOW if percent >= 30 else hp.RED
    ship = [x for x in range(30, 222) if any(
        hp.color_class(*image.getpixel((x, y))) == hp.GREEN for y in range(53, 70))]
    edge = ship[0] + (ship[-1] + 1 - ship[0]) * percent / 100.0
    out = image.copy()
    px = out.load()
    for y in range(30, 95):
        for x in range(30, 470):
            r, g, b = px[x, y]
            if hp.color_class(r, g, b) == hp.GREEN:
                if y < 72 and x >= edge:
                    px[x, y] = (50, 55, 60)
                elif level != hp.GREEN:
                    px[x, y] = tuple(min(255, int(c * g / 228.0)) for c in TARGET[level])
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
    reports, doubts, state = [], [], {'window': 1}
    watcher = hp.HpWatcher(lambda: state['window'], lambda p, unsure: (reports.append(p), doubts.append(unsure)),
                           scale=scale)
    watcher.doubts = doubts
    now = 100.0
    for image, seconds in frames:
        state['window'] = 1 if image else None
        if image:
            grabber.show(image)
        end = now + seconds
        while now < end:
            watcher.step(grabber, now)
            now += watcher.SCAN_INTERVAL if watcher.percent is None else watcher.TRACK_INTERVAL
    return reports, watcher


SIZES = [((1920, 1080), 1.0), ((2560, 1440), 1.0), ((2560, 1440), 4 / 3.0),
         ((3840, 2160), 2.0), ((1600, 900), 900 / 1080.0), ((1920, 1200), 1.25)]


def test_reading():
    ca, dd = fixture('hud_ca'), fixture('hud_dd')
    burning = fixture('hud_yellow_fire')
    cases = [(ca, ca, 100), (dd, dd, 100), (burning, burning, 100 * 23535 / 34150.0)]
    cases += [(base, damaged(base, p), p) for base in (ca, dd) for p in (90, 61, 59, 41, 39, 20, 11, 9, 4)]
    worst = 0
    for size, scale in SIZES:
        for before, image, truth in cases:
            grabber = ImageGrabber(screen(before, size, scale))
            _, watcher = play(grabber, [(grabber.image, 3), (screen(image, size, scale), 1)])
            assert watcher.percent is not None, (size, scale, truth, '找不到血條')
            assert abs(watcher.scale - scale) < 0.03, (size, scale, watcher.scale)
            worst = max(worst, abs(watcher.percent - truth))
            assert abs(watcher.percent - truth) <= 2, (size, scale, truth, watcher.percent)
    print('判讀：通過（最大誤差 %.1f%%）' % worst)


def test_rules():
    base, full = fixture('hud_ca'), (1920, 1080)
    heal = [(p, 1) for p in range(48, 100, 6)]   # 補血是慢慢增加的
    ship = {p: screen(damaged(base, p), full) for p in (100, 90, 87, 85, 82, 78, 72, 62, 53, 47, 28, 22, 12, *range(48, 100, 6))}
    sea = screen(Image.new('RGB', (480, 320), (60, 80, 100)), full)
    fire = sea.copy()   # 火光、夕陽：鮮豔但顏色很雜
    noise = Image.effect_noise((480, 320), 90)
    fire.paste(Image.merge('RGB', (noise.point(lambda v: 255), noise, noise.point(lambda v: v // 4))), (0, 760))
    grab = ImageGrabber(sea)

    def run(*frames):
        frames = [(f if f is None or isinstance(f, Image.Image) else ship[f], t) for f, t in frames]
        reports, watcher = play(grab, frames)
        return reports, watcher

    assert run((sea, 5), (fire, 5))[1].percent is None, '沒有血條不該進入戰鬥狀態'
    assert run((100, 5), (90, 5), (82, 5))[0] == [], '還沒進入範圍不回報'
    assert run((100, 5), (78, 3))[0] == [75], '比門檻高一點就要回報門檻值'
    assert run((100, 5), (72, 3))[0] == [75], '比門檻低一點也回報門檻值'
    assert run((100, 5), (78, 3), (72, 3), (62, 3), (53, 3), (47, 3), (28, 3), (22, 3), (12, 3))[0] \
        == [75, 50, 25], '每個範圍各回報一次'
    assert run((100, 5), (47, 5))[0] == [50], '一次掉過兩個範圍只回報一次'
    got = run((100, 5), (62, 5))[0]
    assert len(got) == 1 and abs(got[0] - 62) <= 2, ('跳過範圍時回報實際百分比', got)
    got = run((100, 5), (12, 5))[0]
    assert len(got) == 1 and abs(got[0] - 12) <= 2, got
    assert run((47, 6))[0] == [], '中途開啟時不補報'
    assert run((47, 6), (22, 4))[0] == [25]
    assert run((100, 5), (fire, 3), (100, 3))[0] == [], '火光蓋住血條不該誤報'
    assert run((100, 5), (47, 0.5), (100, 3))[0] == [], '瞬間誤讀不該回報'
    assert run((100, 5), (78, 4), (82, 40), (78, 4))[0] == [75], '在範圍邊緣來回不重複'
    assert run((100, 5), (47, 4), *heal[:6], (78, 40), (72, 4))[0] == [50], '補血往上經過範圍不回報'
    assert run((100, 5), (72, 4), *heal[4:], (90, 4), (72, 4))[0] == [75], '30 秒內不重複'
    assert run((100, 5), (72, 4), *heal[4:], (90, 40), (72, 4))[0] == [75, 75], '補血後再掉下來要重新回報'
    assert run((100, 5), (72, 4), (None, 60), (72, 4))[0] == [75], '切出再切回不重複回報'
    assert run((100, 5), (72, 4), (sea, 60), (100, 5), (72, 4))[0] == [75, 75], '下一場重新開始'
    assert hp.parse_thresholds('75、50, 25%') == [75, 50, 25]
    assert hp.parse_thresholds('abc') == [75, 50, 25]
    print('規則：通過')


def test_watching():
    """被擊沉後觀戰隊友：不管隊友剩多少血都不能回報，下一場要恢復。"""
    full = (1920, 1080)
    levels = (100, 88, 78, 72, 60, 50, 40, 25, 12)
    ca, dd = [{p: screen(damaged(fixture(n), p), full) for p in levels} for n in ('hud_ca', 'hud_dd')]
    # 同樣長度、只有船名不同的隊友：保留側影與血量，把船名換掉
    alike = {}
    for p, image in ca.items():
        alike[p] = image.copy()
        alike[p].paste(image.crop((50, 837, 180, 853)).transpose(Image.FLIP_LEFT_RIGHT), (50, 837))
    sea = screen(Image.new('RGB', (480, 320), (60, 80, 100)), full)
    fall = lambda ship: [(ship[p], 5) for p in (88, 78, 50, 25, 12)]   # noqa: E731
    grab = ImageGrabber(sea)

    for label, mate in (('不同艦', dd), ('長度相同的艦', alike)):
        for gap in (0, 1, 4, 8, 20):     # 沉沒到切換觀戰之間看不到血條的秒數
            wait = [(sea, gap)] if gap else []
            for own in (100, 60):
                before = [] if own == 100 else [60]
                got, watcher = play(grab, [(ca[100], 5)] + ([(ca[60], 4)] if own == 60 else []) + wait + fall(mate))
                assert len(got) == len(before) and watcher.tracker.dead, (label, gap, own, got)
    # 依序觀戰好幾個人，中間還切出遊戲
    got, _ = play(grab, [(ca[100], 5), (ca[50], 4), (sea, 3), (dd[100], 9), (dd[50], 9), (None, 20),
                         (alike[72], 9), (alike[25], 9), (sea, 2), (dd[25], 9)])
    assert got == [50], got
    # 同一艘艦的隊友：血量比自己多就認得出來
    got, _ = play(grab, [(ca[100], 5), (ca[25], 4), (sea, 3)] + fall(ca))
    assert got == [25], got
    got, _ = play(grab, [(ca[100], 5), (ca[50], 4)] + fall(ca))
    assert got == [50], got
    # 下一場：同一艘或換船都要恢復
    for mine in (ca, dd):
        got, watcher = play(grab, [(ca[100], 5), (ca[50], 4), (sea, 3), (dd[72], 20), (dd[25], 20), (sea, 60),
                                   (mine[100], 20), (mine[72], 4)])
        assert got == [50, 75] and not watcher.tracker.dead, got
    got, _ = play(grab, [(ca[100], 5), (ca[50], 4), (None, 90), (ca[100], 9), (ca[72], 4)])
    assert got == [50, 75], ('切出遊戲期間換場', got)
    # 自己還活著：血條被擋住一陣子、切出遊戲，之後仍要回報
    got, _ = play(grab, [(ca[100], 5), (sea, 9), (ca[88], 4), (ca[78], 4)])
    assert got == [75], got
    got, _ = play(grab, [(ca[100], 5), (None, 20), (ca[78], 4), (None, 9), (ca[50], 4)])
    assert got == [75, 50], got
    print('觀戰：通過')


def test_same_ship():
    """隊友和自己開同一艘船（可能不只一位）：畫面上只有血量不同。"""
    full = (1920, 1080)
    levels = (100, 88, 78, 72, 66, 60, 56, 50, 45, 40, 25, 12)
    ca = {p: screen(damaged(fixture('hud_ca'), p), full) for p in levels}
    sea = screen(Image.new('RGB', (480, 320), (60, 80, 100)), full)
    empty = ca[100].copy()     # 自己沉沒：船名還在，血條全空、數字不是血量顏色
    px = empty.load()
    for y in range(790, 855):
        for x in range(30, 470):
            if hp.color_class(*px[x, y]):
                px[x, y] = (50, 55, 60)
    grab = ImageGrabber(sea)

    def after(own, *frames):
        """自己剩 own% 時被擊沉，之後的 (回報, 是否存疑, 是否認出在觀戰)。"""
        start = [(ca[100], 5)] + ([(ca[own], 4)] if own < 100 else [])
        skip = len(play(grab, start)[0])
        got, watcher = play(grab, start + list(frames))
        return got[skip:], watcher.doubts[skip:], watcher.tracker.dead

    # 沉沒後血條全空：不管隊友剩多少血、輪流看幾位，都不能回報
    for own in (100, 60, 25):
        for gap in (1, 8, 40):
            got, _, dead = after(own, (empty, gap), (ca[56], 5), (ca[50], 5), (ca[100], 5), (ca[72], 5), (ca[25], 5),
                                 (ca[12], 5))
            assert got == [] and dead, (own, gap, got)
    # 沉沒後整個血條消失：血量差很多就認得出來；接近的至少要標成存疑，讓程式和隊友的回報核對
    for own in (100, 60, 50):
        for gap in (1, 3, 8, 20):
            for mate in levels:
                lower = [p for p in levels if p < mate]
                got, doubts, dead = after(own, (sea, gap), (ca[mate], 5), *[(ca[p], 4) for p in lower[:4]])
                assert all(doubts), (own, gap, mate, got, doubts)
                if not own - 15 <= mate <= own + 12:
                    assert got == [] and dead, (own, gap, mate, got)
    # 核對後確定是隊友
    watcher = play(grab, [(ca[100], 5), (sea, 3), (ca[100], 5)])[1]
    assert watcher.tracker.unsure and watcher.percent is not None
    watcher.sunk()
    watcher.step(grab, 1000.0)
    assert watcher.tracker.dead and watcher.percent is None
    # 活著時血條沒有消失過，再大的傷害都立刻回報、不存疑
    for p in (50, 25, 12):
        got, doubts, dead = after(100, (ca[p], 4))
        assert len(got) == 1 and doubts == [False] and not dead, (p, got, doubts)
    # 被火光干擾（船名還在）時受到重傷，也要照樣回報
    flash = ca[88].copy()
    noise = Image.effect_noise((192, 41), 90)
    flash.paste(Image.merge('RGB', (noise.point(lambda v: 255), noise, noise.point(lambda v: v // 4))), (30, 790))
    got, doubts, dead = after(88, (flash, 2), (ca[50], 4))
    assert got == [50] and doubts == [False] and not dead, (got, doubts)
    # 下一場仍開同一艘船
    got, _, dead = after(60, (empty, 5), (ca[50], 9), (sea, 60), (ca[100], 9), (ca[72], 4))
    assert got == [75] and not dead, got
    print('同名艦：通過')


class PillowGrabber:
    def grab(self, x, y, w, h):
        from PIL import ImageGrab
        image = ImageGrab.grab(bbox=(x, y, x + w, y + h)).convert('RGBA')
        return hp.Frame(w, h, image.tobytes('raw', 'BGRA'))


def test_screen():
    """真的從螢幕擷取：全螢幕視窗依序顯示滿血、65%、35%、8%。"""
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
    reports = []
    watcher = hp.HpWatcher(lambda: window, lambda percent, unsure: reports.append(percent))
    green = fixture('hud_ca')
    spent = []
    for image in (green, damaged(green, 65), damaged(green, 35), damaged(green, 8)):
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
    print('回報：', reports)
    assert len(reports) == 3 and all(abs(a - b) <= 1 for a, b in zip(reports, (65, 35, 8))), reports
    print('螢幕擷取：通過')


if __name__ == '__main__':
    test_reading()
    test_rules()
    test_watching()
    test_same_ship()
    test_screen()
