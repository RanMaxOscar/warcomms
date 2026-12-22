// WarComms 雲端轉送（Cloudflare Worker + Durable Object）
//
// 每個「房間」是一個 Durable Object，負責：
//   - 記錄誰認領了哪個位置（DD1、BB1…）
//   - 回報：任何人 → 房間內所有人（不分指揮或隊員）
// 不保存任何戰況歷史。只保留房間密碼。
//
// 連線：wss://<你的網址>/ws/<房號>?key=<房間密碼>&name=<暱稱>&slot=<位置>

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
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
    const key = (url.searchParams.get('key') || '').slice(0, 64);
    const name = (url.searchParams.get('name') || '').slice(0, 24) || '隊員';
    const slot = (url.searchParams.get('slot') || '').toUpperCase().slice(0, 8) || null;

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
    server.serializeAttachment({ name, slot, id: crypto.randomUUID().slice(0, 8) });
    server.send(JSON.stringify({ type: 'hello' }));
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

    if (msg.type === 'claim') {
      // 認領位置（同一位置已有人在線時拒絕）
      const slot = String(msg.slot || '').toUpperCase().slice(0, 8);
      const taken = this.sockets().some(
        (s) => s.ws !== ws && s.info.slot === slot,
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
      // 指令功能已移除；讓還在用舊版的人知道指令沒有送出
      safeSend(ws, { type: 'error', text: '指令功能已移除，請更新 WarComms' });
      return;
    }

    if (msg.type === 'report') {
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
      for (const s of this.sockets()) {
        safeSend(s.ws, s.info.id === info.id ? { ...out, mine: true } : out);
      }
      return;
    }

    if (msg.type === 'ping') {
      safeSend(ws, { type: 'pong', ts: now });
    }
  }

  async broadcastRoster() {
    const members = this.sockets().map((s) => ({ slot: s.info.slot, name: s.info.name }));
    const roster = { type: 'roster', members };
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
