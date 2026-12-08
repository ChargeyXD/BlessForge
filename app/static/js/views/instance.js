/* ============================================================
   Instance — one server, and everything you can do to it.

   The tab set is not fixed: a Paper server gets Plugins where a
   Forge server gets Mods, because they are different folders
   with different catalogues behind them and pretending otherwise
   is how a plugin ends up in mods/ doing nothing.

   Live numbers come from /stats on a short poll while the tab is
   visible; everything else is read once per tab and refreshed on
   demand, so an idle browser is not a load on the node.

   The three live readings — CPU, memory, players — are not a
   corner of the header any more. They are a band of their own
   between the header and the tab strip, painted ONCE and then
   written into in place. See "THE VITALS RAIL" below; the
   distinction is load-bearing rather than tidiness.
   ============================================================ */

import {
  h, hl, mount, clear, icon, api, toast, toastError, pill, bytes, num,
  duration, empty, loadingFox, confirmDialog, prefs, ago, titleCase, copyText,
  pageSkeleton, heldFor, dissolve, mascot, seal, stateInfo, lanternMeter, setMeter,
} from '../core.js';
import { run } from '../jobs.js';
import { state, go, topActions, refreshInstances, groupOf } from '../app.js';
import { may, isAdmin } from '../auth.js';
import { action, retryLoader, loaderArt } from './fleet.js';

/* The tab shelf: every tab is a slip, in three groups
   -- Run (what it is doing), Build (what it is made of), Care (keeping it
   well). `needs` hides a slip from an account that cannot use it on this
   server; `down` greys it out, with the reason, when the state means it
   cannot work. */
const GROUPS = [
  ['Run', [
    { key: 'overview', label: 'Overview' },
    { key: 'console', label: 'Console', needs: 'console.read', down: true },
    { key: 'players', label: 'Players', down: true },
    { key: 'history', label: 'History' },
  ]],
  ['Build', [
    { key: 'mods', label: 'Mods', when: (i) => !i.plugins, down: true },
    { key: 'plugins', label: 'Plugins', when: (i) => i.plugins, down: true },
    { key: 'files', label: 'Files', needs: 'files.read', down: true },
    { key: 'configs', label: 'Configs', needs: 'files.read', down: true },
    // Only when Simple Voice Chat is in mods/ or plugins/ (app/voicechat.py).
    { key: 'voice', label: 'Voice', when: (i) => !!i.voice },
  ]],
  ['Care', [
    { key: 'tune', label: 'Tune', down: true },
    { key: 'diagnose', label: 'Diagnose' },
    { key: 'backups', label: 'World', down: true },
    { key: 'schedules', label: 'Schedules' },
    { key: 'undo', label: 'Undo', down: true },
    { key: 'rules', label: 'Rules' },
  ]],
];
const PLUGIN_FAMILIES = new Set(['paper', 'purpur', 'folia', 'spigot', 'bukkit']);

/* What each state says in its banner, and which mascot says it. */
function bannerFor(ctx, st) {
  const s = ctx.stats || {};
  const exit = s.last_exit || {};
  const live = s.state;
  if (st === 'running' && live === 'starting') {
    return { art: 'run', tone: 'warn', title: 'Starting up',
      text: 'The process is up and loading. It counts as running once the world '
        + 'is ready to join.' };
  }
  if (live === 'stopping') {
    return { art: 'sneakwalk', tone: 'warn', title: 'Stopping',
      text: 'It was asked to stop the normal way: it saves the world, then the '
        + 'process exits. If it hangs past its grace period, it is stopped for it.' };
  }
  if (st === 'running') return null;
  if (st === 'crashed') {
    return { art: 'death', tone: 'bad',
      title: exit.oom ? 'Killed for its memory limit' : 'It crashed',
      text: exit.oom
        ? 'The kernel stopped it because it used all the memory this server may '
          + 'use. That is a sizing problem, not a broken mod: give it more room in '
          + 'Tune, or lower the heap so it fits.'
        : `It stopped on its own${exit.code !== undefined && exit.code !== null
          ? ` (exit code ${exit.code})` : ''}. Diagnose reads the crash report and `
          + 'names what broke.',
      acts: [
        exit.oom ? ['Fix the memory in Tune', 'tune', 'sliders'] : null,
        ['Diagnose', 'diagnose', 'wrench'],
      ].filter(Boolean) };
  }
  if (st === 'orphan') {
    return { art: 'vanish', tone: 'plum', title: 'Lost',
      text: 'There is a record for this server, but its node cannot read its folder '
        + 'or is not answering. Every request about it fails until the node is back '
        + 'or the record is deleted.' };
  }
  if (st === 'incomplete') {
    return { art: 'placeblock', tone: 'gold', title: 'Setup unfinished',
      text: 'The loader install stopped half-way. Finishing retries just the loader '
        + 'and keeps the name, the port and anything already uploaded.',
      finish: true };
  }
  if (st === 'installing') {
    return { art: 'mine', tone: 'info', title: 'Being built',
      text: 'An install is running. The Activity tray along the bottom shows how far '
        + 'it has got.' };
  }
  return { art: 'idle', tone: 'dead', title: 'Resting',
    text: exit.at
      ? `Stopped ${ago(exit.at)}${exit.asked === false ? ', on its own' : ''}. `
        + 'A stopped server costs nothing.'
      : 'Not running. A stopped server costs nothing.' };
}

