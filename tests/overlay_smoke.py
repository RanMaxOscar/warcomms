# -*- coding: utf-8 -*-
"""疊加層檢查

  - 點回報按鈕會送出回報，連點只算一次，而且遊戲視窗保持在前景（Windows）
  - 按鈕以外的地方，滑鼠會穿透到後面的遊戲視窗（Windows）
  - 所有人的回報（含自己的）都列在畫面上，新的在上面

用法：python tests/overlay_smoke.py [截圖資料夾]
Windows 用真的滑鼠點擊；Linux 需要 X 顯示，改用模擬事件（穿透與前景檢查會略過）。
"""
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'companion'))
import warcomms as wc  # noqa: E402

# 假的遊戲視窗：另一個程序，全螢幕、深藍底，記錄自己被點了幾次
FAKE_GAME = r'''
import sys, tkinter as tk
r = tk.Tk(); r.title('FAKE GAME')
r.geometry('%dx%d+0+0' % (r.winfo_screenwidth(), r.winfo_screenheight())); r.overrideredirect(True)
r.configure(bg='#1d3b53')
r.bind('<Button-1>', lambda e: open(sys.argv[1], 'a').write('x'))
r.after(300, r.focus_force); r.mainloop()
'''


GAME_COLOR = (0x1d, 0x3b, 0x53)


def click(app, x, y):
    if wc.IS_WIN:
        import ctypes
        ctypes.windll.user32.SetCursorPos(int(x), int(y))
        time.sleep(0.05)
        ctypes.windll.user32.mouse_event(0x2, 0, 0, 0, 0)
        ctypes.windll.user32.mouse_event(0x4, 0, 0, 0, 0)
    else:
        w = app.overlay.root.winfo_containing(int(x), int(y))
        w.event_generate('<ButtonPress-1>')
        w.event_generate('<ButtonRelease-1>')


def foreground():
    import ctypes
    return ctypes.windll.user32.GetForegroundWindow() if wc.IS_WIN else None


def spin(app, seconds):
    end = time.time() + seconds
    while time.time() < end:
        app.pump()
        app.overlay.tick()
        app.overlay.root.update()
        time.sleep(0.01)


def center(w):
    return w.winfo_rootx() + w.winfo_width() // 2, w.winfo_rooty() + w.winfo_height() // 2


def make_app(sent):
    cfg = wc.load_config()
    cfg['connection'].update(room='TEST01', name='滄影')
    cfg['game']['game_dir'] = ''
    app = wc.App(cfg)
    app.connected = True
    app.link.send = lambda obj: sent.append(obj) or True
    app.overlay = wc.Overlay(cfg)
    app.overlay.show_hp = app.show_hp
    app.overlay.add_buttons(app.reports, lambda t, k: app.on_hotkey('report', (t, k)))
    return app


def test_connection_fields():
    good = 'https://warcomms.scc-cw.workers.dev'
    for server in (good, good + '/', good + '/panel', 'warcomms.scc-cw.workers.dev', ' %s ' % good):
        assert wc.clean_server(server) == good, server
    assert wc.connection_problem(good, 'CLAN01') == ''
    for server, room in ((good, ''), (good, '窩窩屎'), (good, 'AB'), (good, 'CLAN 01'), ('', 'CLAN01'), ('bad', 'CLAN01')):
        assert wc.connection_problem(server, room), (server, room)


def test_network_problem():
    """真的連到各種壞掉的伺服器，確認說明文字對得上原因。"""
    import socket
    import threading
    closed = socket.socket()
    closed.bind(('127.0.0.1', 0))
    port = closed.getsockname()[1]
    closed.close()
    hangup = socket.create_server(('127.0.0.1', 0))
    threading.Thread(target=lambda: hangup.accept()[0].close(), daemon=True).start()
    for server, word in (('https://no-such-host.invalid', '查不到 no-such-host.invalid'),
                         ('http://localhost:%d' % port, '連線被中斷'),
                         ('https://localhost:%d' % hangup.getsockname()[1], '連線被中斷')):
        while not wc.events.empty():
            wc.events.get()
        link = wc.Link(server, 'TEST01', '', '滄影')
        link.start()
        text = ''
        while not text:
            kind, data = wc.events.get(timeout=15)
            text = data if kind == 'conn_error' else ''
        link._stop = True
        print(text)
        assert word in text, (server, text)
    import ssl
    assert '憑證' in wc.network_problem(ssl.SSLCertVerificationError(1, 'x'), 'https://a.b')
    assert '逾時' in wc.network_problem(TimeoutError(), 'https://a.b')
    import certifi
    assert certifi.where() and wc.ssl_context().verify_mode == ssl.CERT_REQUIRED
    while not wc.events.empty():
        wc.events.get()


