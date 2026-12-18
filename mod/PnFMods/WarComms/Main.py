# -*- coding: utf-8 -*-
# WarComms 遊戲內模組（試行版 v0.1）
#
# 功能：
#   1. 每 0.5 秒把「自己」的小地圖格位寫進 position.json，給夥伴程式讀取。
#      只讀自己的位置（隊友小地圖上本來就看得到），不讀任何敵方資訊。
#   2. P0 驗證：測試沙盒內能否寫檔、讀自己寫的檔、讀夥伴程式寫的外部檔，
#      並把 ui / events 模組的可用函式列進 probe_result.txt，供之後做遊戲內顯示。
#
#   3. 每 0.5 秒把「友軍」的血量寫進 team.json，給夥伴程式顯示血量面板。
#      只讀友軍資訊（遊戲隊伍面板本來就顯示），不讀任何敵方資訊。
#
# 本模組不畫任何介面、不攔截按鍵、不改遊戲檔。
# 遊戲內 Python 為 2.7，請勿使用 Python 3 語法。
#
# 部分寫法參考 MIT 授權的 8111_for_wows 專案（github.com/Tz-WIND/8111_for_wows）。

API_VERSION = 'API_v1.0'
MOD_NAME = 'WarComms'
MOD_VERSION = '0.2.0'

POSITION_INTERVAL = 0.5   # 寫入自身格位的間隔（秒）
GRID_SIZE = 10            # 小地圖 10 x 10 格

try:
    import events, ui, utils, dataHub, constants, battle, callbacks
except:
    pass

try:
    import os
except:
    try:
        import xml.sax.saxutils
        os = xml.sax.saxutils.os
    except:
        os = None

try:
    import time as _time
except:
    _time = None

try:
    CC = constants.UiComponents
except:
    CC = None


def _s(v):
    try:
        return str(v)
    except:
        try:
            return repr(v)
        except:
            return '<unprintable>'


def logInfo(*args):
    try:
        utils.logInfo('[{}] {}'.format(MOD_NAME, ' '.join([_s(a) for a in args])))
    except:
        pass


def _try(fn, default=None):
    try:
        return fn()
    except:
        return default


def _get(obj, name, default=None):
    try:
        return getattr(obj, name)
    except:
        try:
            return obj[name]
        except:
            return default


def _now():
    if _time is not None:
        return _try(lambda: _time.time(), 0.0)
    return 0.0


def _json_str(s):
    s = _s(s)
    out = []
    for ch in s:
        if ch == '"':
            out.append('\\"')
        elif ch == '\\':
            out.append('\\\\')
        elif ch == '\n':
            out.append('\\n')
        elif ord(ch) < 32:
            out.append(' ')
        else:
            out.append(ch)
    return '"' + ''.join(out) + '"'


def _json(obj):
    """極簡 JSON 編碼（沙盒可能擋掉 json 模組）。只支援本模組用到的型別。"""
    if obj is None:
        return 'null'
    if obj is True:
        return 'true'
    if obj is False:
        return 'false'
    if isinstance(obj, (int, long)):
        return str(obj)
    if isinstance(obj, float):
        if obj != obj:
            return 'null'
        return repr(round(obj, 4))
    if isinstance(obj, dict):
        return '{' + ','.join([_json_str(k) + ':' + _json(v) for k, v in obj.items()]) + '}'
    if isinstance(obj, (list, tuple)):
        return '[' + ','.join([_json(v) for v in obj]) + ']'
    return _json_str(obj)


def _mod_dir():
    return _try(lambda: utils.getModDir(), '.') or '.'


def _write(path, text):
    """先寫暫存檔再改名，避免夥伴程式讀到寫到一半的檔案。"""
    tmp = path + '.tmp'
    try:
        f = open(tmp, 'w')
        try:
            f.write(text)
        finally:
            f.close()
        if os is not None:
            try:
                if os.path.exists(path):
                    os.remove(path)
                os.rename(tmp, path)
                return True
            except:
                pass
        f = open(path, 'w')
        try:
            f.write(text)
        finally:
            f.close()
        return True
    except Exception, e:
        logInfo('寫檔失敗', path, _s(e))
        return False


