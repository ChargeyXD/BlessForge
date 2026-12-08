/* ============================================================
   console/server — the tools of a customer's own server.

   The server page at the console is in tabs (#/server/<id>/<tab>):

     overview    power, the numbers, the live console, support
                 (drawn by views/console.js, as before)
     files       the file manager                (tab-files.js)
     settings    server.properties, key by key     (here)
     configs     the config files of the server
                 and its mods or plugins          (tab-configs.js)
     players     ops, whitelist, bans, who is on  (tab-players.js)
     addons      mods or plugins, from the catalogue (tab-mods.js)
     world       the world, and its backups       (tab-worldbackups.js)
     schedules   restarts, messages, backups on a clock (tab-schedules.js)
     activity    what happened to it, in words    (here)
     manage      its name, the version it runs, starting over (here)

   Most of it is the house panel's own tabs, given a context that
   says "a customer, at the console" (`customer: true`): they then
   upload as a stream, follow jobs by asking, and leave out what is
   the house's alone. What a customer may never do here -- size the
   memory or the heap, open ports, make servers, Mod Roulette -- is
   not hidden by this file: the console has no route for any of it
   (app/policy.py), so there is nothing to hide.

   Views build structure and set class names only: every look is
   the stylesheet's (the .con-tools, .con-props and .con-feed
   families in shrine.css), so a new design is a stylesheet change.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, modal, field, pill, empty,
  loadingFox, confirmDialog, ago,
} from '../../core.js';
import { followJobsAt } from '../../jobs.js';

// A customer's jobs are asked about one at a time (no stream at the console).
followJobsAt('/api/console/jobs');

const PLUGIN_FAMILIES = new Set(['paper', 'purpur', 'folia', 'spigot', 'bukkit']);

/* The tabs, in order. `needs` is a permission the server's page says the
   customer has on it; `tools` marks a tab that reads or changes the
   server's own files, which a server we stopped after a report keeps
   closed. */
export function serverTabs(server) {
  const plugins = PLUGIN_FAMILIES.has(String(server.loader || '').toLowerCase());
  return [
    { key: 'overview', label: 'Overview', icon: 'server' },
    { key: 'files', label: 'Files', icon: 'folder', needs: 'files.read', tools: true },
    { key: 'settings', label: 'Settings', icon: 'sliders', needs: 'files.read', tools: true },
    { key: 'configs', label: 'Config files', icon: 'fileText', needs: 'files.read',
      tools: true },
    { key: 'players', label: 'Players', icon: 'users', needs: 'server.view', tools: true },
    { key: 'addons', label: plugins ? 'Plugins' : 'Mods', icon: plugins ? 'puzzle' : 'box',
      needs: 'server.view', tools: true },
    { key: 'world', label: 'World and backups', icon: 'globe', needs: 'server.view',
      tools: true },
    { key: 'schedules', label: 'Schedules', icon: 'clock', needs: 'server.view',
      tools: true },
    { key: 'activity', label: 'Activity', icon: 'log' },
    { key: 'manage', label: 'Manage', icon: 'gear' },
  ];
}

/* What the house panel's tabs need to know about the server they are
   drawn for, at the console. */
export function toolsCtx(server, { go, reload }) {
  const id = server.server_id;
  const ctx = {
    id,
    customer: true,
    // Changes are refused while it is not paid for (app/selfserve.py); the
    // tabs still draw, so its owner can look and download.
    readOnly: !!(server.suspended || server.kept_until),
    may: (what) => (server.may || []).includes(what),
    get name() { return server.name; },
    get loader() { return server.loader || ''; },
    get minecraft() { return server.minecraft || ''; },
    get plugins() { return PLUGIN_FAMILIES.has(String(server.loader || '').toLowerCase()); },
    get modDir() { return this.plugins ? 'plugins' : 'mods'; },
    get running() { return server.state === 'running'; },
    link: (tab) => `#/server/${encodeURIComponent(id)}/${tab}`,
    go: (tab) => go(`#/server/${encodeURIComponent(id)}/${CONSOLE_TAB[tab] || tab}`),
    reload,
    set server(next) { server = next; },
  };
  return ctx;
}

// The house panel's tab names, as the console calls them.
const CONSOLE_TAB = { tune: 'settings', backups: 'world', mods: 'addons', plugins: 'addons' };

const SHARED = {
  files: () => import('../tab-files.js'),
  configs: () => import('../tab-configs.js'),
  players: () => import('../tab-players.js'),
  addons: () => import('../tab-mods.js'),
  world: () => import('../tab-worldbackups.js'),
  schedules: () => import('../tab-schedules.js'),
};

