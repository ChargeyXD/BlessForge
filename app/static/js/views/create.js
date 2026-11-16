/* ============================================================
   Create — a server with no modpack.

   Most servers do not start life as a downloaded pack: someone
   picks a loader, picks a version, and puts their own mods in.
   That was the one thing this app could not do.

   Paper is a first-class choice here rather than an afterthought,
   which is why the folder the wizard promises changes with the
   loader: `mods/` for Fabric, Forge and NeoForge, `plugins/` for
   Paper, Purpur and Folia. Putting a plugin in `mods/` does
   nothing at all and reports nothing, so the distinction is made
   loudly rather than left to be discovered.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, field, toggle, pill,
  loadingFox, empty, segmented, bytes, num,
} from '../core.js';
import { run } from '../jobs.js';
import {
  state, go, topActions, refreshInstances, refreshHealth, bannerIfUnhealthy,
} from '../app.js';
import { session } from '../auth.js';

/* The heap inside a memory total, and the total around a heap, for a server
   with no mods yet. The same overhead rule as app/heap.py: at least 768 MB,
   or a fifth of the heap. The server re-derives both at creation; these only
   say what the slider means. */
export function heapInside(totalGb) {
  const mb = totalGb * 1024;
  // specs.heap_for_container_mb: the smaller of the two, down to 256 MB.
  const heap = Math.max(512, Math.floor(Math.min(mb - 768, mb / 1.2) / 256) * 256);
  return Math.round((heap / 1024) * 100) / 100;
}
export function totalAround(heapGb) {
  const mb = heapGb * 1024;
  return Math.round(((mb + Math.max(768, mb * 0.2)) / 1024) * 10) / 10;
}

