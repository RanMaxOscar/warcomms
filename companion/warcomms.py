#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WarComms 夥伴程式

在每位成員的電腦上執行，負責：
  - 連上雲端房間（Cloudflare Worker），收發狀態回報
  - 讀取遊戲內模組寫出的 position.json，回報時自動附上自己的格位
  - 用全域快捷鍵，或直接點遊戲畫面上的按鈕送出回報（不攔截遊戲、不讀遊戲記憶體）
  - 從畫面左下角自己的血條算出剩餘血量，低於設定的百分比時自動回報（可關閉）
  - 把同房間所有人的回報直接顯示在遊戲畫面上（不分指揮或隊員）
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
import re
import sys
import socket
import ssl
import threading
import time

try:
    import websocket  # websocket-client
except ImportError:
    print('缺少套件，請先執行：pip install websocket-client')
    sys.exit(1)

import hpwatch

IS_WIN = sys.platform == 'win32'
if getattr(sys, 'frozen', False):  # PyInstaller 打包後：設定檔放在 exe 旁邊
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, 'config.ini')
VERSION = '0.9.0'

events = queue.Queue()   # 背景執行緒 → 介面執行緒


# ---------------------------------------------------------------- 設定

DEFAULT_CONFIG = r'''; WarComms 夥伴程式設定檔
; 第一次執行會自動複製成 config.ini，之後改 config.ini 即可。
; 啟動時會跳出對話框讓你確認房號、密碼與暱稱，所以不用每次手動改這裡。

[connection]
; 部署 Cloudflare Worker 後得到的網址
server = https://warcomms.scc-cw.workers.dev
room = CLAN01
key =
name =

[game]
; 戰艦世界安裝資料夾（裡面有 bin 資料夾的那一層）
game_dir = C:\Games\World_of_Warships

[keys]
; 關閉 WarComms
quit = ctrl+alt+end
; 進入／離開「調整文字位置」模式
layout = ctrl+alt+home

[reports]
; 格式：快捷鍵 = 回報內容 | 類型
; 同時決定遊戲畫面上的回報按鈕：這裡有幾行就有幾顆按鈕，順序相同
; 類型決定樣式：request（請求，橘底白字）、ack（收到，綠底白字）；其餘只有左側色條不同：
; danger（紅）、help（橘）、enemy（紫）、status（綠）、info（白）
; 可用按鍵：ctrl / alt / shift + numpad0-9、f1-f24、字母、數字、insert、home…
; 注意：避開遊戲本身用到的按鍵組合。
ctrl+numpad1 = 我閒置了，請求指令 | request
ctrl+numpad2 = 收到，滄影 | ack

[auto_report]
; 自動回報自己的血量：從畫面左下角自己船隻的血條算出百分比，到達門檻時送出一則回報（yes / no）
enabled = yes
; 血量到達這些百分比（±5% 以內）時回報門檻值，用逗號分隔
thresholds = 75, 50, 25
; 回報內容，{percent} 會換成百分比
text = 我血剩 {percent}%
; 遊戲介面縮放倍率：auto 會自動尋找，找不到時可填 1、1.25、1.5 等數字
hp_scale = auto

[overlay]
; 只在遊戲視窗位於前景時顯示疊加層（yes / no）
only_when_game_focused = yes
; 遊戲關閉時自動結束 WarComms（yes / no）
exit_with_game = yes
status_font_size = 12
; 回報在畫面上保留的秒數與字級
report_seconds = 40
report_font_size = 16
; 回報按鈕：是否顯示（yes / no）、字級、不透明度（0.3~1）
show_buttons = yes
buttons_font_size = 12
buttons_opacity = 0.8
font = Microsoft JhengHei
; 文字顏色
color = #ffd54a
; 各區塊位置（0~1，相對螢幕寬高）；建議用「調整文字位置」模式直接拖曳
reports_pos = 0.78,0.30
buttons_pos = 0.004,0.38
status_pos = 0.004,0.004
hp_pos = 0.004,0.30
; 友軍血量面板（需要遊戲內模組）：all（顯示）、off（關閉）
show_hp_panel = off
hp_font_size = 13
'''

# 以前版本的預設回報，升級時換成新的內容
OLD_REPORTS = {
    ('ctrl+numpad1', '我被雷達了 | danger'),
    ('ctrl+numpad2', '我被偵測了 | danger'),
    ('ctrl+numpad3', '需要支援 | help'),
    ('ctrl+numpad4', '前方發現 DD | enemy'),
    ('ctrl+numpad5', '前方發現 BB／CA | enemy'),
    ('ctrl+numpad6', '我血量低，準備撤 | help'),
    ('ctrl+numpad7', '我已就位 | status'),
    ('ctrl+numpad8', '敵方開煙 | enemy'),
    ('ctrl+numpad1', '我要推進，請求許可 | request'),
    ('ctrl+numpad2', '我想開雷達，請求許可 | request'),
    ('ctrl+numpad3', '我閒置了，請求指令 | request'),
    ('ctrl+numpad4', '我被集火 | danger'),
    ('ctrl+numpad5', '我被長亮 | danger'),
    ('ctrl+numpad6', '收到，滄影 | status'),
    ('ctrl+numpad7', '撤退 | status'),
}

