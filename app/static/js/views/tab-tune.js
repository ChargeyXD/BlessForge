/* ============================================================
   Tune — memory, the network, how it is running, JVM flags,
   server.properties, and the rest. In that order, because that
   is the order people come here for them.

   ------------------------------------------------------------
   HOW THIS SCREEN IS BUILT, AND WHY

   It was one long page that repainted itself whole. Ticking a JVM
   flag rebuilt every panel on it -- the slider, the ports, three
   hundred server.properties rows -- and each list that had its
   own scroll went back to the top. With everything open at once
   there was also no way to get at the one thing you came for.

   Now every section is a <details>: open or shut it, and it stays
   that way next time (prefs). Each section has a host of its own
   and a paint function of its own, and nothing in one section
   repaints another. A flag tick flips one row; a property edit
   marks one row; the long lists scroll inside their own box.

   Changes to memory and flags are held, not sent: a bar along the
   bottom says what is waiting and applies it in one go, because
   both end in the same write (user_jvm_args.txt or the startup
   command) and sending them separately would write that file twice.

   ------------------------------------------------------------
   MEMORY: TWO WAYS TO SAY IT (app/heap.py)

   "Exact total" is the number the server holds, all of it: a
   server set to 8 GB uses at most 8 GB, and the heap is whatever
   fits inside once Java's own room around it is set aside. "Heap"
   is the old way: -Xmx is the number typed and the server is
   bigger than it, because metaspace, thread stacks and the JIT's
   code cache all live outside the heap. That second way is why
   an 8 GB heap showed as a 9.7 GB server; the first way exists so
   the number typed is the number used.

   ------------------------------------------------------------
   TWO THINGS WORTH KNOWING BEFORE EDITING THIS FILE

   1. The memory control is a `.sldr`, not a `<input type=range>`
      in a `.field`. Its `input` handler writes text nodes and
      custom properties -- it must NEVER repaint. Re-rendering
      under an active pointer drag destroys the element being
      dragged.

   2. The assistant may have moved some numbers. The GET returns
      the deterministic plan plus whatever advice was cached, so
      this screen paints at the node's speed; the model is only
      reached by POST /optimize/advice, after the first paint.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, pill, bytes, loadingFox, debounce,
  segmented, confirmDialog, prefs,
} from '../core.js';
import { runAwait } from '../jobs.js';

const gb = (mb) => `${Math.round((mb / 1024) * 10) / 10} GB`;
const snapHalf = (v) => Math.round(v * 2) / 2;

export async function render(ctx) {
  const node = h('div.tune');
  mount(node, loadingFox('Measuring the host'));

  let plan = null;
  let props = null;
  let port = null;
  let portsInfo = null;
  const flagState = new Map();
  const propEdits = new Map();
  let propGroup = '';
  let propQuery = '';

  // What the person has taken over. Advice that lands after somebody has
  // started editing must never overwrite their choice.
  let touchedMem = false;
  let touchedFlags = false;
  let adviceState = 'idle';       // idle | thinking | done
  let adviceError = '';
  let slider = null;
  let mode = 'total';             // 'total' | 'heap' -- see the note above
  let value = 4;                  // GB, in whichever mode is showing
  let perf = null;
  const perfPick = new Set();
  let pregenRadius = 2000;

  /* --- the sections ------------------------------------------ */
  const hosts = {};
  const subs = {};
  const ofudaHost = h('div');
  const applyHost = h('div.tune-apply', { role: 'region', 'aria-label': 'Unsaved changes' });

  function section(key, ico, title, defOpen) {
    const body = h('div.tsec-body');
    const sp = h('span.sp');
    const el = h('details.panel.tsec', { id: `tune-${key}`,
      open: prefs.get(`tune.open.${key}`, defOpen) },
    h('summary', icon(ico, 15), h('h3', title), sp,
      h('span.tsec-chev', { 'aria-hidden': 'true' }, icon('chevronDown', 14))),
    body);
    el.addEventListener('toggle', () => prefs.set(`tune.open.${key}`, el.open));
    hosts[key] = body;
    subs[key] = sp;
    return el;
  }

  function jump(key) {
    const el = node.querySelector(`#tune-${key}`);
    if (!el) return;
    el.open = true;
    el.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  async function load() {
    try {
      [plan, props, port, portsInfo] = await Promise.all([
        api.get(`/api/instances/${ctx.id}/optimize`),
        api.get(`/api/instances/${ctx.id}/properties`),
        api.get(`/api/instances/${ctx.id}/port`),
        api.get(`/api/instances/${ctx.id}/ports`).catch(() => null),
      ]);
    } catch (e) {
      mount(node, h('div.note.bad', e.message));
      return false;
    }
    flagState.clear();
    for (const f of plan.flags || []) flagState.set(f.flag, f.enabled ?? f.applied);
    startMemory();
    touchedMem = false;
    touchedFlags = false;
    return true;
  }

  function build() {
    mount(node,
      h('nav.tune-nav', { 'aria-label': 'Tune sections' },
        ...[['memory', 'Memory'], ['network', 'Network and ports'],
          ['running', 'How it runs'], ['flags', 'JVM flags'],
          ['properties', 'server.properties'], ['advanced', 'Advanced']]
          .map(([key, label]) => h('button.chip', {
            type: 'button', onclick: () => jump(key),
          }, label))),
      section('memory', 'cpu', 'Memory', true),
      section('network', 'globe', 'Network and ports', true),
      section('running', 'activity', 'How it is running', false),
      section('flags', 'bolt', 'JVM flags', false),
      section('properties', 'sliders', 'server.properties', false),
      section('advanced', 'wrench', 'Advanced', false),
      applyHost);
    paintMemory();
    paintNetwork();
    paintFlags();
    paintProps();
    paintAdvanced();
    paintApply();
    mount(hosts.running, h('div.skel', { style: { height: '64px' } }));
  }

  /* ============================================================
     MEMORY
     ============================================================ */

  const ov = () => (plan.container || {}).overhead || {};
  const byMods = () => {
    const o = ov();
    return Math.min(o.mods_max_mb ?? 3072,
      (o.min_mb ?? 768) + (o.per_mod_mb ?? 2.5) * (o.mod_count ?? plan.mod_count ?? 0));
  };
  // The same sums as app/specs.py, so the split shown is the split applied.
  const overheadFor = (heapMb) => Math.max(ov().min_mb ?? 768,
    heapMb * (ov().share ?? 0.2), byMods());
  const heapForTotal = (totalMb) => {
    const fit = Math.min(totalMb - byMods(), totalMb / (1 + (ov().share ?? 0.2)));
    return Math.max(512, Math.floor(fit / 256) * 256);
  };
  function split() {
    if (mode === 'total') {
      const total = value * 1024;
      const heap = heapForTotal(total);
      return { total, heap, java: total - heap };
    }
    const heap = value * 1024;
    const java = overheadFor(heap);
    return { total: heap + java, heap, java };
  }

  /* Where the slider starts: what is applied now, in the mode it was set
     in -- not the recommendation, which used to be shown as if it were
     the server's current setting. */
  function startMemory() {
    const box = plan.container || {};
    const current = plan.current || {};
    mode = box.mode === 'heap' ? 'heap' : 'total';
    const memMb = Number(box.memory_mb) || 0;
    const heapMb = Number(box.heap_mb) || Number(current.xmx_mb) || 0;
    if (mode === 'total' && memMb) value = snapHalf(memMb / 1024);
    else if (mode === 'heap' && heapMb) value = snapHalf(heapMb / 1024);
    else {
      const suggested = (plan.memory?.heap_gb || 4) * 1024;
      value = snapHalf((mode === 'total' ? suggested + overheadFor(suggested)
        : suggested) / 1024);
    }
  }

  const memEcho = { line: null, bar: null, heapSeg: null, javaSeg: null };

  function drawSplit() {
    const s = split();
    const host = plan.host || {};
    const total = Number(host.total_ram_gb) || 0;
    const warnAt = (plan.container?.warn_share ?? 0.85) * total * 1024;
    const heapPct = Math.max(4, Math.min(96, (s.heap / s.total) * 100));
    if (memEcho.heapSeg) memEcho.heapSeg.style.flexBasis = `${heapPct}%`;
    if (memEcho.heapSeg) memEcho.heapSeg.textContent = `heap ${gb(s.heap)}`;
    if (memEcho.javaSeg) memEcho.javaSeg.textContent = `Java ${gb(s.java)}`;
    if (memEcho.line) {
      const used = total - (Number(host.available_ram_gb) || total);
      const warn = total && s.total > warnAt;
      memEcho.line.className = warn ? 'note warn' : 'sldr-help';
      memEcho.line.textContent = (mode === 'total'
        ? `This server holds at most ${gb(s.total)}, exactly as set. ${gb(s.heap)} of `
          + `it is heap; ${gb(s.java)} is kept for Java around the heap`
        : `A ${gb(s.heap)} heap makes a server of ${gb(s.total)}: Java needs `
          + `${gb(s.java)} around the heap`)
        + (ov().mod_count ? ` with ${ov().mod_count} mods.` : '.')
        + (warn ? ` This machine has ${total} GB`
          + (used >= 0.5 ? `; other apps use about ${used.toFixed(0)}` : '')
          + '. It is set as asked; it may be squeezed.' : '');
    }
  }

  function paintMemory() {
    const host = plan.host || {};
    const mem = plan.memory || {};
    const current = plan.current || {};
    const total = Number(host.total_ram_gb) || 0;
    const top = mem.unmeasured || !total ? Math.max(16, Math.ceil(value * 2))
      : Math.max(1.5, Math.floor(total * 2) / 2);
    const s = split();
    subs.memory.textContent = mode === 'total' ? `${gb(s.total)} in all`
      : `${gb(s.heap)} heap`;

    slider = shrineRange({
      label: mode === 'total' ? 'Memory for this server' : 'Heap (-Xmx)',
      min: mode === 'total' ? 1.5 : 1,
      max: top,
      snap: 0.5,
      value,
      ariaLabel: mode === 'total' ? 'Total memory in gigabytes'
        : 'Heap size in gigabytes',
      format: (v) => `${v} GB`,
      capLabel: mem.unmeasured || !total ? 'no measured total' : `machine ${total} GB`,
      oninput: (v) => {
        value = v;
        touchedMem = true;
        const now = split();
        subs.memory.textContent = mode === 'total' ? `${gb(now.total)} in all`
          : `${gb(now.heap)} heap`;
        drawSplit();
        paintApply();
      },
    });

    memEcho.heapSeg = h('span.ms-heap');
    memEcho.javaSeg = h('span.ms-java');
    memEcho.bar = h('div.memsplit', { 'aria-hidden': 'true' }, memEcho.heapSeg, memEcho.javaSeg);
    memEcho.line = h('div.sldr-help');

    const live = ctx.stats?.memory || null;
    const running = !!ctx.stats?.running;

    mount(hosts.memory,
      mem.unmeasured
        ? h('div.note.bad', h('b', "This machine's memory could not be read"),
          (mem.warnings || []).join(' '))
        : (mem.warnings || []).length
          ? h('div.note.warn', h('b', mem.capped_by_host
            ? 'The pack asks for more than this machine can give' : 'Worth knowing'),
          h('ul', { style: { margin: '4px 0 0 18px' } },
            ...mem.warnings.map((w) => h('li', w))))
          : null,
      h('div.memmode',
        segmented([
          { value: 'total', label: 'Exact total' },
          { value: 'heap', label: 'Heap only' },
        ], mode, (v) => {
          if (v === mode) return;
          const now = split();
          mode = v;
          value = snapHalf((v === 'total' ? now.total : now.heap) / 1024);
          touchedMem = true;
          paintMemory();
          paintApply();
        }, 'How memory is set'),
        h('p.muted', mode === 'total'
          ? 'The server holds exactly this much. Recommended: what you set is what '
            + 'it uses, and the heap is sized to fit.'
          : 'You set -Xmx; the server is that plus room for Java around it, so it '
            + 'holds more than the number set here.')),
      slider.node,
      memEcho.bar,
      memEcho.line,
      h('div.kpis', { style: { marginTop: '14px' } },
        stat('Now', current.xmx_mb ? `${gb(current.xmx_mb)} heap` : 'not set',
          plan.container?.memory_mb ? `server limit ${gb(plan.container.memory_mb)}`
            : 'no limit recorded'),
        stat('In use', live && running && live.heap_used
          ? `${gb(live.heap_used / 1048576)}` : running ? 'measuring' : '—',
        live && running && live.heap_percent !== null && live.heap_percent !== undefined
          ? `${Math.round(live.heap_percent)}% of the heap, after the last collection`
          : running ? 'appears after Java\'s first collection' : 'not running'),
        stat('Suggested', mem.unmeasured ? '—' : `${mem.heap_gb} GB heap`,
          mem.source === 'ai' ? 'chosen by the assistant'
            : (mem.basis || `${plan.mod_count} mods`)),
        stat('Machine', total ? `${total} GB` : 'unknown',
          total ? `${host.available_ram_gb ?? '?'} GB free now` : 'set HOST_RAM_GB')),
      !mem.unmeasured && mem.heap_gb ? h('div.btnrow', { style: { marginTop: '10px' } },
        h('button.btn.sm.ghost', {
          onclick: () => {
            const heapMb = mem.heap_gb * 1024;
            value = mode === 'total' ? snapHalf((heapMb + overheadFor(heapMb)) / 1024)
              : mem.heap_gb;
            touchedMem = true;
            paintMemory();
            paintApply();
          },
        }, icon('check', 13), h('span', 'Use the suggestion'))) : null,
      h('div', { style: { marginTop: '14px' } }, ofudaHost),
      !plan.jvm_file_supported && plan.note
        ? h('div.note', { style: { marginTop: '10px' } }, plan.note) : null);
    drawSplit();
    paintOfuda();
  }

  /* ============================================================
     NETWORK AND PORTS
     ============================================================ */

  function paintNetwork() {
    const addons = portsInfo?.addons || [];
    const clashes = addons.filter((a) => a.clash).length;
    subs.network.textContent = `:${port.record_port ?? '?'}`
      + (addons.length ? ` · ${addons.length} more` : '')
      + (clashes ? ` · ${clashes} clash` : '');

    const joinInput = h('input.inp', {
      value: ctx.detail?.join_address || '',
      placeholder: ctx.detail?.join_host
        ? `${ctx.detail.join_host}${port.record_port === 25565 ? '' : `:${port.record_port}`}`
          + ' (the panel\'s)'
        : 'play.example.net or 203.0.113.7:25565',
      'aria-label': 'Join address',
      maxLength: 260,
    });

    mount(hosts.network,
      port.mismatch
        ? h('div.note.bad', h('b', 'The server record and server.properties disagree'),
          port.note) : null,

      h('div.netgrid',
        h('div.netcell',
          h('div.nc-lbl', 'Game port'),
          h('div.nc-row',
            h('input.inp', {
              id: 'portinput', type: 'number', min: 1024, max: 65535,
              value: port.record_port ?? 25565, inputMode: 'numeric',
              'aria-label': 'Game port',
            }),
            h('button.btn.sm', { onclick: savePort }, hl(), icon('save', 13),
              h('span', 'Save'))),
          h('div.help', 'TCP and UDP. Written to server.properties and the server '
            + 'record together.'),
          port.in_use_by_others?.length
            ? h('div.help', 'Also in use: ' + port.in_use_by_others
              .map((o) => `${o.name} :${o.port}`).join(', ')) : null,
          port.taken_by_apps?.length
            ? h('div.help', 'Held by other apps here: ' + port.taken_by_apps
              .map((r) => (r.from === r.to ? `${r.from}` : `${r.from}–${r.to}`)
                + ` (${r.by})`).join(', ')) : null),

        h('div.netcell',
          h('div.nc-lbl', 'Join address'),
          h('div.nc-row', joinInput,
            h('button.btn.sm', {
              onclick: async (e) => {
                const btn = e.currentTarget;
                btn.classList.add('busy');
                try {
                  const r = await api.post(`/api/instances/${ctx.id}/address`,
                    { address: joinInput.value });
                  ctx.detail.join_address = r.join_address;
                  toast(r.join_address ? `Players join with ${r.join_address}.`
                    : r.resolved ? `Back to the panel's address: ${r.resolved}.`
                      : 'Cleared. The address shown is this browser\'s host name.', 'ok');
                  ctx.reload?.().catch(() => {});
                } catch (err) { toastError(err); }
                btn.classList.remove('busy');
              },
            }, hl(), icon('save', 13), h('span', 'Save'))),
          h('div.help', 'What players type to connect: a host name or IP, with a port '
            + 'if it is not the game port (a relay or tunnel usually gives you both). '
            + 'Blank uses the panel\'s address, set by an admin in the Gate.'))),

      h('div.netchecks',
        h('label.check',
          h('input', { type: 'checkbox', checked: !!port.auto,
            onchange: (e) => setAutoPort(e.target.checked) }),
          h('span', h('b', 'Pick a free port at each start'),
            ' — keeps this port if it is free, otherwise the next free one.')),
        h('label.check',
          h('input', { type: 'checkbox', checked: !!port.auto_start,
            onchange: (e) => setAutoStart(e.target, e.target.checked) }),
          h('span', h('b', 'Start by itself'),
            ' — when this machine comes up, and again after a crash.'))),

      h('div.portlist-hd',
        h('h4', 'Add-on ports'),
        h('span.muted', 'Voice chat, Bedrock, web maps — each on a port of its own')),
      !portsInfo
        ? h('div.note.warn', 'Could not read the add-on ports just now.')
        : !addons.length
          ? h('p.muted', { style: { fontSize: '13px' } },
            'Nothing here opens a port besides the game port. Install Simple Voice Chat, '
            + 'Geyser, Dynmap, BlueMap or squaremap and it is listed here to set.')
          : h('div.portlist', ...addons.map(portRow)),
      h('p.muted', { style: { fontSize: '11.5px', marginTop: '10px' } },
        'Each port is opened for this server only, on the same number inside and out. '
        + 'If the machine is behind a router, forward these too. Changes take effect at '
        + 'the next start.'));
  }

  function portRow(a) {
    const input = h('input.inp', {
      type: 'number', min: 1024, max: 65535, value: a.port ?? '',
      inputMode: 'numeric', disabled: !a.editable || a.shares_game_port,
      'aria-label': `${a.name} port`,
    });
    const send = async (body, btn) => {
      btn?.classList.add('busy');
      try {
        const r = await api.post(`/api/instances/${ctx.id}/ports`, { key: a.key, ...body });
        toast(`${a.name} is on ${a.proto.toUpperCase()} ${r.port} from the next start.`, 'ok');
        portsInfo = await api.get(`/api/instances/${ctx.id}/ports`);
        paintNetwork();
      } catch (e) {
        if (e.status === 409 && /already/.test(e.message) && body.port) {
          const ok = await confirmDialog({
            title: 'That port is taken', message: e.message,
            confirmLabel: 'Use it anyway', danger: true,
          });
          if (ok) await send({ ...body, force: true });
        } else toastError(e);
      }
      btn?.classList.remove('busy');
    };
    return h(`div.portrow${a.clash ? '.clash' : ''}`,
      h('div.ptr-who',
        h('div.ptr-name', a.name, pill(a.proto.toUpperCase(), 'ghost'),
          a.off ? pill('switched off', 'dead') : null,
          a.clash ? pill('clash', 'bad', `Port ${a.port} is ${a.clash}`) : null),
        h('div.ptr-what', a.shares_game_port ? `${a.what} Shares the game port.` : a.what),
        a.clash ? h('div.ptr-what.bad', `Port ${a.port} is already ${a.clash}.`) : null,
        !a.configured ? h('div.ptr-what', a.editable
          ? 'No config file yet: BlessForge writes one when you save.'
          : 'Not run yet, so on its default. Start the server once to set it here.') : null),
      h('div.ptr-set',
        input,
        h('button.btn.sm.ghost', {
          disabled: !a.editable || a.shares_game_port,
          title: 'The next port nothing else here uses',
          onclick: (e) => send({ auto: true }, e.currentTarget),
        }, h('span', 'Pick free')),
        h('button.btn.sm', {
          disabled: !a.editable || a.shares_game_port,
          onclick: (e) => send({ port: Number(input.value) }, e.currentTarget),
        }, hl(), h('span', 'Save')),
        a.key === 'voicechat'
          ? h('a.btn.sm.ghost', { href: `#/i/${ctx.id}/voice`, title: 'Voice chat settings' },
            icon('sliders', 13))
          : null));
  }

  /* ============================================================
     JVM FLAGS
     ============================================================ */

  function flagCount() {
    return (plan.flags || []).filter((f) => flagState.get(f.flag)).length;
  }

  function paintFlags() {
    subs.flags.textContent = `${flagCount()} of ${(plan.flags || []).length} on`;
    const current = plan.current || {};
    mount(hosts.flags,
      h('p.muted', { style: { fontSize: '13px' } },
        'Aikar\'s set, adjusted for this heap and core count. Anything you untick is '
        + 'left out of what is written. Changes wait in the bar below until you apply.'),
      h('div.tsec-scroll', ...(plan.flags || []).map(flagRow)),
      current.extra_flags?.length
        ? h('div.note', { style: { marginTop: '12px' } },
          h('b', 'Flags already set that this proposal does not manage'),
          current.extra_flags.join(' '))
        : null);
  }

  const PRETOUCH = '-XX:+AlwaysPreTouch';

  function flagRow(f) {
    const on = !!flagState.get(f.flag);
    const fromAi = f.source === 'ai';
    const row = h(`label.flagrow${on ? '.on' : ''}${fromAi ? '.ai' : ''}`,
      h('input', {
        type: 'checkbox', checked: on,
        onchange: (e) => {
          flagState.set(f.flag, e.target.checked);
          touchedFlags = true;
          row.classList.toggle('on', e.target.checked);
          subs.flags.textContent = `${flagCount()} of ${(plan.flags || []).length} on`;
          paintApply();
        },
      }),
      h('div', { style: { minWidth: 0 } },
        h('div.mono.wrapany.fr-flag', f.flag),
        h('div.muted.fr-why', f.why || f.description || ''),
        f.flag === PRETOUCH
          ? h('div.fr-why', 'With this on, Java claims the whole heap at start, so the '
            + 'process looks full from the first second. The Memory gauge reads the '
            + 'heap\'s real use instead, from Java\'s own account.')
          : null,
        f.applied ? pill('already set', 'ok') : null,
        fromAi ? pill('assistant', 'gold',
          'The deterministic optimizer proposed something else here') : null,
        fromAi && f.optimizer_flag && f.optimizer_flag !== f.flag
          ? h('span.src-why', `The optimizer had ${f.optimizer_flag}.`) : null));
    return row;
  }

  /* ============================================================
     SERVER.PROPERTIES
     ============================================================ */

  const propList = h('div.tsec-scroll.props');
  const propSave = h('div');

  function paintProps() {
    subs.properties.textContent = `${props.count} keys`;
    const recommended = (plan.properties || []).filter((p) => !p.applied);
    mount(hosts.properties,
      recommended.length
        ? h('div.note', { style: { marginBottom: '12px' } },
          h('b', `${recommended.length} performance setting${recommended.length > 1 ? 's' : ''} `
            + 'suggested'),
          h('div.mono', { style: { fontSize: '11.5px', margin: '4px 0 8px' } },
            recommended.map((p) => `${p.key} = ${p.value}`).join(' · ')),
          h('button.btn.sm', { onclick: applyRecommendedProps }, hl(), icon('check', 13),
            h('span', 'Apply them')))
        : null,
      h('div.listbar', { style: { position: 'static', marginBottom: '10px' } },
        h('input.inp.grow', {
          type: 'search', placeholder: 'Search keys…', 'data-keep': 'prop-filter',
          'aria-label': 'Search server.properties keys', value: propQuery,
          oninput: debounce((e) => { propQuery = e.target.value; paintPropList(); }, 160),
        }),
        h('select.inp', {
          style: { maxWidth: '200px' }, 'aria-label': 'Group',
          onchange: (e) => { propGroup = e.target.value; paintPropList(); },
        },
        h('option', { value: '' }, 'Every group'),
        ...(props.groups || []).map((g) => h('option', {
          value: g.name, selected: g.name === propGroup,
        }, `${g.name} (${g.count})`)))),
      propList,
      propSave);
    paintPropList();
    paintPropSave();
  }

  function paintPropList() {
    const q = propQuery.trim().toLowerCase();
    const shown = (props.items || []).filter((p) => {
      if (propGroup && p.group !== propGroup) return false;
      if (!q) return true;
      return p.key.includes(q) || (p.description || '').toLowerCase().includes(q);
    });
    mount(propList, ...(shown.length ? shown.slice(0, 300).map(propRow)
      : [h('p.muted', { style: { padding: '12px' } }, 'No key matches that.')]));
  }

  function paintPropSave() {
    mount(propSave, propEdits.size
      ? h('div.btnrow', { style: { marginTop: '12px' } },
        h('button.btn.sm.primary', { onclick: saveProps }, hl(), icon('save', 13),
          h('span', `Save ${propEdits.size} change${propEdits.size > 1 ? 's' : ''}`)),
        h('button.btn.sm.ghost', {
          onclick: () => { propEdits.clear(); paintPropList(); paintPropSave(); },
        }, h('span', 'Discard')))
      : null);
  }

  function propRow(p) {
    const edited = propEdits.has(p.key);
    const value0 = edited ? propEdits.get(p.key) : p.value;
    let row;
    const mark = (v) => {
      if (String(v) === String(p.value)) propEdits.delete(p.key);
      else propEdits.set(p.key, v);
      row.classList.toggle('edited', propEdits.has(p.key));
      paintPropSave();
    };
    let control;
    if (p.guarded) {
      control = h('div', h('input.inp', { value: value0, disabled: true, 'aria-label': p.key }),
        h('div.help', p.guarded));
    } else if (p.type === 'bool') {
      const label = h('span', String(value0));
      control = h('label.switch',
        h('input', {
          type: 'checkbox', checked: String(value0) === 'true', 'aria-label': p.key,
          onchange: (e) => {
            const v = e.target.checked ? 'true' : 'false';
            label.textContent = v;
            mark(v);
          },
        }), h('span.track'), label);
    } else if (p.choices?.length) {
      control = h('select.inp', {
        'aria-label': p.key, onchange: (e) => mark(e.target.value),
      }, ...p.choices.map((c) => h('option', {
        value: c, selected: String(c) === String(value0),
      }, c)));
    } else {
      control = h('input.inp', {
        value: value0, type: p.type === 'int' ? 'number' : 'text',
        inputMode: p.type === 'int' ? 'numeric' : null, 'aria-label': p.key,
        oninput: (e) => mark(e.target.value),
      });
    }
    row = h(`div.proprow${edited ? '.edited' : ''}`,
      h('div', { style: { minWidth: 0 } },
        h('div.mono.wrapany.prop-key', p.key,
          h('span.prop-changed', 'changed'),
          p.absent ? pill('not in the file', 'dead') : null,
          !p.known ? pill('added by a mod', 'plum') : null),
        p.description ? h('div.muted.prop-desc', p.description) : null),
      control);
    return row;
  }

  /* ============================================================
     ADVANCED
     ============================================================ */

  function paintAdvanced() {
    subs.advanced.textContent = plan.container?.cpuset ? `cores ${plan.container.cpuset}` : '';
    mount(hosts.advanced,
      h('div.field',
        h('label', 'Pin to cores (optional)'),
        h('input.inp', {
          id: 'cpusetinput', placeholder: 'e.g. 0-3', inputMode: 'numeric',
          value: plan.container?.cpuset || '', style: { maxWidth: '220px' },
          onchange: (e) => saveCpuset(e.target.value),
        }),
        h('div.help', 'Keeps a big pack on these cores. Blank: any core. From the next '
          + 'start.')));
  }

  /* ============================================================
     THE APPLY BAR
     ============================================================ */

  function paintApply() {
    if (!touchedMem && !touchedFlags) {
      applyHost.classList.remove('on');
      mount(applyHost);
      return;
    }
    const s = split();
    const parts = [];
    if (touchedMem) {
      parts.push(mode === 'total' ? `memory ${gb(s.total)} in all (${gb(s.heap)} heap)`
        : `heap ${gb(s.heap)} (server ${gb(s.total)})`);
    }
    if (touchedFlags) parts.push(`${flagCount()} JVM flags`);
    applyHost.classList.add('on');
    mount(applyHost,
      h('div.ta-words', h('b', 'Waiting to apply: '), parts.join(' · '),
        h('span.muted', ' — takes effect at the next restart')),
      h('button.btn.sm.ghost', { onclick: discard }, h('span', 'Discard')),
      h('button.btn.sm.primary', { onclick: apply }, hl(), icon('bolt', 13),
        h('span', 'Apply')));
  }

  function discard() {
    flagState.clear();
    for (const f of plan.flags || []) flagState.set(f.flag, f.enabled ?? f.applied);
    startMemory();
    touchedMem = false;
    touchedFlags = false;
    paintMemory();
    paintFlags();
    paintApply();
  }

  async function apply() {
    const flags = [...flagState.entries()].filter(([, on]) => on).map(([f]) => f);
    let body;
    if (touchedMem) {
      body = mode === 'total' ? { memory_gb: value, flags } : { heap_gb: value, flags };
    } else {
      const box = plan.container || {};
      const heapMb = Number(box.heap_mb) || Number(plan.current?.xmx_mb) || 0;
      body = box.mode === 'total' && box.memory_mb
        ? { memory_gb: box.memory_mb / 1024, flags }
        : { heap_gb: heapMb ? heapMb / 1024 : value, flags };
    }
    const btn = applyHost.querySelector('.btn.primary');
    btn?.classList.add('busy');
    try {
      const res = await api.post(`/api/instances/${ctx.id}/optimize`, body);
      const m = res.memory || {};
      toast(m.memory_mb
        ? `Saved: ${gb(m.memory_mb)} in all, ${gb(m.heap_mb)} heap, ${flags.length} flags. `
          + 'Restart for it to take effect.'
        : `Saved ${flags.length} flags. Restart for them to take effect.`,
      'ok', { timeout: 8000 });
      (res.warnings || []).forEach((w) => toast(w, 'warn', { timeout: 9000 }));
      if (await load()) {
        paintMemory();
        paintFlags();
        paintApply();
        askAdvice();
      }
    } catch (e) {
      toastError(e, 'Could not apply');
      btn?.classList.remove('busy');
    }
  }

  /* --- the assistant, in the background ------------------------------
     Never awaited by load(). If it is slow, unreachable, off or talking
     nonsense, this screen is already painted and stays painted. */
  async function askAdvice(refresh = false) {
    const advice = plan.advice || {};
    if (!advice.enabled) return;
    if (!refresh && advice.state === 'ready') { adviceState = 'done'; return; }
    adviceState = 'thinking';
    adviceError = '';
    paintOfuda();
    try {
      const res = await api.post(`/api/instances/${ctx.id}/optimize/advice`,
        refresh ? { refresh: true } : {});
      adviceState = 'done';
      if (res?.plan) adopt(res.plan);
      else paintOfuda();
    } catch (e) {
      adviceState = 'done';
      adviceError = e?.message || 'the request failed';
      paintOfuda();
    }
  }

  function adopt(next) {
    // Never yank the control out from under a live drag.
    if (slider?.busy()) { setTimeout(() => adopt(next), 300); return; }
    const keep = new Map(flagState);
    plan = next;
    flagState.clear();
    for (const f of plan.flags || []) {
      flagState.set(f.flag, touchedFlags && keep.has(f.flag) ? keep.get(f.flag)
        : (f.enabled ?? f.applied));
    }
    if (!touchedMem) startMemory();
    paintMemory();
    paintFlags();
  }

  /* --- saving the rest --------------------------------------------- */

  async function applyRecommendedProps() {
    const updates = {};
    for (const p of (plan.properties || [])) if (!p.applied) updates[p.key] = p.value;
    try {
      await api.post(`/api/instances/${ctx.id}/optimize`, { properties: updates });
      toast(`${Object.keys(updates).length} performance settings written.`, 'ok');
      await reloadProps();
    } catch (e) { toastError(e); }
  }

  async function reloadProps() {
    [plan, props] = await Promise.all([
      api.get(`/api/instances/${ctx.id}/optimize`),
      api.get(`/api/instances/${ctx.id}/properties`),
    ]);
    paintProps();
  }

  async function saveProps() {
    const updates = Object.fromEntries(propEdits);
    try {
      const res = await api.post(`/api/instances/${ctx.id}/properties`, { updates });
      const saved = Object.keys(res.saved || {}).length;
      toast(`${saved} saved${res.rejected?.length ? `, ${res.rejected.length} rejected` : ''}. `
        + 'Restart to apply.', res.rejected?.length ? 'warn' : 'ok');
      (res.rejected || []).forEach((r) => toast(`${r.key}: ${r.reason}`, 'warn', { timeout: 8000 }));
      propEdits.clear();
      await reloadProps();
    } catch (e) { toastError(e); }
  }

  async function saveCpuset(cpuset) {
    try {
      const res = await api.post(`/api/instances/${ctx.id}/cpu`, { cpuset });
      toast(res.cpuset ? `Pinned to cores ${res.cpuset} from the next start.`
        : 'Not pinned: any core, from the next start.', 'ok');
      plan.container = { ...(plan.container || {}), cpuset: res.cpuset };
      paintAdvanced();
    } catch (e) { toastError(e); }
  }

  async function refreshPort() {
    [port, portsInfo] = await Promise.all([
      api.get(`/api/instances/${ctx.id}/port`),
      api.get(`/api/instances/${ctx.id}/ports`).catch(() => portsInfo),
    ]);
    paintNetwork();
  }

  async function setAutoStart(box, enabled) {
    try {
      await api.post(`/api/instances/${ctx.id}/autostart`, { enabled });
      toast(enabled ? 'Starts by itself when its machine comes up, and after a crash.'
        : 'Starts only when someone starts it.', 'ok');
      await refreshPort();
    } catch (e) {
      box.checked = !enabled;
      toastError(e);
    }
  }

  async function setAutoPort(auto) {
    try {
      await api.post(`/api/instances/${ctx.id}/port`, { auto });
      toast(auto ? 'Port: automatic. A taken port is swapped for a free one at start.'
        : 'Port: fixed.', 'ok');
      await refreshPort();
    } catch (e) { toastError(e); }
  }

  async function savePort() {
    const value2 = Number(node.querySelector('#portinput').value);
    try {
      const res = await api.post(`/api/instances/${ctx.id}/port`, { port: value2 });
      toast(`Port ${res.port} written to ${res.updated.join(', ')}.`, 'ok');
      (res.warnings || []).forEach((w) => toast(w, 'warn', { timeout: 10000 }));
      await refreshPort();
      ctx.reload?.().catch(() => {});
    } catch (e) {
      if (e.status === 400 && /already used/i.test(e.message)) {
        const ok = await confirmDialog({
          title: 'That port is taken', message: e.message,
          confirmLabel: 'Use it anyway', danger: true,
        });
        if (!ok) return;
        try {
          const res = await api.post(`/api/instances/${ctx.id}/port`,
            { port: value2, force: true });
          toast(`Port ${res.port} set — only one server can actually bind it.`, 'warn');
          await refreshPort();
        } catch (err) { toastError(err); }
        return;
      }
      toastError(e);
    }
  }

  /* Leaving with something waiting in the apply bar is worth one question. */
  const guard = (e) => {
    if (!touchedMem && !touchedFlags && !propEdits.size) return;
    e.preventDefault();
    e.returnValue = '';
  };
  window.addEventListener('beforeunload', guard);

  /* ============================================================
     HOW IT IS RUNNING
     ------------------------------------------------------------
     The reading of what is in place (app/perf.py): JVM settings
     that stop the server or slow it, the pack's optimisation mods
     and what they change, the Paper/Spigot settings worth having,
     and spark's numbers. Faults are ticked for fixing by default;
     taste is not. Loaded after the first paint, into its own
     section, so the reading never holds the tab up.
     ============================================================ */
  async function loadPerf() {
    try {
      perf = await api.get(`/api/instances/${ctx.id}/perf`);
    } catch (e) {
      subs.running.textContent = 'could not read';
      mount(hosts.running, h('div.note.warn', `Could not read how it is running: ${e.message}`));
      return;
    }
    perfPick.clear();
    for (const i of perf.jvm.issues) if (i.fix && i.level === 'bad') perfPick.add(issueKey(i));
    // A fault opens the section the first time it is seen, unless somebody
    // has already decided whether they want it open.
    if (perf.counts.bad && prefs.get('tune.open.running', null) === null) {
      const el = node.querySelector('#tune-running');
      if (el) el.open = true;
    }
    paintPerf();
  }

  function issueKey(i) { return `jvm:${i.title}`; }

  function paintPerf() {
    const issues = perf.jvm.issues || [];
    const tone = (l) => ({ bad: 'bad', warn: 'warn', info: 'ghost', ok: 'ok' }[l] || 'ghost');
    const fixable = issues.filter((i) => i.fix);
    const paper = perf.paper || [];
    const modSettings = perf.mod_settings || [];
    const settings = paper.concat(modSettings);
    const s = perf.spark;
    subs.running.textContent = perf.counts.bad ? `${perf.counts.bad} fault(s)`
      : perf.counts.warn ? `${perf.counts.warn} to look at` : 'nothing holding it back';
    node.querySelector('#tune-running')?.classList.toggle('has-fault', !!perf.counts.bad);
    mount(hosts.running,
      s ? h('div.chiprow',
        s.tps ? pill(`${s.tps['1m'] ?? s.tps['10s']} TPS`,
          (s.tps['1m'] ?? 20) >= 19.5 ? 'ok' : 'warn') : null,
        s.mspt ? pill(`${s.mspt.p95} ms per tick (p95)`,
          s.mspt.p95 <= 40 ? 'ok' : s.mspt.p95 <= 50 ? 'warn' : 'bad') : null,
        s.memory_mb ? pill(`heap ${s.memory_mb.percent}% used`, 'ghost') : null,
        h('span.muted', { style: { fontSize: '12px' } },
          'measured by spark — Diagnose › Profiler'))
        : null,
      issues.length
        ? h('div.modlist',
          ...issues.map((i) => h('div.modrow',
            i.fix ? h('input', {
              type: 'checkbox', checked: perfPick.has(issueKey(i)),
              'aria-label': `Fix: ${i.title}`,
              onchange: (e) => {
                if (e.target.checked) perfPick.add(issueKey(i));
                else perfPick.delete(issueKey(i));
              },
            }) : h('span', { style: { width: '16px' } }),
            h('div.who',
              h('div.nm', i.title),
              h('div.fn', i.detail),
              h('div.tags', pill(i.level === 'bad' ? 'fault' : i.level, tone(i.level)),
                i.arg ? pill(i.arg, 'ghost') : null)))))
        : h('div.note.ok', h('b', 'The JVM settings are sound'),
          `Read from the ${perf.jvm.source}: nothing removed, conflicting or `
          + 'oversized for this server.'),
      (perf.mods || []).length
        ? h('div',
          h('div.muted', { style: { fontSize: '12px', margin: '12px 0 6px' } },
            'Optimisation mods in this pack'),
          h('div', { style: { display: 'grid', gap: '6px' } },
            ...perf.mods.map((m) => h('div', { style: { fontSize: '13px' } },
              h('b', m.name), ' — ', h('span.muted', m.what)))))
        : null,
      ...(perf.notes || []).map((n) => h('div.note', { style: { marginTop: '10px' } }, n)),
      settingList('Paper and Spigot settings', paper),
      settingList('Switches in the optimisation mods', modSettings),
      (fixable.length || settings.some((x) => !x.applied))
        ? h('div.btnrow', { style: { marginTop: '12px' } },
          h('button.btn.sm.primary', { onclick: applyPerf },
            hl(), icon('check', 13), h('span', 'Apply the ticked fixes')),
          h('span.muted', { style: { fontSize: '12px' } }, 'Takes effect at the next start.'))
        : null,
      ...(perf.actions || []).map((a) => h('div.card', {
        style: { padding: '10px 12px', marginTop: '10px' },
      },
        h('div', h('b', a.title), h('div.muted', { style: { fontSize: '12.5px' } }, a.detail)),
        a.id === 'pregen'
          ? h('div.btnrow',
            segmented([
              { value: 1000, label: '1k' }, { value: 2000, label: '2k' },
              { value: 4000, label: '4k' }, { value: 8000, label: '8k' },
            ], pregenRadius, (v) => { pregenRadius = v; paintPerf(); }, 'Radius in blocks'),
            h('button.btn.sm', { disabled: !ctx.running, onclick: pregen },
              icon('compass', 13), h('span', `Pre-generate ${pregenRadius} blocks`)))
          : h('div.btnrow', h('button.btn.sm', {
            onclick: () => installTool(a.id === 'install_chunky' ? 'chunky' : 'spark'),
          }, icon('download', 13), h('span', a.id === 'install_chunky'
            ? 'Install Chunky' : 'Install spark'))))));
  }

  /* Settings that live in a config file: Paper/Spigot's, and the switches
     the optimisation mods ship turned off. Never ticked by default -- each
     is a trade, and the reason is written next to it. */
  function settingList(title, items) {
    if (!items.length) return null;
    return h('div',
      h('div.muted', { style: { fontSize: '12px', margin: '12px 0 6px' } }, title),
      h('div.modlist', ...items.map((x) => h('div.modrow',
        h('input', {
          type: 'checkbox', checked: perfPick.has(x.id) || false,
          disabled: x.applied, 'aria-label': `Set ${x.key}`,
          onchange: (e) => {
            if (e.target.checked) perfPick.add(x.id); else perfPick.delete(x.id);
          },
        }),
        h('div.who',
          h('div.nm', `${x.mod ? `${x.mod}: ` : ''}${x.key}: ${x.current} → ${x.value}`),
          h('div.fn', x.why),
          h('div.tags', pill(x.file.split('/').pop(), 'ghost'),
            x.applied ? pill('already set', 'ok') : null,
            x.gameplay ? pill('changes gameplay a little', 'warn') : null))))));
  }

  async function applyPerf() {
    const jvm = (perf.jvm.issues || []).filter((i) => i.fix && perfPick.has(issueKey(i)))
      .map((i) => i.fix);
    const yaml = (perf.paper || []).concat(perf.mod_settings || [])
      .filter((x) => perfPick.has(x.id)).map((x) => x.id);
    if (!jvm.length && !yaml.length) { toast('Nothing is ticked.', 'warn'); return; }
    try {
      const r = await api.post(`/api/instances/${ctx.id}/perf/apply`,
        { jvm_fixes: jvm, yaml_ids: yaml });
      toast(r.applied.length ? `${r.applied.length} change(s) written. They take effect `
        + 'at the next start.' : 'Nothing needed changing.', 'ok', { timeout: 8000 });
    } catch (e) { toastError(e); }
    loadPerf();
  }

  async function installTool(tool) {
    try {
      await runAwait(`/api/instances/${ctx.id}/perf/install`, { tool },
        { title: `Install ${tool}` });
      toast(`${tool} installed. It loads at the next start.`, 'ok', { timeout: 7000 });
    } catch (e) { toastError(e); }
    loadPerf();
  }

  async function pregen() {
    const ok = await confirmDialog({
      title: `Pre-generate ${pregenRadius} blocks around spawn?`,
      message: 'Chunky generates the terrain now, while nobody is exploring it. '
        + 'It uses CPU and disk while it runs; players can stay on. Cancelling '
        + 'the job pauses it, and running it again carries on.',
      confirmLabel: 'Pre-generate',
    });
    if (!ok) return;
    try {
      await runAwait(`/api/instances/${ctx.id}/pregen`, { radius: pregenRadius },
        { title: `Pre-generating ${pregenRadius} blocks` });
      toast('Pre-generation finished.', 'ok');
    } catch (e) { toastError(e); }
  }

  function stat(label, value2, sub, tone = '') {
    return h('div.kpi', h('div.lbl', label),
      h(`div.v${tone ? `.${tone}` : ''}`, { style: { fontSize: '17px' } }, value2),
      h('div.sub', sub));
  }

  /* --- provenance ----------------------------------------------------
     One plaque, at most one line per number that moved. Not a
     transcript: nobody opened this screen to read the model's prose. */
  function paintOfuda() {
    const a = plan.advice || {};
    if (adviceState === 'thinking') {
      mount(ofudaHost, h('div.ofuda.thinking',
        h('span.ofuda-seal', { 'aria-hidden': 'true' }),
        h('div', h('div.ofuda-hd', 'The assistant is reading this pack'),
          h('div.sldr-help', 'These numbers are already safe to apply. If it '
            + 'finds a better one it will be swapped in and explained here.'))));
      return;
    }
    const changes = a.changes || [];
    if (a.state === 'ready' && changes.length) {
      mount(ofudaHost, h('div.ofuda',
        h('span.ofuda-seal', { 'aria-hidden': 'true' }),
        h('div', { style: { minWidth: 0 } },
          h('div.ofuda-hd', `Adjusted by the assistant${a.model ? ` · ${a.model}` : ''}`),
          a.summary ? h('div.ofuda-sum', a.summary) : null,
          h('ul.ofuda-lines', ...changes.map(ofudaLine)),
          h('div.ofuda-foot',
            `${changes.length} number${changes.length > 1 ? 's' : ''} changed`
            + `${(a.rejected || []).length
              ? ` · ${a.rejected.length} suggestion`
                + `${a.rejected.length > 1 ? 's' : ''} refused as unsafe` : ''}`
            + ' · everything else came from the deterministic optimizer'))));
      return;
    }
    // Nothing to say: say nothing. A plaque explaining that the assistant
    // is off was the busiest thing in the Memory section and the least read.
    mount(ofudaHost);
  }

  function ofudaLine(c) {
    return h('li.ofuda-line',
      h('span.what', c.what),
      h('span.move', h('s', String(c.from)), String(c.to)),
      c.why ? h('span.why', c.why) : null,
      c.note ? h('span.ofuda-note', c.note) : null);
  }

  if (!await load()) return { node };
  build();
  askAdvice();          // after the first paint, never before it
  loadPerf();           // its own section; never holds the tab up
  return {
    node,
    dispose() { window.removeEventListener('beforeunload', guard); },
  };
}

