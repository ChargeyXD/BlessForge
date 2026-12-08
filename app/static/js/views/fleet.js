/* ============================================================
   Fleet — every server on every node, at a glance.

   The one word each card leads with is `state`, computed on the
   server so the rail, this grid and any activity chip can never
   disagree about what a server is doing. `orphan` is the one
   worth naming: a record whose files have gone, or whose node
   is not answering, fails every request about it, which looks
   like a broken app unless it is said out loud.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, bar, bytes,
  empty, skeletonGrid, confirmDialog, segmented, prefs, duration, titleCase,
  seal, stateInfo, lanternMeter, setMeter,
} from '../core.js';
import { run } from '../jobs.js';
import {
  state, refreshInstances, refreshGroups, go, topActions, bannerIfUnhealthy,
  onState, onLive, groupOf, motif, lastRan, engineLabel, NEEDS_YOU,
} from '../app.js';
import { may, isAdmin } from '../auth.js';

const LOADER_ART = {
  fabric: '/assets/loader-fabric.png',
  forge: '/assets/loader-forge.png',
  neoforge: '/assets/loader-neoforge.png',
  quilt: '/assets/loader-quilt-light.png',
  vanilla: '/assets/loader-vanilla.svg',
  paper: '/assets/loader-paper.png',
  purpur: '/assets/loader-purpur.png',
  folia: '/assets/loader-folia.webp',
  spigot: '/assets/loader-spigot.png',
  bukkit: '/assets/loader-bukkit.png',
};
export const loaderArt = (loader) => LOADER_ART[(loader || '').toLowerCase()] || null;

/* Why a server is in "Needs you", in one line, and the one fix for it. */
function trouble(s) {
  if (s.state === 'crashed') {
    return { why: 'It stopped on its own. Diagnose reads the crash and names what broke.',
      fix: 'diagnose' };
  }
  if (s.state === 'incomplete') {
    return { why: 'The loader install stopped half-way. Finishing keeps the name, port and '
      + 'anything uploaded.', fix: 'finish' };
  }
  if (s.state === 'orphan') {
    return { why: 'Its node is not answering, or cannot read its folder. The record is '
      + 'kept until you decide.', fix: 'node' };
  }
  if ((s.problems || 0) > 0) {
    return { why: `${s.problems} problem${s.problems > 1 ? 's' : ''} found by the last check.`,
      fix: 'diagnose' };
  }
  return null;
}
/* A stopped server reads nothing, which is a fact; a server whose node has
   gone quiet reads unknown, which is not the same thing. */
const reading = (s, value) => (s.node_down || s.state === 'orphan' ? null
  : s.state === 'running' ? value : 0);
const urgent = (s) => NEEDS_YOU.has(s.state) || (s.problems || 0) > 0;

const SORTS = {
  urgent: (a, b) => Number(urgent(b)) - Number(urgent(a))
    || Number(b.state === 'running') - Number(a.state === 'running')
    || String(a.name || '').localeCompare(String(b.name || '')),
  name: (a, b) => String(a.name || '').localeCompare(String(b.name || '')),
  busy: (a, b) => (b.players || 0) - (a.players || 0) || (b.cpu || 0) - (a.cpu || 0),
};