/* One tab's body. Returns { node, dispose? }. */
export async function openTab(key, ctx, manage) {
  if (key === 'settings') return propertiesTab(ctx);
  if (key === 'activity') return activityTab(ctx);
  if (key === 'manage') return manageTab(ctx, manage);
  const load = SHARED[key];
  if (!load) return { node: h('div') };
  const { render } = await load();
  return render(ctx);
}

/* A server we stopped after a report: its tools stay shut. */
export function heldNote() {
  return h('div.note.bad.con-held', { role: 'status' },
    h('b', 'This is closed while the server is stopped by us'),
    'Its files and settings stay exactly as they are until the report about it is '
    + 'looked into. Your support tickets have the details.');
}

/* Not paid for, or kept after its subscription ended: looked at, not changed. */
export function readOnlyNote() {
  return h('div.note.warn.con-readonly', { role: 'status' },
    h('b', 'Nothing here can be changed just now'),
    'This server is not being paid for. You can still look at everything and download '
    + 'its files and backups.');
}

/* --- settings: server.properties ------------------------------ */

// How each group of keys is introduced, in a customer's words.
const GROUP_WORDS = {
  Identity: 'What players see in their server list.',
  Network: 'How players connect. The port is part of your plan and is set for you.',
  Performance: 'How far the world is loaded and simulated around each player.',
  Players: 'Who may join, and how many at once.',
  World: 'How the world is made and played.',
  Misc: 'Everything else Minecraft reads from this file.',
  Other: 'Keys a mod or plugin added, or that Minecraft does not describe.',
};

async function propertiesTab(ctx) {
  const node = h('div.con-props');
  const edits = new Map();
  let data = null;
  let group = null;
  let query = '';

  const bar = h('div.listbar.con-props-bar');
  const list = h('div.con-props-list');
  const saveBar = h('div.con-props-save', { hidden: true });
  mount(node, bar, list, saveBar);
  mount(list, loadingFox('Reading server.properties'));

  async function load() {
    try {
      data = await api.get(`/api/instances/${encodeURIComponent(ctx.id)}/properties`);
    } catch (e) {
      mount(list, h('div.note.bad', e.message));
      return;
    }
    group ||= data.groups?.[0]?.name || null;
    paint();
  }

  function control(item) {
    const value = edits.has(item.key) ? edits.get(item.key) : item.value;
    const locked = !!item.guarded || ctx.readOnly;
    const set = (v) => {
      if (String(v) === String(item.value)) edits.delete(item.key);
      else edits.set(item.key, v);
      paintSave();
    };
    if (item.type === 'bool') {
      return h('input.con-props-check', {
        type: 'checkbox', checked: String(value) === 'true', disabled: locked,
        'aria-label': item.key,
        onchange: (e) => set(e.target.checked ? 'true' : 'false'),
      });
    }
    if (Array.isArray(item.choices) && item.choices.length) {
      return h('select.inp', {
        disabled: locked, 'aria-label': item.key,
        onchange: (e) => set(e.target.value),
      }, ...item.choices.map((c) => h('option', { value: c, selected: c === value }, c)));
    }
    return h('input.inp', {
      type: item.type === 'int' ? 'number' : 'text', value, disabled: locked,
      'aria-label': item.key, maxLength: 400,
      oninput: (e) => set(e.target.value),
    });
  }

  function row(item) {
    return h('div.con-props-row', { 'data-changed': edits.has(item.key) ? 'true' : null },
      h('div.con-props-name',
        h('code', item.key),
        item.modified ? pill('changed', 'info', 'Not the default') : null,
        item.absent ? pill('not set', 'ghost', 'Minecraft uses its default') : null),
      h('div.con-props-help', item.guarded ? 'Set for you by your plan.'
        : item.description || ''),
      h('div.con-props-input', control(item)));
  }

  function paint() {
    const groups = data.groups || [];
    mount(bar,
      h('nav.con-chips', { 'aria-label': 'Groups' },
        ...groups.map((g) => h('button.con-chip', {
          type: 'button', 'aria-pressed': String(g.name === group && !query),
          onclick: () => { group = g.name; query = ''; paint(); },
        }, g.name, h('span.n', String(g.count))))),
      h('input.inp.con-props-find', {
        type: 'search', placeholder: 'Find a setting…', value: query,
        'aria-label': 'Find a setting',
        oninput: (e) => { query = e.target.value.trim().toLowerCase(); paintList(); },
      }));
    paintList();
    paintSave();
  }

  function paintList() {
    const items = (data.items || []).filter((i) => (query
      ? i.key.includes(query) || (i.description || '').toLowerCase().includes(query)
      : i.group === group));
    mount(list,
      !query && GROUP_WORDS[group] ? h('p.muted.con-props-intro', GROUP_WORDS[group]) : null,
      items.length ? h('div.con-props-rows', ...items.map(row))
        : h('div.note', 'Nothing matches that.'));
  }

  function paintSave() {
    saveBar.hidden = !edits.size;
    mount(saveBar,
      h('span', `${edits.size} change${edits.size === 1 ? '' : 's'} not saved`),
      h('div.btnrow',
        h('button.btn.ghost.sm', {
          onclick: () => { edits.clear(); paint(); },
        }, h('span', 'Undo')),
        h('button.btn.primary.sm', { onclick: save }, hl(), icon('save', 13),
          h('span', 'Save'))));
  }

  async function save() {
    const updates = Object.fromEntries(edits);
    try {
      const res = await api.post(`/api/instances/${encodeURIComponent(ctx.id)}/properties`,
        { updates });
      const saved = Object.keys(res.saved || {}).length;
      toast(`${saved} saved. ${ctx.running ? 'Restart the server to use them.' : ''}`,
        res.rejected?.length ? 'warn' : 'ok');
      (res.rejected || []).forEach((r) => toast(`${r.key}: ${r.why}`, 'warn',
        { timeout: 8000 }));
      edits.clear();
      await load();
    } catch (e) { toastError(e); }
  }

  await load();
  return { node };
}

