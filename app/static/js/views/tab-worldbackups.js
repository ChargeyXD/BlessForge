/* ============================================================
   World — the world itself, and copies of it.

   THE WORLD (2026-11): every part of it by name -- the Overworld,
   the Nether, the End, and any dimension a mod adds -- with its
   size, and a way to start any of them over (app/worlds.py). It
   used to take Files, knowing which folders are the world on THIS
   server software, typing DELETE twice, and then finding the seed
   in a different file. A running server is stopped first and
   started again after; the world is backed up first unless that
   is switched off.

   BACKUPS, below it:

   Snapshots are kept on the node, deduplicated: a file that has
   not changed since the last backup is stored once, so ten
   nightly backups of a 4 GB world cost a little over 4 GB
   (agent/worldbackup.py). Restoring stops the server, backs the
   world up as it is first, makes the folder exactly the snapshot,
   and starts it again.

   Drawn as a rope timeline: each backup hangs from it as a tag,
   newest first, with what it was for, how big it is and how much
   of it was new.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, ago, empty, loadingFox,
  confirmDialog, promptDialog, toggle, field, mascot, bytes, segmented,
} from '../core.js';
import { run } from '../jobs.js';
import { may } from '../auth.js';

export async function render(ctx) {
  const node = h('div.wbackups');
  const worldHost = h('div');
  const host = h('div');
  mount(node, worldHost, host);
  let data = null;
  const can = (p) => (ctx.may ? ctx.may(p) : may(p, ctx.id));
  const canMake = can('backups.make');
  const canRestore = can('backups.restore');
  // At the console a customer resets their own world through the console's
  // own route (it needs no permission to delete a server).
  const canReset = ctx.customer ? can('backups.restore') : may('server.delete', ctx.id);
  const resetPath = ctx.customer
    ? `/api/console/servers/${encodeURIComponent(ctx.id)}/worlds/reset`
    : `/api/instances/${ctx.id}/worlds/reset`;
  const schedulesLink = ctx.link ? ctx.link('schedules') : `#/i/${ctx.id}/schedules`;

  /* --- the world -------------------------------------------- */
  let world = null;
  const picked = new Set();
  let seedMode = 'keep';            // keep | new | set
  let seedText = '';
  let backupFirst = true;

  async function loadWorld() {
    try {
      world = await api.get(`/api/instances/${ctx.id}/worlds`);
    } catch (e) {
      mount(worldHost, h('div.note.warn', `Could not read the world: ${e.message}`));
      return;
    }
    backupFirst = world.backup_first !== false;
    picked.clear();
    paintWorld();
  }

  const whole = () => picked.has('overworld') || picked.has('all');
  // How many backups the plan keeps (a sold server's), or undefined.
  const slots = () => data?.settings?.slots;
  const noSlots = () => slots() === 0;

  function paintWorld() {
    const parts = world.parts || [];
    const actHost = h('div');
    const paintAct = () => mount(actHost,
      h('div.wr-seed', { hidden: !whole() },
        h('div.nc-lbl', 'Seed for the new world'),
        segmented([
          { value: 'keep', label: world.seed ? `Keep ${world.seed}` : 'Keep (random)' },
          { value: 'new', label: 'A new random one' },
          { value: 'set', label: 'This one…' },
        ], seedMode, (v) => { seedMode = v; paintAct(); }, 'Seed'),
        seedMode === 'set' ? h('input.inp', {
          value: seedText, placeholder: 'a number or any word', maxLength: 64,
          'aria-label': 'Seed', oninput: (e) => { seedText = e.target.value; },
          style: { maxWidth: '280px', marginTop: '8px' },
        }) : null),
      noSlots() ? h('p.muted', 'Your plan keeps no backups, so none is taken first.')
        : toggle('Back the world up first', backupFirst, (v) => { backupFirst = v; },
        { help: 'Strongly advised. The backup is kept with the others below, so a '
          + 'reset can be undone with Restore.' }),
      h('div.btnrow', { style: { marginTop: '10px' } },
        h('button.btn.danger', {
          disabled: !canReset || !picked.size,
          title: !canReset ? 'Your role cannot delete worlds on this server' : '',
          onclick: resetWorld,
        }, hl(), icon('refresh', 13), h('span', !picked.size ? 'Tick what to start over'
          : `Start over: ${describePick()}`)),
        world.running ? h('span.muted', { style: { fontSize: '12px' } },
          'It is running: it will be stopped first and started again after.') : null));

    if (!parts.length) {
      mount(worldHost, h('section.panel.world-panel',
        h('header', icon('globe', 15), h('h3', 'The world'),
          h('span.sp', world.level || 'world')),
        h('div.pad', h('p.muted', 'There is no world yet: the server makes one the first '
          + 'time it starts.'))));
      return;
    }
    mount(worldHost, h('section.panel.world-panel',
      h('header', icon('globe', 15), h('h3', 'The world'),
        h('span.sp', [world.level, world.total_bytes ? bytes(world.total_bytes) : null,
          world.seed ? `seed ${world.seed}` : null].filter(Boolean).join(' · '))),
      h('div.pad',
        h('p.muted', { style: { fontSize: '13px', marginTop: 0 } },
          'Tick what to start over. It is deleted, and the server makes it again on its '
          + 'next start — the same terrain from the same seed, unless you give it a new one.'),
        h('div.wr-parts', ...parts.map((part) => {
          const box = h('input', {
            type: 'checkbox', checked: picked.has(part.key),
            'aria-label': `Start ${part.label} over`,
            onchange: (e) => {
              if (e.target.checked) picked.add(part.key); else picked.delete(part.key);
              paintAct();
            },
          });
          return h('label.wr-part', box,
            h('div.wr-who',
              h('div.wr-name', part.label,
                part.key === 'overworld' ? h('span.pill.warn', 'player data too') : null),
              h('div.wr-note', part.note),
              h('div.mono.wr-path', `${part.path}/`)),
            h('span.wr-size', part.bytes ? bytes(part.bytes) : ''));
        })),
        actHost)));
    paintAct();
  }

  function describePick() {
    const by = new Map((world.parts || []).map((p) => [p.key, p.label]));
    const names = [...picked].map((k) => by.get(k) || k);
    return names.length > 2 ? `${names.length} parts` : names.join(' and ');
  }

  async function resetWorld() {
    if (seedMode === 'set' && whole() && !seedText.trim()) {
      toast('Type the seed, or pick another option.', 'warn');
      return;
    }
    const what = describePick();
    const ok = await confirmDialog({
      title: `Start ${what} over?`,
      message: `${what} is deleted from ${ctx.name}, and made again from `
        + (whole() && seedMode !== 'keep' ? 'a new seed' : 'the same seed')
        + ' the next time the server starts.'
        + (whole() ? ' Every player starts again from nothing: inventories, '
          + 'advancements and homes are part of the Overworld.' : ''),
      detail: backupFirst && !noSlots() ? 'A backup is taken first, and kept with the others.'
        : 'No backup is taken. There is no undo.',
      confirmLabel: 'Start it over', danger: true, art: 'vanish',
      requireText: backupFirst && !noSlots() ? undefined : 'RESET',
    });
    if (!ok) return;
    const body = { parts: [...picked], backup: backupFirst && !noSlots() };
    if (whole() && seedMode === 'new') body.new_seed = true;
    if (whole() && seedMode === 'set') body.seed = seedText.trim();
    run(resetPath, body, {
      title: `Start ${what} over on ${ctx.name}`,
      onEnd: (rec) => {
        if (rec.status !== 'done') return;
        const r = rec.result || {};
        toast(`${(r.labels || []).join(', ')} removed. `
          + (r.started ? 'The server is making it again now.'
            : 'It is made again on the next start.'), 'ok', { timeout: 9000 });
        loadWorld();
        load(true);
        ctx.reload?.().catch(() => {});
      },
    }).catch(() => {});
  }

  async function load(quiet) {
    if (!quiet) mount(host, loadingFox('Reading the backups', 'nod'));
    try {
      data = await api.get(`/api/instances/${ctx.id}/worldbackups`);
    } catch (e) {
      mount(host, h('div.note.bad', e.message));
      return;
    }
    paint();
  }

  function paint() {
    const snaps = data.snapshots || [];
    const st = data.settings || {};
    mount(host,
      h('div.listbar',
        h('b.brush', 'Backups'),
        h('span.muted', snaps.length
          ? `${snaps.length} kept · ${data.store_human || '—'} on disk, unchanged files stored once`
          : 'none yet'),
        h('div.grow'),
        h('button.btn.sm.primary', { onclick: take, disabled: !canMake || noSlots() },
          hl(), icon('save', 13), h('span', 'Back up now')),
        h('button.btn.icon.sm.ghost', { 'aria-label': 'Reload', onclick: () => load() },
          icon('refresh', 14))),

      (data.running || []).length ? h('div.note.info',
        h('b', 'A backup is being taken'), 'It shows here when it finishes.') : null,
      slots() === undefined ? null : h(`div.note${noSlots() ? '.warn' : ''}.wb-slots`,
        noSlots() ? h('b', 'Your plan keeps no backups')
          : h('b', `Your plan keeps up to ${slots()} backups`),
        noSlots() ? 'Download the world from Files to keep a copy of your own.'
          : 'When there are more, the oldest goes. Restoring keeps the backup you restore '
            + 'and the copy taken just before it.'),

      h('div.wb-grid',
        h('div',
          !snaps.length
            ? empty('nod', 'No backups yet',
              'Take one now, or let a schedule take them for you -- Schedules has a '
              + '"back up every few hours" preset. One is also taken by itself before '
              + 'anything risky, like switching the pack version.',
              h('button.btn.primary', { onclick: take, disabled: !canMake || noSlots() }, hl(),
                h('span', 'Back up now')),
              h('a.btn', { href: schedulesLink }, hl(), h('span', 'Schedule them')))
            : h('ol.rope-line', ...snaps.map((s, i) => tag(s, i === 0)))),
        settingsCard(st)));
  }

  function tag(s, newest) {
    const when = new Date((s.created || 0) * 1000);
    return h(`li.rl-item${newest ? '.newest' : ''}`,
      h('span.rl-knot', { 'aria-hidden': 'true' }),
      h('div.rl-card',
        h('div.rl-top',
          h('b.brush', when.toLocaleDateString([], { day: 'numeric', month: 'short' })),
          h('span.mono', when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })),
          h('span.muted', ago(s.created)),
          newest ? h('span.pill.ok', 'newest') : null),
        h('div.rl-why', s.reason || 'manual'),
        h('div.chiprow',
          h('span.pill.ghost', s.size_human || '—'),
          s.files !== undefined ? h('span.pill.ghost', `${s.files} files`) : null,
          s.new_human ? h('span.pill.info', { title: 'What this backup added to the store' },
            `+${s.new_human} new`) : null,
          s.skipped ? h('span.pill.warn', { title: 'Links and hard-linked files are not copied' },
            `${s.skipped} skipped`) : null),
        h('div.btnrow',
          h('button.btn.xs.primary', { disabled: !canRestore, onclick: () => restore(s) },
            hl(), icon('undo', 12), h('span', 'Restore')),
          h('a.btn.xs.ghost', {
            href: `/api/instances/${ctx.id}/worldbackups/${encodeURIComponent(s.id)}/download`,
            download: '',
          }, icon('download', 12), h('span', 'Download zip')),
          h('button.btn.xs.ghost', { disabled: !canRestore, onclick: () => remove(s),
            'aria-label': `Delete the backup from ${ago(s.created)}` },
          icon('trash', 12)))));
  }

  function settingsCard(st) {
    const keep = h('input.inp', { type: 'number', min: 1, max: st.slots || 500,
      value: st.keep ?? 8, 'aria-label': 'Backups to keep' });
    const exclude = h('input.inp', { type: 'text', value: (st.exclude || []).join(', '),
      placeholder: 'dynmap, bluemap/web', 'aria-label': 'Folders to leave out' });
    let compress = !!st.compress;
    let beforeRisky = st.before_risky !== false;
    const save = h('button.btn.sm', { disabled: !canMake || st.slots === 0, onclick: async () => {
      save.classList.add('busy');
      try {
        await api.post(`/api/instances/${ctx.id}/worldbackups/settings`, {
          keep: Number(keep.value), exclude: exclude.value,
          compress, before_risky: beforeRisky,
        });
        toast('Backup settings saved.', 'ok');
        load(true);
      } catch (e) { toastError(e); } finally { save.classList.remove('busy'); }
    } }, hl(), icon('save', 13), h('span', 'Save'));
    return h('aside.panel.wb-settings',
      h('header', icon('gear', 15), h('h3', 'How backups are kept')),
      h('div.pad',
        field('Keep the newest', keep, st.slots
          ? `Up to ${st.slots} on your plan. Older ones go when a new one is taken.`
          : 'Older ones go when a new one is taken.'),
        field('Leave out these folders', exclude,
          'Comma-separated, inside the server folder. Logs, crash reports and caches '
          + 'are always left out.'),
        toggle('Compress the stored files', compress, (v) => { compress = v; },
          { help: 'Smaller on disk, slower to take. Worth it for big worlds.' }),
        toggle('Back up before risky changes', beforeRisky, (v) => { beforeRisky = v; },
          { help: 'Switching the pack version, updating the server jar. If that backup '
            + 'fails, the change does not happen.' }),
        h('div.btnrow', { style: { marginTop: '12px' } }, save),
        h('div.wb-fox', mascot('nod', 48),
          h('span.muted', 'A backup of a running server saves the world first, so it is '
            + 'never caught half-written.'))));
  }

  async function take() {
    const reason = await promptDialog({
      title: 'Back up the world', label: 'What is it for?', value: 'manual',
      placeholder: 'before the dragon fight', confirmLabel: 'Back it up',
    });
    if (!reason) return;
    run(`/api/instances/${ctx.id}/worldbackups`, { reason }, {
      title: `Back up ${ctx.name}`,
      onEnd: (rec) => { if (rec.status === 'done') load(true); },
    }).catch(() => {});
  }

  async function restore(s) {
    let startAfter = true;
    const ok = await confirmDialog({
      title: 'Restore this backup?',
      message: `${ctx.name} is stopped, the world as it is now is backed up first, and `
        + `the folder is made exactly as it was ${ago(s.created)}.`,
      detail: `Taken for: ${s.reason || 'manual'}.`,
      confirmLabel: 'Restore', art: 'nod',
    });
    if (!ok) return;
    run(`/api/instances/${ctx.id}/worldbackups/${encodeURIComponent(s.id)}/restore`,
      { start_after: startAfter }, {
        title: `Restore ${ctx.name}`,
        onEnd: (rec) => { if (rec.status === 'done') { load(true); ctx.reload().catch(() => {}); } },
      }).catch(() => {});
  }

  async function remove(s) {
    const ok = await confirmDialog({
      title: 'Delete this backup?',
      message: `The backup from ${ago(s.created)} goes for good. Files other backups `
        + 'still share are kept.',
      confirmLabel: 'Delete it', danger: true, art: 'vanish',
    });
    if (!ok) return;
    try {
      await api.del(`/api/instances/${ctx.id}/worldbackups/${encodeURIComponent(s.id)}`);
      toast('Backup deleted.', 'ok');
      load(true);
    } catch (e) { toastError(e); }
  }

  loadWorld();
  await load();
  return { node };
}
