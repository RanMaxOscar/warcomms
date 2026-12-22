// WarComms 雲端轉送（Cloudflare Worker + Durable Object）
//
// 每個「房間」是一個 Durable Object，負責：
//   - 記錄誰認領了哪個位置（DD1、BB1…）
//   - 回報：隊員 → 只送給會長
// 不保存任何戰況歷史。只保留房間密碼。
//
// 連線：wss://<你的網址>/ws/<房號>?role=commander|member&key=<房間密碼>&name=<暱稱>&slot=<位置>
// 網頁面板：https://<你的網址>/

import PANEL_HTML from './panel.html';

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

  // ---- 房間設定（存在 Durable Object 儲存裡，會永久保留）----
  async config() {
    return (await this.state.storage.get('cfg')) || { key: null };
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
    server.send(JSON.stringify({ type: 'hello', role }));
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

    if (msg.type === 'cmd') {
      // 指令功能已移除；讓還在用舊版的會長知道指令沒有送出
      safeSend(ws, { type: 'error', text: '指令功能已移除，請更新 WarComms' });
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
        ts: now,
      };
      if (!out.text) return;
      this.toCommanders(out);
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
    const members = this.sockets()
      .filter((s) => s.info.role === 'member')
      .map((s) => ({ slot: s.info.slot, name: s.info.name }));
    const commanders = this.sockets().filter((s) => s.info.role === 'commander').length;
    const roster = { type: 'roster', members, commanders };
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
    if (left.length === 0) return; // 房間密碼會保留
    await this.broadcastRoster();
  }
}

function safeSend(ws, obj) {
  try {
    ws.send(JSON.stringify(obj));
  } catch {}
}