DEFAULT_SERVER = 'https://warcomms.scc-cw.workers.dev'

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
    # 指令、身分與位置都已移除，清掉舊版設定檔留下的項目
    cfg.remove_section('commands')
    if cfg.has_section('keys'):
        cfg.remove_option('keys', 'ack')
    if cfg.has_section('connection'):
        cfg.remove_option('connection', 'role')
        cfg.remove_option('connection', 'slot')
    if cfg.has_section('auto_report'):   # v0.5 依顏色回報的設定
        cfg.remove_option('auto_report', 'yellow')
        cfg.remove_option('auto_report', 'red')
        if cfg['auto_report'].get('thresholds') == '60, 40, 10':   # v0.6.0 的預設值，自己改過的不動
            cfg.remove_option('auto_report', 'thresholds')
    # 舊版設定檔缺少的區段，用內建預設補上
    defaults = configparser.ConfigParser(interpolation=None)
    defaults.optionxform = str
    defaults.read_string(DEFAULT_CONFIG)
    for sec in defaults.sections():
        if not cfg.has_section(sec):
            cfg.add_section(sec)
            for k, v in defaults[sec].items():
                cfg[sec][k] = v
        elif sec == 'auto_report':
            for k, v in defaults[sec].items():
                cfg[sec].setdefault(k, v)
    # 舊的預設回報換成新的；使用者自己改過的那幾行保留
    old = [k for k, v in cfg['reports'].items() if (k, v) in OLD_REPORTS]
    if old:
        for k in old:
            cfg.remove_option('reports', k)
        custom = dict(cfg['reports'])
        cfg['reports'] = {**defaults['reports'], **custom}
    if cfg.has_section('game'):
        gd = cfg['game'].get('game_dir', '')
        if not os.path.isdir(os.path.join(gd, 'bin')):
            found = guess_game_dir()
            if found:
                cfg['game']['game_dir'] = found
    return cfg


def is_on(value):
    return value.strip().lower() in ('1', 'yes', 'true', 'on', 'all')


def save_config(cfg):
    with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
        cfg.write(f)


# ---------------------------------------------------------------- 遊戲模組資料夾

def _resource(*parts):
    """打包後的內嵌檔案位置（PyInstaller 的 _MEIPASS），開發時則是程式庫內的路徑。"""
    base = getattr(sys, '_MEIPASS', None)
    if base:
        return os.path.join(base, *parts)
    return os.path.join(HERE, '..', *parts)


def latest_build_dir(game_dir):
    """<game_dir>/bin/ 底下數字最大、且有 res_mods 的資料夾。"""
    if not game_dir:
        return None
    best, best_no = None, -1
    for p in glob.glob(os.path.join(game_dir, 'bin', '*')):
        name = os.path.basename(p)
        if name.isdigit() and os.path.isdir(os.path.join(p, 'res_mods')) and int(name) > best_no:
            best, best_no = p, int(name)
    return best


def install_mod(game_dir):
    """自動把遊戲內模組放到最新版本資料夾，並補上 PnFModsLoader.py（空的啟用標記檔）。
    回傳 (模組資料夾, 訊息)。遊戲需在安裝後重新啟動才會載入模組。"""
    build = latest_build_dir(game_dir)
    if not build:
        return None, '找不到遊戲資料夾（請確認遊戲資料夾設定）'
    res_mods = os.path.join(build, 'res_mods')
    mod_dir = os.path.join(res_mods, 'PnFMods', 'WarComms')
    notes = []
    try:
        os.makedirs(mod_dir, exist_ok=True)
        loader = os.path.join(res_mods, 'PnFModsLoader.py')
        if not os.path.exists(loader):
            open(loader, 'w').close()
            notes.append('已建立 PnFModsLoader.py')
        src = _resource('mod', 'Main.py')
        if not os.path.exists(src):
            src = _resource('mod', 'PnFMods', 'WarComms', 'Main.py')
        dst = os.path.join(mod_dir, 'Main.py')
        if os.path.exists(src):
            with open(src, 'rb') as f:
                data = f.read()
            old = None
            if os.path.exists(dst):
                with open(dst, 'rb') as f:
                    old = f.read()
            if old != data:
                with open(dst, 'wb') as f:
                    f.write(data)
                notes.append('已安裝／更新遊戲內模組')
    except OSError as e:
        return mod_dir if os.path.isdir(mod_dir) else None, '無法寫入遊戲資料夾：%s' % e
    msg = ''
    if notes:
        msg = '、'.join(notes) + '（若遊戲已開啟，請重新啟動遊戲）'
    return mod_dir, msg


def find_mod_dir(game_dir):
    build = latest_build_dir(game_dir)
    if not build:
        return None
    d = os.path.join(build, 'res_mods', 'PnFMods', 'WarComms')
    return d if os.path.isdir(d) else None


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

    def team(self):
        """友軍血量清單；不在戰鬥中或資料過舊（> 3 秒）回傳 None。"""
        t = self._read_json('team.json')
        if not t or not t.get('inBattle'):
            return None
        if time.time() - float(t.get('ts') or 0) > 3:
            return None
        return t.get('allies') or []


# ---------------------------------------------------------------- 雲端連線

def clean_server(text):
    """整理使用者填的伺服器網址：補上 https://，去掉主機後面多餘的路徑（例如舊的網頁位址）。"""
    text = text.strip()
    if text and '://' not in text:
        text = 'https://' + text
    m = re.match(r'(https?://(?:[^/\s]+\.[^/\s]+|localhost(?::\d+)?))(?:/|$)', text, re.I)
    return m.group(1) if m else ''


def connection_problem(server, room):
    """房號或網址填錯時回傳說明文字，沒問題則回傳空字串。規則需和雲端一致。"""
    if not clean_server(server):
        return '伺服器網址不正確，應該像 https://warcomms.scc-cw.workers.dev'
    if not room:
        return '請填寫房號'
    if not re.fullmatch(r'[A-Za-z0-9_-]{3,32}', room):
        return '房號只能用英文、數字、- 和 _，長度 3～32 個字，不能有中文或空格'
    return ''


def ssl_context():
    """系統憑證再加上內建的 certifi：有些 Windows 缺少根憑證，只靠系統的會連不上。"""
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        pass
    return context


