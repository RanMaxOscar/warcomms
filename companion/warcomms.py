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
VERSION = '0.2.3'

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
; 進入／離開「調整文字位置」模式
layout = ctrl+alt+home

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

[commands]
; 會長專用：在遊戲中按快捷鍵直接送出指令（身分選「會長」時才會啟用）
; 格式：快捷鍵 = 對象 | 指令內容
; 對象：ALL（全隊）、DD／CA／BB／CV／SS 或 驅逐／巡洋／戰艦／航艦／潛艇（群組）、或位置名稱（如 BB1）；多個用逗號分隔
ctrl+numpad1 = ALL | 推進
ctrl+numpad2 = ALL | 撤退
ctrl+numpad3 = ALL | 守住目前位置
ctrl+numpad4 = DD | DD 前出開光
ctrl+numpad5 = ALL | 集火最近的 BB
ctrl+numpad6 = ALL | 集火最近的 DD
ctrl+numpad7 = ALL | 散開，避免被集火
ctrl+numpad8 = BB | BB 往前壓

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
; 所有文字的顏色
color = #ffd54a
; 各區塊位置（0~1，相對螢幕寬高）；建議用「調整文字位置」模式直接拖曳
command_pos = 0.5,0.16
reports_pos = 0.78,0.30
status_pos = 0.004,0.004
hp_pos = 0.004,0.30
brief_pos = 0.5,0.26
; 友軍血量面板：commander（只有會長顯示）、all（所有人）、off（關閉）
show_hp_panel = commander
hp_font_size = 13
; 簡報卡寬度（相對螢幕寬度）
brief_width = 0.32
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
    # 舊版設定檔缺少的區段，用內建預設補上（例如新加入的 [commands]）
    defaults = configparser.ConfigParser(interpolation=None)
    defaults.optionxform = str
    defaults.read_string(DEFAULT_CONFIG)
    for sec in defaults.sections():
        if not cfg.has_section(sec):
            cfg.add_section(sec)
            for k, v in defaults[sec].items():
                cfg[sec][k] = v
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


# ---------------------------------------------------------------- 遊戲錄影資訊（不需模組）

SHIP_CLASS_LETTER = {'D': 'Destroyer', 'C': 'Cruiser', 'B': 'Battleship', 'A': 'AirCarrier', 'S': 'Submarine'}


def parse_vehicle_code(code):
    """'PJSD012-Shimakaze-1943' → ('Shimakaze', 'Destroyer')。"""
    parts = (code or '').split('-')
    if len(parts) < 2 or len(parts[0]) < 4:
        return None, None
    name = parts[1].replace('_', ' ')
    return name, SHIP_CLASS_LETTER.get(parts[0][3].upper())


def read_arena_ship(game_dir):
    """讀遊戲開戰時寫在 replays 資料夾的 tempArenaInfo.json，取得「自己」的船名與艦種。
    這是遊戲為了錄影本來就會寫出的檔案；只取自己的船，不讀其他玩家。"""
    if not game_dir:
        return None
    path = os.path.join(game_dir, 'replays', 'tempArenaInfo.json')
    try:
        if time.time() - os.path.getmtime(path) > 40 * 60:
            return None
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            info = json.load(f)
    except (OSError, ValueError):
        return None
    name, cls = parse_vehicle_code(info.get('playerVehicle'))
    if not name:
        return None
    return {'ship': name, 'shipType': cls, 'map': info.get('mapDisplayName')}


def engine_config_path(game_dir):
    build = latest_build_dir(game_dir)
    if not build:
        return None
    p = os.path.join(build, 'res', 'engine_config.xml')
    return p if os.path.exists(p) else None


