// WarComms 雲端轉送（Cloudflare Worker + Durable Object）試行版 v0.1
//
// 每個「房間」是一個 Durable Object，負責：
//   - 記錄位置清單（DD1、BB1…）與誰認領了哪個位置
//   - 指令：會長 → 指定位置／群組／全隊的隊員
//   - 回報、收到確認：隊員 → 只送給會長
// 不保存任何戰況歷史。房間設定（位置清單、密碼）會保留。
//
// 連線：wss://<你的網址>/ws/<房號>?role=commander|member&key=<房間密碼>&name=<暱稱>&slot=<位置>
// 網頁面板：https://<你的網址>/

import PANEL_HTML from './panel.html';

// DD、CA/CL、BB 各 7 個位置（公會戰不使用 CV、SS）
const DEFAULT_SLOTS = ['DD', 'CA', 'BB'].flatMap((c) => [1, 2, 3, 4, 5, 6, 7].map((n) => c + n));
const OLD_DEFAULT = 'DD1,DD2,CA1,CA2,BB1,BB2,CV1';

// 群組：位置名稱以這些字開頭就歸入該群組（支援中文）
const GROUP_PREFIXES = {
  DD: ['DD', '驅逐', '驅'],
  CA: ['CA', 'CL', '巡洋', '巡'],
  BB: ['BB', '戰艦', '戰'],
};
// 遊戲回報的艦種 → 群組代號
const SHIP_CLASS = { DESTROYER: 'DD', CRUISER: 'CA', BATTLESHIP: 'BB' };


export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === '/' || url.pathname === '/panel') {
      return new Response(PANEL_HTML, {
        headers: { 'content-type': 'text/html; charset=utf-8' },
      });
    }
    const m = url.pathname.match(/^\/ws\/([A-Za-z0-9_-]{3,32})$/);
    if (m) {
      if (request.headers.get('Upgrade') !== 'websocket') {
        return new Response('需要 WebSocket 連線', { status: 426 });
      }
      const id = env.ROOMS.idFromName(m[1].toUpperCase());
      return env.ROOMS.get(id).fetch(request);
    }
    return new Response('Not found', { status: 404 });
  },
};

export class Room {
  constructor(state, env) {
    this.state = state;
    this.env = env;
  }

  // ---- 房間設定（存在 Durable Object 儲存裡，所有人離線後會被清掉）----
  async config() {
    let cfg = await this.state.storage.get('cfg');
    if (!cfg) cfg = { key: null, slots: DEFAULT_SLOTS };
    if (cfg.slots && cfg.slots.join(',') === OLD_DEFAULT) cfg.slots = DEFAULT_SLOTS; // 舊版預設自動升級
    return cfg;
  }

  sockets() {
    return this.state.getWebSockets().map((ws) => ({ ws, info: ws.deserializeAttachment() || {} }));
  }

  async fetch(request) {
    const url = new URL(request.url);
    const role = url.searchParams.get('role') === 'commander' ? 'commander' : 'member';
    const key = (url.searchParams.get('key') || '').slice(0, 64);
    const name = (url.searchParams.get('name') || '').slice(0, 24) || (role === 'commander' ? '會長' : '隊員');
    let slot = (url.searchParams.get('slot') || '').toUpperCase().slice(0, 8) || null;

    const cfg = await this.config();
    // 第一個連進來的人設定房間密碼；之後的人必須一致
    if (cfg.key === null) {
      cfg.key = key;
      await this.state.storage.put('cfg', cfg);
    } else if (cfg.key !== key) {
      return new Response('房間密碼錯誤', { status: 403 });
    }

    const pair = new WebSocketPair();
    const [client, server] = Object.values(pair);
    this.state.acceptWebSocket(server);
    server.serializeAttachment({ role, name, slot, id: crypto.randomUUID().slice(0, 8) });
    server.send(JSON.stringify({ type: 'hello', role, slots: cfg.slots }));
    await this.broadcastRoster();
    return new Response(null, { status: 101, webSocket: client });
  }

