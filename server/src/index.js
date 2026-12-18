// WarComms 雲端轉送（Cloudflare Worker + Durable Object）試行版 v0.1
//
// 每個「房間」是一個 Durable Object，負責：
//   - 記錄位置清單（DD1、BB1…）與誰認領了哪個位置
//   - 指令：會長 → 指定位置／群組／全隊的隊員
//   - 回報、收到確認：隊員 → 只送給會長
// 不保存任何戰況歷史。房間設定（位置清單、密碼）與簡報卡圖片會保留。
//
// 連線：wss://<你的網址>/ws/<房號>?role=commander|member&key=<房間密碼>&name=<暱稱>&slot=<位置>
// 網頁面板：https://<你的網址>/

import PANEL_HTML from './panel.html';

const DEFAULT_SLOTS = ['DD1', 'DD2', 'CA1', 'CA2', 'BB1', 'BB2', 'CV1'];

// 群組：位置名稱以這些字開頭就歸入該群組（支援中文）
const GROUP_PREFIXES = {
  DD: ['DD', '驅逐', '驅'],
  CA: ['CA', 'CL', '巡洋', '巡'],
  BB: ['BB', '戰艦', '戰'],
  CV: ['CV', '航艦', '航母', '航'],
  SS: ['SS', '潛艇', '潛'],
};
// 遊戲回報的艦種 → 群組代號
const SHIP_CLASS = { DESTROYER: 'DD', CRUISER: 'CA', BATTLESHIP: 'BB', AIRCARRIER: 'CV', SUBMARINE: 'SS' };
const MAX_BRIEF_BYTES = 1_500_000;

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === '/' || url.pathname === '/panel') {
      return new Response(PANEL_HTML, {
        headers: { 'content-type': 'text/html; charset=utf-8' },
      });
    }
    const b = url.pathname.match(/^\/brief\/([A-Za-z0-9_-]{3,32})(?:\/([a-z0-9]{1,16}))?$/);
    if (b) {
      const id = env.ROOMS.idFromName(b[1].toUpperCase());
      return env.ROOMS.get(id).fetch(request);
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
    return cfg;
  }

  sockets() {
    return this.state.getWebSockets().map((ws) => ({ ws, info: ws.deserializeAttachment() || {} }));
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname.startsWith('/brief/')) return this.handleBrief(request, url);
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
        .slice(0, 12);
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

    if (msg.type === 'brief_show' && info.role === 'commander') {
      const list = (await this.state.storage.get('briefs')) || [];
      const card = list.find((x) => x.id === String(msg.id || ''));
      if (!card) return;
      const out = { type: 'brief', id: card.id, name: card.name, seconds: Math.min(Math.max(Number(msg.seconds) || 8, 2), 60), ts: now };
      for (const s of this.sockets()) safeSend(s.ws, out);
      return;
    }

    if (msg.type === 'brief_list' && info.role === 'commander') {
      safeSend(ws, { type: 'briefs', list: (await this.state.storage.get('briefs')) || [] });
      return;
    }

    if (msg.type === 'ping') {
      safeSend(ws, { type: 'pong', ts: now });
    }
  }

  // ---- 地圖簡報卡：會長上傳圖片，推送時全隊疊加層顯示 ----
  async handleBrief(request, url) {
    const cfg = await this.config();
    const key = url.searchParams.get('key') || '';
    if (cfg.key === null || cfg.key !== key) return new Response('房間密碼錯誤', { status: 403 });
    const briefId = url.pathname.split('/')[3];
    const list = (await this.state.storage.get('briefs')) || [];
    if (request.method === 'GET' && !briefId) {
      return Response.json(list);
    }
    if (request.method === 'GET') {
      const data = await this.state.storage.get('brief:' + briefId);
      if (!data) return new Response('找不到', { status: 404 });
      const meta = list.find((x) => x.id === briefId) || {};
      return new Response(data, { headers: { 'content-type': meta.type || 'image/jpeg', 'cache-control': 'private, max-age=3600' } });
    }
    const role = url.searchParams.get('role');
    if (role !== 'commander') return new Response('只有會長可以修改簡報卡', { status: 403 });
    if (request.method === 'POST') {
      const buf = await request.arrayBuffer();
      if (buf.byteLength === 0 || buf.byteLength > MAX_BRIEF_BYTES) return new Response('圖片太大', { status: 413 });
      if (list.length >= 30) return new Response('簡報卡最多 30 張', { status: 400 });
      const id = Date.now().toString(36);
      const name = (url.searchParams.get('name') || '未命名').slice(0, 30);
      const type = (request.headers.get('content-type') || 'image/jpeg').slice(0, 40);
      await this.state.storage.put('brief:' + id, buf);
      list.push({ id, name, type, size: buf.byteLength });
      await this.state.storage.put('briefs', list);
      this.toCommanders({ type: 'briefs', list });
      return Response.json({ id });
    }
    if (request.method === 'DELETE' && briefId) {
      await this.state.storage.delete('brief:' + briefId);
      const next = list.filter((x) => x.id !== briefId);
      await this.state.storage.put('briefs', next);
      this.toCommanders({ type: 'briefs', list: next });
      return Response.json({ ok: true });
    }
    return new Response('不支援', { status: 405 });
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