export async function render() {
  const node = h('div.wrap');
  topActions(h('a.btn.sm.ghost', { href: '#/discover' },
    icon('compass', 14), h('span', 'Install a modpack instead')));

  mount(node, loadingFox('Reading the loader catalogue'));

  let catalogue;
  let hostSpecs = null;
  let takenByApps = [];
  try {
    // The host is asked for alongside the catalogue, and failing to answer
    // is not fatal: it only decides how far the heap rope runs, and which
    // ports another app on the machine holds.
    // Opened straight from a link (or reloaded here), this runs before the
    // app's first health check and fleet poll have landed, and the form
    // never repaints for them: it said "No node is answering" with the
    // button disabled, and offered a port the fleet already uses. So wait
    // for both, here, when they are not in yet.
    const [data, specs, ports] = await Promise.all([
      api.get('/api/loaders'),
      api.get('/api/host/specs').catch(() => null),
      api.get('/api/nodes/ports').catch(() => null),
      state.health ? null : refreshHealth(),
      state.fleetLoaded ? null : refreshInstances({ quiet: true }),
    ]);
    catalogue = data.items || [];
    hostSpecs = specs;
    takenByApps = ports?.taken_by_apps || [];
  } catch (e) {
    mount(node, bannerIfUnhealthy() || null,
      empty('hurt', 'Could not read the loader catalogue',
        e.message + ' — the loaders\' own sites were unreachable. Check '
        + 'this container\'s route to the internet.',
        h('button.btn.primary', { onclick: () => render().then((v) =>
          mount(document.querySelector('#main'), v.node)) },
          hl(), h('span', 'Try again'))));
    return { node };
  }
  if (!catalogue.length) {
    mount(node, empty('shake', 'No loaders are available',
      'None of the loaders\' own projects answered.'));
    return { node };
  }

  // How far the heap rope runs. Mirrors the reserve in specs.recommend_memory
  // -- 25% of total, never below 1.5 GB and never above 4 -- so the gate at
  // the end of the slider is the real one rather than a hardcoded 16 that
  // happily let someone ask an 8 GB box for 16. The server re-derives the
  // number properly at creation; this only shapes what can be asked for.
  const totalRam = Number(hostSpecs?.total_ram_gb) || 0;
  const heapCeiling = totalRam
    ? Math.max(4, Math.round((totalRam
      - Math.min(4, Math.max(1.5, totalRam * 0.25))) * 2) / 2)
    : 16;

  // The racks this account can hang a server on. One rack is chosen for them
  // (the server lands there anyway, app/ownership.py); several, they pick.
  const racks = state.groups?.groups || [];
  const myRacks = (session.user?.scope?.racks || []).filter((id) => racks.some((g) => g.id === id));

  const form = {
    loader: catalogue[0].key,
    minecraft: catalogue[0].versions[0],
    name: '',
    port: 25565,
    // Memory is said one of two ways (app/heap.py). "total" is what the
    // server may use, all of it, and the heap is fitted inside -- what a
    // person means by "give it 8 GB". "heap" is the -Xmx, with the JVM's
    // own needs on top: the old way, which made an 8 GB server use ~10.
    memMode: 'total',
    memory_gb: Math.min(5, totalRam ? Math.max(2, Math.floor(totalRam / 2)) : 5),
    mem_max: Math.min(4, heapCeiling),
    rack_id: myRacks.length === 1 ? myRacks[0] : '',
    join_address: '',
    motd: '',
    difficulty: 'normal',
    gamemode: 'survival',
    max_players: 20,
    online_mode: true,
    optimize: true,
    starters: new Set(),
  };
  let starterPack = null;
  let starterLoading = false;
  let submitting = false;
  let errors = {};

  const usedPorts = new Set(state.instances.map((s) => s.port).filter(Boolean));
  const sharedWith = (port) => {
    const app = takenByApps.find((r) => r.from <= port && port <= r.to);
    if (app) return `Taken by another app on this machine (${app.by}).`;
    const names = state.instances.filter((s) => s.port === port).map((s) => s.name);
    return names.length
      ? `Also used by ${names.join(', ')} (only one can run at a time).` : '';
  };
  // Offer a port nothing has claimed rather than making the user find out by
  // failing: two servers on one port is the classic silent broken server.
  while (usedPorts.has(form.port) && form.port < 25700) form.port += 1;

  const chosen = () => catalogue.find((c) => c.key === form.loader) || catalogue[0];

  async function loadStarters() {
    if (chosen().kind !== 'plugins') { starterPack = null; return; }
    starterLoading = true;
    paint();
    try {
      const data = await api.get(
        `/api/plugins/starter?family=${form.loader}&game_version=${form.minecraft}`);
      starterPack = data.items || [];
    } catch {
      starterPack = [];
    } finally {
      starterLoading = false;
      paint();
    }
  }

  function validate() {
    errors = {};
    if (!form.name.trim()) errors.name = 'Give the server a name.';
    else if (form.name.length > 60) errors.name = 'That name is too long.';
    if (!form.minecraft) errors.minecraft = 'Pick a Minecraft version.';
    const port = Number(form.port);
    // A port another server uses is allowed: several servers can share one
    // address, one running at a time (the hint under the field says who).
    if (!Number.isInteger(port) || port < 1024 || port > 65535) {
      errors.port = 'A port between 1024 and 65535.';
    }
    const address = form.join_address.trim();
    if (address && !/^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:\d{1,5})?$/.test(address)) {
      errors.join_address = 'A host name or IP, optionally with :port — e.g. play.example.net:30412.';
    }
    return Object.keys(errors).length === 0;
  }

  async function submit() {
    if (submitting) return;
    if (!validate()) {
      paint();
      // Focus the summary rather than a field: with several errors, the
      // summary is the thing that says how many there are.
      node.querySelector('#createerrors')?.focus();
      return;
    }
    submitting = true;
    paint();

    const seed = starterPack
      ? starterPack.filter((p) => form.starters.has(p.project_id) && p.file_id)
        .map((p) => ({ source: 'modrinth', project_id: p.project_id,
          file_id: p.file_id, name: p.name }))
      : [];

    try {
      await run('/api/provision/server', {
        name: form.name.trim(),
        loader: form.loader,
        minecraft: form.minecraft,
        port: Number(form.port),
        ...(form.memMode === 'total'
          ? { memory_gb: Number(form.memory_gb) }
          : { mem_max: Number(form.mem_max) }),
        rack_id: form.rack_id || undefined,
        join_address: form.join_address.trim() || undefined,
        motd: form.motd.trim() || null,
        difficulty: form.difficulty,
        gamemode: form.gamemode,
        max_players: Number(form.max_players),
        online_mode: form.online_mode,
        optimize: form.optimize,
        seed_mods: seed,
      }, {
        title: `Create ${form.name.trim()}`,
        onEnd: (rec) => {
          submitting = false;
          if (rec.status === 'done' && rec.result?.server_id) {
            refreshInstances({ quiet: true });
            toast(`${rec.result.name} is ready — an empty `
              + `${rec.result.mod_directory}/ folder is waiting for you.`, 'ok',
            { title: 'Server created' });
            go(`/i/${rec.result.server_id}/overview`);
          } else {
            paint();
          }
        },
      });
    } catch {
      submitting = false;
      paint();
    }
  }

  function paint() {
    const c = chosen();
    const plugins = c.kind === 'plugins';
    const folder = c.mod_directory;

    // The heap control and the summary line that follows it. The old
    // version called paint() from its own `input` handler, which rebuilt
    // this entire screen -- loader art and all -- on every pixel of a drag,
    // destroying the very element the pointer was holding. That, far more
    // than the step size, is what made it feel broken. Nothing here
    // repaints: one text node changes.
    const exact = form.memMode === 'total';
    const memText = () => (exact ? `${form.memory_gb} GB total` : `${form.mem_max} GB heap`);
    const memSubText = () => (exact ? `heap about ${heapInside(form.memory_gb)} GB inside it`
      : `uses about ${totalAround(form.mem_max)} GB in all`);
    const heapEcho = h('span', memText());
    const memSub = h('span', memSubText());
    const heapSlider = shrineRange({
      label: exact ? 'Server memory' : 'Heap size',
      min: exact ? 1.5 : 1,
      // Up to the whole machine: the suggestion is the starting value, not
      // a cap (the panel warns above about 85% of it, never refuses).
      max: totalRam ? Math.max(2, Math.floor(totalRam)) : (exact ? heapCeiling + 2 : heapCeiling),
      snap: exact ? 0.5 : 1,
      value: exact ? form.memory_gb : form.mem_max,
      ariaLabel: exact ? 'Server memory in gigabytes, all of it' : 'Heap size in gigabytes',
      format: (v) => `${v} GB`,
      capLabel: totalRam ? `machine ${totalRam} GB` : 'no measured host',
      oninput: (v) => {
        if (exact) form.memory_gb = v; else form.mem_max = v;
        heapEcho.textContent = memText();
        memSub.textContent = memSubText();
      },
    });
    const memMode = segmented([
      { value: 'total', label: 'Exact total' },
      { value: 'heap', label: 'Heap only' },
    ], form.memMode, (v) => {
      // Carry the amount across, so switching does not change the size.
      if (v === 'heap' && form.memMode === 'total') form.mem_max = Math.max(1, Math.round(heapInside(form.memory_gb)));
      if (v === 'total' && form.memMode === 'heap') form.memory_gb = Math.max(1.5, Math.round(totalAround(form.mem_max) * 2) / 2);
      form.memMode = v;
      paint();
    }, 'How memory is set');

    mount(node,
      bannerIfUnhealthy(),
      h('div.sec-head.mon',
        h('div',
          h('p.eyebrow', 'No modpack · ', h('b', 'just a loader and a version')),
          h('h2', 'New server')),
      ),

      Object.keys(errors).length
        ? h('div.note.bad', {
          id: 'createerrors', tabIndex: -1, role: 'alert',
          style: { marginBottom: '18px' },
        },
          h('b', `There ${Object.keys(errors).length === 1 ? 'is 1 problem'
            : `are ${Object.keys(errors).length} problems`} with this form`),
          h('ul', { style: { margin: '6px 0 0 18px', padding: 0 } },
            ...Object.entries(errors).map(([k, v]) =>
              h('li', h('a', {
                href: `#`,
                onclick: (e) => {
                  e.preventDefault();
                  node.querySelector(`[name="${k}"]`)?.focus();
                },
              }, v)))))
        : null,

      h('div.split.wide-aside',
        h('div', { style: { display: 'grid', gap: '18px' } },
          /* --- loader ------------------------------------------ */
          h('div.panel',
            h('header', icon('layers', 15), h('h3', 'Server software'),
              h('span.sp', `${catalogue.length} available`)),
            h('div.pad',
              h('div.loadergrid',
                ...catalogue.map((entry) => loaderCard(entry, form.loader,
                  () => {
                    form.loader = entry.key;
                    if (!entry.versions.includes(form.minecraft)) {
                      form.minecraft = entry.versions[0];
                    }
                    form.starters.clear();
                    loadStarters();
                    paint();
                  }))),
              h('div.note', { style: { marginTop: '14px' } },
                h('b', plugins ? 'This creates a plugins/ folder'
                  : 'This creates a mods/ folder'),
                plugins
                  ? 'Paper-family servers load Bukkit plugins, not mods. A mod '
                    + 'jar dropped into plugins/ is ignored silently — the '
                    + 'Plugins tab only ever offers you things that fit.'
                  : `${c.title} loads mods from mods/. The Mods tab searches `
                    + 'CurseForge and Modrinth filtered to this loader.'),
            )),

          /* --- identity ---------------------------------------- */
          h('div.panel',
            h('header', icon('server', 15), h('h3', 'Identity')),
            h('div.pad',
              field('Server name *',
                h('input.inp', {
                  name: 'name', value: form.name, maxLength: 60,
                  placeholder: 'Sakura SMP', autocomplete: 'off',
                  'aria-describedby': errors.name ? 'err-name' : null,
                  oninput: (e) => { form.name = e.target.value; },
                  onblur: () => { if (form.name.trim()) { delete errors.name; paint(); } },
                }),
                'What it is called here and in the fleet.', errors.name),

              h('div.grid.g2',
                field('Minecraft version *',
                  h('select.inp', {
                    name: 'minecraft',
                    onchange: (e) => {
                      form.minecraft = e.target.value;
                      form.starters.clear();
                      loadStarters();
                      paint();
                    },
                  }, ...c.versions.map((v) => h('option', {
                    value: v, selected: v === form.minecraft,
                  }, v))),
                  'Fetched straight from the loader\'s own project when the '
                    + 'server is created.',
                  errors.minecraft),

                field('Port *',
                  h('input.inp', {
                    name: 'port', type: 'number', value: form.port,
                    min: 1024, max: 65535, inputMode: 'numeric',
                    oninput: (e) => { form.port = e.target.value; },
                    onblur: () => { validate(); paint(); },
                  }),
                  sharedWith(Number(form.port))
                    || (usedPorts.size
                      ? `In use: ${[...usedPorts].sort((a, b) => a - b).join(', ')}`
                      : 'Nothing else is using a port yet.'),
                  errors.port),
              ),

              field('MOTD',
                h('input.inp', {
                  name: 'motd', value: form.motd, maxLength: 120,
                  placeholder: `A ${c.title} server`,
                  oninput: (e) => { form.motd = e.target.value; },
                }),
                'The line players see in their server list.'),

              h('div.grid.g2',
                racks.length ? field('Rack',
                  h('select.inp', {
                    name: 'rack_id',
                    onchange: (e) => { form.rack_id = e.target.value; paint(); },
                  }, h('option', { value: '' }, 'No rack'),
                  ...racks.filter((g) => session.user?.role === 'admin' || session.user?.scope?.all
                    || myRacks.includes(g.id)).map((g) => h('option', {
                    value: g.id, selected: g.id === form.rack_id,
                  }, g.name))),
                  myRacks.length === 1 ? 'Your rack: the servers you make hang on it.'
                    : 'Where it hangs in the fleet. Changeable later.') : null,
                field('Join address',
                  h('input.inp.mono', {
                    name: 'join_address', value: form.join_address, maxLength: 120,
                    placeholder: `${state.joinHost || location.hostname}`
                      + `${Number(form.port) === 25565 ? '' : `:${form.port}`}`,
                    autocomplete: 'off', spellcheck: 'false',
                    oninput: (e) => { form.join_address = e.target.value; },
                  }),
                  'Optional. Only when players reach this server some other way than the '
                    + 'machine\'s address — a playit.gg address, an SRV record.',
                  errors.join_address),
              ),
            )),

          /* --- world ------------------------------------------- */
          h('div.panel',
            h('header', icon('compass', 15), h('h3', 'World and players')),
            h('div.pad',
              h('div.grid.g3',
                field('Difficulty', h('select.inp', {
                  onchange: (e) => { form.difficulty = e.target.value; },
                }, ...['peaceful', 'easy', 'normal', 'hard'].map((d) =>
                  h('option', { value: d, selected: d === form.difficulty }, d)))),
                field('Game mode', h('select.inp', {
                  onchange: (e) => { form.gamemode = e.target.value; },
                }, ...['survival', 'creative', 'adventure', 'spectator'].map((d) =>
                  h('option', { value: d, selected: d === form.gamemode }, d)))),
                field('Max players', h('input.inp', {
                  type: 'number', min: 1, max: 500, value: form.max_players,
                  inputMode: 'numeric',
                  oninput: (e) => { form.max_players = e.target.value; },
                })),
              ),
              h('div', { style: { display: 'grid', gap: '10px' } },
                toggle('Online mode — verify accounts with Mojang',
                  form.online_mode, (v) => { form.online_mode = v; },
                  { help: 'Turn this off only for a LAN or cracked server. '
                    + 'With it off, usernames are not verified and anybody can '
                    + 'claim any name.' }),
                toggle('Tune the JVM for this host', form.optimize,
                  (v) => { form.optimize = v; },
                  { help: 'Sizes the heap against the memory this machine '
                    + 'actually has free, and writes the flags for it.' }),
              ),
            )),

          /* --- starter plugins --------------------------------- */
          plugins ? h('div.panel',
            h('header', icon('puzzle', 15), h('h3', 'Starter plugins'),
              h('span.sp', 'optional')),
            h('div.pad',
              starterLoading
                ? loadingFox('Asking Modrinth')
                : !starterPack || !starterPack.length
                  ? h('p.muted', 'Modrinth could not be reached, so there is '
                    + 'nothing to offer here. The Plugins tab will work once '
                    + 'the server exists.')
                  : h('div', { style: { display: 'grid', gap: '10px' } },
                    h('p.muted', { style: { fontSize: '13.5px' } },
                      'The handful every new Paper server ends up with. Each '
                      + 'is installed with its own dependencies.'),
                    ...starterPack.map((p) => starterRow(p, form, paint)))),
          ) : null,
        ),

        /* --- summary ------------------------------------------ */
        h('div.sticky',
          h('div.panel',
            h('header', icon('flask', 15), h('h3', 'What you get')),
            h('div.pad', { style: { display: 'grid', gap: '12px' } },
              h('div', { style: { position: 'relative', textAlign: 'center' } },
                h('div.fox-halo'),
                h('img.fox.mascot', {
                  src: '/assets/mascot/placeblock.gif', alt: '',
                  style: { width: '130px', margin: '0 auto' },
                })),
              summaryRow('Software', `${c.title} ${form.minecraft}`),
              summaryRow('Mod folder', `${folder}/`, 'empty, ready for you'),
              summaryRow('Port', String(form.port)),
              summaryRow('Memory', heapEcho, memSub),
              form.rack_id ? summaryRow('Rack',
                racks.find((g) => g.id === form.rack_id)?.name || 'a rack') : null,
              summaryRow('EULA', 'accepted at creation'),
              plugins && form.starters.size
                ? summaryRow('Plugins', `${form.starters.size} selected`)
                : null,
              memMode,
              heapSlider.node,
              h('div.sldr-help', exact
                ? 'Exactly what the server may use, heap and the JVM\'s own needs together: '
                  + 'give it 8 GB and it never goes past 8 GB. The heap is fitted inside.'
                : 'The heap only. Java needs memory of its own on top, so the server uses '
                  + 'more than this number.',
              totalRam ? ` This machine reports ${totalRam} GB.` : ''),
              h('button.btn.primary.block', {
                class: submitting ? 'btn primary block busy' : 'btn primary block',
                disabled: submitting || !state.health?.ready,
                onclick: submit,
              }, hl(), icon('plus', 15),
                h('span', submitting ? 'Creating…' : 'Create the server')),
              !state.health?.ready
                ? h('div.note.bad', 'No node is answering.')
                : null,
            )),
          h('div.torii', { style: { marginTop: '14px' } }, toriiSvg()),
        ),
      ),
    );
  }

  paint();
  loadStarters();
  return { node };
}