def network_problem(error, server):
    """沒有連到雲端時，依錯誤種類說明原因。"""
    host = server.split('://')[-1]
    if isinstance(error, (socket.gaierror, websocket.WebSocketAddressException)):
        reason = '查不到 %s，請檢查網路，或把 DNS 改成 1.1.1.1' % host
    elif isinstance(error, ssl.SSLCertVerificationError):
        reason = '安全憑證驗證失敗，請檢查電腦日期時間，或防毒軟體的 HTTPS 掃描'
    elif isinstance(error, (TimeoutError, websocket.WebSocketTimeoutException)):
        reason = '連線逾時，請檢查網路、防火牆或 VPN'
    elif isinstance(error, (ConnectionError, ssl.SSLError, websocket.WebSocketConnectionClosedException)):
        reason = '連線被中斷，請檢查防毒軟體、防火牆或 VPN'
    else:
        reason = '請檢查網路'
    code = getattr(error, 'winerror', None) or getattr(error, 'errno', None)
    return '連不上雲端：%s（%s%s），稍後自動重試' % (reason, type(error).__name__, ' %s' % code if code else '')


class Link:
    def __init__(self, server, room, key, name):
        server = clean_server(server)
        base = server
        if base.startswith('https://'):
            base = 'wss://' + base[8:]
        elif base.startswith('http://'):
            base = 'ws://' + base[7:]
        from urllib.parse import urlencode
        q = urlencode({'key': key, 'name': name})
        self.server = server
        self.url = '%s/ws/%s?%s' % (base, room.upper(), q)
        self.room, self.key = room.upper(), key
        self.name = name
        self.ws = None
        self.connected = False
        self._stop = False
        self._retry = 2   # 下次重連前等待的秒數；連不上時逐次拉長，避免浪費雲端額度

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        sslopt = {'context': ssl_context()}
        while not self._stop:
            self.ws = websocket.WebSocketApp(
                self.url,
                on_open=self._on_open,
                on_message=self._on_message,
                on_close=self._on_close,
                on_error=self._on_error)
            self.ws.run_forever(ping_interval=20, ping_timeout=10, sslopt=sslopt)
            self.connected = False
            events.put(('conn', False))
            if self._stop:
                break
            time.sleep(self._retry)
            self._retry = min(self._retry * 2, 60)

    def _on_open(self, ws):
        self.connected = True
        self._retry = 2
        events.put(('conn', True))

    def _on_close(self, ws, code, msg):
        self.connected = False
        events.put(('conn', False))

    def _on_error(self, ws, error):
        code = getattr(error, 'status_code', None)
        if code in (403, 404):
            self._stop = True   # 再試也不會成功
            events.put(('conn_error', '房間密碼錯誤，請結束 WarComms 後重新輸入' if code == 403
                        else '找不到房間，請結束 WarComms 後檢查房號'))
        elif code:
            events.put(('conn_error', '雲端暫時無法使用（代碼 %s），稍後自動重試' % code))
        else:
            events.put(('conn_error', network_problem(error, self.server)))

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
        self.window = None    # 遊戲在前景時的視窗代碼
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
            self.window = None
            return False
        pid, exe = self._exe_of_window(hwnd)
        if GAME_EXE_KEYWORD in os.path.basename(exe).lower():
            if pid != self.pid:
                self._track(pid)
            self.seen = True
            self.window = hwnd
            return True
        self.window = None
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

# 有底色的醒目回報：類型 → (底色, 快消失前的字色)，文字一律白色
BOXES = {'hp': ('#d32f2f', '#f0b4b4'), 'request': ('#d9580a', '#f7cfb0'), 'ack': ('#2e7d32', '#b9d8ba')}
KIND_COLORS = {'hp': '#ffffff', 'request': '#ff8a1f', 'ack': '#22c55e', 'danger': '#ef4444', 'help': '#f59e0b', 'enemy': '#a855f7', 'status': '#22c55e'}


def kind_color(kind):
    return KIND_COLORS.get(kind, '#e6edf3')


GWL_EXSTYLE = -20
WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW, WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x20, 0x80, 0x80000, 0x08000000


def window_handle(win):
    """tkinter 視窗的最外層 HWND（Windows）。"""
    import ctypes
    from ctypes import wintypes
    get_parent = ctypes.windll.user32.GetParent
    get_parent.argtypes, get_parent.restype = [wintypes.HWND], wintypes.HWND
    return get_parent(win.winfo_id()) or win.winfo_id()


def change_exstyle(win, add=0, remove=0):
    if not IS_WIN:
        return
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    hwnd = window_handle(win)
    style = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    u32.SetWindowLongW(hwnd, GWL_EXSTYLE, (style | add) & ~remove)