def test_report_migration():
    """舊的預設回報換成新的，自己改過的保留，之後不再重填。"""
    new = ['我閒置了，請求指令 | request', '收到，滄影 | ack']
    folder = tempfile.mkdtemp()

    def load(rows):
        wc.CONFIG_PATH = os.path.join(folder, 'config.ini')
        with open(wc.CONFIG_PATH, 'w', encoding='utf-8') as f:
            f.write('[reports]\n' + ''.join('%s = %s\n' % row for row in rows))
        return dict(wc.load_config()['reports'])

    fresh = dict(zip(['ctrl+numpad1', 'ctrl+numpad2'], new))
    old = sorted(wc.OLD_REPORTS)
    v7, v8 = [r for r in old if '雷達了' in r[1] or '開煙' in r[1]], [r for r in old if '許可' in r[1] or '滄影' in r[1]]
    assert v7 and v8
    for rows in (v7, v8):
        assert load(rows) == fresh, rows
        custom = {'ctrl+numpad2': '自訂 | info', 'ctrl+f5': '另一則 | info'}
        assert load(dict(rows, **custom).items()) == dict(fresh, **custom)
    assert load([('ctrl+numpad1', new[0])]) == {'ctrl+numpad1': new[0]}
    os.remove(wc.CONFIG_PATH)
    assert [v for v in wc.load_config()['reports'].values()] == new