/* ============================================================
   THE VITALS RAIL
   ------------------------------------------------------------
   Three readings, three different objects, one frame.

     CPU      a torii standing in the tide. The water climbs the
              pillars with load and the crest line IS the
              reading; at full it reaches the kasagi.
     MEMORY   a chochin. Unlit while the server is down, filling
              with light as memory fills, glowing harder the
              fuller it gets.
     PLAYERS  blossoms. A count out of a max is not a percentage,
              so it gets no level at all: one mark per seat, open
              where a player is here and a closed bud where none
              is.

   Four things this had to get right, none of them decoration.

   1. HONESTY. A stopped server's /stats answers cpu 0, mem 0,
      mem_percent 0. Those are not readings, they are the shape
      of the payload — and a gauge resting at 0% is a lie that
      looks exactly like data. So an absent number stays `null`
      the whole way through (see `reading`), "not running" and
      "no reading" are different states with different art, and
      only a running server with a real figure gets a level.

   2. THE POLL MUST NOT RESTART THE MOTION. `paintHead` rebuilds
      the header every six seconds, and anything rebuilt loses
      its running CSS transitions — a gauge inside it would snap
      to each new value or replay from empty on every tick. So
      the rail lives in its OWN host, is built once, and the poll
      only writes values into it. That is the whole reason it is
      not a third column of the header.

   3. A STALLED TIMELINE MUST NOT LEAVE A WRONG NUMBER. Levels
      move on CSS transitions, which need no frames from us. The
      numerals roll on rAF, which does not fire in a background
      tab — so `roll` writes the FINAL value synchronously first
      and only then walks back and animates towards it, and a
      setTimeout (which does fire when throttled) collapses any
      half-finished roll onto the real figure. The worst case is
      a number that is right and did not move.

   4. IT CARRIES NO WIGGLING POLYGON, deliberately. Nothing here
      is a .card or a .btn, so it declares no layer that could
      argue with the three-layer contract those have, and it
      introduces no rule that could outrank .p5-hl.
   ============================================================ */

const REDUCED = window.matchMedia('(prefers-reduced-motion:reduce)');
const motionOn = () =>
  document.documentElement.classList.contains('js-motion') && !REDUCED.matches;

/* The one that matters. `Number(null)` is 0 and `Number('')` is 0, so the
   obvious cast turns "the node did not say" into "zero" — the exact lie this
   rail exists to stop telling. Absent stays absent. */
function reading(x) {
  if (x === null || x === undefined || x === '') return null;
  const v = Number(x);
  return Number.isFinite(v) ? v : null;
}

function toneFor(v, warn, hot) {
  if (v === null) return 'unknown';
  if (v >= hot) return 'hot';
  if (v >= warn) return 'warm';
  return 'calm';
}

const clamp01 = (v) => Math.max(0, Math.min(100, v));

function offReason(st, crashed) {
  if (crashed) return 'crashed';
  if (st === 'incomplete') return 'setup unfinished';
  if (st === 'orphan') return 'no server directory';
  return 'not running';
}

/* A figure that moves to its new value instead of cutting to it.

   The order is the safety argument. The true value is written FIRST, so a
   browser that never hands us a frame still shows the right number; the
   roll then steps back to the previous value and catches up. The timer is
   the second belt — setTimeout survives background throttling where rAF
   does not, so a tab hidden mid-roll cannot be left showing 2.1 GB of a
   3.4 GB reading. */