/* --- activity --------------------------------------------------- */

const WHO_WORDS = { you: 'You', schedule: 'A schedule', server: 'The server' };

async function activityTab(ctx) {
  const node = h('div.con-feed');
  const listHost = h('ol.con-feed-list');
  const more = h('div.btnrow.con-feed-more');
  let oldest = null;
  mount(node,
    h('p.muted.con-feed-intro', 'What happened to this server: what you did here, what '
      + 'its schedules did, and what the server itself reported. What support did is in ',
    h('a', { href: '#/support/log' }, 'the support log'), '.'),
    listHost, more);
  mount(listHost, loadingFox('Reading what happened'));

  function line(item) {
    return h(`li.con-feed-item${item.ok ? '' : '.bad'}`,
      h('span.con-feed-when', { title: new Date(item.at * 1000).toLocaleString() },
        ago(item.at)),
      h('span.con-feed-who', WHO_WORDS[item.who] || item.who),
      h('span.con-feed-what', item.what, item.said ? h('q', item.said) : null,
        item.ok ? null : pill('did not work', 'bad')));
  }

  async function page(first) {
    let items = [];
    try {
      const got = await api.get(`/api/console/servers/${encodeURIComponent(ctx.id)}/activity`
        + (oldest ? `?before=${encodeURIComponent(oldest)}` : ''));
      items = got.items || [];
    } catch (e) {
      if (first) mount(listHost, h('div.note.bad', e.message));
      else toastError(e);
      return;
    }
    if (first) {
      mount(listHost, ...(items.length ? items.map(line)
        : [empty('idle', 'Nothing yet', 'Changes you make, and what the server and its '
          + 'schedules do, show here.')]));
    } else {
      listHost.append(...items.map(line));
    }
    if (items.length) oldest = items[items.length - 1].at;
    mount(more, items.length >= 50 ? h('button.btn.ghost.sm', { onclick: () => page(false) },
      h('span', 'Older')) : null);
  }

  await page(true);
  return { node };
}

/* --- manage: name, version, starting over --------------------------- */