class ReportPanel:
    """遊戲畫面上的回報按鈕。

    獨立的小視窗：疊加層本身會讓滑鼠穿透，只有這塊能點。
    設定為不取得焦點，所以點按鈕時遊戲仍在前景。戰鬥中按住 Ctrl 叫出游標即可點選。"""
    BG = '#101418'
    ROW = '#1a2129'
    HOVER = '#2c3a4a'
    REPEAT_GUARD = 0.8   # 同一顆按鈕在這段時間內的連點只算一次

    def __init__(self, overlay, reports, on_report):
        """reports: list of (快捷鍵, 內容, 類型)；on_report(text, kind)。"""
        tk = overlay.tk
        self.overlay, self.on_report = overlay, on_report
        ov = overlay.cfg['overlay']
        size = int(ov.get('buttons_font_size', '12'))
        self.color = overlay.color
        self.win = tk.Toplevel(overlay.root)
        self.win.withdraw()  # 排好位置才顯示，避免先閃在左上角
        self.win.title('WarComms 回報')
        self.win.overrideredirect(True)
        self.win.attributes('-topmost', True)
        self.win.attributes('-alpha', min(max(float(ov.get('buttons_opacity', '0.8')), 0.3), 1.0))
        self.win.configure(bg=self.BG)
        self.collapsed = ov.get('buttons_collapsed', 'no') == 'yes'
        self.rows = {}        # 內容 → (列, 內容標籤)
        self._last_click = {}
        self._drag = None

        self.header = tk.Label(self.win, fg=self.color, bg=self.BG, anchor='w', padx=8, pady=3,
                               font=(overlay.font, size, 'bold'))
        self.header.pack(fill='x')
        self.body = tk.Frame(self.win, bg=self.BG)
        for hk, text, kind in reports:
            row = tk.Frame(self.body, bg=self.ROW)
            row.pack(fill='x', padx=3, pady=(0, 3))
            tk.Frame(row, bg=kind_color(kind), width=4).pack(side='left', fill='y')
            label = tk.Label(row, text=text, fg=self.color, bg=self.ROW, anchor='w', padx=8, pady=4,
                             font=(overlay.font, size, 'bold'))
            label.pack(side='left', fill='x', expand=True)
            hint = tk.Label(row, text=short_hotkey(hk), fg='#8b98a5', bg=self.ROW, padx=6,
                            font=(overlay.font, max(size - 3, 8)))
            hint.pack(side='right')
            self.rows[text] = (row, label, hint)
            for w in (row, label, hint):
                w.bind('<ButtonRelease-1>', lambda e, t=text, k=kind: self._click(t, k))
                w.bind('<Enter>', lambda e, t=text: self._paint(t, self.HOVER))
                w.bind('<Leave>', lambda e, t=text: self._paint(t, self.ROW))
        self.header.bind('<ButtonRelease-1>', self._toggle)
        # 綁在視窗上，底下所有元件都會收到，調整位置時整塊都能拖
        self.win.bind('<ButtonPress-1>', self._press)
        self.win.bind('<B1-Motion>', self._motion)
        self._refresh()
        x, y = overlay._parse_pos(ov.get('buttons_pos', '0.004,0.38'))
        self._place(x * overlay.sw, y * overlay.sh)
        self.win.deiconify()
        self.win.lift()  # 要在全螢幕的疊加層之上才點得到
        self.win.after(200, lambda: change_exstyle(self.win, add=WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW))

    def _place(self, x, y):
        """放到指定位置，並保證整塊都在螢幕內。"""
        self.win.update_idletasks()
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        x = min(max(int(x), 0), max(self.overlay.sw - w, 0))
        y = min(max(int(y), 0), max(self.overlay.sh - h, 0))
        self.win.geometry('%dx%d+%d+%d' % (w, h, x, y))
        self.pos = (x, y)

    def _refresh(self):
        if self.overlay.layout_mode:
            title = '拖曳調整按鈕位置'
        else:
            title = '回報 ▸' if self.collapsed else '回報 ▾'
        self.header.config(text=title)
        if self.collapsed and not self.overlay.layout_mode:
            self.body.pack_forget()
        else:
            self.body.pack(fill='x')

    def _toggle(self, event=None):
        if self.overlay.layout_mode:
            return
        self.collapsed = not self.collapsed
        self.overlay.cfg['overlay']['buttons_collapsed'] = 'yes' if self.collapsed else 'no'
        save_config(self.overlay.cfg)
        self._refresh()
        self._place(*self.pos)

    def _click(self, text, kind):
        if self.overlay.layout_mode:
            return
        now = time.time()
        if now - self._last_click.get(text, 0) < self.REPEAT_GUARD:
            return
        self._last_click[text] = now
        self.on_report(text, kind)

    def _paint(self, text, color):
        for w in self.rows[text]:
            w.config(bg=color)

    def flash(self, text, ok):
        """送出後在該按鈕（收合時在標題）短暫顯示結果；快捷鍵回報也會顯示。"""
        note, color = ('✓ 已送出', '#4ade80') if ok else ('✕ 未送出', '#ff6b6b')
        if self.collapsed or text not in self.rows:
            self.header.config(text='%s　%s' % (note, text), fg=color)
            self._place(*self.pos)
            self.header.after(1200, self._end_header_flash)
        else:
            hint = self.rows[text][2]
            if not hasattr(hint, 'original'):
                hint.original = (hint.cget('text'), hint.cget('fg'))
            hint.config(text=note, fg=color)
            hint.after(1200, lambda: hint.config(text=hint.original[0], fg=hint.original[1]))

    def _end_header_flash(self):
        self.header.config(fg=self.color)
        self._refresh()
        self._place(*self.pos)

    def _press(self, e):
        self._drag = (e.x_root - self.pos[0], e.y_root - self.pos[1]) if self.overlay.layout_mode else None

    def _motion(self, e):
        if self._drag:
            self._place(e.x_root - self._drag[0], e.y_root - self._drag[1])

    def set_layout_mode(self, on):
        self._refresh()
        self._place(*self.pos)
        self._drag = None
        if on:
            self.win.lift()
        else:
            self.overlay.cfg['overlay']['buttons_pos'] = '%.4f,%.4f' % (
                self.pos[0] / self.overlay.sw, self.pos[1] / self.overlay.sh)

    def set_visible(self, visible):
        if visible:
            self.win.deiconify()
            self.win.attributes('-topmost', True)
            self.win.lift()
            # 重新顯示時 tkinter 可能重設視窗樣式
            change_exstyle(self.win, add=WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        else:
            self.win.withdraw()


def short_hotkey(text):
    """'ctrl+numpad1' → 'Ctrl+數字鍵1'。"""
    names = {'ctrl': 'Ctrl', 'control': 'Ctrl', 'alt': 'Alt', 'shift': 'Shift', 'win': 'Win'}
    out = []
    for part in text.lower().replace(' ', '').split('+'):
        out.append(names.get(part) or ('數字鍵' + part[6:] if part.startswith('numpad') else part.upper()))
    return '+'.join(out)


class Overlay:
    TRANSPARENT = '#010203'
    BOX = '#101418'

    def __init__(self, cfg):
        import tkinter as tk
        self.tk = tk
        self.cfg = cfg
        ov = cfg['overlay']
        self.report_seconds = float(ov.get('report_seconds', '40'))
        self.color = ov.get('color', '#ffd54a')        # 所有文字統一顏色
        self.font = ov.get('font', 'Microsoft JhengHei')
        self.report_font_size = int(ov.get('report_font_size', '16'))
        self.root = tk.Tk()
        self.root.title('WarComms')
        self.root.overrideredirect(True)
        self.root.attributes('-topmost', True)
        self.sw, self.sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry('%dx%d+0+0' % (self.sw, self.sh))
        bg = self.TRANSPARENT
        self.root.configure(bg=bg)
        if IS_WIN:
            self.root.attributes('-transparentcolor', bg)
        else:
            self.root.attributes('-alpha', 0.85)
        self.layout_mode = False
        self.show_hp = False
        self._visible = True

        # 回報按鈕（由 add_buttons 建立）
        self.panel = None
        # 回報清單
        self.report_frame = tk.Frame(self.root, bg=bg)
        self.report_rows = []
        self.report_hint = None

        # 友軍血量面板
        self.hp_label = tk.Label(self.root, text='', fg=self.color, bg=bg, justify='left', anchor='nw',
                                 font=(self.font, int(ov.get('hp_font_size', '13')), 'bold'))
        # 狀態列（維持黑底白字）
        self.status = tk.Label(self.root, text='', fg=ov.get('status_color', '#e6edf3'), bg=self.BOX, padx=8, pady=2,
                               font=(self.font, int(ov.get('status_font_size', '12'))),
                               justify='left', anchor='w')

        self._drag_handlers = {}
        # 各區塊位置：錨點的相對座標（可拖曳，存回 config.ini）
        self.items = {
            'reports_pos': (self.report_frame, 'nw', ov.get('reports_pos', '0.78,0.30')),
            'status_pos': (self.status, 'nw', ov.get('status_pos', '0.004,0.004')),
            'hp_pos': (self.hp_label, 'nw', ov.get('hp_pos', '0.004,0.30')),
        }
        for key, (w, anchor, pos) in self.items.items():
            x, y = self._parse_pos(pos)
            w.place(relx=x, rely=y, anchor=anchor)
            self._bind_drag(w, key)

        # 調整模式的控制列
        self.bar = tk.Frame(self.root, bg=self.BOX)
        tk.Label(self.bar, text='拖曳畫面上的區塊來調整位置', fg=self.color, bg=self.BOX,
                 font=(self.font, 12)).pack(side='left', padx=10, pady=6)
        tk.Button(self.bar, text='完成', command=self.toggle_layout, font=(self.font, 11)).pack(side='left', padx=4)
        tk.Button(self.bar, text='結束 WarComms', command=self.request_quit,
                  font=(self.font, 11)).pack(side='left', padx=4)
        self.quit_requested = False

        if IS_WIN:
            self.root.after(200, lambda: self._set_click_through(True))

    @staticmethod
    def _parse_pos(text):
        try:
            x, y = [float(v) for v in text.split(',')]
            return min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)
        except ValueError:
            return 0.5, 0.5

    def add_buttons(self, reports, on_report):
        self.panel = ReportPanel(self, reports, on_report)

    # ---- 滑鼠穿透 ----
    def _set_click_through(self, on):
        """on=True：滑鼠點擊穿透疊加層，不影響遊戲；調整位置時關閉。"""
        change_exstyle(self.root, add=WS_EX_LAYERED | WS_EX_TOOLWINDOW | (WS_EX_TRANSPARENT if on else 0),
                       remove=0 if on else WS_EX_TRANSPARENT)

    # ---- 拖曳 ----
    def _bind_drag(self, widget, key):
        def press(e, w=widget):
            if not self.layout_mode:
                return
            info = w.place_info()
            ax = float(info.get('relx', 0)) * self.sw
            ay = float(info.get('rely', 0)) * self.sh
            self._drag = (key, e.x_root - ax, e.y_root - ay)

        def motion(e, w=widget):
            if not self.layout_mode or not getattr(self, '_drag', None) or self._drag[0] != key:
                return
            _, dx, dy = self._drag
            x = min(max((e.x_root - dx) / self.sw, 0.0), 1.0)
            y = min(max((e.y_root - dy) / self.sh, 0.0), 1.0)
            w.place_configure(relx=x, rely=y)

        self._drag_handlers[key] = (press, motion)
        for w in [widget] + list(widget.winfo_children()):
            w.bind('<ButtonPress-1>', press)
            w.bind('<B1-Motion>', motion)

    def toggle_layout(self):
        self.layout_mode = not self.layout_mode
        if self.layout_mode:
            self.set_visible(True, force=True)
            self.report_hint = self.tk.Label(self.report_frame, text='（回報清單位置）', fg=self.color,
                                             bg=self.BOX, font=(self.font, 14, 'bold'), padx=6)
            self.report_hint.pack(anchor='w')
            self.report_frame.config(bg=self.BOX)
            self._bind_drag(self.report_frame, 'reports_pos')
            self._saved_hp = self.hp_label.cget('text')
            if self.show_hp:
                self.hp_label.config(text=self._saved_hp or '（血量面板位置）\n85%  隊友A\n40%  隊友B', bg=self.BOX)
            self.bar.place(relx=0.5, rely=0.5, anchor='center')
            self._set_click_through(False)
            if self.panel:
                self.panel.set_layout_mode(True)
        else:
            self.bar.place_forget()
            if self.report_hint:
                self.report_hint.destroy()
                self.report_hint = None
            t = self.TRANSPARENT
            for w in (self.report_frame, self.hp_label):
                w.config(bg=t)
            self.hp_label.config(text=self._saved_hp)
            if self.panel:
                self.panel.set_layout_mode(False)
            for key, (w, _, _) in self.items.items():
                info = w.place_info()
                self.cfg['overlay'][key] = '%.4f,%.4f' % (float(info['relx']), float(info['rely']))
            save_config(self.cfg)
            self._set_click_through(True)

    def request_quit(self):
        self.quit_requested = True

    # ---- 內容 ----
    def set_visible(self, visible, force=False):
        if self.layout_mode and not force:
            return
        if visible != self._visible:
            self._visible = visible
            if visible:
                self.root.deiconify()
                self.root.attributes('-topmost', True)
            else:
                self.root.withdraw()
            if self.panel:
                self.panel.set_visible(visible)

    def add_report(self, meta, text, kind):
        """回報卡：左側類型色條、小字時間與位置、大字內容；新的在最上面。

        一般回報是無底黃字；自動血量是紅底白字、請求是橘底白字、
        收到是綠底白字，一眼就能分開。"""
        box = BOXES.get(kind)
        bg, fg = (box[0], '#ffffff') if box else (self.TRANSPARENT, self.color)
        dim = box[1] if box else '#8f7a35'
        row = self.tk.Frame(self.report_frame, bg=bg)
        self.tk.Frame(row, bg='#ffffff' if box else kind_color(kind), width=5).pack(side='left', fill='y')
        labels = [
            self.tk.Label(row, text=meta, fg=fg, bg=bg, anchor='w', padx=8, pady=0,
                          font=(self.font, max(self.report_font_size - 5, 9), 'bold')),
            self.tk.Label(row, text=text, fg=fg, bg=bg, anchor='w', padx=8, pady=0, justify='left',
                          wraplength=int(self.sw * 0.3), font=(self.font, self.report_font_size, 'bold')),
        ]
        for lbl in labels:
            lbl.pack(anchor='w', fill='x')
        first = self.report_rows[-1][1] if self.report_rows else None
        row.pack(anchor='w', fill='x', pady=(0, 6), **({'before': first} if first else {}))
        self._drag_children(row)
        self.report_rows.append((time.time(), row, labels, dim))
        while len(self.report_rows) > 8:
            self.report_rows.pop(0)[1].destroy()

    def _drag_children(self, row):
        """調整位置時，按在回報卡上也能拖動整個清單。"""
        for w in [row] + list(row.winfo_children()):
            w.bind('<ButtonPress-1>', self._drag_handlers['reports_pos'][0])
            w.bind('<B1-Motion>', self._drag_handlers['reports_pos'][1])

    def set_status(self, text):
        self.status.config(text=text)

    def set_hp(self, text):
        if not self.layout_mode and self.hp_label.cget('text') != text:
            self.hp_label.config(text=text)

    def tick(self):
        now = time.time()
        keep = []
        for t, row, labels, dim in self.report_rows:
            age = now - t
            if age > self.report_seconds:
                row.destroy()
                continue
            if age > self.report_seconds * 0.7:  # 快消失前先變暗，一眼分得出新舊
                for lbl in labels:
                    lbl.config(fg=dim)
            keep.append((t, row, labels, dim))
        self.report_rows = keep