function roll(el, fmt) {
  let cur = null;
  let raf = 0;
  let timer = 0;
  const stop = () => {
    if (raf) cancelAnimationFrame(raf);
    clearTimeout(timer);
    raf = 0;
    timer = 0;
  };
  return {
    stop,
    set(v, format) {
      stop();
      const f = format || fmt;
      el.textContent = f(v);
      const from = cur;
      cur = v;
      if (v === null || from === null || from === v || !motionOn()) return;
      const ms = 620;
      const t0 = performance.now();
      const step = (now) => {
        const k = Math.min(1, (now - t0) / ms);
        el.textContent = f(from + (v - from) * (1 - (1 - k) ** 3));
        raf = k < 1 ? requestAnimationFrame(step) : 0;
      };
      raf = requestAnimationFrame(step);
      timer = setTimeout(() => { stop(); el.textContent = f(v); }, ms + 160);
    },
  };
}

/* Seats are drawn one per slot only while there are few enough to count by
   eye. Past this a 200-slot server becomes a grey field that says nothing,
   so the marks switch to one per PLAYER PRESENT and the max is carried by
   the text instead. Neither mode ever draws a mark standing for a fraction
   of a person. */
const SEAT_CAP = 40;

const intFmt = (v) => (v === null ? '—' : String(Math.round(v)));
const byteFmt = (v) => (v === null ? '—' : bytes(Math.max(0, Math.round(v))));