function summaryRow(label, value, sub) {
  return h('div', {
    style: { display: 'flex', justifyContent: 'space-between', gap: '12px',
      alignItems: 'baseline', fontSize: '13.5px' },
  },
    h('span.muted', label),
    h('span', { style: { textAlign: 'right' } },
      h('b', { class: 'h-num' }, value),
      sub && h('div.mono.muted', { style: { fontSize: '10px' } }, sub)));
}

function loaderCard(entry, selected, onpick) {
  const on = entry.key === selected;
  // One fixed art box for every loader. The source marks are a 4 KB PNG, a
  // JPEG on a white ground, a 140 KB PNG and a 152 KB SVG at four different
  // aspect ratios — rendered at their natural sizes they read as four
  // different visual weights and the row looks like a ransom note.
  return h('button.loadercard', {
    type: 'button',
    'aria-pressed': String(on),
    onclick: onpick,
  },
    h('div.top',
      h('div.loader-art', entry.logo
        ? h('img', { src: entry.logo, alt: '', loading: 'lazy', decoding: 'async' })
        : icon(entry.kind === 'plugins' ? 'puzzle' : 'box', 20)),
      h('div', { style: { flex: 1, minWidth: 0 } },
        h('div.nm', entry.title),
        h('div.meta', `${entry.mod_directory}/ · ${entry.versions.length} versions`)),
      h('span.tick', icon('check', 17))),
    h('p', entry.blurb),
  );
}