async function manageTab(ctx, { server, catalogue, kindPicker, startOver, after }) {
  const node = h('div.con-manage');
  const locked = ctx.readOnly || server.stopped_by_us;
  const base = `/api/console/servers/${encodeURIComponent(ctx.id)}`;

  const name = h('input.inp', { type: 'text', maxlength: 60, value: server.name,
    autocomplete: 'off', disabled: locked });
  const renameBox = h('section.panel.con-tool',
    h('header', icon('edit', 15), h('h3', 'Name')),
    h('div.pad',
      field('What you call it', name, 'Only you see it. Players see the server list '
        + 'message, which is under Settings.'),
      h('div.btnrow',
        h('button.btn.sm', {
          disabled: locked,
          onclick: async () => {
            try {
              const res = await api.post(`${base}/name`, { name: name.value });
              name.value = res.name;
              toast('Renamed.', 'ok');
              after();
            } catch (e) { toastError(e); }
          },
        }, hl(), icon('save', 13), h('span', 'Rename')))));

  const versionBox = h('section.panel.con-tool',
    h('header', icon('layers', 15), h('h3', 'What it runs')),
    h('div.pad',
      h('p.con-line', `${titleOf(server.loader)} for Minecraft ${server.minecraft}. Another `
        + 'kind of server or another version is installed in place: the world, the '
        + 'settings and your files stay. The world is backed up first when your plan '
        + 'keeps backups.'),
      h('div.btnrow',
        h('button.btn.sm', {
          disabled: locked,
          onclick: () => versionForm(ctx, server, { catalogue, kindPicker, after }),
        }, hl(), icon('refresh', 13), h('span', 'Change the version…')))));

  const overBox = server.kept_until || server.stopped_by_us ? null
    : h('section.panel.con-tool.con-danger',
      h('header', icon('alert', 15), h('h3', 'Start over')),
      h('div.pad',
        h('p.con-line', 'Delete this server and everything in it, and make a new, empty '
          + 'one in its place. Stop the server first.'),
        h('div.btnrow',
          h('button.btn.danger.sm', { disabled: locked, onclick: startOver },
            hl(), icon('trash', 14), h('span', 'Start over…')))));

  const plan = server.plan || {};
  const planBox = h('section.panel.con-tool',
    h('header', icon('tag', 15), h('h3', 'Your plan')),
    h('div.pad',
      h('dl.con-facts',
        h('dt', 'Memory'), h('dd', `${(server.memory_mb / 1024).toFixed(1).replace(/\.0$/, '')} GB`),
        plan.disk_gb ? [h('dt', 'Disk'), h('dd', `${plan.disk_gb} GB`)] : null,
        plan.backup_slots != null ? [h('dt', 'Backups kept'),
          h('dd', plan.backup_slots ? `up to ${plan.backup_slots}` : 'none')] : null),
      h('p.muted.con-line', 'The game gets as much of the memory as Java leaves it, worked '
        + 'out for you. A bigger plan is under Billing.')));

  mount(node, h('div.con-tools', renameBox, versionBox, planBox, overBox));
  return { node };
}

const titleOf = (loader) => {
  const word = String(loader || 'Minecraft');
  return word.charAt(0).toUpperCase() + word.slice(1);
};

function versionForm(ctx, server, { catalogue, kindPicker, after }) {
  const problem = h('div');
  const picked = h('div', h('p.muted', 'Reading what can be run…'));
  let picker = null;
  let busy = false;
  const send = async (older) => {
    if (busy || !picker) return;
    busy = true;
    try {
      const made = await api.post(
        `/api/console/servers/${encodeURIComponent(ctx.id)}/version`,
        { ...picker.value(), older });
      shut();
      toast('Changing the version. It takes a minute or two.', 'ok');
      const { follow } = await import('../../jobs.js');
      follow(made.job_id, {
        title: `Change ${server.name}`,
        onEnd: (rec) => { if (rec.status === 'done') after(); },
      });
    } catch (e) {
      if (e?.body?.error === 'older' && !older) {
        busy = false;
        const ok = await confirmDialog({
          title: 'Run an older Minecraft?', message: e.message,
          confirmLabel: 'Change it anyway', danger: true,
        });
        if (ok) await send(true);
        return;
      }
      mount(problem, h('div.cfg-refusal', { role: 'alert' },
        e?.message || 'That did not work.'));
    } finally { busy = false; }
  };
  const { close: shut } = modal({
    title: `Change what ${server.name} runs`,
    body: h('div.adm-form',
      h('div.note.cf-below', 'Stop the server first. Mods and plugins made for the old '
        + 'version may not load on the new one: check them after it starts.'),
      picked, problem),
    footer: h('div.btnrow',
      h('button.btn.ghost', { onclick: () => shut() }, h('span', 'Cancel')),
      h('button.btn.primary', { onclick: () => send(false) }, hl(),
        h('span', 'Change it'))),
  });
  catalogue().then((items) => {
    if (!items.length) throw new Error('nothing');
    picker = kindPicker(items, server);
    mount(picked, ...picker.fields);
  }).catch(() => {
    mount(picked, h('div.cfg-refusal', { role: 'alert' },
      'The list could not be read just now. Close this and try again in a minute.'));
  });
}