def replays_enabled(game_dir):
    """True／False；找不到設定檔時回傳 None。"""
    p = engine_config_path(game_dir)
    if not p:
        return None
    try:
        with open(p, 'r', encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return None
    import re
    m = re.search(r'<replays>(.*?)</replays>', text, re.S)
    return bool(m and re.search(r'<isEnabled>\s*true\s*</isEnabled>', m.group(1), re.I))


def enable_replays(game_dir):
    """依 Wargaming 官方客服文件的方法開啟錄影（在 engine_config.xml 的 <replays> 內加 isEnabled），
    會先備份原檔。回傳訊息字串。"""
    import re
    import shutil
    p = engine_config_path(game_dir)
    if not p:
        return '找不到 engine_config.xml'
    with open(p, 'r', encoding='utf-8', errors='replace') as f:
        text = f.read()
    m = re.search(r'<replays>(.*?)</replays>', text, re.S)
    if not m:
        return 'engine_config.xml 格式不符，請依官方說明手動開啟'
    inner = m.group(1)
    if re.search(r'<isEnabled>.*?</isEnabled>', inner, re.S):
        inner = re.sub(r'<isEnabled>.*?</isEnabled>', '<isEnabled>true</isEnabled>', inner, flags=re.S)
    else:
        inner = inner + '<isEnabled>true</isEnabled>'
    shutil.copyfile(p, p + '.warcomms.bak')
    text = text[:m.start(1)] + inner + text[m.end(1):]
    with open(p, 'w', encoding='utf-8') as f:
        f.write(text)
    return '已開啟遊戲錄影（重新啟動遊戲後生效）'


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
        self.http_base = server.rstrip('/')
        self.room, self.key = room.upper(), key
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
        events.put(('reconnected', None))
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

    def fetch_brief(self, brief_id):
        """背景下載簡報卡圖片。"""
        from urllib.parse import urlencode
        from urllib.request import urlopen, Request

        def work():
            url = '%s/brief/%s/%s?%s' % (self.http_base, self.room, brief_id, urlencode({'key': self.key}))
            try:
                with urlopen(Request(url, headers={'User-Agent': 'WarComms/' + VERSION}), timeout=10) as r:
                    events.put(('brief_img', r.read()))
            except Exception as e:
                events.put(('status', '簡報卡下載失敗：%s' % e))
        threading.Thread(target=work, daemon=True).start()

    def send(self, obj):
        try:
            if self.ws and self.connected:
                self.ws.send(json.dumps(obj, ensure_ascii=False))
                return True
        except Exception:
            pass
        return False


# ---------------------------------------------------------------- 指令對象

GROUP_ALIASES = {
    'DD': 'DD', '驅逐': 'DD', '驅': 'DD',
    'CA': 'CA', 'CL': 'CA', '巡洋': 'CA', '巡': 'CA',
    'BB': 'BB', '戰艦': 'BB', '戰': 'BB',
    'CV': 'CV', '航艦': 'CV', '航母': 'CV', '航': 'CV',
    'SS': 'SS', '潛艇': 'SS', '潛': 'SS',
}


def parse_targets(text):
    """'ALL'／'全隊' → ['ALL']；'DD'／'驅逐' → ['GROUP:DD']；其他視為位置名稱。可用逗號分隔多個。"""
    out = []
    for t in text.replace('，', ',').split(','):
        t = t.strip().upper()
        if not t:
            continue
        if t in ('ALL', '全隊', '全體'):
            out.append('ALL')
        elif t in GROUP_ALIASES:
            out.append('GROUP:' + GROUP_ALIASES[t])
        else:
            out.append(t)
    return out or ['ALL']


def target_label(targets):
    return '、'.join('全隊' if x == 'ALL' else ('全體 ' + x[6:] if x.startswith('GROUP:') else x)
                    for x in targets)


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
    BOX = '#101418'

    def __init__(self, cfg, role):
        import tkinter as tk
        self.tk = tk
        self.cfg = cfg
        self.role = role
        ov = cfg['overlay']
        self.cmd_seconds = float(ov.get('command_seconds', '10'))
        self.report_seconds = float(ov.get('report_seconds', '40'))
        self.color = ov.get('color', '#ffd54a')        # 所有文字統一顏色
        self.font = ov.get('font', 'Microsoft JhengHei')
        font_size = int(ov.get('font_size', '26'))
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
        self._visible = True

        # 指令（畫面中上方，無底色）
        self.cmd_frame = tk.Frame(self.root, bg=bg)
        self.cmd_label = tk.Label(self.cmd_frame, text='', fg=self.color, bg=bg,
                                  font=(self.font, font_size, 'bold'))
        self.cmd_label.pack()
        self.cmd_sub = tk.Label(self.cmd_frame, text='', fg=self.color, bg=bg, font=(self.font, 12, 'bold'))
        self.cmd_sub.pack()

        # 回報清單（會長）
        self.report_frame = tk.Frame(self.root, bg=bg)
        self.report_rows = []
        self.report_hint = None

        # 友軍血量面板
        self.hp_label = tk.Label(self.root, text='', fg=self.color, bg=bg, justify='left', anchor='nw',
                                 font=(self.font, int(ov.get('hp_font_size', '13')), 'bold'))
        # 地圖簡報卡
        self.brief_label = tk.Label(self.root, bg=bg, bd=0)
        self.brief_until = 0
        self.brief_width = float(ov.get('brief_width', '0.32'))
        self._brief_photo = None

        # 狀態列（維持黑底白字）
        self.status = tk.Label(self.root, text='', fg=ov.get('status_color', '#e6edf3'), bg=self.BOX, padx=8, pady=2,
                               font=(self.font, int(ov.get('status_font_size', '12'))),
                               justify='left', anchor='w')

        # 各區塊位置：錨點的相對座標（可拖曳，存回 config.ini）
        self.items = {
            'command_pos': (self.cmd_frame, 'n', ov.get('command_pos', '0.5,0.16')),
            'reports_pos': (self.report_frame, 'nw', ov.get('reports_pos', '0.78,0.30')),
            'status_pos': (self.status, 'nw', ov.get('status_pos', '0.004,0.004')),
            'hp_pos': (self.hp_label, 'nw', ov.get('hp_pos', '0.004,0.30')),
            'brief_pos': (self.brief_label, 'n', ov.get('brief_pos', '0.5,0.26')),
        }
        for key, (w, anchor, pos) in self.items.items():
            x, y = self._parse_pos(pos)
            w.place(relx=x, rely=y, anchor=anchor)
            self._bind_drag(w, key)

        # 調整模式的控制列
        self.bar = tk.Frame(self.root, bg=self.BOX)
        tk.Label(self.bar, text='拖曳黃色文字區塊來調整位置', fg=self.color, bg=self.BOX,
                 font=(self.font, 12)).pack(side='left', padx=10, pady=6)
        tk.Button(self.bar, text='完成', command=self.toggle_layout, font=(self.font, 11)).pack(side='left', padx=4)
        tk.Button(self.bar, text='結束 WarComms', command=self.request_quit,
                  font=(self.font, 11)).pack(side='left', padx=4)
        self.quit_requested = False

        self.cmd_until = 0
        if IS_WIN:
            self.root.after(200, lambda: self._set_click_through(True))

    @staticmethod
    def _parse_pos(text):
        try:
            x, y = [float(v) for v in text.split(',')]
            return min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)
        except ValueError:
            return 0.5, 0.5

    # ---- 滑鼠穿透 ----
    def _hwnd(self):
        import ctypes
        return ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()

    def _set_click_through(self, on):
        """on=True：滑鼠點擊穿透疊加層，不影響遊戲；調整位置時關閉。"""
        if not IS_WIN:
            return
        import ctypes
        hwnd = self._hwnd()
        GWL_EXSTYLE, WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = -20, 0x80000, 0x20, 0x80
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_LAYERED | WS_EX_TOOLWINDOW
        style = (style | WS_EX_TRANSPARENT) if on else (style & ~WS_EX_TRANSPARENT)
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)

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

        for w in [widget] + list(widget.winfo_children()):
            w.bind('<ButtonPress-1>', press, add='+')
            w.bind('<B1-Motion>', motion, add='+')

    def _rebind_children(self):
        self._bind_drag(self.report_frame, 'reports_pos')
        self._bind_drag(self.cmd_frame, 'command_pos')

    def toggle_layout(self):
        self.layout_mode = not self.layout_mode
        if self.layout_mode:
            self.set_visible(True, force=True)
            self._saved_cmd = (self.cmd_label.cget('text'), self.cmd_sub.cget('text'))
            self.cmd_label.config(text=self.cmd_label.cget('text') or '（指令顯示位置）', bg=self.BOX)
            self.cmd_sub.config(text=self.cmd_sub.cget('text') or '會長 → 你的位置', bg=self.BOX)
            self.cmd_frame.config(bg=self.BOX)
            self.report_hint = self.tk.Label(self.report_frame, text='（回報清單位置）', fg=self.color,
                                             bg=self.BOX, font=(self.font, 14, 'bold'), padx=6)
            self.report_hint.pack(anchor='w')
            self.report_frame.config(bg=self.BOX)
            self._saved_hp = self.hp_label.cget('text')
            self.hp_label.config(text=self._saved_hp or '（血量面板位置）\n85%  隊友A\n40%  隊友B', bg=self.BOX)
            if not self._brief_photo:
                self.brief_label.config(text='（簡報卡位置）', fg=self.color, bg=self.BOX,
                                        font=(self.font, 16, 'bold'), width=24, height=8)
            self._rebind_children()
            self.bar.place(relx=0.5, rely=0.5, anchor='center')
            self._set_click_through(False)
        else:
            self.bar.place_forget()
            if self.report_hint:
                self.report_hint.destroy()
                self.report_hint = None
            t = self.TRANSPARENT
            for w in (self.cmd_frame, self.cmd_label, self.cmd_sub, self.report_frame, self.hp_label):
                w.config(bg=t)
            self.hp_label.config(text=self._saved_hp)
            if not self._brief_photo:
                self.brief_label.config(text='', bg=t, width=0, height=0)
            self.cmd_label.config(text=self._saved_cmd[0])
            self.cmd_sub.config(text=self._saved_cmd[1])
            for key, (w, _, _) in self.items.items():
                info = w.place_info()
                self.cfg['overlay'][key] = '%.4f,%.4f' % (float(info['relx']), float(info['rely']))
            save_config(self.cfg)
            self._set_click_through(True)

    def request_quit(self):
        self.quit_requested = True

    # ---- 內容 ----
    def show_command(self, text, sub):
        self.cmd_label.config(text=text)
        self.cmd_sub.config(text=sub)
        self.cmd_until = time.time() + self.cmd_seconds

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

    def add_report(self, text, color=None):
        lbl = self.tk.Label(self.report_frame, text=text, fg=self.color,
                            bg=self.BOX if self.layout_mode else self.TRANSPARENT,
                            font=(self.font, 14, 'bold'), anchor='w', justify='left')
        lbl.pack(anchor='w')
        self._bind_drag(self.report_frame, 'reports_pos')
        self.report_rows.append((time.time(), lbl))
        while len(self.report_rows) > 8:
            self.report_rows.pop(0)[1].destroy()

    def set_status(self, text):
        self.status.config(text=text)

    def set_hp(self, text):
        if not self.layout_mode and self.hp_label.cget('text') != text:
            self.hp_label.config(text=text)

    def show_brief(self, data, seconds):
        try:
            import io
            from PIL import Image
            try:
                from PIL import ImageTk
            except ImportError:
                ImageTk = None
            img = Image.open(io.BytesIO(data)).convert('RGB')
            w = max(int(self.sw * self.brief_width), 120)
            if img.width > w:
                img = img.resize((w, int(img.height * w / img.width)))
            try:
                self._brief_photo = ImageTk.PhotoImage(img)
            except Exception:
                import base64
                out = io.BytesIO()
                img.save(out, 'PNG')
                self._brief_photo = self.tk.PhotoImage(data=base64.b64encode(out.getvalue()))
        except Exception:
            try:
                self._brief_photo = self.tk.PhotoImage(data=data)
            except Exception:
                return False
        self.brief_label.config(image=self._brief_photo, text='', width=0, height=0)
        self.brief_until = time.time() + seconds
        return True

    def tick(self):
        now = time.time()
        if self.cmd_until and now > self.cmd_until and not self.layout_mode:
            self.cmd_label.config(text='')
            self.cmd_sub.config(text='')
            self.cmd_until = 0
        if self.brief_until and now > self.brief_until and not self.layout_mode:
            self.brief_label.config(image='')
            self._brief_photo = None
            self.brief_until = 0
        keep = []
        for t, lbl in self.report_rows:
            if now - t > self.report_seconds:
                lbl.destroy()
            else:
                keep.append((t, lbl))
        self.report_rows = keep