function starterRow(p, form, paint) {
  const on = form.starters.has(p.project_id);
  return h('label.addon', {
    style: {
      display: 'flex', alignItems: 'center', gap: '12px', cursor: 'pointer',
      border: '2px solid var(--rule)', padding: '10px 12px',
      background: on ? 'var(--rose-soft)' : 'var(--paper-2)',
      opacity: p.available ? 1 : 0.5,
    },
  },
    h('input', {
      type: 'checkbox', checked: on, disabled: !p.available,
      onchange: (e) => {
        if (e.target.checked) form.starters.add(p.project_id);
        else form.starters.delete(p.project_id);
        paint();
      },
    }),
    p.logo ? h('img', {
      src: p.logo, alt: '', loading: 'lazy',
      style: { width: '30px', height: '30px', border: '2px solid var(--rule)' },
    }) : icon('puzzle', 20),
    h('div', { style: { flex: 1, minWidth: 0 } },
      h('div.h-num', { style: { fontSize: '14px' } }, p.name),
      h('div.mono.muted', { style: { fontSize: '10.5px', lineHeight: 1.45 } },
        p.available ? p.why : `No build for this version.`)),
    p.available && p.version
      ? h('span.pill.ghost', p.version) : h('span.pill.dead', 'n/a'),
  );
}

export function toriiSvg() {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 120 100');
  svg.setAttribute('aria-hidden', 'true');
  svg.innerHTML = '<g fill="currentColor">'
    + '<rect x="2" y="6" width="116" height="8" rx="1"/>'
    + '<rect x="12" y="20" width="96" height="6"/>'
    + '<rect x="26" y="26" width="10" height="74"/>'
    + '<rect x="84" y="26" width="10" height="74"/>'
    + '<rect x="20" y="0" width="80" height="5" rx="2"/></g>';
  return svg;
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