export async function render() {
  const node = h('div.wrap.fleet');
  let filter = prefs.get('fleet.filter', 'all');
  let sort = prefs.get('fleet.sort', 'urgent');
  let hangBy = prefs.get('fleet.hang', 'state');
  let query = '';
  // The rack filter is a SECOND axis, not a fifth segment: "running" and
  // "on the Survival rack" are different questions and you routinely want
  // to ask both at once. Remembered, but validated against the racks that
  // still exist -- a rack deleted from another tab must not leave this
  // screen permanently showing nothing.
  let rackId = prefs.get('fleet.rack', '');
  let unsub = null;
  let unsubLive = null;
  // Committed memory per node: the running servers' limits against its RAM.
  let memory = [];
  // Players across the fleet, last 24 hours (app/history.py).
  let trend = null;
  const live = new Map();     // server_id -> { cpu, ram, players } nodes, patched
  const loadMemory = () => api.get('/api/nodes/memory')
    .then((r) => { memory = r.nodes || []; paint(); }).catch(() => {});
  const loadTrend = () => api.get('/api/fleet/history?hours=24')
    .then((r) => { trend = r; paintTrend(); }).catch(() => {});
  const trendHost = h('div.kpi-spark');

  topActions();

  function paintTrend() {
    const pts = (trend?.points || []).map((p) => ({ t: p.t, v: p.online }));
    mount(trendHost, pts.length > 1 ? sparkline(pts, {
      label: `Players over the last day: peak ${trend.peak_online}`,
    }) : null);
  }

  function paint() {
    const banner = bannerIfUnhealthy();
    const all = state.instances;
    const racks = state.groups.groups || [];
    const assign = state.groups.assign || {};
    if (rackId && rackId !== '__yard__'
        && !racks.some((g) => g.id === rackId)) {
      rackId = '';
      prefs.set('fleet.rack', '');
    }
    const inRack = (s) => (rackId === '__yard__'
      ? !assign[s.server_id]
      : assign[s.server_id] === rackId);
    const q = query.trim().toLowerCase();
    const shown = all.filter((s) => {
      if (rackId && !inRack(s)) return false;
      if (q && !`${s.name} ${s.pack?.name || ''} ${s.loader || ''} ${s.minecraft || ''} ${s.port}`
        .toLowerCase().includes(q)) return false;
      if (filter === 'all') return true;
      if (filter === 'running') return s.state === 'running';
      if (filter === 'stopped') return s.state !== 'running';
      if (filter === 'attention') return urgent(s);
      return true;
    }).sort(SORTS[sort] || SORTS.urgent);

    const counts = {
      running: all.filter((s) => s.state === 'running').length,
      players: all.reduce((n, s) => n + (s.running ? (s.players || 0) : 0), 0),
      attention: all.filter(urgent).length,
      mods: all.reduce((n, s) => n + (s.mod_count || 0), 0),
    };
    const nodes = state.health?.checks?.engine;
    live.clear();

    mount(node,
      banner,
      h('header.sec-head.fleet-head',
        h('div.fh-words',
          h('h2', 'The fleet'),
          h('p.lede', all.length
            ? `${all.length} server${all.length === 1 ? '' : 's'} on ${nodes?.ok
              ? `${nodes.nodes} node${nodes.nodes === 1 ? '' : 's'}` : 'a node that is not answering'}. `
              + `${counts.running} up, ${counts.players} player${counts.players === 1 ? '' : 's'} `
              + `online${counts.attention ? `, and ${counts.attention} need${counts.attention === 1 ? 's' : ''} you` : ''}.`
            : 'Nothing hangs here yet.'),
          h('p.fleet-engine.mono', engineLabel(nodes?.driver || state.health?.config?.engine))),
        h('span.grow'),
        h('div.btnrow',
          h('a.btn', { href: '#/discover' }, h('span', 'Discover a modpack')),
          may('server.create') ? h('a.btn.primary', { href: '#/create' }, icon('plus', 15),
            h('span', 'New server')) : null)),

      // m.pool: the machine's memory is split, and this is the part kept
      // for these servers (app/pools.py) -- not the whole machine.
      all.length ? h('div.fleet-figs',
        h('div.fleet-fig',
          h('span.lbl', 'Players, last day'), trendHost,
          h('b.tnum', String(counts.players)), h('span.sub', 'online now')),
        ...memory.filter((m) => m.total_mb).map((m) => h(
          `div.fleet-fig${m.committed_mb > m.total_mb ? '.warn' : ''}`,
          h('span.lbl', memory.length > 1 ? `Memory · ${m.node}` : 'Memory committed'),
          bar(Math.min(100, (m.committed_mb / m.total_mb) * 100),
            m.committed_mb > m.total_mb ? 'warn' : ''),
          h('b.tnum', `${(m.committed_mb / 1024).toFixed(1)} of `
            + `${(m.total_mb / 1024).toFixed(m.pool ? 1 : 0)} GB`),
          h('span.sub', m.committed_mb > m.total_mb
            ? (m.pool ? 'more than is kept for these servers' : 'more than the machine has')
            : (m.pool ? 'running servers’ limits, of the memory kept for them'
              : 'running servers’ limits')))),
      ) : null,

      all.length ? h('div.fleet-bar',
        segmented([
          { value: 'all', label: 'All', count: all.length },
          { value: 'running', label: 'Up', count: counts.running },
          { value: 'stopped', label: 'Down', count: all.length - counts.running },
          { value: 'attention', label: 'Needs you', count: counts.attention },
        ], filter, (v) => { filter = v; prefs.set('fleet.filter', v); paint(); },
          'Filter servers'),
        h('label.fleet-search',
          icon('search', 15),
          h('input', {
            type: 'search', value: query, placeholder: 'Name, pack, loader or port',
            'data-keep': 'fleet-search', 'aria-label': 'Search the fleet',
            oninput: (e) => { query = e.target.value; paint(); },
          })),
        segmented([
          { value: 'urgent', label: 'Urgent first' },
          { value: 'name', label: 'A–Z' },
          { value: 'busy', label: 'Busiest' },
        ], sort, (v) => { sort = v; prefs.set('fleet.sort', v); paint(); }, 'Sort'),
        racks.length ? segmented([
          { value: 'state', label: 'By state' },
          { value: 'rack', label: 'By rack' },
        ], hangBy, (v) => { hangBy = v; prefs.set('fleet.hang', v); paint(); }, 'Hang by')
          : null,
      ) : null,

      racks.length ? h('div.rackbar', { role: 'group', 'aria-label': 'Rack' },
        h('span.rb-lbl.mono', 'Racks'),
        rackChip('', 'All', all.length, null, rackId, (v) => {
          rackId = v; prefs.set('fleet.rack', v); paint();
        }),
        ...racks.map((g) => rackChip(g.id, g.name,
          all.filter((s) => assign[s.server_id] === g.id).length,
          g.motif, rackId, (v) => {
            rackId = v; prefs.set('fleet.rack', v); paint();
          })),
        rackChip('__yard__', 'Open yard',
          all.filter((s) => !assign[s.server_id]).length, 'yuki', rackId,
          (v) => { rackId = v; prefs.set('fleet.rack', v); paint(); }),
        h('a.rb-more', { href: '#/groups' }, 'arrange…'),
      ) : null,

      ...portGroups(all),

      !all.length
        ? (state.health?.ready
          ? empty('placeblock', 'No servers yet',
            'Raise one from a loader and a version, install a modpack from the '
            + 'catalogue, or bring a CurseForge export you already have.',
            may('server.create')
              ? h('a.btn.primary', { href: '#/create' }, hl(), h('span', 'New server')) : null,
            h('a.btn', { href: '#/discover' }, hl(), h('span', 'Discover a modpack')))
          : empty('sneakwalk', 'No node is answering yet',
            'BlessForge cannot reach the node that runs the servers. '
            + 'Settings lists exactly what is missing.',
            h('a.btn.primary', { href: isAdmin() ? '#/gate/nodes' : '#/settings' },
              hl(), h('span', isAdmin() ? 'Check the nodes' : 'Settings'))))
        : shown.length
          ? groups(shown, hangBy, racks, assign)
          : h('div.note', rackId
            ? 'Nothing on that rack matches that filter.'
            : 'Nothing matches that.'),
    );
  }

  /* The servers hang in groups from ropes: "Needs you" first on a red cord,
     then what is up, then what is resting -- or one rope per rack. */
  function groups(list, by, racks, assign) {
    const sets = [];
    if (by === 'rack' && racks.length) {
      for (const g of racks) {
        const members = list.filter((s) => assign[s.server_id] === g.id);
        if (members.length) sets.push({ title: g.name, glyph: motif(g.motif).glyph, members });
      }
      const yard = list.filter((s) => !assign[s.server_id]);
      if (yard.length) sets.push({ title: 'The open yard', glyph: '庭', members: yard });
    } else {
      const bad = list.filter(urgent);
      const up = list.filter((s) => !urgent(s) && s.state === 'running');
      const rest = list.filter((s) => !urgent(s) && s.state !== 'running');
      if (bad.length) sets.push({ title: 'Needs you', glyph: '急', members: bad, kind: 'alarm' });
      if (up.length) sets.push({ title: 'Lit', glyph: '灯', members: up });
      if (rest.length) sets.push({ title: 'Resting', glyph: '休', members: rest, kind: 'quiet' });
    }
    return h('div.fleet-sets', ...sets.map((set) => h(`section.fleet-set${set.kind ? `.${set.kind}` : ''}`,
      { 'aria-label': set.title },
      h('h3.fleet-set-h', h('span', set.title), h('small.tnum', String(set.members.length))),
      h('div.fleet-grid', ...set.members.map((s) => plaque(s))))));
  }

  /* One server: its name and stamp, what it runs, why it needs you if it
     does, two readings, and the one or two things you would do next. */
  function plaque(s) {
    const art = loaderArt(s.loader);
    const st = stateInfo(s.state);
    const open = () => go(`/i/${s.server_id}/overview`);
    const g = groupOf(s.server_id);
    const t = trouble(s);
    const up = s.state === 'running';
    const cpu = h('b');
    const ram = h('b');
    const players = h('span.tnum');
    const cpuMeter = lanternMeter(reading(s, s.cpu));
    const ramMeter = lanternMeter(reading(s, s.mem), { warn: 70, hot: 88 });
    live.set(s.server_id, { cpu, ram, players, cpuMeter, ramMeter });
    const what = [
      s.pack?.name ? `${s.pack.name}${s.pack.version ? ` ${s.pack.version}` : ''}`
        : s.managed === false ? 'Not made here' : '',
      [titleCase(s.loader || ''), s.minecraft].filter(Boolean).join(' ') || 'unmanaged',
    ].filter(Boolean).join(' · ');

    const el = h(`article.k-card.fleet-card.st-${s.state || 'stopped'}`, {
      role: 'link', tabIndex: 0, 'aria-label': `${s.name || 'Server'}: ${st.label}. Open it.`,
      onclick: (e) => { if (!e.target.closest('button,a')) open(); },
      onkeydown: (e) => {
        if ((e.key === 'Enter' || e.key === ' ') && e.target === e.currentTarget) {
          e.preventDefault(); open();
        }
      },
    },
      h('div.fc-top',
        h('span.fc-tick', { 'aria-hidden': 'true' }),
        h('h3.fc-name.trunc', s.name || s.server_id.slice(0, 8)),
        seal(s.state || 'stopped', { size: 'sm' })),
      h('div.fc-what',
        art ? h('img', { src: art, alt: '', width: 18, height: 18, loading: 'lazy' })
          : icon('box', 15),
        h('span.trunc', { title: what }, what)),
      t ? h('p.fc-why', t.why) : null,
      s.node_down ? h('p.fc-why', 'Its node is not answering: this is the last '
        + 'reading it sent.') : null,
      s.state === 'orphan' ? null : h('div.fc-gauges',
        h('div.k-gauge', { title: s.cpu_allowance && s.cpu_cores != null
          ? `${s.cpu_cores.toFixed(1)} of the ${s.cpu_allowance} cores it may use are busy`
          : 'A share of the cores this server may use' },
        h('span', 'CPU'), cpuMeter, cpu),
        h('div.k-gauge', { title: s.mem_kind === 'heap'
          ? 'How full its heap is, after Java\'s last collection'
          : 'Its memory, against its own limit' },
        h('span', s.mem_kind === 'heap' ? 'Heap' : 'Memory'), ramMeter, ram)),
      h('div.fc-foot',
        h('span.fc-players', icon('users', 14), players),
        (s.mod_count || 0) > 0 ? h('span', `${s.mod_count} ${PLUGIN_LOADERS.has(
          (s.loader || '').toLowerCase()) ? 'plugins' : 'mods'}`) : null,
        h('button.racktag', {
          type: 'button',
          'aria-label': g ? `${s.name} is on the ${g.name} rack. Move it.`
            : `${s.name} is not on a rack. Hang it.`,
          onclick: (e) => { e.stopPropagation(); hang(s); },
        }, icon('layers', 12), h('span.trunc', g ? g.name : 'No rack')),
        h('span.grow'),
        s.port ? h('span.mono', `port ${s.port}`) : null),
      h('div.fc-acts', ...actionsFor(s)),
    );
    if (g) el.style.setProperty('--g-ink', motif(g.motif).ink);
    patchOne(s);
    return el;
  }

  /* Live numbers are written into the plaque, never rebuilt -- a stats event
     every few seconds must not restart every plaque's sway. */
  function patchOne(s) {
    const v = live.get(s.server_id);
    if (!v) return;
    const up = s.state === 'running';
    setMeter(v.cpuMeter, reading(s, s.cpu), 60, 85);
    setMeter(v.ramMeter, reading(s, s.mem), 70, 88);
    v.cpu.textContent = up && s.cpu !== null && s.cpu !== undefined
      ? `${Math.round(s.cpu)}%` : (s.node_down ? 'unknown' : '0%');
    v.ram.textContent = up && s.mem_bytes ? bytes(s.mem_bytes) : (s.node_down ? 'unknown' : '—');
    v.players.textContent = up && s.players !== null && s.players !== undefined
      ? `${s.players} of ${s.max_players ?? '—'}` : (s.state === 'orphan' ? 'unknown'
        : `0 of ${s.max_players ?? '—'}`);
  }

  if (!state.instances.length && state.health?.ready) {
    mount(node, skeletonGrid(6));
    await refreshInstances({ quiet: true }).catch(() => {});
  }
  refreshGroups();
  paint();
  loadMemory();
  loadTrend();
  unsub = onState(() => { paint(); paintTrend(); });
  unsubLive = onLive(() => { state.instances.forEach(patchOne); });
  const memTimer = setInterval(loadMemory, 20000);
  const trendTimer = setInterval(loadTrend, 300000);

  return {
    node,
    dispose: () => {
      unsub?.(); unsubLive?.(); clearInterval(memTimer); clearInterval(trendTimer);
    },
  };
}