  async webSocketMessage(ws, raw) {
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    const info = ws.deserializeAttachment() || {};
    const now = Date.now();

    if (msg.type === 'claim' && info.role === 'member') {
      // 認領位置（同一位置已有人在線時拒絕）
      const slot = String(msg.slot || '').toUpperCase().slice(0, 8);
      const taken = this.sockets().some(
        (s) => s.ws !== ws && s.info.role === 'member' && s.info.slot === slot,
      );
      if (taken) {
        ws.send(JSON.stringify({ type: 'error', text: `位置 ${slot} 已有人認領` }));
        return;
      }
      info.slot = slot || null;
      if (msg.name) info.name = String(msg.name).slice(0, 24);
      ws.serializeAttachment(info);
      ws.send(JSON.stringify({ type: 'claimed', slot: info.slot }));
      await this.broadcastRoster();
      return;
    }

    if (msg.type === 'ship' && info.role === 'member') {
      // 夥伴程式從遊戲內模組讀到的自己船名與艦種
      info.ship = msg.ship ? String(msg.ship).slice(0, 40) : null;
      const t = String(msg.shipType || '').toUpperCase().replace(/[^A-Z]/g, '');
      info.shipClass = SHIP_CLASS[t] || null;
      ws.serializeAttachment(info);
      await this.broadcastRoster();
      return;
    }

    if (msg.type === 'slots' && info.role === 'commander') {
      const slots = (Array.isArray(msg.slots) ? msg.slots : [])
        .map((s) => String(s).toUpperCase().slice(0, 8))
        .filter(Boolean)
        .slice(0, 21);
      const cfg = await this.config();
      cfg.slots = slots.length ? slots : DEFAULT_SLOTS;
      await this.state.storage.put('cfg', cfg);
      await this.broadcastRoster();
      return;
    }

    if (msg.type === 'cmd' && info.role === 'commander') {
      // to：['BB1']、['group:DD']、['all'] 的任意組合
      const to = (Array.isArray(msg.to) ? msg.to : ['all']).map((t) => String(t).toUpperCase());
      const out = {
        type: 'cmd',
        id: String(msg.id || now).slice(0, 32),
        text: String(msg.text || '').slice(0, 80),
        to,
        from: info.name,
        ts: now,
      };
      if (!out.text) return;
      let delivered = [];
      for (const s of this.sockets()) {
        if (s.info.role !== 'member') continue;
        if (matches(to, s.info.slot, s.info.shipClass)) {
          safeSend(s.ws, out);
          delivered.push(s.info.slot);
        }
      }
      // 會長端（含會長自己的夥伴程式疊加層）也收到一份，方便確認已送出
      this.toCommanders({ ...out, type: 'cmd_sent', delivered });
      return;
    }

    if (msg.type === 'report' && info.role === 'member') {
      const out = {
        type: 'report',
        text: String(msg.text || '').slice(0, 60),
        kind: String(msg.kind || 'info').slice(0, 12),
        grid: msg.grid ? String(msg.grid).slice(0, 4) : null,
        slot: info.slot,
        name: info.name,
        ship: info.ship || null,
        ts: now,
      };
      if (!out.text) return;
      this.toCommanders(out);
      return;
    }

    if (msg.type === 'ack' && info.role === 'member') {
      this.toCommanders({ type: 'ack', cmdId: String(msg.cmdId || ''), slot: info.slot, name: info.name, ship: info.ship || null, ts: now });
      return;
    }

    if (msg.type === 'ping') {
      safeSend(ws, { type: 'pong', ts: now });
    }
  }

  toCommanders(obj) {
    for (const s of this.sockets()) {
      if (s.info.role === 'commander') safeSend(s.ws, obj);
    }
  }

  async broadcastRoster() {
    const cfg = await this.config();
    const members = this.sockets()
      .filter((s) => s.info.role === 'member')
      .map((s) => ({ slot: s.info.slot, name: s.info.name, ship: s.info.ship || null, shipClass: s.info.shipClass || null }));
    const commanders = this.sockets().filter((s) => s.info.role === 'commander').length;
    const roster = { type: 'roster', slots: cfg.slots, members, commanders };
    for (const s of this.sockets()) safeSend(s.ws, roster);
  }

  async webSocketClose(ws) {
    try {
      ws.close();
    } catch {}
    await this.afterLeave(ws);
  }

  async webSocketError(ws) {
    await this.afterLeave(ws);
  }

  async afterLeave(ws) {
    const left = this.sockets().filter((s) => s.ws !== ws && s.ws.readyState === 1);
    if (left.length === 0) return; // 房間設定、密碼與簡報卡會保留
    await this.broadcastRoster();
  }
}

function matches(to, slot, shipClass) {
  if (!slot) return to.includes('ALL') || (shipClass && to.includes('GROUP:' + shipClass));
  for (const t of to) {
    if (t === 'ALL') return true;
    if (t === slot) return true;
    if (t.startsWith('GROUP:')) {
      // 有遊戲回報的艦種時以艦種為準，否則看位置名稱開頭
      if (shipClass) {
        if (t.slice(6) === shipClass) return true;
        continue;
      }
      const prefixes = GROUP_PREFIXES[t.slice(6)] || [t.slice(6)];
      if (prefixes.some((p) => slot.startsWith(p))) return true;
    }
  }
  return false;
}

function safeSend(ws, obj) {
  try {
    ws.send(JSON.stringify(obj));
  } catch {}
}