def start_tray(on_layout, on_quit):
    """系統匣圖示：右鍵選單有「調整文字位置」與「結束」。"""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(255, 213, 74, 255))
    d.text((22, 22), 'W', fill=(16, 20, 24, 255))
    icon = pystray.Icon('WarComms', img, 'WarComms v' + VERSION, menu=pystray.Menu(
        pystray.MenuItem('調整文字位置', lambda i, it: on_layout(), default=True),
        pystray.MenuItem('結束 WarComms', lambda i, it: on_quit())))
    threading.Thread(target=icon.run, daemon=True).start()
    return icon


def beep(kind='info'):
    if not IS_WIN:
        print('\a', end='', flush=True)
        return

    def play():
        try:
            import winsound
            winsound.Beep(880 if kind in ('danger', 'help', 'hp', 'request') else 660, 120)
        except Exception:
            pass  # 沒有音效裝置時不影響使用
    # Beep 會卡住呼叫端，放到背景執行緒避免連續回報時畫面停頓
    threading.Thread(target=play, daemon=True).start()


# ---------------------------------------------------------------- 啟動對話框

def setup_dialog(cfg):
    """每次啟動讓使用者確認房號、密碼與暱稱。"""
    import tkinter as tk
    from tkinter import ttk
    c = cfg['connection']
    c['game_dir'] = cfg['game'].get('game_dir', '')
    root = tk.Tk()
    root.title('WarComms 夥伴程式 v' + VERSION)
    root.attributes('-topmost', True)
    fields = {}
    # 網址不再讓使用者填；設定檔裡的若是壞的就換回預設值
    c['server'] = clean_server(c.get('server', '')) or DEFAULT_SERVER
    rows = [('room', '房號（3～32 個英文或數字）'), ('key', '房間密碼'), ('name', '暱稱'),
            ('game_dir', '遊戲資料夾（含 bin 的那層）')]
    for i, (k, label) in enumerate(rows):
        ttk.Label(root, text=label).grid(row=i, column=0, sticky='w', padx=8, pady=4)
        e = ttk.Entry(root, width=44, show='*' if k == 'key' else '')
        e.insert(0, c.get(k, ''))
        e.grid(row=i, column=1, padx=8, pady=4)
        fields[k] = e
    auto = tk.BooleanVar(value=is_on(cfg['auto_report'].get('enabled', 'yes')))
    levels = '、'.join('%d%%' % t for t in hpwatch.parse_thresholds(cfg['auto_report'].get('thresholds', '')))
    ttk.Checkbutton(root, text='血量剩 %s 時自動回報' % levels, variable=auto).grid(
        row=len(rows), column=1, sticky='w', padx=8, pady=4)
    problem = tk.Label(root, text='', fg='#c62828', wraplength=520, justify='left')
    result = {}

    def ok():
        text = connection_problem(c['server'], fields['room'].get().strip())
        if not text and not fields['name'].get().strip():
            text = '請填寫暱稱，大家才知道是誰回報的'
        if text:
            problem.config(text=text)
            problem.grid(row=len(rows) + 1, column=0, columnspan=2, sticky='w', padx=8)
            return
        cfg['auto_report']['enabled'] = 'yes' if auto.get() else 'no'
        for k, e in fields.items():
            c[k] = e.get().strip()
        cfg['game']['game_dir'] = c.pop('game_dir', '')
        result['ok'] = True
        root.destroy()
    ttk.Button(root, text='開始', command=ok).grid(row=len(rows) + 2, column=1, sticky='e', padx=8, pady=8)
    root.bind('<Return>', lambda e: ok())
    root.mainloop()
    return bool(result.get('ok'))