const PLUGIN_LOADERS = new Set(['paper', 'purpur', 'folia', 'spigot', 'bukkit']);

/* Each state's buttons: what you would want to do next, and nothing else. */
function actionsFor(s) {
  const stop = (e) => e.stopPropagation();
  const enter = h('a.btn.sm.ghost', { href: `#/i/${s.server_id}/overview`, onclick: stop },
    h('span', 'Open'), icon('arrowRight', 13));
  const powerOk = may('server.power', s.server_id);
  if (s.state === 'incomplete') {
    return [h('button.btn.sm.gold', {
      onclick: (e) => { stop(e); retryLoader(s); }, disabled: !may('mods.manage', s.server_id),
    }, hl(), icon('wrench', 13), h('span', 'Finish setup')), enter];
  }
  if (s.state === 'orphan') {
    return [isAdmin() ? h('a.btn.sm', { href: '#/gate/nodes', onclick: stop }, hl(),
      icon('node', 13), h('span', 'Check the node')) : null, enter];
  }
  if (s.state === 'crashed') {
    return [h('a.btn.sm.danger', { href: `#/i/${s.server_id}/diagnose`, onclick: stop },
      hl(), icon('wrench', 13), h('span', 'Diagnose')),
    h('button.btn.sm', { disabled: !powerOk, onclick: (e) => { stop(e); action(s, 'start_server'); } },
      hl(), icon('play', 13), h('span', 'Start')), enter];
  }
  if (s.state === 'running') {
    return [h('button.btn.sm.ghost', {
      disabled: !powerOk, onclick: (e) => { stop(e); action(s, 'stop_server'); },
    }, icon('stop', 13), h('span', 'Stop')),
    h('button.btn.icon.sm.ghost', {
      'aria-label': `Restart ${s.name}`, disabled: !powerOk,
      onclick: (e) => { stop(e); action(s, 'restart_server'); },
    }, icon('restart', 14)), enter];
  }
  return [h('button.btn.sm.primary', {
    disabled: !powerOk, onclick: (e) => { stop(e); action(s, 'start_server'); },
  }, hl(), icon('play', 13), h('span', 'Start')), enter];
}

