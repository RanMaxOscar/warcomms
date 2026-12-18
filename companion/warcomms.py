#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WarComms 夥伴程式（試行版 v0.1）

在每位成員的電腦上執行，負責：
  - 連上雲端房間（Cloudflare Worker），收發指令與回報
  - 讀取遊戲內模組寫出的 position.json，回報時自動附上自己的格位
  - 全域快捷鍵送出回報（不攔截遊戲、不讀遊戲記憶體）
  - 透明置頂疊加層顯示指令（隊員）或回報清單（會長）
  - P0 驗證：寫出 inbox_test.txt，讓遊戲內模組測試能否讀外部檔

需求：Windows 10/11、Python 3.9 以上、pip install websocket-client
遊戲需設為「視窗化全螢幕（無邊框）」疊加層才會蓋在遊戲上方。
"""
import argparse
import configparser
import glob
import json
import os
import queue
import sys
import threading
import time

try:
    import websocket  # websocket-client
except ImportError:
    print('缺少套件，請先執行：pip install websocket-client')
    sys.exit(1)

IS_WIN = sys.platform == 'win32'
if getattr(sys, 'frozen', False):  # PyInstaller 打包後：設定檔放在 exe 旁邊
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, 'config.ini')
VERSION = '0.1.1'

events = queue.Queue()   # 背景執行緒 → 介面執行緒


# ---------------------------------------------------------------- 設定

DEFAULT_CONFIG = r'''; WarComms 夥伴程式設定檔
; 第一次執行會自動複製成 config.ini，之後改 config.ini 即可。
; 啟動時會跳出對話框讓你確認房號、暱稱與位置，所以不用每次手動改這裡。

[connection]
; 部署 Cloudflare Worker 後得到的網址
server = https://warcomms.scc-cw.workers.dev
room = CLAN01
key =
name =
; member = 隊員；commander = 會長（疊加層顯示回報清單）
role = member
; 你這場負責的位置，例如 DD1、BB2（會長可留空）
slot =

[game]
; 戰艦世界安裝資料夾（裡面有 bin 資料夾的那一層）
game_dir = C:\Games\World_of_Warships

[keys]
; 回覆「收到」最新一則指令
ack = ctrl+numpad0
; 關閉 WarComms
quit = ctrl+alt+end

[reports]
; 格式：快捷鍵 = 回報內容 | 類型
; 類型：danger（紅）、help（橘）、enemy（紫）、status（綠）、info（白）
; 可用按鍵：ctrl / alt / shift + numpad0-9、f1-f24、字母、數字、insert、home…
; 注意：避開遊戲本身用到的按鍵組合。
ctrl+numpad1 = 我被雷達了 | danger
ctrl+numpad2 = 我被偵測了 | danger
ctrl+numpad3 = 需要支援 | help
ctrl+numpad4 = 前方發現 DD | enemy
ctrl+numpad5 = 前方發現 BB／CA | enemy
ctrl+numpad6 = 我血量低，準備撤 | help
ctrl+numpad7 = 我已就位 | status
ctrl+numpad8 = 敵方開煙 | enemy

[overlay]
; 只在遊戲視窗位於前景時顯示疊加層（yes / no）
only_when_game_focused = yes
; 遊戲關閉時自動結束 WarComms（yes / no）
exit_with_game = yes
status_font_size = 12
; 指令顯示秒數、回報保留秒數
command_seconds = 10
report_seconds = 40
font = Microsoft JhengHei
font_size = 26
; 位置（0~1，相對螢幕寬高）
command_y = 0.16
reports_x = 0.78
reports_y = 0.30
'''

GAME_DIR_GUESSES = [
    r'C:\Games\World_of_Warships',
    r'D:\Games\World_of_Warships',
    r'C:\Program Files (x86)\Steam\steamapps\common\World of Warships',
    r'D:\SteamLibrary\steamapps\common\World of Warships',
    r'C:\Program Files\Wargaming.net\World_of_Warships',
    r'C:\World_of_Warships',
    r'D:\World_of_Warships',
]


def guess_game_dir():
    for g in GAME_DIR_GUESSES:
        if os.path.isdir(os.path.join(g, 'bin')):
            return g
    return ''


def load_config():
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str  # 保留大小寫
    if not os.path.exists(CONFIG_PATH):
        # 第一次執行：用內建預設值建立 config.ini
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            f.write(DEFAULT_CONFIG)
    cfg.read(CONFIG_PATH, encoding='utf-8')
    if cfg.has_section('game'):
        gd = cfg['game'].get('game_dir', '')
        if not os.path.isdir(os.path.join(gd, 'bin')):
            found = guess_game_dir()
            if found:
                cfg['game']['game_dir'] = found
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
        cfg.write(f)


# ---------------------------------------------------------------- 遊戲模組資料夾

def find_mod_dir(game_dir):
    """找 <game_dir>/bin/<最新 build>/res_mods/PnFMods/WarComms。"""
    if not game_dir:
        return None
    cands = glob.glob(os.path.join(game_dir, 'bin', '*', 'res_mods', 'PnFMods', 'WarComms'))
    if not cands:
        return None

    def build_no(p):
        name = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(p))))
        return int(name) if name.isdigit() else -1
    return max(cands, key=build_no)


class GameBridge:
    """與遊戲內模組透過檔案交換資料。"""

    def __init__(self, mod_dir):
        self.mod_dir = mod_dir

    def write_inbox_test(self):
        if not self.mod_dir:
            return
        try:
            with open(os.path.join(self.mod_dir, 'inbox_test.txt'), 'w', encoding='utf-8') as f:
                f.write('warcomms-companion %s %d' % (VERSION, int(time.time())))
        except OSError:
            pass

    def _read_json(self, name):
        if not self.mod_dir:
            return None
        try:
            with open(os.path.join(self.mod_dir, name), 'r', encoding='utf-8', errors='replace') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def position(self):
        """回傳目前格位；不在戰鬥中或資料過舊（> 3 秒）回傳 None。"""
        p = self._read_json('position.json')
        if not p or not p.get('inBattle') or not p.get('grid'):
            return None
        if time.time() - float(p.get('ts') or 0) > 3:
            return None
        return p['grid']

    def probe(self):
        return self._read_json('probe.json')


# ---------------------------------------------------------------- 雲端連線

class Link:
    def __init__(self, server, room, key, name, role, slot):
        base = server.rstrip('/')
        if base.startswith('https://'):
            base = 'wss://' + base[8:]
        elif base.startswith('http://'):
            base = 'ws://' + base[7:]
        from urllib.parse import urlencode
        q = urlencode({'role': role, 'key': key, 'name': name, 'slot': slot or ''})
        self.url = '%s/ws/%s?%s' % (base, room.upper(), q)
        self.role, self.slot, self.name = role, slot, name
        self.ws = None
        self.connected = False
        self._stop = False

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self._stop:
            self.ws = websocket.WebSocketApp(
                self.url,
                on_open=self._on_open,
                on_message=self._on_message,
                on_close=self._on_close,
                on_error=lambda ws, e: events.put(('status', '連線錯誤：%s' % e)))
            self.ws.run_forever(ping_interval=20, ping_timeout=10)
            self.connected = False
            events.put(('conn', False))
            time.sleep(2)

    def _on_open(self, ws):
        self.connected = True
        events.put(('conn', True))
        if self.role == 'member' and self.slot:
            self.send({'type': 'claim', 'slot': self.slot, 'name': self.name})

    def _on_close(self, ws, code, msg):
        self.connected = False
        events.put(('conn', False))
        if code == 403 or (msg and '密碼' in str(msg)):
            events.put(('status', '房間密碼錯誤'))

    def _on_message(self, ws, raw):
        try:
            events.put(('msg', json.loads(raw)))
        except ValueError:
            pass

    def send(self, obj):
        try:
            if self.ws and self.connected:
                self.ws.send(json.dumps(obj, ensure_ascii=False))
                return True
        except Exception:
            pass
        return False


# ---------------------------------------------------------------- 全域快捷鍵（Windows）

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000


def parse_hotkey(text):
    """'ctrl+numpad1' → (modifiers, vk)。"""
    mods, vk = 0, None
    for part in text.lower().replace(' ', '').split('+'):
        if part in ('ctrl', 'control'):
            mods |= MOD_CONTROL
        elif part == 'alt':
            mods |= MOD_ALT
        elif part == 'shift':
            mods |= MOD_SHIFT
        elif part == 'win':
            mods |= MOD_WIN
        elif part.startswith('numpad') and part[6:].isdigit():
            vk = 0x60 + int(part[6:])
        elif part.startswith('f') and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            vk = 0x6F + int(part[1:])
        elif len(part) == 1 and (part.isalpha() or part.isdigit()):
            vk = ord(part.upper())
        elif part in ('insert', 'ins'):
            vk = 0x2D
        elif part in ('delete', 'del'):
            vk = 0x2E
        elif part == 'home':
            vk = 0x24
        elif part == 'end':
            vk = 0x23
        elif part in ('pageup', 'pgup'):
            vk = 0x21
        elif part in ('pagedown', 'pgdn'):
            vk = 0x22
        else:
            raise ValueError('看不懂的按鍵：%s' % part)
    if vk is None:
        raise ValueError('缺少主按鍵：%s' % text)
    return mods | MOD_NOREPEAT, vk


def start_hotkeys(bindings):
    """bindings: list of (hotkey_text, action)。在獨立執行緒註冊並等待。"""
    if not IS_WIN:
        events.put(('status', '非 Windows：快捷鍵停用（可在主控台輸入數字代替）'))
        return
    import ctypes
    from ctypes import wintypes

    def worker():
        user32 = ctypes.windll.user32
        ok_list, bad = [], []
        for i, (text, action) in enumerate(bindings):
            try:
                mods, vk = parse_hotkey(text)
            except ValueError as e:
                bad.append(str(e))
                continue
            if user32.RegisterHotKey(None, i + 1, mods, vk):
                ok_list.append(text)
            else:
                bad.append('%s（可能已被其他程式占用）' % text)
        if bad:
            events.put(('status', '快捷鍵註冊失敗：' + '；'.join(bad)))
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                idx = msg.wParam - 1
                if 0 <= idx < len(bindings):
                    events.put(('hotkey', bindings[idx][1]))
    threading.Thread(target=worker, daemon=True).start()


# ---------------------------------------------------------------- 遊戲視窗偵測（Windows）

GAME_EXE_KEYWORD = 'worldofwarships'


class GameWatcher:
    """偵測遊戲是否在前景、是否還在執行。只看視窗與程序名稱，不碰遊戲內容。"""

    def __init__(self):
        self.pid = None
        self.seen = False
        self._handle = None
        if IS_WIN:
            import ctypes
            from ctypes import wintypes
            self.ct, self.wt = ctypes, wintypes
            self.u32 = ctypes.windll.user32
            self.k32 = ctypes.windll.kernel32
            self.u32.GetForegroundWindow.restype = wintypes.HWND
            self.k32.OpenProcess.restype = wintypes.HANDLE
            self.k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            self.k32.CloseHandle.argtypes = [wintypes.HANDLE]
            self.k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            self.k32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            self.u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]

    def _exe_of_window(self, hwnd):
        ct, wt = self.ct, self.wt
        pid = wt.DWORD()
        self.u32.GetWindowThreadProcessId(hwnd, ct.byref(pid))
        h = self.k32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
        if not h:
            return pid.value, ''
        try:
            buf = ct.create_unicode_buffer(520)
            size = wt.DWORD(520)
            if self.k32.QueryFullProcessImageNameW(h, 0, buf, ct.byref(size)):
                return pid.value, buf.value
        finally:
            self.k32.CloseHandle(h)
        return pid.value, ''

    def game_in_foreground(self):
        if not IS_WIN:
            return True
        hwnd = self.u32.GetForegroundWindow()
        if not hwnd:
            return False
        pid, exe = self._exe_of_window(hwnd)
        if GAME_EXE_KEYWORD in os.path.basename(exe).lower():
            if pid != self.pid:
                self._track(pid)
            self.seen = True
            return True
        return False

    def _track(self, pid):
        if self._handle:
            self.k32.CloseHandle(self._handle)
        self.pid = pid
        self._handle = self.k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE

    def game_exited(self):
        """曾經看到遊戲、而遊戲程序已結束時回傳 True。"""
        if not IS_WIN or not self.seen or not self._handle:
            return False
        return self.k32.WaitForSingleObject(self._handle, 0) == 0  # WAIT_OBJECT_0


# ---------------------------------------------------------------- 疊加層

class Overlay:
    TRANSPARENT = '#010203'

    def __init__(self, cfg, role):
        import tkinter as tk
        self.tk = tk
        self.role = role
        ov = cfg['overlay'] if cfg.has_section('overlay') else {}
        self.cmd_seconds = float(ov.get('command_seconds', '10'))
        self.report_seconds = float(ov.get('report_seconds', '40'))
        font_size = int(ov.get('font_size', '26'))
        self.root = tk.Tk()
        self.root.title('WarComms')
        self.root.overrideredirect(True)
        self.root.attributes('-topmost', True)
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry('%dx%d+0+0' % (sw, sh))
        bg = self.TRANSPARENT
        self.root.configure(bg=bg)
        if IS_WIN:
            self.root.attributes('-transparentcolor', bg)
        else:
            self.root.attributes('-alpha', 0.85)
        font = ov.get('font', 'Microsoft JhengHei')

        # 隊員：畫面中上方的大字指令
        self.cmd_label = tk.Label(self.root, text='', fg='#ffd54a', bg=bg,
                                  font=(font, font_size, 'bold'))
        self.cmd_label.place(relx=0.5, rely=float(ov.get('command_y', '0.16')), anchor='n')
        self.cmd_sub = tk.Label(self.root, text='', fg='#e6edf3', bg=bg, font=(font, 12))
        self.cmd_sub.place(relx=0.5, rely=float(ov.get('command_y', '0.16')) + 0.06, anchor='n')

        # 會長：右側回報清單
        self.report_frame = tk.Frame(self.root, bg=bg)
        self.report_frame.place(relx=float(ov.get('reports_x', '0.78')),
                                rely=float(ov.get('reports_y', '0.30')), anchor='nw')
        self.report_rows = []

        # 狀態列（左上角小字）
        self.status = tk.Label(self.root, text='', fg='#c9d1d9', bg=bg, font=(font, int(ov.get('status_font_size', '12'))),
                               justify='left', anchor='w')
        self.status.place(x=8, y=4)
        self.cmd_until = 0
        if IS_WIN:
            self.root.after(200, self._click_through)

    def _click_through(self):
        """讓滑鼠點擊穿透疊加層，不影響遊戲操作。"""
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
        GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = -20, 0x80000, 0x20, 0x80
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                            style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW)

    BOX = '#101418'

    def _set(self, label, text):
        label.config(text=text, bg=self.BOX if text else self.TRANSPARENT,
                     padx=8 if text else 0, pady=2 if text else 0)

    def show_command(self, text, sub):
        self._set(self.cmd_label, text)
        self._set(self.cmd_sub, sub)
        self.cmd_until = time.time() + self.cmd_seconds

    def set_visible(self, visible):
        if visible != getattr(self, '_visible', True):
            self._visible = visible
            if visible:
                self.root.deiconify()
                self.root.attributes('-topmost', True)
            else:
                self.root.withdraw()

    def add_report(self, text, color):
        lbl = self.tk.Label(self.report_frame, text=text, fg=color, bg=self.BOX, padx=6,
                            font=('Microsoft JhengHei', 14, 'bold'), anchor='w', justify='left')
        lbl.pack(anchor='w')
        self.report_rows.append((time.time(), lbl))
        while len(self.report_rows) > 8:
            self.report_rows.pop(0)[1].destroy()

    def set_status(self, text):
        self._set(self.status, text)

    def tick(self):
        now = time.time()
        if self.cmd_until and now > self.cmd_until:
            self._set(self.cmd_label, '')
            self._set(self.cmd_sub, '')
            self.cmd_until = 0
        keep = []
        for t, lbl in self.report_rows:
            if now - t > self.report_seconds:
                lbl.destroy()
            else:
                keep.append((t, lbl))
        self.report_rows = keep


def beep(kind='cmd'):
    if IS_WIN:
        try:
            import winsound
            winsound.Beep(1000 if kind == 'cmd' else 700, 120)
        except Exception:
            pass
    else:
        print('\a', end='', flush=True)


# ---------------------------------------------------------------- 啟動對話框

def setup_dialog(cfg):
    """每次啟動讓使用者確認房號、暱稱、位置（成員不固定，位置常常要換）。"""
    import tkinter as tk
    from tkinter import ttk
    c = cfg['connection']
    c['game_dir'] = cfg['game'].get('game_dir', '')
    root = tk.Tk()
    root.title('WarComms 夥伴程式 v' + VERSION)
    root.attributes('-topmost', True)
    fields = {}
    rows = [('server', '伺服器網址'), ('room', '房號'), ('key', '房間密碼'),
            ('name', '暱稱'), ('slot', '位置（例如 BB1；會長留空）'),
            ('game_dir', '遊戲資料夾（含 bin 的那層）')]
    for i, (k, label) in enumerate(rows):
        ttk.Label(root, text=label).grid(row=i, column=0, sticky='w', padx=8, pady=4)
        e = ttk.Entry(root, width=44, show='*' if k == 'key' else '')
        e.insert(0, c.get(k, ''))
        e.grid(row=i, column=1, padx=8, pady=4)
        fields[k] = e
    role = tk.StringVar(value=c.get('role', 'member'))
    rf = ttk.Frame(root)
    rf.grid(row=len(rows), column=1, sticky='w', padx=8)
    ttk.Radiobutton(rf, text='隊員', variable=role, value='member').pack(side='left')
    ttk.Radiobutton(rf, text='會長（顯示回報）', variable=role, value='commander').pack(side='left')
    ttk.Label(root, text='身分').grid(row=len(rows), column=0, sticky='w', padx=8)
    result = {}

    def ok():
        for k, e in fields.items():
            c[k] = e.get().strip()
        c['slot'] = c['slot'].upper()
        c['role'] = role.get()
        cfg['game']['game_dir'] = c.pop('game_dir', '')
        result['ok'] = True
        root.destroy()
    ttk.Button(root, text='開始', command=ok).grid(row=len(rows) + 1, column=1, sticky='e', padx=8, pady=8)
    root.bind('<Return>', lambda e: ok())
    root.mainloop()
    return bool(result.get('ok'))


# ---------------------------------------------------------------- 主程式

class App:
    def __init__(self, cfg, console=False):
        self.cfg = cfg
        c = cfg['connection']
        self.role = c.get('role', 'member')
        self.slot = c.get('slot', '').upper() or None
        self.name = c.get('name', '') or ('會長' if self.role == 'commander' else '隊員')
        mod_dir = find_mod_dir(cfg['game'].get('game_dir', '') if cfg.has_section('game') else '')
        self.bridge = GameBridge(mod_dir)
        self.link = Link(c.get('server', ''), c.get('room', ''), c.get('key', ''),
                         self.name, self.role, self.slot)
        self.reports = []  # (hotkey, text, kind)
        if cfg.has_section('reports'):
            for hk, val in cfg['reports'].items():
                text, _, kind = val.partition('|')
                self.reports.append((hk, text.strip(), (kind.strip() or 'info')))
        keys = cfg['keys'] if cfg.has_section('keys') else {}
        self.ack_key = keys.get('ack', 'ctrl+numpad0')
        self.quit_key = keys.get('quit', 'ctrl+alt+end')
        ov = cfg['overlay'] if cfg.has_section('overlay') else {}
        self.only_with_game = ov.get('only_when_game_focused', 'yes').lower() in ('1', 'yes', 'true', 'on')
        self.exit_with_game = ov.get('exit_with_game', 'yes').lower() in ('1', 'yes', 'true', 'on')
        self.watcher = GameWatcher()
        self._next_watch = 0
        self.last_cmd = None
        self.connected = False
        self.notice = ''
        self.console = console
        self.overlay = None
        self.mod_dir = mod_dir

    def run(self):
        self.bridge.write_inbox_test()
        self.link.start()
        bindings = [(self.ack_key, ('ack', None)), (self.quit_key, ('quit', None))]
        if self.role == 'member':
            bindings += [(hk, ('report', (text, kind))) for hk, text, kind in self.reports]
        start_hotkeys(bindings)
        if self.console:
            threading.Thread(target=self._console_input, daemon=True).start()
            while True:
                self.pump()
                time.sleep(0.1)
        else:
            self.overlay = Overlay(self.cfg, self.role)
            self._loop_tk()
            self.overlay.root.mainloop()

    def _loop_tk(self):
        self.pump()
        self.overlay.tick()
        now = time.time()
        if now >= self._next_watch:
            self._next_watch = now + 0.5
            fg = self.watcher.game_in_foreground()
            if self.only_with_game:
                self.overlay.set_visible(fg)
            if self.exit_with_game and self.watcher.game_exited():
                self.overlay.root.destroy()
                os._exit(0)
        self.overlay.root.after(100, self._loop_tk)

    def _console_input(self):
        print('主控台模式：輸入回報編號（1..%d）送出回報，輸入 a 回覆收到。' % len(self.reports))
        for line in sys.stdin:
            line = line.strip()
            if line == 'a':
                events.put(('hotkey', ('ack', None)))
            elif line.isdigit() and 1 <= int(line) <= len(self.reports):
                _, text, kind = self.reports[int(line) - 1]
                events.put(('hotkey', ('report', (text, kind))))

    # ---- 事件處理 ----
    def pump(self):
        while True:
            try:
                kind, data = events.get_nowait()
            except queue.Empty:
                break
            if kind == 'conn':
                self.connected = data
            elif kind == 'status':
                self.notice = data
                self.log(data)
            elif kind == 'msg':
                self.on_message(data)
            elif kind == 'hotkey':
                self.on_hotkey(*data)
        self.refresh_status()

    def on_message(self, m):
        t = m.get('type')
        if t == 'cmd':
            self.last_cmd = m
            target = '、'.join('全隊' if x == 'ALL' else ('全體 ' + x[6:] if x.startswith('GROUP:') else x)
                              for x in m.get('to', []))
            sub = '%s → %s　（%s 回覆收到）' % (m.get('from', '會長'), target, self.ack_key)
            self.ui_command(m.get('text', ''), sub)
            beep('cmd')
        elif t == 'report':
            grid = (' ' + m['grid']) if m.get('grid') else ''
            text = '%s%s　%s' % (m.get('slot') or '?', grid, m.get('text', ''))
            color = {'danger': '#ff6b6b', 'help': '#ffb020', 'enemy': '#c084fc',
                     'status': '#4ade80'}.get(m.get('kind'), '#e6edf3')
            self.ui_report(text, color)
            beep('report')
        elif t == 'cmd_sent':
            self.ui_report('已送出 → %s' % m.get('text', ''), '#60a5fa')
        elif t == 'ack':
            self.ui_report('%s 收到' % (m.get('slot') or '?'), '#4ade80')
        elif t == 'claimed':
            self.notice = '已認領位置 %s' % m.get('slot')
        elif t == 'error':
            self.notice = m.get('text', '')
            self.log(self.notice)

    def on_hotkey(self, action, arg):
        if action == 'quit':
            if self.overlay:
                self.overlay.root.destroy()
            os._exit(0)
        if action == 'ack':
            if self.role == 'member' and self.last_cmd:
                self.link.send({'type': 'ack', 'cmdId': self.last_cmd.get('id')})
                self.notice = '已回覆收到'
        elif action == 'report':
            text, kind = arg
            grid = self.bridge.position()
            ok = self.link.send({'type': 'report', 'text': text, 'kind': kind, 'grid': grid})
            self.notice = ('已回報：%s%s' % (text, ('（' + grid + '）') if grid else '')) if ok else '尚未連線，回報未送出'
            self.log(self.notice)

    # ---- 顯示 ----
    def ui_command(self, text, sub):
        if self.overlay:
            self.overlay.show_command(text, sub)
        self.log('【指令】%s　%s' % (text, sub))

    def ui_report(self, text, color):
        if self.overlay and self.role == 'commander':
            self.overlay.add_report(text, color)
        self.log('【回報】' + text)

    def refresh_status(self):
        probe = self.bridge.probe() or {}
        grid = self.bridge.position()
        parts = ['WarComms v' + VERSION,
                 '● 已連線' if self.connected else '○ 未連線',
                 '身分：' + ('會長' if self.role == 'commander' else '隊員 ' + (self.slot or '未選位置')),
                 '格位：' + (grid or '—')]
        if not self.mod_dir:
            parts.append('找不到遊戲內模組資料夾（請檢查 game_dir）')
        elif probe:
            parts.append('讀檔測試：' + ('成功' if probe.get('readExternal') else '失敗'))
        if self.notice:
            parts.append(self.notice)
        text = '　'.join(parts)
        if self.overlay:
            self.overlay.set_status(text)

    def log(self, text):
        if self.console:
            print(time.strftime('%H:%M:%S'), text, flush=True)


def main():
    ap = argparse.ArgumentParser(description='WarComms 夥伴程式')
    ap.add_argument('--console', action='store_true', help='不開疊加層，只在主控台顯示（測試用）')
    ap.add_argument('--no-dialog', action='store_true', help='略過啟動對話框，直接用 config.ini')
    args = ap.parse_args()
    cfg = load_config()
    for sec in ('connection', 'game', 'keys', 'reports', 'overlay'):
        if not cfg.has_section(sec):
            cfg.add_section(sec)
    if not args.no_dialog and not args.console:
        if not setup_dialog(cfg):
            return
        save_config(cfg)
    if not cfg['connection'].get('server') or not cfg['connection'].get('room'):
        print('請填寫伺服器網址與房號')
        return
    App(cfg, console=args.console).run()


if __name__ == '__main__':
    main()
