/* ============================================================
   Console — the server's output, live, with a command box.

   On a node running the BlessForge agent the browser follows the
   panel's own websocket, on this page's origin (so wss:// behind a
   proxy or tunnel), which relays the node's: lines arrive as they
   are written, and commands go back the same way. If the socket
   cannot open -- or there is no agent (the in-memory engine) -- it
   falls back to the panel's polled stream. Two
   behaviours matter either way, both about reading scrollback on
   a chatty server: following pauses the moment you scroll up and
   resumes at the bottom, and the filter never discards lines, it
   only hides them.
   ============================================================ */

import {
  h, hl, mount, clear, icon, api, toast, toastError, pill, empty,
  loadingFox, debounce, segmented, prefs, copyText,
} from '../core.js';

const LEVEL = [
  [/\b(ERROR|FATAL|SEVERE|Exception|Caused by:)\b/i, 'err'],
  [/\bWARN(ING)?\b/i, 'warn'],
  [/\b(Done \(|Starting minecraft server|Preparing level)\b/i, 'ok'],
  [/<[^>]{1,20}>/, 'chat'],
  [/\bINFO\b/i, 'info'],
];

function levelOf(line) {
  for (const [re, cls] of LEVEL) if (re.test(line)) return cls;
  return '';
}

/* `ctx.customer`: this is a customer's own console (views/console.js). The
   same pane, with words that do not send them to screens they do not have. */
export async function render(ctx) {
  const node = h('div');
  const SOURCE = ctx.customer
    ? { live: ['live', 'Lines arrive as the server writes them'],
      buffer: ['live console', 'The output since this server last started'],
      file: ['from the log', 'Read from the log of the last time this server ran'] }
    : { live: ['live from the node', 'Live from the node, relayed over a websocket'],
      buffer: ['live console', 'The node started this server and is holding its output'],
      file: ['logs/latest.log', 'Read from the log file — the node has not started this '
        + 'server since it came up'] };
  const sourced = (which) => {
    [sourcePill.textContent, sourcePill.title] = SOURCE[which];
  };
  const term = h('div.term', {
    role: 'log', 'aria-live': 'off', 'aria-label': 'Server console',
    tabIndex: 0,
  });
  const statusPill = h('span.pill.dead', 'connecting');
  const sourcePill = h('span.pill.ghost', '—');
  const countPill = h('span.pill.ghost', '0 lines');

  let follow = true;
  let filter = prefs.get('console.filter', 'all');
  let query = '';
  let lines = [];
  let source = null;
  let socket = null;
  let socketFailures = 0;
  let mayType = true;
  let closed = false;

  const cmd = h('input.inp', {
    placeholder: ctx.running ? 'Type a command and press Enter (no leading /)'
      : 'The server is not running',
    disabled: !ctx.running,
    'aria-label': 'Send a command to the server',
    onkeydown: (e) => {
      if (e.key === 'Enter') { send(); return; }
      if (e.key === 'ArrowUp') { e.preventDefault(); history(-1); }
      if (e.key === 'ArrowDown') { e.preventDefault(); history(1); }
    },
  });

  let sent = prefs.get('console.history', []);
  let histIdx = sent.length;

  function history(delta) {
    if (!sent.length) return;
    histIdx = Math.max(0, Math.min(sent.length, histIdx + delta));
    cmd.value = sent[histIdx] ?? '';
    cmd.setSelectionRange(cmd.value.length, cmd.value.length);
  }

  async function send() {
    const line = cmd.value.trim();
    if (!line) return;
    cmd.value = '';
    sent = [...sent.filter((s) => s !== line), line].slice(-40);
    histIdx = sent.length;
    prefs.set('console.history', sent);
    // Over the socket the node echoes the command into the console itself.
    if (socket && socket.readyState === WebSocket.OPEN) {
      if (!mayType) {
        toast('You can read this console but not type into it.', 'warn');
        return;
      }
      socket.send(JSON.stringify({ type: 'command', command: line }));
      return;
    }
    try {
      await api.post(`/api/instances/${ctx.id}/command`, { command: line });
      push([`> ${line}`], true);
    } catch (e) {
      toastError(e, 'The server did not accept that');
    }
  }

  function matches(line) {
    if (query && !line.toLowerCase().includes(query.toLowerCase())) return false;
    if (filter === 'all') return true;
    const l = levelOf(line);
    if (filter === 'errors') return l === 'err';
    if (filter === 'warnings') return l === 'err' || l === 'warn';
    if (filter === 'chat') return l === 'chat';
    return true;
  }

  function repaint() {
    clear(term);
    const shown = lines.filter(matches);
    for (const line of shown) term.append(renderLine(line));
    countPill.textContent = query || filter !== 'all'
      ? `${shown.length} of ${lines.length}` : `${lines.length} lines`;
    if (follow) term.scrollTop = term.scrollHeight;
  }

  function renderLine(line) {
    const cls = levelOf(line);
    return h(`div.ln${cls ? `.${cls}` : ''}`, line);
  }

  function push(fresh, local) {
    if (!fresh.length) return;
    lines.push(...fresh);
    // The buffer is unbounded on the server side but the DOM is not: past a
    // few thousand nodes scrolling stutters, and nobody reads line 12,000.
    if (lines.length > 3000) lines = lines.slice(-2500);
    const atBottom = term.scrollHeight - term.scrollTop - term.clientHeight < 40;
    for (const line of fresh) {
      if (matches(line)) term.append(renderLine(line));
    }
    while (term.childElementCount > 3000) term.firstElementChild.remove();
    countPill.textContent = `${lines.length} lines`;
    if (follow && atBottom) term.scrollTop = term.scrollHeight;
    if (local) term.scrollTop = term.scrollHeight;
  }

  term.addEventListener('scroll', () => {
    const atBottom = term.scrollHeight - term.scrollTop - term.clientHeight < 40;
    if (atBottom !== follow) {
      follow = atBottom;
      followBtn.setAttribute('aria-pressed', String(follow));
      mount(followBtn, icon(follow ? 'eye' : 'minus', 13),
        h('span', follow ? 'Following' : 'Paused'));
    }
  }, { passive: true });

  const followBtn = h('button.btn.sm.ghost', {
    'aria-pressed': 'true',
    onclick: () => {
      follow = !follow;
      if (follow) term.scrollTop = term.scrollHeight;
      followBtn.setAttribute('aria-pressed', String(follow));
      mount(followBtn, icon(follow ? 'eye' : 'minus', 13),
        h('span', follow ? 'Following' : 'Paused'));
    },
  }, icon('eye', 13), h('span', 'Following'));

  function setRunning(running) {
    statusPill.className = `pill ${running ? 'ok' : 'dead'}`;
    statusPill.textContent = running ? 'running' : 'stopped';
    cmd.disabled = !running;
    cmd.placeholder = running
      ? 'Type a command and press Enter (no leading /)'
      : 'The server is not running';
  }

  /* The live socket. A dropped socket connects again; two failures in a
     row fall back to the polled stream for the rest of the visit. A socket
     that cannot even be made (the constructor throws: a ws:// address from
     an https page) counts as a failure, never as a hang. */
  async function connectSocket() {
    let info;
    try {
      info = await api.get(`/api/instances/${ctx.id}/console/socket`);
    } catch {
      return false;
    }
    if (!info?.available || closed) return false;
    mayType = info.may_type !== false;
    const url = info.url
      || `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}${info.path}`;
    return new Promise((resolve) => {
      let opened = false;
      try {
        socket = new WebSocket(url);
      } catch {
        socket = null;
        resolve(false);
        return;
      }
      socket.onopen = () => {
        opened = true;
        socketFailures = 0;
        sourced('live');
        resolve(true);
      };
      socket.onmessage = (event) => {
        let frame;
        try { frame = JSON.parse(event.data); } catch { return; }
        if (frame.type === 'backlog') {
          lines = frame.lines || [];
          repaint();
          setRunning(['starting', 'running'].includes(frame.state));
        } else if (frame.type === 'lines') {
          push(frame.lines || []);
        } else if (frame.type === 'stats') {
          setRunning(!!frame.running);
        } else if (frame.type === 'error') {
          toast(frame.message, 'warn');
        }
      };
      socket.onclose = () => {
        socket = null;
        if (!opened) { resolve(false); return; }
        if (closed) return;
        statusPill.className = 'pill warn';
        statusPill.textContent = 'reconnecting';
        socketFailures += 1;
        setTimeout(() => { if (!closed) connect(); }, 1500);
      };
    });
  }

  async function connect() {
    let live = false;
    if (socketFailures < 2) live = await connectSocket().catch(() => false);
    if (live || closed) return;
    connectStream();
  }

  function connectStream() {
    source?.close();
    source = new EventSource(`/api/instances/${ctx.id}/console/stream`);
    source.onmessage = (event) => {
      let frame;
      try { frame = JSON.parse(event.data); } catch { return; }
      if (frame.event === 'reset') {
        // The node's buffer is a ring; when it wraps, the tail no longer starts
        // where we left off and the honest answer is to repaint.
        lines = [];
        clear(term);
        return;
      }
      if (frame.event === 'error') {
        statusPill.className = 'pill bad';
        statusPill.textContent = 'stream error';
        return;
      }
      if (frame.source) sourced(frame.source === 'buffer' ? 'buffer' : 'file');
      if (typeof frame.running === 'boolean') {
        statusPill.className = `pill ${frame.running ? 'ok' : 'dead'}`;
        statusPill.textContent = frame.running ? 'running' : 'stopped';
        cmd.disabled = !frame.running;
        cmd.placeholder = frame.running
          ? 'Type a command and press Enter (no leading /)'
          : 'The server is not running';
      }
      if (frame.event === 'lines') push(frame.lines || []);
    };
    source.onerror = () => {
      if (closed) return;
      statusPill.className = 'pill warn';
      statusPill.textContent = 'reconnecting';
      // EventSource retries on its own; this only reports it.
    };
  }

  mount(node,
    h('div.listbar',
      statusPill, sourcePill, countPill,
      h('input.inp', {
        type: 'search', placeholder: 'Filter lines…', 'data-keep': 'console-filter',
        'aria-label': 'Filter console lines',
        style: { maxWidth: '200px', minHeight: '36px' },
        oninput: debounce((e) => { query = e.target.value; repaint(); }, 150),
      }),
      segmented([
        { value: 'all', label: 'All' },
        { value: 'warnings', label: 'Warnings' },
        { value: 'errors', label: 'Errors' },
        { value: 'chat', label: 'Chat' },
      ], filter, (v) => {
        filter = v; prefs.set('console.filter', v); repaint();
      }, 'Filter by severity'),
      h('div.grow'),
      followBtn,
      h('button.btn.icon.sm.ghost', {
        'aria-label': 'Copy everything shown', title: 'Copy',
        onclick: () => copyText(lines.filter(matches).join('\n'), 'Console'),
      }, icon('copy', 14)),
      h('button.btn.icon.sm.ghost', {
        'aria-label': 'Clear the view', title: 'Clear the view (not the log)',
        onclick: () => { lines = []; clear(term); countPill.textContent = '0 lines'; },
      }, icon('trash', 14)),
    ),
    term,
    h('div.term-bar',
      icon('chevronRight', 15),
      cmd,
      h('button.btn.sm.primary', {
        onclick: send, disabled: !ctx.running,
      }, hl(), h('span', 'Send')),
    ),
    h('p.muted', { style: { fontSize: '12px', marginTop: '10px' } },
      'Commands go straight to the server\'s standard input, exactly as if '
      + 'they were typed at its console. No leading slash. Up and down arrows '
      + 'walk back through what you have sent.'),
  );

  // Seed with a snapshot so the pane is not empty for the first poll.
  try {
    const snap = await api.get(`/api/instances/${ctx.id}/console`);
    lines = snap.lines || [];
    repaint();
    sourced(snap.source === 'buffer' ? 'buffer' : 'file');
    statusPill.className = `pill ${snap.running ? 'ok' : 'dead'}`;
    statusPill.textContent = snap.running ? 'running' : 'stopped';
    if (!lines.length) {
      term.append(h('div.ln.info', ctx.customer
        ? 'No output yet. It appears here once the server has been started.'
        : 'No output yet. If this server has never started, its log does not '
          + 'exist — a boot test from Overview is the quickest way to find out '
          + 'what it does.'));
    }
  } catch (e) {
    term.append(h('div.ln.err', `Could not read the console: ${e.message}`));
  }
  connect();

  return {
    node,
    dispose() { closed = true; source?.close(); socket?.close(); },
    onRunningChanged(running) {
      cmd.disabled = !running;
      statusPill.className = `pill ${running ? 'ok' : 'dead'}`;
      statusPill.textContent = running ? 'running' : 'stopped';
    },
  };
}