/* A small line of the last day, drawn by hand: no chart library for twenty
   points. The newest point is marked; the area under it is a sakura wash. */
export function sparkline(points, { width = 160, height = 34, label = '' } = {}) {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
  svg.setAttribute('class', 'spark');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', label);
  const t0 = points[0].t;
  const t1 = points[points.length - 1].t;
  const max = Math.max(1, ...points.map((p) => p.v || 0));
  const x = (t) => ((t - t0) / Math.max(1, t1 - t0)) * (width - 4) + 2;
  const y = (v) => height - 3 - ((v || 0) / max) * (height - 8);
  const line = points.map((p, i) => `${i ? 'L' : 'M'}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join('');
  const area = `${line}L${x(t1).toFixed(1)},${height}L${x(t0).toFixed(1)},${height}Z`;
  const a = document.createElementNS(NS, 'path');
  a.setAttribute('d', area);
  a.setAttribute('class', 'spark-area');
  const l = document.createElementNS(NS, 'path');
  l.setAttribute('d', line);
  l.setAttribute('class', 'spark-line');
  const last = points[points.length - 1];
  const dot = document.createElementNS(NS, 'circle');
  dot.setAttribute('cx', x(last.t).toFixed(1));
  dot.setAttribute('cy', y(last.v).toFixed(1));
  dot.setAttribute('r', '2.6');
  dot.setAttribute('class', 'spark-dot');
  svg.append(a, l, dot);
  return svg;
}

function rackChip(value, label, count, motifName, current, onpick) {
  const chip = h('button.chip.rackchip', {
    type: 'button',
    'aria-pressed': String(current === value),
    onclick: () => onpick(current === value && value ? '' : value),
  },
    motifName
      ? h('span.rc-g', { 'aria-hidden': 'true' }, motif(motifName).glyph)
      : null,
    h('span', label),
    h('span.rc-n.tnum', String(count)),
  );
  if (motifName) chip.style.setProperty('--g-ink', motif(motifName).ink);
  return chip;
}

/* The rack picker lives on the Racks screen and is loaded on demand, so a
   fleet that nobody groups never downloads it. One implementation either
   way -- the alternative is two dialogs that drift apart. */
async function hang(s) {
  try {
    const mod = await import('./groups.js');
    await mod.openHangPicker([s]);
  } catch (e) {
    toastError(e, 'Could not open the rack picker');
  }
}

/* Servers sharing one port -- one address, switched between, one running
   at a time: a line per port, saying which is up. */
function portGroups(all) {
  const byPort = new Map();
  for (const s of all) {
    if (!s.port) continue;
    byPort.set(s.port, [...(byPort.get(s.port) || []), s]);
  }
  return [...byPort].filter(([, list]) => list.length > 1)
    .sort(([a], [b]) => a - b)
    .map(([port, list]) => h('div.note.fleet-port',
      h('b', `Port ${port}: `),
      list.map((s) => `${s.name} ${s.state === 'running' ? '● running' : '○'}`)
        .join(', ')));
}

export async function action(s, act) {
  const verb = { start_server: 'Starting', stop_server: 'Stopping',
    restart_server: 'Restarting', kill_server: 'Killing',
    switch_server: 'Switching to' }[act];
  if (act === 'stop_server' && s.players > 0) {
    const ok = await confirmDialog({
      title: `Stop ${s.name}?`,
      message: `${s.players} player${s.players > 1 ? 's are' : ' is'} connected. `
        + 'Stopping saves the world and disconnects them.',
      confirmLabel: 'Stop anyway',
      danger: true,
    });
    if (!ok) return;
  }
  try {
    const res = await api.post(`/api/instances/${s.server_id}/action/${act}`);
    toast(res.why || `${verb} ${s.name}…`, res.upgraded ? 'warn' : 'ok');
    setTimeout(() => refreshInstances({ quiet: true }), 1200);
    setTimeout(() => refreshInstances({ quiet: true }), 5000);
  } catch (e) {
    // Past the machine's memory, or past the house pool on a machine whose
    // kernel holds the pools apart: a warning to confirm, not a refusal.
    if (e?.status === 409 && e?.body?.overcommit
        && ['start_server', 'restart_server', 'switch_server'].includes(act)) {
      const ok = await confirmDialog({
        title: `Start ${s.name} anyway?`,
        message: e.message,
        confirmLabel: 'Start anyway',
      });
      if (ok) {
        try {
          const res = await api.post(
            `/api/instances/${s.server_id}/action/${act}?confirm=true`);
          toast(res.why || `Starting ${s.name}…`, 'ok');
          setTimeout(() => refreshInstances({ quiet: true }), 1200);
        } catch (err) { toastError(err, `Could not start ${s.name}`); }
      }
      return;
    }
    // A fixed port another app holds: offer the next free one.
    const nextFree = e?.body?.next_free;
    if (e?.status === 409 && nextFree && act === 'start_server') {
      const ok = await confirmDialog({
        title: `Port ${e.body.taken} is taken`,
        message: `${e.message} Use the next free port (${nextFree}) for ${s.name}?`,
        confirmLabel: `Use port ${nextFree}`,
      });
      if (ok) {
        try {
          await api.post(`/api/instances/${s.server_id}/port`, { port: nextFree });
          await action(s, 'start_server');
        } catch (err) { toastError(err); }
      }
      return;
    }
    // Another server holds the port: offer to switch rather than only fail.
    const other = e?.body?.conflict;
    if (e?.status === 409 && other && act !== 'switch_server') {
      const ok = await confirmDialog({
        title: `Switch to ${s.name}?`,
        message: `${other.name} is running on port ${other.port}, which ${s.name} `
          + `uses too. Switching stops ${other.name} the normal way (it saves `
          + `its world) and then starts ${s.name}.`,
        confirmLabel: 'Switch to this server',
      });
      if (ok) await action(s, 'switch_server');
      return;
    }
    toastError(e, `Could not ${act.split('_')[0]} ${s.name}`);
  }
}

export function retryLoader(s) {
  return run(`/api/instances/${s.server_id}/loader/reinstall`, {}, {
    title: `Finish setting up ${s.name}`,
    onEnd: (rec) => {
      if (rec.status === 'done') {
        toast('The loader is installed. This server can start now.', 'ok');
        refreshInstances({ quiet: true });
      }
    },
  });
}