function vitalsRail() {
  const timers = new Set();
  const after = (ms, fn) => {
    const t = setTimeout(() => { timers.delete(t); fn(); }, ms);
    timers.add(t);
  };

  /* --- the frame all three share ---------------------------- */
  function shell(key, label, meter, below) {
    const val = h('span.vt-val', '—');
    const unit = h('span.vt-unit', { hidden: true });
    const sub = h('div.vt-sub');
    const node = h(`div.vital.vital-${key}`, { dataset: { tone: 'unknown' } },
      h('div.vt-lbl', h('i.vt-dot', { 'aria-hidden': 'true' }), h('span', label)),
      h('div.vt-num', val, unit),
      meter,
      below,
      sub);
    return {
      node,
      val,
      tone(t) { node.dataset.tone = t; },
      say(unitText, subText, title) {
        unit.textContent = unitText || '';
        unit.hidden = !unitText;
        sub.textContent = subText;
        node.title = title;
      },
    };
  }

  /* CPU and memory are ten slats each, the same meter every card in the
     fleet uses, so a reading looks the same wherever it is read. */
  const cpuMeter = lanternMeter(null);
  const cpu = shell('cpu', 'CPU', cpuMeter, null);
  const cpuRoll = roll(cpu.val, intFmt);

  const memMeter = lanternMeter(null, { warn: 70, hot: 88 });
  const mem = shell('mem', 'Memory', memMeter, null);
  const memRoll = roll(mem.val, intFmt);

  /* --- Players: one blossom per seat ------------------------ */
  const field = h('div.vt-petals', { 'aria-hidden': 'true' });
  const more = h('span.vt-more', { hidden: true });
  const players = shell('players', 'Players', null,
    h('div.vt-seats', field, more));
  const playersRoll = roll(players.val, intFmt);

  /* Marks are reused, never rebuilt. Rebuilding them would replay the
     opening on every poll — twenty blossoms popping every six seconds for
     no reason at all. Only a seat that actually changed hands moves. */
  function seats(slots, filled) {
    while (field.childElementCount > slots) field.lastElementChild.remove();
    while (field.childElementCount < slots) field.append(h('i.vt-petal'));
    let i = 0;
    for (const petal of field.children) {
      const on = i < filled;
      if (on && !petal.classList.contains('on')) {
        petal.classList.add('on', 'just');
        /* `.just` comes off on a timer rather than on animationend: a
           throttled tab never fires animationend, and a petal abandoned
           mid-pop would sit at 40% scale for good. setTimeout still
           fires, so the mark is always returned to its real size. */
        after(520, () => petal.classList.remove('just'));
      } else if (!on) {
        petal.classList.remove('on', 'just');
      }
      i += 1;
    }
  }

  const node = h('div.vitals.anim-rise', {
    role: 'group', 'aria-label': 'Live vital signs',
  }, cpu.node, mem.node, players.node);

  let first = true;

  function update(stats, st) {
    const s = stats || {};
    const up = !!s.running;
    const crashed = !!s.crashed;
    const down = offReason(st, crashed);
    /* The opening reading arrives; it does not fill up to itself. Animating
       from empty to 46% on load animates a change that never happened, and
       on a stalled timeline that opening transition would never run — every
       level stuck at zero beside a numeral reading 46%. Suppressed for this
       one pass, so the first state is right under any timeline and only
       real changes move afterwards. */
    if (first) node.classList.add('vt-still');

    /* ---- CPU ------------------------------------------------ */
    const c = up ? reading(s.cpu) : null;
    cpu.tone(up ? toneFor(c, 60, 85) : crashed ? 'hot' : 'off');
    cpuRoll.set(c);
    cpu.say(c === null ? '' : '%',
      c === null ? (up ? 'no reading' : down)
        : c >= 85 ? 'straining' : c >= 60 ? 'busy' : 'steady',
      c === null
        ? `CPU — ${up ? 'the node reported no CPU figure' : down}`
        : `CPU ${c.toFixed(1)}%${s.cpu_allowance
          ? ` of the ${s.cpu_allowance} cores this server may use (${s.cpu_cores} busy)`
          : ', as the node reports it'}. The slats turn `
          + 'amber at 60% and red at 85%.');
    /* `is-blank` is the hatch that means "running, but the node sent no
       figure" — NOT the same thing as a stopped server, which keeps its
       art and is paled by data-tone="off" instead. Two different silences
       that must not look alike. */
    setMeter(cpuMeter, up ? c : (st === 'orphan' ? null : 0), 60, 85);

    /* ---- Memory ---------------------------------------------
       How full the heap is, where Java has said (app/heap.py). The
       resident set is the fallback, not the reading: with AlwaysPreTouch
       -- one of the flags BlessForge writes -- the whole heap is resident
       from the first second, so the lantern sat at 91% with one player on
       and said nothing about whether the server was short of memory. */
    const memo = up ? (s.memory || null) : null;
    const byHeap = !!memo && memo.kind === 'heap' && reading(memo.heap_used) !== null;
    const pct = !up ? null
      : byHeap ? reading(memo.heap_percent) : reading(s.mem_percent);
    const raw = !up ? null : byHeap ? reading(memo.heap_used) : reading(s.mem);
    /* Bytes are the concrete figure and the percentage is the pressure, so
       bytes take the big numeral whenever the node sent them and the share
       goes underneath. With only a percentage the percentage is promoted,
       rather than a byte count being invented for the sake of symmetry. */
    const useBytes = raw !== null && raw > 0;
    const known = useBytes || pct !== null;
    mem.tone(up ? toneFor(pct, 70, 88) : crashed ? 'hot' : 'off');
    memRoll.set(useBytes ? raw : pct, useBytes ? byteFmt : intFmt);
    mem.say(useBytes || !known ? '' : '%',
      !up ? down
        : !known ? 'no reading'
          : pct === null ? 'share unknown'
            : byHeap
              ? `${Math.round(pct)}% of a ${memo.heap_max ? bytes(memo.heap_max) : '?'} heap`
              // The share is of this server's own memory limit, not of the
              // machine: this read "85% of host" for 2.3 GB on a 15 GB box.
              : useBytes ? `${Math.round(pct)}% of ${s.mem_limit ? bytes(s.mem_limit) : 'its limit'}`
                : 'of its limit',
      !up ? `Memory — ${down}`
        : !known ? 'Memory — the node reported no memory figure'
          : byHeap
            ? `${bytes(raw)} of the heap in use after Java's last collection`
              + `${pct === null ? '' : ` (${pct.toFixed(1)}%)`}. The process holds `
              + `${s.mem ? bytes(s.mem) : 'more'}${s.mem_limit ? ` of its ${bytes(s.mem_limit)} limit`
                : ''}: Java claims its heap up front, so that number stays high. `
              + 'The slats fill with the heap in use.'
            : `${useBytes ? bytes(raw) : '?'} resident`
              + `${pct === null ? '' : `, ${pct.toFixed(1)}% of the memory this server may use`}`
              + '. The slats fill with that share. (How full the heap is shows here once '
              + 'Java has made its first collection.)');
    /* With bytes but no share there is no level to draw, so the meter
       reads unknown rather than pretending to a percentage. */
    setMeter(memMeter, up ? pct : (st === 'orphan' ? null : 0), 70, 88);

    /* ---- Players -------------------------------------------- */
    const online = reading(s.online);
    const max = reading(s.max);
    const seatMode = max !== null && max > 0 && max <= SEAT_CAP;
    let slots = 0;
    let filled = 0;
    if (online !== null) {
      if (seatMode) {
        slots = max;
        filled = Math.min(online, max);
      } else {
        filled = Math.min(online, SEAT_CAP);
        slots = Math.max(1, filled);
      }
    }
    seats(slots, filled);
    const spare = online !== null && max !== null
      ? Math.max(0, max - online) : null;
    const overflow = online !== null && !seatMode && online > SEAT_CAP;
    more.hidden = !overflow;
    more.textContent = overflow ? `+${online - SEAT_CAP}` : '';
    field.dataset.mode = online === null ? 'none' : seatMode ? 'seats' : 'heads';
    players.tone(
      online === null ? 'unknown'
        : !up ? 'off'
          : max === null || max <= 0 ? 'calm'
            : online >= max ? 'hot'
              : online / max >= 0.75 ? 'warm' : 'calm');
    playersRoll.set(online);
    players.say(max === null || max <= 0 ? '' : `/ ${max}`,
      online === null ? 'no reading'
        : !up ? 'offline'
          : max === null || max <= 0 ? 'no slot limit'
            : spare === 0 ? 'full'
              : online === 0 ? 'nobody online'
                : `${spare} seat${spare === 1 ? '' : 's'} free`,
      online === null ? 'Players — the node reported no player count'
        : `${!up ? `Nobody can join while the server is ${down}. ` : ''}${
          seatMode
            ? `One mark for each of the ${max} slots; a lit mark is `
              + `a player who is here, and ${filled} of them are.`
            : `One mark for each player online${
              max === null ? '' : `, of ${max} slots`}.`}`);

    if (first) {
      /* Forcing layout here is the point: it commits everything written
         above while transitions are still off, so removing the class cannot
         animate any of it. A reflow, not a frame — nothing here waits on
         requestAnimationFrame. */
      void node.offsetHeight;
      node.classList.remove('vt-still');
      first = false;
    }
  }

  return {
    node,
    update,
    stop() {
      cpuRoll.stop();
      memRoll.stop();
      playersRoll.stop();
      for (const t of timers) clearTimeout(t);
      timers.clear();
    },
  };
}