def main():
    test_connection_fields()
    test_network_problem()
    test_report_migration()
    out = sys.argv[1] if len(sys.argv) > 1 else None
    if out:
        os.makedirs(out, exist_ok=True)

    def shot(name):
        if out:
            from PIL import ImageGrab
            ImageGrab.grab().save(os.path.join(out, name + '.png'))

    tmp = tempfile.mkdtemp()
    wc.CONFIG_PATH = os.path.join(tmp, 'config.ini')  # 不動使用者的設定檔
    clicks_file = os.path.join(tmp, 'clicks')
    open(clicks_file, 'w').close()
    game = subprocess.Popen([sys.executable, '-c', FAKE_GAME, clicks_file])
    try:
        time.sleep(2)
        sent = []
        app = make_app(sent)
        spin(app, 0.8)
        panel = app.overlay.panel
        if wc.IS_WIN:
            click(app, app.overlay.sw * 0.7, app.overlay.sh * 0.5)
            spin(app, 0.3)
            assert os.path.getsize(clicks_file) == 1, '按鈕以外的地方應該穿透到遊戲'
        assert (panel.win.winfo_rootx(), panel.win.winfo_rooty()) == panel.pos, '按鈕沒有放在設定的位置'
        before = foreground()
        x, y = center(panel.rows['我閒置了，請求指令'][1])
        click(app, x, y)
        click(app, x, y)
        spin(app, 0.4)
        assert [m['text'] for m in sent] == ['我閒置了，請求指令'], sent
        assert foreground() == before, '點按鈕後遊戲失去焦點'
        shot('buttons')
        if wc.IS_WIN:
            from PIL import ImageGrab
            img = ImageGrab.grab().convert('RGB')
            assert img.getpixel((int(app.overlay.sw * 0.7), int(app.overlay.sh * 0.5))) == GAME_COLOR, '疊加層沒有透明'
            assert img.getpixel((panel.pos[0] + 1, panel.pos[1] + 1)) != GAME_COLOR, '按鈕沒有顯示'
        spin(app, 1.2)
        assert panel.rows['我閒置了，請求指令'][2].cget('text') == 'Ctrl+數字鍵1'

        # 收合後只剩標題，快捷鍵回報的結果改顯示在標題
        click(app, *center(panel.header))
        spin(app, 0.3)
        assert panel.collapsed and panel.win.winfo_height() < 60
        app.on_hotkey('report', ('撤退', 'status'))
        spin(app, 0.2)
        assert '已送出' in panel.header.cget('text')
        shot('buttons_collapsed')
        spin(app, 1.2)

        # 調整位置模式：整塊可拖、不會誤送，位置會存檔
        app.on_hotkey('layout', None)
        spin(app, 0.3)
        n = len(sent)
        click(app, *center(panel.rows['我閒置了，請求指令'][1]))
        spin(app, 0.2)
        shot('buttons_layout')
        assert len(sent) == n
        app.on_hotkey('layout', None)
        assert 'buttons_pos' in open(wc.CONFIG_PATH, encoding='utf-8').read()
        wc.events.put(('hp', (58, False)))   # 自動血量回報
        spin(app, 0.2)
        assert (sent[-1]['text'], sent[-1]['kind']) == ('我血剩 58%', 'hp'), sent[-1]
        # 存疑的回報（可能在觀戰開同一艘船的隊友）：隊友先後送出一樣的血量就不送，否則等一下照送
        sunk = []
        app.hp_watch = type('Watch', (), {'sunk': lambda self: sunk.append(1), 'percent': 50, 'failed': False})()
        heard = {'type': 'report', 'name': '小明', 'kind': 'hp'}
        n = len(sent)
        app.on_message(dict(heard, text='我血剩 50%'))
        wc.events.put(('hp', (50, True)))
        spin(app, 0.3)
        assert len(sent) == n and sunk == [1], '隊友剛送出一樣的血量'
        wc.events.put(('hp', (25, True)))
        spin(app, 0.5)
        app.on_message(dict(heard, text='我血剩 25%'))
        spin(app, 2)
        assert len(sent) == n and sunk == [1, 1], '隊友稍後送出一樣的血量'
        app.on_message(dict(heard, text='我血剩 75%'))
        app.on_message(dict(heard, text='我血剩 25%', mine=True))
        app.hp_heard = [h for h in app.hp_heard if h[1] == 75]
        wc.events.put(('hp', (25, True)))
        spin(app, 1)
        assert len(sent) == n, '存疑時先等一下'
        spin(app, 1.4)
        assert [m['text'] for m in sent[n:]] == ['我血剩 25%'] and sunk == [1, 1], sent[n:]
        # 隱藏再顯示（切出再切回遊戲）後仍不搶焦點
        app.overlay.set_visible(False)
        spin(app, 0.2)
        app.overlay.set_visible(True)
        spin(app, 0.3)
        click(app, app.overlay.sw * 0.7, app.overlay.sh * 0.5)
        spin(app, 0.2)
        before = foreground()
        click(app, *center(panel.header))
        spin(app, 0.3)
        assert not panel.collapsed and foreground() == before
        app.overlay.root.destroy()

        app = make_app([])
        app.on_message({'type': 'roster', 'members': [{}, {}, {}]})
        for name, slot, grid, text, kind in [
                ('小明', 'BB1', None, '撤退', 'status'), ('滄影', 'DD1', 'D5', '收到，滄影', 'ack'),
                ('阿海', 'CA2', None, '我閒置了，請求指令', 'request'), ('滄影', 'DD1', 'D6', '我被集火', 'danger'),
                ('阿海', 'CA2', None, '我血剩 38%', 'hp')]:
            app.on_message({'type': 'report', 'name': name, 'slot': slot, 'grid': grid, 'text': text, 'kind': kind})
        spin(app, 0.8)
        rows = app.overlay.report_rows
        assert rows[-1][1].winfo_rooty() < rows[0][1].winfo_rooty(), '新的回報應該在最上面'
        colors = {row[2][1].cget('text').split('　')[1]: row[2][1].cget('bg') for row in rows}
        assert colors['我閒置了，請求指令'] == wc.BOXES['request'][0] and colors['我血剩 38%'] == wc.BOXES['hp'][0]
        assert colors['收到，滄影'] == wc.BOXES['ack'][0]
        assert colors['我被集火'] == app.overlay.TRANSPARENT, '一般回報沒有底色'
        shot('reports')
        app.on_hotkey('layout', None)
        spin(app, 0.3)
        shot('reports_layout')
        app.overlay.root.destroy()
        print('全部通過')
    finally:
        game.kill()


if __name__ == '__main__':
    main()