# ---------------------------------------------------------------- 主程式

class App:
    def __init__(self, cfg, console=False):
        self.cfg = cfg
        c = cfg['connection']
        self.name = c.get('name', '') or '隊員'
        self.game_dir = cfg['game'].get('game_dir', '') if cfg.has_section('game') else ''
        mod_dir, install_msg = install_mod(cfg['game'].get('game_dir', '') if cfg.has_section('game') else '')
        self.bridge = GameBridge(mod_dir)
        self.link = Link(c.get('server', ''), c.get('room', ''), c.get('key', ''),
                         self.name)
        self.reports = []  # (hotkey, text, kind)
        if cfg.has_section('reports'):
            for hk, val in cfg['reports'].items():
                text, _, kind = val.partition('|')
                self.reports.append((hk, text.strip(), (kind.strip() or 'info')))
        self.hp_watch = None
        self.hp_waiting = []   # 存疑的血量回報：(時間, 百分比)，等一下再和隊友的回報核對
        self.hp_heard = []     # 隊友最近的血量回報：(時間, 百分比)
        auto = cfg['auto_report'] if cfg.has_section('auto_report') else {}
        self.hp_text = auto.get('text', '').strip() or '我血剩 {percent}%'
        self.auto_hp = is_on(auto.get('enabled', 'yes'))
        keys = cfg['keys'] if cfg.has_section('keys') else {}
        self.quit_key = keys.get('quit', 'ctrl+alt+end')
        self.layout_key = keys.get('layout', 'ctrl+alt+home')
        ov = cfg['overlay'] if cfg.has_section('overlay') else {}
        self.only_with_game = is_on(ov.get('only_when_game_focused', 'yes'))
        self.exit_with_game = is_on(ov.get('exit_with_game', 'yes'))
        self.show_hp = is_on(ov.get('show_hp_panel', 'off'))
        self.watcher = GameWatcher()
        self._next_watch = 0
        self.show_buttons = is_on(ov.get('show_buttons', 'yes'))
        self.members = 0
        self.connected = False
        self.notice = install_msg
        self.conn_error = None
        self.console = console
        self.overlay = None
        self.mod_dir = mod_dir

    def run(self):
        self.bridge.write_inbox_test()
        self.link.start()
        bindings = [(self.quit_key, ('quit', None)), (self.layout_key, ('layout', None))]
        bindings += [(hk, ('report', (text, kind))) for hk, text, kind in self.reports]
        start_hotkeys(bindings)
        if self.auto_hp and hpwatch.SUPPORTED and not self.console:
            self.hp_watch = hpwatch.HpWatcher(
                lambda: self.watcher.window, lambda percent, unsure: events.put(('hp', (percent, unsure))),
                thresholds=hpwatch.parse_thresholds(self.cfg['auto_report'].get('thresholds', '')),
                scale=self.cfg['auto_report'].get('hp_scale', 'auto'))
            self.hp_watch.start()
        if self.console:
            threading.Thread(target=self._console_input, daemon=True).start()
            while True:
                self.pump()
                time.sleep(0.1)
        else:
            self.overlay = Overlay(self.cfg)
            self.overlay.show_hp = self.show_hp
            if self.show_buttons and self.reports:
                self.overlay.add_buttons(self.reports, lambda text, kind: self.on_hotkey('report', (text, kind)))
            self.tray = start_tray(lambda: events.put(('hotkey', ('layout', None))),
                                   lambda: events.put(('hotkey', ('quit', None))))
            self._loop_tk()
            self.overlay.root.mainloop()

    def _loop_tk(self):
        self.pump()
        self.overlay.tick()
        if self.overlay.quit_requested:
            self.on_hotkey('quit', None)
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
        print('主控台模式：輸入回報編號（1..%d）送出回報。' % len(self.reports))
        for line in sys.stdin:
            line = line.strip()
            if line.isdigit() and 1 <= int(line) <= len(self.reports):
                _, text, kind = self.reports[int(line) - 1]
                events.put(('hotkey', ('report', (text, kind))))

    # ---- 事件處理 ----
    HP_WAIT = 2.0

    def pump(self):
        while True:
            try:
                kind, data = events.get_nowait()
            except queue.Empty:
                break
            if kind == 'conn':
                self.connected = data
                if data and self.notice == self.conn_error:
                    self.notice = ''   # 已恢復連線，不再顯示舊的錯誤
            elif kind == 'conn_error':
                self.notice = self.conn_error = data
                self.log(data)
            elif kind == 'status':
                self.notice = data
                self.log(data)
            elif kind == 'msg':
                self.on_message(data)
            elif kind == 'hotkey':
                self.on_hotkey(*data)
            elif kind == 'hp':
                percent, unsure = data
                if unsure:
                    self.hp_waiting.append((time.monotonic(), percent))
                else:
                    self.report_hp(percent)
        self.check_hp()
        self.refresh_status()

    def report_hp(self, percent):
        self.on_hotkey('report', (self.hp_text.replace('{percent}', str(percent)), 'hp'))

    def check_hp(self):
        """存疑的回報先等 HP_WAIT 秒：隊友也在這時送出一樣的血量，就表示我正在觀戰那位隊友，不送出。"""
        now = time.monotonic()
        self.hp_heard = [h for h in self.hp_heard if now - h[0] <= 10]
        waiting, self.hp_waiting = self.hp_waiting, []
        for asked, percent in waiting:
            if any(t >= asked - 4 and abs(p - percent) <= 3 for t, p in self.hp_heard):
                if self.hp_watch:
                    self.hp_watch.sunk()
            elif now - asked < self.HP_WAIT:
                self.hp_waiting.append((asked, percent))
            else:
                self.report_hp(percent)

    def on_message(self, m):
        t = m.get('type')
        if t == 'report':
            meta = time.strftime('%H:%M:%S') + (('　' + m['grid']) if m.get('grid') else '')
            self.ui_report(meta, '%s　%s' % (m.get('name') or '?', m.get('text', '')), m.get('kind'))
            if not m.get('mine'):  # 自己送出的已有「✓ 已送出」提示，不再出聲
                beep(m.get('kind'))
                numbers = re.findall(r'\d+', m.get('text', '')) if m.get('kind') == 'hp' else []
                if numbers:
                    self.hp_heard.append((time.monotonic(), int(numbers[-1])))
        elif t == 'roster':
            self.members = len(m.get('members') or [])
        elif t == 'error':
            self.notice = m.get('text', '')
            self.log(self.notice)

    def on_hotkey(self, action, arg):
        if action == 'quit':
            try:
                if getattr(self, 'tray', None):
                    self.tray.stop()
                if self.overlay:
                    if self.overlay.layout_mode:
                        self.overlay.toggle_layout()  # 先存下位置
                    self.overlay.root.destroy()
            finally:
                os._exit(0)
        if action == 'layout':
            if self.overlay:
                self.overlay.toggle_layout()
            return
        if action == 'report':
            text, kind = arg
            grid = self.bridge.position()
            ok = self.link.send({'type': 'report', 'text': text, 'kind': kind, 'grid': grid})
            self.notice = ('已回報：%s%s' % (text, ('（' + grid + '）') if grid else '')) if ok else '尚未連線，回報未送出'
            if self.overlay and self.overlay.panel:
                self.overlay.panel.flash(text, ok)
            self.log(self.notice)

    # ---- 顯示 ----
    def ui_report(self, meta, text, kind):
        if self.overlay:
            self.overlay.add_report(meta, text, kind)
        self.log('【回報】%s　%s' % (meta, text))

    def refresh_hp(self):
        if not self.overlay:
            return
        if not self.show_hp:
            return
        allies = self.bridge.team()
        if not allies:
            self.overlay.set_hp('')
            return
        lines = []
        for a in allies:
            name = a.get('name') or '?'
            ship = a.get('ship') or ''
            if a.get('alive') is False:
                lines.append('  ✖ 擊沉   %s' % name)
                continue
            hp, mx = a.get('hp'), a.get('maxHp')
            if hp is None or not mx:
                lines.append('   ?      %s' % name)
                continue
            pct = int(round(100.0 * hp / mx))
            mark = '⚠' if pct < 30 else '  '
            lines.append('%s %3d%%  %s%s' % (mark, pct, name, ('（%s）' % ship) if ship else ''))
        self.overlay.set_hp('\n'.join(lines))

    def refresh_status(self):
        grid = self.bridge.position()
        parts = ['WarComms v' + VERSION,
                 '● 已連線' if self.connected else '○ 未連線',
                 self.name]
        if self.connected:
            parts.append('%d 人在線' % self.members)
        if grid:
            parts.append('格位：' + grid)
        if self.hp_watch:
            percent = self.hp_watch.percent
            parts.append('自動血量：' + ('無法使用' if self.hp_watch.failed else
                                     '%d%%' % percent if percent is not None else
                                     '觀戰中，暫停回報' if self.hp_watch.watching else '等待戰鬥'))
        if self.notice:
            parts.append(self.notice)
        text = '　'.join(parts)
        if self.overlay:
            self.overlay.set_status(text)
        self.refresh_hp()

    def log(self, text):
        if self.console:
            print(time.strftime('%H:%M:%S'), text, flush=True)


def main():
    ap = argparse.ArgumentParser(description='WarComms 夥伴程式')
    ap.add_argument('--console', action='store_true', help='不開疊加層，只在主控台顯示（測試用）')
    ap.add_argument('--no-dialog', action='store_true', help='略過啟動對話框，直接用 config.ini')
    args = ap.parse_args()
    cfg = load_config()
    for sec in ('connection', 'game', 'keys', 'reports', 'auto_report', 'overlay'):
        if not cfg.has_section(sec):
            cfg.add_section(sec)
    if not args.no_dialog and not args.console:
        if not setup_dialog(cfg):
            return
        save_config(cfg)
    text = connection_problem(cfg['connection'].get('server', ''), cfg['connection'].get('room', ''))
    if text:
        print(text)
        return
    App(cfg, console=args.console).run()


if __name__ == '__main__':
    main()