/* ============================================================
   THE SHRINE SLIDER
   ------------------------------------------------------------
   Duplicated verbatim in views/create.js. core.js is owned by
   another pass and cannot take a new shared helper, so this
   lives in both call sites rather than in one place — if a
   third screen ever needs it, that is the moment to promote it.

   What it fixes, and why each part is necessary:

     * The drag is continuous because `step` is a fifth of the
       snap unit AND because `input` does not repaint anything.
       Either one alone still stutters.
     * The value the app commits is always on the snap grid.
       `input` reports the snapped number while `--pct` follows
       the raw one, so the fill glides while the readout counts
       in halves; `change` settles the thumb onto the committed
       value.
     * Arrow keys move by the snap unit, not by the fine step —
       otherwise a keyboard user needs a hundred presses to
       cross the rope.
     * `--strain` is a smoothstep of how far past 70% of the
       range the value sits. Every visual is multiplied by it,
       so the effect grows rather than switching on.
   ============================================================ */

function shrineRange(o) {
  const min = Number(o.min);
  const max = Math.max(Number(o.max), min + (Number(o.snap) || 1));
  const snap = Number(o.snap) || 1;
  const fine = Math.max(snap / 5, 0.01);
  const fmt = o.format || ((v) => String(v));
  const onset = 0.7;                   // strain starts here, as a fraction

  const settle = (v) => {
    if (!Number.isFinite(v)) return min;
    const stepped = Math.round(v / snap) * snap;
    const bounded = Math.min(max, Math.max(min, stepped));
    return Math.round(bounded * 1000) / 1000;
  };

  let value = settle(Number(o.value));
  // A drag in progress, and when it was last seen alive. The timestamp is
  // the safety net: `busy()` gates a deferred re-render, so a `dragging`
  // flag that got stuck true would defer it forever.
  let dragging = false;
  let dragAt = 0;

  const val = h('b.sldr-val', fmt(value));
  const input = h('input.sldr-in', {
    type: 'range', min, max, step: fine, value,
    'aria-label': o.ariaLabel || o.label,
  });
  input.setAttribute('aria-valuetext', fmt(value));

  const wrap = h('div.sldr',
    h('div.sldr-head', h('span.sldr-lbl', o.label), val),
    h('div.sldr-lane', input, h('span.sldr-heat', { 'aria-hidden': 'true' })),
    h('div.sldr-scale', { 'aria-hidden': 'true' }),
    h('div.sldr-ends',
      h('span', fmt(min)),
      h('span.sldr-cap', sldrTorii(), o.capLabel || fmt(max))));

  // Notches every snap unit, thinned until they are countable.
  let every = snap;
  while ((max - min) / every > 26) every *= 2;
  wrap.style.setProperty('--tick', `${(100 * every) / (max - min)}%`);

  function draw(raw) {
    const span = max - min || 1;
    const t = Math.min(1, Math.max(0, (raw - min) / span));
    const over = Math.min(1, Math.max(0, (t - onset) / (1 - onset)));
    const strain = over * over * (3 - 2 * over);      // smoothstep
    wrap.style.setProperty('--pct', String(t));
    wrap.style.setProperty('--strain', strain.toFixed(3));
    wrap.classList.toggle('straining', strain > 0.02);
  }

  input.addEventListener('input', () => {
    dragAt = Date.now();
    const raw = Number(input.value);
    draw(raw);
    const next = settle(raw);
    if (next === value) return;
    value = next;
    val.textContent = fmt(value);
    input.setAttribute('aria-valuetext', fmt(value));
    o.oninput?.(value, raw);
  });
  input.addEventListener('change', () => {
    // Land the bell on the committed number rather than wherever the
    // pointer happened to let go.
    dragging = false;
    input.value = String(value);
    draw(value);
    o.onchange?.(value);
  });
  // Every listener is on the input itself. A window-level pointerup would
  // be tidier to reason about and would also leak one listener per repaint,
  // and this panel repaints on every property edit.
  input.addEventListener('pointerdown', () => {
    dragging = true;
    dragAt = Date.now();
  });
  for (const done of ['pointerup', 'pointercancel', 'lostpointercapture',
    'blur']) {
    input.addEventListener(done, () => { dragging = false; });
  }
  input.addEventListener('keydown', (e) => {
    const by = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1,
      PageDown: -4, PageUp: 4 }[e.key];
    if (by === undefined) return;
    e.preventDefault();
    const next = settle(value + by * snap);
    if (next === value) return;
    value = next;
    input.value = String(value);
    val.textContent = fmt(value);
    input.setAttribute('aria-valuetext', fmt(value));
    draw(value);
    o.oninput?.(value, value);
    o.onchange?.(value);
  });

  draw(value);
  return {
    node: wrap,
    value: () => value,
    busy: () => dragging && Date.now() - dragAt < 2500,
    set(v) {
      value = settle(v);
      input.value = String(value);
      val.textContent = fmt(value);
      input.setAttribute('aria-valuetext', fmt(value));
      draw(value);
    },
  };
}

/* The gate at the end of the rope. Drawn at 24x20 with chunky members
   rather than reusing the page ornament, which is built for 120x100 and
   disappears at this size. */
function sldrTorii() {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 24 20');
  svg.setAttribute('aria-hidden', 'true');
  svg.innerHTML = '<g fill="currentColor">'
    + '<rect x="2" y="0" width="20" height="1.6" rx=".6"/>'
    + '<rect x="0" y="2.4" width="24" height="3"/>'
    + '<rect x="3.5" y="7" width="17" height="2.2"/>'
    + '<rect x="6" y="9.2" width="3.2" height="10.8"/>'
    + '<rect x="14.8" y="9.2" width="3.2" height="10.8"/></g>';
  return svg;
}