export async function render({ params }) {
  const id = params.id;
  const node = h('div.wrap.wide');
  let detail = null;
  let tabView = null;
  let statsTimer = null;
  let disposed = false;

  const headHost = h('div');
  /* Its own host, and never cleared once filled. That is what lets the
     levels transition across a poll instead of snapping — see the note on
     the vitals rail above. */
  const vitalsHost = h('div');
  const tabsHost = h('nav.k-shelf.shelf', { role: 'tablist', 'aria-label': 'Server sections' });
  const bodyHost = h('div.tabbody');
  const bannerHost = h('div');
  mount(node, headHost, bannerHost, vitalsHost, tabsHost, bodyHost);
  mount(bodyHost, pageSkeleton({ kpis: 4, panels: 2 }));

  try {
    detail = await api.get(`/api/instances/${id}`);
  } catch (e) {
    mount(node, empty('vanish', 'This server is not answering',
      e.message + ' — if its folder was removed, or its node is down, the '
      + 'record stays and every request about it fails until the node is back '
      + 'or the record is deleted.',
      h('a.btn.primary', { href: '#/' }, hl(), h('span', 'Back to the fleet')),
      h('button.btn.danger', { onclick: () => deleteInstance(id, 'this server') },
        hl(), icon('trash', 14), h('span', 'Delete the record'))));
    return { node };
  }

  const ctx = {
    id,
    detail,
    server: detail.server || {},
    manifest: detail.manifest || {},
    stats: detail.stats || {},
    get name() { return this.server.server_name || id.slice(0, 8); },
    get loader() { return (this.manifest.loader || inferLoader(this.server)) || ''; },
    get minecraft() { return this.manifest.minecraft || detail.java?.minecraft || ''; },
    get plugins() { return PLUGIN_FAMILIES.has((this.loader || '').toLowerCase()); },
    get modDir() { return this.plugins ? 'plugins' : 'mods'; },
    get running() { return !!this.stats.running; },
    reload: async () => {
      ctx.detail = await api.get(`/api/instances/${id}`);
      ctx.server = ctx.detail.server || {};
      ctx.manifest = ctx.detail.manifest || {};
      ctx.stats = ctx.detail.stats || {};
      paintHead();
      paintTabs();
    },
    go: (tab) => go(`/i/${id}/${tab}`),
  };

  const rail = vitalsRail();
  mount(vitalsHost, rail.node);

  /* The threshold: the server stands inside a torii -- kasagi and nuki
     across the top, a pillar each side, paper shide hanging from the beam --
     with its state stamped as a hanko seal. The seal only stamps when the
     state changes, so a six-second poll does not keep re-stamping it. */
  let stampedState = null;
  function paintHead() {
    const art = loaderArt(ctx.loader);
    const st = ctx.detail.state || 'stopped';
    const live = ctx.stats.state;
    const shown = st === 'running' && live === 'starting' ? 'starting'
      : live === 'stopping' ? 'stopping' : st;
    const powerOk = may('server.power', id);
    const port = ctx.server.server_port;
    /* The address players join by (app/addresses.py): this server's own,
       else the panel's with this port, else -- only then -- the host this
       browser reached the PANEL on, which behind a web tunnel is a domain
       that carries no game traffic at all. The last is marked as a guess
       and points at where to set the real one. */
    const withPort = (host) => (port ? (port === 25565 ? host : `${host}:${port}`) : '');
    const stated = ctx.detail.join_address || '';
    const panelHost = ctx.detail.join_host || '';
    const join = stated || (panelHost ? withPort(panelHost)
      : withPort(location.hostname || 'this machine'));
    const guessed = !stated && !panelHost;
    const sealEl = seal(shown, { size: 'md' });
    if (stampedState !== shown) { sealEl.classList.add('stamp'); stampedState = shown; }

    const g = groupOf(id);
    const what = [
      ctx.manifest.pack?.name
        ? `${ctx.manifest.pack.name}${ctx.manifest.pack.version ? ` ${ctx.manifest.pack.version}` : ''}`
        : '',
      [titleCase(ctx.loader), ctx.minecraft].filter(Boolean).join(' '),
      port ? `port ${port}` : '',
      g ? `rack ${g.name}` : '',
      isAdmin() && ctx.detail.server?.node ? `node ${ctx.detail.server.node}` : '',
    ].filter(Boolean).join(' · ');

    mount(headHost, h(`header.srv-head.st-${shown}`,
      h('div.srv-id',
        h('div.srv-title', h('h1.srv-name', ctx.name), sealEl),
        h('div.srv-what',
          art ? h('img', { src: art, alt: '', width: 20, height: 20 })
            : icon(ctx.plugins ? 'puzzle' : 'box', 16),
          h('span', what)),
        h('div.srv-chips',
          ctx.detail.java?.major
            ? pill(`Java ${ctx.detail.java.major}`,
              ctx.detail.java.ok === false ? 'bad'
                : ctx.detail.java.ok === true ? 'ok' : 'warn',
              ctx.detail.java.ok === false
                ? `Minecraft ${ctx.minecraft} needs Java ${ctx.detail.java.required}`
                : null)
            : null,
          ctx.running && ctx.detail.uptime_s
            ? pill(`up ${duration(ctx.detail.uptime_s)}`, 'info') : null,
          join ? h(`button.k-addr.srv-join${guessed ? '.guess' : ''}`, {
            type: 'button',
            title: guessed ? 'A guess: the address this browser reached the panel on. '
              + 'Set the real one in Tune › Network.' : 'Copy the address players join with',
            onclick: () => copyText(join, 'The join address'),
          }, h('span.mono', join), icon('copy', 13)) : null,
          join && guessed && may('config.edit', id)
            ? h('a.srv-joinset', { href: `#/i/${id}/tune`,
              onclick: () => { try { localStorage.setItem('bf.tune.open.network', 'true'); } catch { /* fine */ } },
            }, 'Set the address players use')
            : null)),
      h('div.srv-acts',
        h('div.btnrow.inst-actions',
          ctx.running
            ? h('button.btn', { disabled: !powerOk,
              onclick: () => act('stop_server') }, icon('stop', 14), h('span', 'Stop'))
            : h('button.btn.primary', {
              disabled: st === 'orphan' || st === 'incomplete' || !powerOk,
              onclick: () => act('start_server'),
            }, icon('play', 14), h('span', 'Start')),
          ctx.running && h('button.btn', { disabled: !powerOk,
            onclick: () => act('restart_server') }, icon('restart', 14), h('span', 'Restart')),
          ctx.running && may('server.kill', id) && h('button.btn.danger', {
            title: 'Kill: stops it without saving',
            onclick: async () => {
              const ok = await confirmDialog({
                title: 'Kill the server process?',
                message: 'This stops the JVM without letting Minecraft save. '
                  + 'Recent world changes will be lost. Use Stop unless the '
                  + 'server has genuinely hung.',
                confirmLabel: 'Kill it', danger: true, art: 'stab',
              });
              if (ok) act('kill_server');
            },
          }, h('span', 'Kill')),
          st === 'incomplete' && h('button.btn.gold', {
            onclick: () => retryLoader({ server_id: id, name: ctx.name }),
          }, icon('wrench', 14), h('span', 'Finish setup'))),
        !powerOk ? h('span.srv-note', 'Your role can look at this server but not run it.')
          : null),
    ));
    paintBanner(st);

    /* Written into, not rebuilt. */
    rail.update(ctx.stats, st);
  }

  /* The state banner: an ofuda strip under the threshold for every state but
     a settled, running one. Repainted only when what it says changes. */
  let bannerKey = '';
  function paintBanner(st) {
    const b = bannerFor(ctx, st);
    const key = b ? `${b.title}|${b.text}` : '';
    if (key === bannerKey) return;
    bannerKey = key;
    if (!b) { clear(bannerHost); return; }
    mount(bannerHost, h(`div.note.st-banner.${b.tone}`, { role: 'status' },
      mascot(b.art, 56, { cls: 'stb-fox' }),
      h('div.stb-words', h('b', b.title), h('p', b.text)),
      h('div.btnrow',
        ...(b.acts || []).map(([label, tab, ic]) => h('a.btn.sm', { href: `#/i/${id}/${tab}` },
          hl(), icon(ic, 13), h('span', label))),
        b.finish ? h('button.btn.sm.gold', {
          onclick: () => retryLoader({ server_id: id, name: ctx.name }),
        }, hl(), icon('wrench', 13), h('span', 'Finish setup')) : null)));
  }

  async function act(a) {
    await action({ server_id: id, name: ctx.name,
      players: ctx.stats.online || 0 }, a);
    setTimeout(() => ctx.reload().catch(() => {}), 1500);
  }

  function paintTabs() {
    const st = ctx.detail.state || 'stopped';
    const why = st === 'orphan' ? 'Its node cannot read this server right now.'
      : st === 'incomplete' ? 'Finish setup first: the loader is not installed yet.' : '';
    const counts = {
      players: ctx.running ? ctx.stats.online : null,
      mods: ctx.manifest.mods?.length || null,
      plugins: ctx.manifest.mods?.length || null,
      diagnose: (ctx.manifest.problems || []).length || null,
    };
    mount(tabsHost,
      ...GROUPS.map(([group, tabs]) => {
        const shown = tabs.filter((t) => (!t.when || t.when(ctx))
          && (!t.needs || may(t.needs, id)));
        if (!shown.length) return null;
        return h('div.k-shelf-g.shelf-group', { role: 'presentation' },
          h('span.k-nav-title.sg-label', group),
          h('div', { role: 'presentation' }, ...shown.map((t) => {
            const off = t.down && why && !(st === 'incomplete' && t.key === 'files');
            const n = counts[t.key];
            return h(`button.k-slip.slipbtn${off ? '.is-off' : ''}`, {
              type: 'button', role: 'tab',
              'aria-selected': String(t.key === params.tab),
              disabled: off, title: off ? why : t.label,
              onclick: () => ctx.go(t.key),
            }, h('span.sl-label', t.label),
            n ? h('span.k-count.n', String(n)) : null);
          })));
      }));
    // On a phone the shelf scrolls sideways, and the open slip could be off
    // its right-hand end: Files open, and the shelf showing Overview to
    // History. Brought into view -- by the shelf's own scroll, never the
    // page's. Twice, because on a navigation the page is attached to the
    // document only after this runs, and an unattached shelf has no width.
    const showOpen = () => {
      const on = tabsHost.querySelector('[aria-selected="true"]');
      if (!on || !tabsHost.isConnected || tabsHost.scrollWidth <= tabsHost.clientWidth) return;
      const shelf = tabsHost.getBoundingClientRect();
      const slip = on.getBoundingClientRect();
      tabsHost.scrollLeft += (slip.left + slip.width / 2) - (shelf.left + shelf.width / 2);
    };
    setTimeout(showOpen, 0);
    setTimeout(showOpen, 450);
  }

  paintHead();
  paintTabs();
  // Whether Simple Voice Chat is here decides whether its slip hangs. Asked
  // once, after the shelf is up, so the page never waits on it.
  api.get(`/api/instances/${id}/voicechat`).then((v) => {
    ctx.voice = v?.present ? v : null;
    if (ctx.voice && !disposed) paintTabs();
  }).catch(() => {});

  /* --- the tab itself ---------------------------------------- */
  const loaders = {
    overview: () => import('./tab-overview.js'),
    mods: () => import('./tab-mods.js'),
    plugins: () => import('./tab-mods.js'),
    files: () => import('./tab-files.js'),
    players: () => import('./tab-players.js'),
    console: () => import('./tab-console.js'),
    configs: () => import('./tab-configs.js'),
    tune: () => import('./tab-tune.js'),
    diagnose: () => import('./tab-diagnose.js'),
    history: () => import('./tab-history.js'),
    backups: () => import('./tab-worldbackups.js'),
    schedules: () => import('./tab-schedules.js'),
    undo: () => import('./tab-backups.js'),
    rules: () => import('./tab-rules.js'),
    voice: () => import('./tab-voice.js'),
  };
  const load = loaders[params.tab] || loaders.overview;

  /* The head and the tab strip are already painted and do not change when
     you move between tabs, so only the body needs a placeholder -- and
     giving it the right shape is what stops the strip jumping as the body
     under it changes height. */
  const TAB_SHAPES = {
    overview: { kpis: 4, panels: 2 },
    mods: { bar: 1, rows: 8 },
    plugins: { bar: 1, rows: 8 },
    files: { bar: 1, rows: 10 },
    players: { kpis: 3, rows: 6 },
    console: { panels: 1 },
    configs: { bar: 1, rows: 8 },
    tune: { kpis: 4, panels: 2 },
    diagnose: { panels: 2 },
    history: { kpis: 4, panels: 2 },
    backups: { bar: 1, rows: 5 },
    schedules: { bar: 1, rows: 5 },
    undo: { bar: 1, rows: 5 },
    rules: { panels: 3 },
    voice: { panels: 2 },
  };
  const tabShownAt = Date.now();
  mount(bodyHost, pageSkeleton(TAB_SHAPES[params.tab] || { rows: 6 }));

  try {
    const mod = await load();
    if (disposed) return { node, dispose: () => {} };
    tabView = await mod.render(ctx);
    await heldFor(tabShownAt);
    if (disposed) { try { tabView?.dispose?.(); } catch { /* gone */ } return { node, dispose: () => {} }; }
    dissolve(bodyHost, tabView.node);
  } catch (e) {
    console.error(e);
    mount(bodyHost, empty('hurt', 'That tab would not open',
      e.message || String(e),
      h('button.btn.primary', { onclick: () => ctx.go(params.tab) },
        hl(), h('span', 'Try again'))));
  }

  /* --- live stats --------------------------------------------- */
  statsTimer = setInterval(async () => {
    if (document.hidden || disposed) return;
    try {
      const s = await api.get(`/api/instances/${id}/stats`);
      ctx.stats = s;
      ctx.detail.stats = s;
      ctx.detail.uptime_s = s.uptime_s;
      const wasRunning = ctx.detail.state === 'running';
      ctx.detail.state = s.running ? 'running'
        : s.crashed ? 'crashed' : ctx.detail.state === 'incomplete'
          ? 'incomplete' : 'stopped';
      paintHead();
      if (wasRunning !== !!s.running) paintTabs();
      if (wasRunning !== !!s.running) {
        tabView?.onRunningChanged?.(!!s.running);
        refreshInstances({ quiet: true }).catch(() => {});
      }
    } catch { /* a stats blip is not worth a toast every six seconds */ }
  }, 6000);

  topActions(
    h('button.btn.icon.sm.ghost', {
      'aria-label': 'Reload this instance',
      onclick: () => ctx.reload().then(() => toast('Reloaded', 'ok', { timeout: 1400 }))
        .catch((e) => toastError(e)),
    }, icon('refresh', 15)),
    may('server.delete', id) ? h('button.btn.sm.danger', {
      onclick: () => deleteInstance(id, ctx.name),
    }, icon('trash', 14), h('span', 'Delete')) : null,
  );

  return {
    node,
    dispose() {
      disposed = true;
      clearInterval(statsTimer);
      rail.stop();
      try { tabView?.dispose?.(); } catch (e) { console.error(e); }
    },
  };
}

function inferLoader(server) {
  const exe = (server.executable || '').toLowerCase();
  for (const fam of ['neoforge', 'forge', 'fabric', 'purpur', 'folia', 'paper']) {
    if (exe.includes(fam)) return fam;
  }
  return '';
}

export async function deleteInstance(id, name) {
  const keepFiles = { value: false };
  const ok = await confirmDialog({
    title: `Delete ${name}?`,
    message: 'This removes the server from its node and deletes its folder — '
      + 'the world, the mods, the configs, all of it. There is no undo for '
      + 'this one.',
    detail: 'If you only want to stop using it, stop the server instead. A '
      + 'stopped server costs nothing.',
    confirmLabel: 'Delete permanently',
    danger: true,
    requireText: 'DELETE',
    art: 'vanish',
  });
  if (!ok) return;
  try {
    await api.del(`/api/instances/${id}?files=true`);
    toast(`${name} was deleted.`, 'ok');
    await refreshInstances({ quiet: true });
    go('/');
  } catch (e) {
    toastError(e, 'Could not delete it');
  }
}
