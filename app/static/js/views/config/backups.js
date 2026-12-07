/* ============================================================
   config/backups — backups kept off the machine (app/offsite.py):
   where they go, starting them (which makes the recovery key,
   shown once), how last night and the last drill went, and
   running either now.

   The storage's keys are set under Keys, like every other key.
   Built from the shared kit only: no styles of its own.
   ============================================================ */

import {
  h, api, page, card, sub, note, facts, table, button, state, formDialog, change,
  shownOnce, ago, day, mount, toast, toastError, plural,
} from './kit.js';
import { settingsCard, settings } from './site.js';

const MB = 1024 * 1024;

function size(bytes) {
  if (bytes === undefined || bytes === null) return '';
  if (bytes < MB) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  if (bytes < 1024 * MB) return `${(bytes / MB).toFixed(1)} MB`;
  return `${(bytes / 1024 / MB).toFixed(2)} GB`;
}

const okState = (part) => (part?.ok ? state('done', 'ok')
  : state(part ? 'failed' : 'not run', part ? 'bad' : 'info'));

function startBackups(view, repaint) {
  formDialog({
    title: 'Start backups kept off the machine',
    lead: view.keys['backup.password']
      ? 'The recovery key under Keys is used: it has to open whatever is already kept '
        + 'in the storage.'
      : 'This makes the recovery key and shows it once. Keep it somewhere other than this '
        + 'machine, such as a password manager: with it and the storage, everything comes '
        + 'back, even if every machine is lost. Without it, nothing does.',
    needsCode: true, button: 'Start them',
    send: (code) => api.post('/api/config/backups/start', { code }),
    done: (a) => (a.recovery_key ? null : `Backups are started (the storage was ${a.storage})`),
    after: (a) => {
      if (!a.recovery_key) return;
      shownOnce({
        title: 'The recovery key',
        lead: 'Shown this once and never again. Write it down or put it in a password '
          + 'manager now, away from this machine.',
        value: a.recovery_key, after: repaint,
      });
    },
  });
}

async function runNow(path, words, repaint) {
  try {
    await change(() => api.post(path, {}));
    toast(words, 'ok');
    setTimeout(repaint, 1500);
  } catch (e) {
    if (e?.status === 401) { location.reload(); return; }
    toastError(e, 'It could not be started');
  }
}

function nightCard(night) {
  if (!night) return card({ icon: 'archive', title: 'Last night' }, sub('Nothing has run yet.'));
  const panel = night.panel || {};
  const rows = [
    ['The database', panel.db], ['The panel\'s folder', panel.files], ['Its secret', panel.keys],
  ].map(([name, part]) => [name, okState(part), part?.ok ? size(part.added) : (part?.error || ''),
    part?.ok ? `${part.seconds}s` : '']);
  for (const [id, n] of Object.entries(night.nodes || {})) {
    const servers = n.servers || [];
    const added = servers.reduce((sum, s) => sum + (s.added || 0), 0);
    rows.push([`Machine ${id}: ${plural(servers.length, 'server')}`, okState(n),
      n.ok ? size(added) : (n.error || ''), '']);
  }
  return card({ icon: 'archive', title: 'Last night' },
    sub(`${night.running ? 'Running since' : 'Ran'} ${day(night.running ? night.since : night.at)}`
      + `${night.pruned ? '; what was let go has left the storage' : ''}.`),
    night.error ? note(night.error, 'bad') : null,
    table(['Part', 'State', 'Added', 'Took'], rows));
}

function drillCard(drill, days) {
  if (!drill) {
    return card({ icon: 'shieldCheck', title: 'Last restore drill' },
      sub(`None yet. It runs by itself ${days} days after backups start, after a good night.`));
  }
  const panel = drill.panel || {};
  const db = panel.db || {};
  const rows = [
    ['The database', okState(db), db.ok
      ? (db.restored ? `put back into a scratch database: ${plural(db.accounts, 'account')}, `
        + `schema ${db.schema}` : (db.why || 'read back')) : (db.error || panel.error || '')],
    ['Its secret', okState(panel.secret), panel.secret?.error || ''],
    ['The panel\'s settings', okState(panel.files),
      panel.files?.ok ? plural(panel.files.files, 'file') : (panel.files?.error || '')],
    ['Stored data read back', okState(panel.check), panel.check?.part
      ? `part ${panel.check.part}` : ''],
  ];
  for (const [id, n] of Object.entries(drill.nodes || {})) {
    rows.push([`Machine ${id}`, okState(n), n.ok
      ? `a server brought back ${n.whole ? 'whole' : 'in part (too big to bring back whole)'}: `
        + `${plural(n.files, 'file')}, ${size(n.bytes)}; part ${n.checked} read back`
      : (n.error || '')]);
  }
  return card({ icon: 'shieldCheck', title: 'Last restore drill' },
    sub(`Ran ${day(drill.at)}.`), table(['What', 'State', ''], rows));
}

export async function backupsTab(body, repaint) {
  const [data, got] = await Promise.all([settings(repaint),
    api.get('/api/config/backups')]);
  const view = got.backups;
  const started = view.started;
  const machines = view.machines.map((m) => [`Machine ${m.id}`, !m.answering
    ? state('not answering', 'warn')
    : (m.restic ? state(`restic ${m.restic}`, 'ok') : state('restic is not installed', 'bad'))]);
  mount(body, page('Backups',
    'Everything the business runs on, copied off the machine every night and encrypted '
    + 'before it leaves: the database, the panel\'s own files and secret, and every '
    + 'server\'s folder. Once a month a drill brings some of it back to prove it works.',
    view.missing.length
      ? note(`Not running. Missing: ${view.missing.join('; ')}.`, 'warn') : null,
    card({
      icon: 'archive', title: 'Right now',
      actions: started ? [
        button('Back up now', () => runNow('/api/config/backups/run',
          'The backups are running', repaint), { glyph: 'save' }),
        button('Run the drill now', () => runNow('/api/config/backups/drill',
          'The drill is running', repaint), { kind: 'ghost' }),
      ] : button('Start backups', () => startBackups(view, repaint), { kind: 'primary' }),
    },
    facts([
      ['Backups', started ? `started ${ago(started.at)}${started.by ? ` by ${started.by}` : ''}`
        : 'not started'],
      ['Running now', view.running ? 'yes' : 'no'],
      ['Last good night', view.night?.last_ok ? ago(view.night.last_ok) : 'none yet'],
      ['The recovery key', view.keys['backup.password'] ? 'made (it is not shown again)'
        : 'not made yet'],
      ['restic on the panel\'s machine', view.restic || 'not installed'],
      ...machines,
    ]),
    sub(`A night with nothing done, a part that fails, or a failed drill is a staff alert. `
      + `Nothing backed up for ${view.stale_hours} hours is one too.`)),
    settingsCard(data, 'backups', {
      icon: 'gear', title: 'Where, when and how long',
      lead: 'Each machine gets a folder of its own in the storage, with a key of its own '
        + `made from the recovery key. A deleted server's backups go ${view.keep_gone_days} `
        + 'days after its last.',
      extra: sub(h('a', { href: '#/keys' }, 'The storage\'s keys are set under Keys.')),
    }),
    nightCard(view.night),
    drillCard(view.drill, view.drill_days)));
}