def _read(path):
    try:
        f = open(path, 'r')
        try:
            return f.read()
        finally:
            f.close()
    except Exception, e:
        return None


def grid_name(nx, ny):
    """小地圖正規化座標 (0..1) 轉格位，例如 'D5'。
    欄 1-10 由左到右，列 A-J 由上到下。
    座標方向若與遊戲不符，P0 實測後在這裡調整。"""
    col = int(nx * GRID_SIZE)
    row = int(ny * GRID_SIZE)
    col = max(0, min(GRID_SIZE - 1, col))
    row = max(0, min(GRID_SIZE - 1, row))
    return 'ABCDEFGHIJ'[row] + str(col + 1)


class WarComms(object):
    def __init__(self):
        self._handle = None
        self._selfId = None
        self._inBattle = False
        self._probeDone = False
        self._dir = _mod_dir()
        self._posPath = self._dir + '/position.json'
        self._teamPath = self._dir + '/team.json'
        self._selfTeam = None
        self._lastRaw = None
        events.onBattleShown(self._on_shown)
        events.onBattleQuit(self._on_quit)
        _try(lambda: events.onBattleStart(self._on_start))
        self._write_position(None)
        self._run_probe('loaded')
        logInfo('已載入 v' + MOD_VERSION + '，輸出目錄：', self._abs(self._dir))

    def _abs(self, p):
        if os is not None:
            return _try(lambda: os.path.abspath(p), p)
        return p

    # ---------- 戰鬥生命週期 ----------
    def _on_start(self, *a):
        self._selfId = _try(lambda: battle.getSelfPlayerInfo().id)

    def _on_shown(self, *a):
        self._inBattle = True
        if self._selfId is None:
            self._selfId = _try(lambda: battle.getSelfPlayerInfo().id)
        if not self._probeDone:
            self._run_probe('battle')
            self._probeDone = True
        self._stop()
        self._handle = _try(lambda: callbacks.callback(POSITION_INTERVAL, self._tick))

    def _on_quit(self, *a):
        self._inBattle = False
        self._stop()
        self._selfId = None
        self._selfTeam = None
        self._write_position(None)
        _write(self._teamPath, _json({'inBattle': False, 'ts': _now(), 'allies': []}))

    def _stop(self):
        if self._handle is not None:
            _try(lambda: callbacks.cancel(self._handle))
            self._handle = None

    def _tick(self, *a):
        self._handle = None
        if not self._inBattle:
            return
        _try(lambda: self._write_position(self._self_map_xy()))
        _try(lambda: self._write_team())
        self._handle = _try(lambda: callbacks.callback(POSITION_INTERVAL, self._tick))

    # ---------- 自身位置 ----------
    def _self_map_xy(self):
        """從 dataHub 的 avatar 實體找出自己，讀 mapPosition（小地圖正規化座標）。"""
        if CC is None:
            return None
        mpKey = _get(CC, 'mapPosition')
        avKey = _get(CC, 'avatar')
        if mpKey is None or avKey is None:
            return None
        if self._selfId is None:
            self._selfId = _try(lambda: battle.getSelfPlayerInfo().id)
        for entity in _try(lambda: dataHub.getEntityCollections('avatar'), []) or []:
            a = _try(lambda e=entity: e[avKey])
            if a is None:
                continue
            pid = _get(a, 'playerId')
            if pid is None:
                pid = _get(a, 'id')
            if pid is None or pid != self._selfId:
                continue
            comp = _try(lambda e=entity: e[mpKey])
            pt = _get(comp, 'position')
            if pt is None:
                return None
            x = _try(lambda: float(pt.x))
            y = _try(lambda: float(pt.y))
            if x is None or y is None:
                x = _try(lambda: float(pt[0]))
                y = _try(lambda: float(pt[1]))
            if x is None or y is None:
                return None
            return (x, y)
        return None

    # ---------- 友軍血量 ----------
    def _self_team(self):
        if self._selfTeam is None:
            self._selfTeam = _try(lambda: battle.getSelfPlayerInfo().teamId)
        return self._selfTeam

    def _write_team(self):
        if CC is None:
            return
        avKey, hpKey = _get(CC, 'avatar'), _get(CC, 'health')
        team = self._self_team()
        if avKey is None or team is None:
            return
        allies = []
        for entity in _try(lambda: dataHub.getEntityCollections('avatar'), []) or []:
            a = _try(lambda e=entity: e[avKey])
            if a is None or _get(a, 'teamId') != team:
                continue
            pid = _get(a, 'playerId')
            if pid is None:
                pid = _get(a, 'id')
            rec = {'id': pid, 'name': _get(a, 'name'),
                   'shipType': _s(_get(a, 'shipType') or ''),
                   'ship': _try(lambda aa=a: aa.ship.ref.ship.fullName),
                   'self': pid == self._selfId}
            h = _try(lambda e=entity: e[hpKey]) if hpKey is not None else None
            if h is not None:
                alive = _get(h, 'isAlive')
                cur = _try(lambda: float(_get(h, 'value')))
                mx = _try(lambda: float(_get(h, 'max')))
                if alive is False or alive == 0:
                    rec['alive'] = False
                    rec['hp'] = 0.0
                else:
                    rec['alive'] = True
                    # 介面在尚未更新時 value 為 0，視為滿血
                    rec['hp'] = mx if (cur is None or cur <= 0) else cur
                rec['maxHp'] = mx
            allies.append(rec)
        _write(self._teamPath, _json({'inBattle': self._inBattle, 'ts': _now(), 'allies': allies}))

    def _write_position(self, xy):
        data = {'mod': MOD_NAME, 'version': MOD_VERSION, 'ts': _now(),
                'inBattle': self._inBattle}
        if xy is not None:
            nx, ny = xy
            data['nx'] = nx
            data['ny'] = ny
            if -0.01 <= nx <= 1.01 and -0.01 <= ny <= 1.01:
                data['grid'] = grid_name(nx, ny)
        _write(self._posPath, _json(data))

    # ---------- P0 驗證 ----------
    def _run_probe(self, stage):
        lines = ['WarComms P0 驗證結果（階段：{}）'.format(stage), '']
        d = self._dir
        lines.append('輸出目錄：' + self._abs(d))

        # 1. 寫檔
        okWrite = _write(d + '/probe_write_test.txt', 'hello')
        lines.append('1. 寫檔：' + ('成功' if okWrite else '失敗'))

        # 2. 讀自己寫的檔
        back = _read(d + '/probe_write_test.txt')
        lines.append('2. 讀回自己寫的檔：' + ('成功' if back == 'hello' else '失敗'))

        # 3. 讀夥伴程式寫的外部檔（最關鍵）
        ext = _read(d + '/inbox_test.txt')
        if ext is None:
            lines.append('3. 讀外部檔 inbox_test.txt：讀不到（請先開夥伴程式再進遊戲）')
        else:
            lines.append('3. 讀外部檔 inbox_test.txt：成功，內容 = ' + ext.strip()[:80])

        # 4. 自身格位
        xy = self._self_map_xy() if stage == 'battle' else None
        if stage == 'battle':
            if xy is None:
                lines.append('4. 自身小地圖座標：讀不到')
            else:
                lines.append('4. 自身小地圖座標：nx={:.3f} ny={:.3f} 格位={}'.format(
                    xy[0], xy[1], grid_name(xy[0], xy[1])))
                lines.append('   請對照遊戲小地圖，確認格位是否正確。')

        # 5. 可用 API（供之後做遊戲內顯示）
        for name in ('ui', 'events', 'utils'):
            mod = globals().get(name)
            names = _try(lambda: [x for x in dir(mod) if not x.startswith('_')], [])
            lines.append('')
            lines.append('dir({})：'.format(name) + ', '.join(names))

        _write(d + '/probe_result.txt', '\n'.join(lines))
        for l in lines[:8]:
            logInfo(l)
        # 也寫進一個簡短的 JSON，讓夥伴程式能顯示結果
        _write(d + '/probe.json', _json({
            'stage': stage,
            'write': bool(okWrite),
            'readBack': back == 'hello',
            'readExternal': ext is not None,
            'externalContent': (ext or '').strip()[:80],
            'selfGrid': grid_name(xy[0], xy[1]) if xy else None,
            'ts': _now()}))


g_warComms = WarComms()