def start_tray(on_layout, on_quit, on_replays=None):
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
        pystray.MenuItem('開啟遊戲錄影（自動讀船名用）', lambda i, it: on_replays and on_replays()),
        pystray.MenuItem('結束 WarComms', lambda i, it: on_quit())))
    threading.Thread(target=icon.run, daemon=True).start()
    return icon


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
            ('ship', '船名（選填；遊戲讀不到時顯示這個）'),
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
        self.manual_ship = c.get('ship', '').strip()
        self.game_dir = cfg['game'].get('game_dir', '') if cfg.has_section('game') else ''
        self.replays_on = replays_enabled(self.game_dir)
        mod_dir, install_msg = install_mod(cfg['game'].get('game_dir', '') if cfg.has_section('game') else '')
        self.bridge = GameBridge(mod_dir)
        self.link = Link(c.get('server', ''), c.get('room', ''), c.get('key', ''),
                         self.name, self.role, self.slot)
        self.reports = []  # (hotkey, text, kind)
        if cfg.has_section('reports'):
            for hk, val in cfg['reports'].items():
                text, _, kind = val.partition('|')
                self.reports.append((hk, text.strip(), (kind.strip() or 'info')))
        self.commands = []  # 會長快捷鍵：(hotkey, [targets], text)
        if cfg.has_section('commands'):
            for hk, val in cfg['commands'].items():
                target, _, text = val.partition('|')
                if text.strip():
                    self.commands.append((hk, parse_targets(target), text.strip()))
        keys = cfg['keys'] if cfg.has_section('keys') else {}
        self.ack_key = keys.get('ack', 'ctrl+numpad0')
        self.quit_key = keys.get('quit', 'ctrl+alt+end')
        self.layout_key = keys.get('layout', 'ctrl+alt+home')
        ov = cfg['overlay'] if cfg.has_section('overlay') else {}
        self.only_with_game = ov.get('only_when_game_focused', 'yes').lower() in ('1', 'yes', 'true', 'on')
        self.exit_with_game = ov.get('exit_with_game', 'yes').lower() in ('1', 'yes', 'true', 'on')
        hp_mode = ov.get('show_hp_panel', 'commander').lower()
        self.show_hp = hp_mode in ('all', 'yes', 'on') or (hp_mode == 'commander' and self.role == 'commander')
        self.brief_seconds = 8
        self.watcher = GameWatcher()
        self._next_watch = 0
        self.last_cmd = None
        self.connected = False
        self.notice = install_msg
        self.console = console
        self.overlay = None
        self.mod_dir = mod_dir

    def run(self):
        self.bridge.write_inbox_test()
        self.link.start()
        bindings = [(self.ack_key, ('ack', None)), (self.quit_key, ('quit', None)),
                    (self.layout_key, ('layout', None))]
        if self.role == 'member':
            bindings += [(hk, ('report', (text, kind))) for hk, text, kind in self.reports]
        else:
            bindings += [(hk, ('command', (targets, text))) for hk, targets, text in self.commands]
        start_hotkeys(bindings)
        if self.console:
            threading.Thread(target=self._console_input, daemon=True).start()
            while True:
                self.pump()
                time.sleep(0.1)
        else:
            self.overlay = Overlay(self.cfg, self.role)
            self.tray = start_tray(lambda: events.put(('hotkey', ('layout', None))),
                                   lambda: events.put(('hotkey', ('quit', None))),
                                   lambda: events.put(('hotkey', ('replays', None))))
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
            elif kind == 'reconnected':
                self._sent_ship = None
            elif kind == 'status':
                self.notice = data
                self.log(data)
            elif kind == 'msg':
                self.on_message(data)
            elif kind == 'hotkey':
                self.on_hotkey(*data)
            elif kind == 'brief_img':
                if self.overlay and not self.overlay.show_brief(data, self.brief_seconds):
                    self.notice = '簡報卡圖片無法顯示'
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
            who = ('%s（%s）' % (m['ship'], m.get('name', ''))) if m.get('ship') else (
                '%s（%s）' % (m.get('slot') or '?', m.get('name', '')))
            text = '%s%s　%s' % (who, grid, m.get('text', ''))
            color = {'danger': '#ff6b6b', 'help': '#ffb020', 'enemy': '#c084fc',
                     'status': '#4ade80'}.get(m.get('kind'), '#e6edf3')
            self.ui_report(text, color)
            beep('report')
        elif t == 'cmd_sent':
            self.ui_report('已送出 → %s' % m.get('text', ''), '#60a5fa')
        elif t == 'ack':
            self.ui_report('%s 收到' % (m.get('ship') or m.get('slot') or '?'), '#4ade80')
        elif t == 'brief':
            self.brief_seconds = float(m.get('seconds') or 8)
            self.link.fetch_brief(m.get('id'))
            self.log('【簡報卡】' + m.get('name', ''))
        elif t == 'claimed':
            self.notice = '已認領位置 %s' % m.get('slot')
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
        if action == 'command':
            targets, text = arg
            ok = self.link.send({'type': 'cmd', 'id': '%x' % int(time.time() * 1000), 'text': text, 'to': targets})
            self.notice = ('已送出：%s → %s' % (text, target_label(targets))) if ok else '尚未連線，指令未送出'
            return
        if action == 'replays':
            try:
                self.notice = enable_replays(self.game_dir)
            except OSError as e:
                self.notice = '無法修改設定檔：%s' % e
            self.replays_on = replays_enabled(self.game_dir)
            return
        if action == 'layout':
            if self.overlay:
                self.overlay.toggle_layout()
            return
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

    def sync_ship(self):
        """把遊戲內模組讀到的自己船名與艦種告訴雲端，會長面板就能顯示「船名（暱稱）」。"""
        if self.role != 'member' or not self.connected:
            return
        now = time.time()
        if now < getattr(self, '_next_ship', 0):
            return
        self._next_ship = now + 1.0
        me = next((a for a in (self.bridge.team() or []) if a.get('self')), None)
        arena = read_arena_ship(self.game_dir)
        if me and me.get('ship'):
            cur = (me.get('ship'), me.get('shipType'))
        elif arena:
            cur = (arena['ship'], arena['shipType'])   # 不需模組：從遊戲錄影資訊讀取
        elif self.manual_ship:
            cur = (self.manual_ship, None)   # 遊戲內模組讀不到時，用使用者自己填的船名
        else:
            return
        if cur != getattr(self, '_sent_ship', None):
            if self.link.send({'type': 'ship', 'ship': cur[0], 'shipType': cur[1]}):
                self._sent_ship = cur
                self.ship = cur[0]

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
        probe = self.bridge.probe() or {}
        grid = self.bridge.position()
        parts = ['WarComms v' + VERSION,
                 '● 已連線' if self.connected else '○ 未連線',
                 '身分：' + ('會長' if self.role == 'commander' else '隊員 ' + (self.slot or '未選位置')),
                 '格位：' + (grid or '—')]
        if not self.mod_dir:
            parts.append('找不到遊戲內模組資料夾（請檢查 game_dir）')
        if self.role == 'member' and self.replays_on is False:
            parts.append('遊戲錄影未開啟（系統匣選單可開啟，用於自動讀船名）')
        if not self.mod_dir:
            pass
        elif not probe:
            parts.append('遊戲內模組：未載入')
        else:
            parts.append('遊戲內模組：已載入')
        if self.notice:
            parts.append(self.notice)
        text = '　'.join(parts)
        if self.overlay:
            self.overlay.set_status(text)
        self.sync_ship()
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
    for sec in ('connection', 'game', 'keys', 'reports', 'commands', 'overlay'):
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
