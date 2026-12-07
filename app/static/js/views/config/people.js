/* ============================================================
   config/people — the keys, the staff, and the record of what
   was done.

   KEYS are the secrets the business runs on (app/vault.py).
   One goes in and never comes back out: the page shows that a
   key is in place, when, by whom, and its last four characters.

   STAFF are the people who work at the dashboard and the
   support desk (app/staff.py). A new one gets a password the
   program makes up, shown here once.

   Every change to either needs a fresh code of its own,
   whether or not the session is unlocked.

   The LOG is everything done at the business addresses and at
   the customers'. The panel's own log stays at the panel.
   ============================================================ */

import {
  h, api, field, page, card, sub, note, facts, table, actions, twoLine, button, state,
  textInput, selectInput, check, formDialog, shownOnce, day, ago, plural, mount,
} from './kit.js';

/* --- keys ---------------------------------------------------------- */

const KEY_GROUPS = {
  payments: 'Payments', mail: 'Mail', accounts: 'Customer accounts',
  content: 'Mods and modpacks', network: 'Names for servers', backups: 'Backup storage',
  alerts: 'Staff alerts',
};

function setKey(key, repaint) {
  const value = h('input.inp.cf-mono', {
    type: 'password', autocomplete: 'new-password', maxlength: 4096,
  });
  formDialog({
    title: key.set ? `Replace: ${key.label}` : key.label,
    lead: `${key.help ? `${key.help} ` : ''}Once saved it cannot be read back here or `
      + 'anywhere: to change it, set it again.',
    fields: [field('The key', value)], needsCode: true,
    button: key.set ? 'Replace it' : 'Save it', repaint,
    send: (code) => api.put(`/api/config/keys/${key.name}`, { value: value.value, code }),
    done: () => `${key.label} is in place`,
  });
}

function clearKey(key, repaint) {
  formDialog({
    title: `Remove: ${key.label}`,
    lead: 'Whatever uses it stops being able to, at once.',
    needsCode: true, danger: true, button: 'Remove it', repaint,
    send: (code) => api.del(`/api/config/keys/${key.name}`, { body: { code } }),
    done: () => `${key.label} was removed`,
  });
}

function keyState(key) {
  if (!key.set) return state('not set', 'ghost');
  if (!key.readable) return state('cannot be opened: set it again', 'bad');
  return h('span.cf-states', state('in place', 'ok'),
    key.hint ? h('code.cf-hint', `ends in ${key.hint}`) : null);
}

export async function keysTab(body, repaint) {
  const data = await api.get('/api/config/keys');
  const groups = [...new Set(data.keys.map((k) => k.group))];
  mount(body, page('Keys',
    'The secrets the business runs on. Each is sealed when it is saved and is never '
    + 'shown again, here or anywhere; setting or removing one needs a fresh code.',
    ...groups.map((group) => card({ icon: 'key', title: KEY_GROUPS[group] || group },
      table(['Key', 'State', 'Set', ''],
        data.keys.filter((k) => k.group === group).map((k) => [
          twoLine(k.label, k.used ? k.help
            : 'Nothing uses this yet. It can be set ahead of time.'),
          h('span.cf-states', keyState(k), k.used ? null : state('not used yet', 'info')),
          k.set ? `${ago(k.set_at)}${k.set_by ? ` by ${k.set_by}` : ''}` : '',
          actions(
            button(k.set ? 'Replace' : 'Set', () => setKey(k, repaint)),
            k.set ? button('Remove', () => clearKey(k, repaint),
              { kind: 'ghost', glyph: 'trash' }) : null),
        ]))))));
}

/* --- staff --------------------------------------------------------- */

function memberState(m) {
  if (m.disabled) return state('switched off', 'bad');
  if (m.lapsed) return state('first password lapsed', 'bad');
  if (m.locked) return state('locked after wrong passwords', 'warn');
  if (m.waiting) return state('has not signed in yet', 'info');
  if (!m.two_factor) return state('has to set up two-factor', 'warn');
  return state('working', 'ok');
}

function handOver(title, password, hours, addresses, after) {
  shownOnce({
    title,
    lead: `This password is shown this once. Pass it on by hand. It has to be replaced `
      + `at the first sign-in, and stops working after ${hours} hours if it is not. `
      + `They sign in at ${addresses.support || 'the support address'} or `
      + `${addresses.dash || 'the dashboard address'}, and set up two-factor before `
      + 'anything else.',
    value: password, after,
  });
}

function addMember(data, repaint) {
  const username = textInput('', { max: 32, mono: true, placeholder: 'sam' });
  const display = textInput('', { max: 60, placeholder: 'Sam, support' });
  const role = selectInput('support', Object.keys(data.roles).map((r) => [r, r]));
  const what = sub();
  const say = () => { what.textContent = data.roles[role.value] || ''; };
  role.addEventListener('change', say);
  say();
  formDialog({
    title: 'Add a member of staff',
    lead: 'Staff work at the dashboard and the support desk. They cannot open the '
      + 'panel or this address.',
    fields: [
      field('Username', username, 'What they sign in with.'),
      field('Name', display, 'What is shown beside what they do.'),
      field('Role', role), what,
    ],
    needsCode: true, button: 'Add them',
    send: (code) => api.post('/api/config/staff', {
      username: username.value.trim(), display: display.value.trim(),
      role: role.value, code }),
    after: (a) => handOver(`${a.member.username}'s first password`, a.password,
      a.password_hours, data.addresses, repaint),
  });
}

function changeMember(m, data, repaint) {
  const display = textInput(m.display, { max: 60 });
  const role = selectInput(m.role, Object.keys(data.roles).map((r) => [r, r]));
  formDialog({
    title: `Change ${m.username}`,
    lead: 'A change of role signs them out: what a session may do was decided for '
      + 'the role it was opened under.',
    fields: [field('Name', display), field('Role', role)],
    needsCode: true, repaint,
    send: (code) => api.put(`/api/config/staff/${m.username}`, {
      ...(display.value.trim() !== m.display ? { display: display.value.trim() } : {}),
      ...(role.value !== m.role ? { role: role.value } : {}),
      code }),
    done: () => `${m.username} was changed`,
  });
}

/* One of the things done to a member of staff with a code and nothing
   else to fill in. */
function coded(title, lead, label, send, done, repaint, { danger, after } = {}) {
  formDialog({ title, lead, needsCode: true, button: label, danger, send, done, after,
    repaint: after ? null : repaint });
}

function memberCard(m, data, repaint) {
  const at = `/api/config/staff/${m.username}`;
  const manage = !m.managed ? [] : [
    button('Change', () => changeMember(m, data, repaint)),
    button('New password', () => coded(
      `A new password for ${m.username}`,
      'For somebody who has lost theirs. The old one stops working and they are '
      + 'signed out everywhere.', 'Make one',
      (code) => api.post(`${at}/password`, { code }), null, repaint,
      { after: (a) => handOver(`${m.username}'s new password`, a.password,
        a.password_hours, data.addresses, repaint) })),
    m.two_factor ? button('Reset two-factor', () => coded(
      `Reset two-factor for ${m.username}`,
      'For a lost phone with no recovery codes left. They are signed out, and set it '
      + 'up again the next time they sign in.', 'Reset it',
      (code) => api.del(`${at}/2fa`, { body: { code } }),
      () => `${m.username} sets two-factor up again at the next sign-in`, repaint)) : null,
    m.locked ? button('Clear the lock', () => coded(
      `Clear the lock on ${m.username}`, 'It was locked by wrong passwords.', 'Clear it',
      (code) => api.put(at, { unlock: true, code }),
      () => `${m.username} can sign in again`, repaint)) : null,
    m.sessions ? button('Sign out everywhere', () => coded(
      `Sign ${m.username} out`, `${plural(m.sessions, 'session')} will end.`, 'Sign out',
      (code) => api.del(`${at}/sessions`, { body: { code } }),
      (a) => `${plural(a.sessions_ended, 'session')} ended`, repaint), { kind: 'ghost' }) : null,
    button(m.disabled ? 'Switch on' : 'Switch off', () => coded(
      `Switch ${m.username} ${m.disabled ? 'on' : 'off'}`,
      m.disabled ? 'They can sign in again.'
        : 'They are signed out and cannot sign in until switched on again.',
      m.disabled ? 'Switch on' : 'Switch off',
      (code) => api.put(at, { disabled: !m.disabled, code }),
      () => `${m.username} is switched ${m.disabled ? 'on' : 'off'}`, repaint,
      { danger: !m.disabled }), { kind: 'ghost' }),
    button('Remove', () => coded(
      `Remove ${m.username}`, 'The account is taken away, sessions and all.', 'Remove',
      (code) => api.del(at, { body: { code } }),
      () => `${m.username} was removed`, repaint, { danger: true }),
    { kind: 'ghost', glyph: 'trash' }),
  ];
  return card({
    icon: m.owner ? 'crown' : 'user', title: m.display,
    count: m.owner ? 'owner' : m.role,
    actions: memberState(m),
  },
  facts([
    ['Signs in as', m.username],
    ['Can open', m.opens.length ? m.opens.join(', ') : 'nothing'],
    ['Two-factor', m.two_factor ? 'on' : 'not set up'],
    m.waiting && m.password_until ? ['First password works until', day(m.password_until)] : null,
    ['Last signed in', m.last_login ? ago(m.last_login) : 'never'],
    ['Signed in on', plural(m.sessions, 'device')],
  ]),
  m.managed ? h('div.btnrow.cf-wrap', ...manage.filter(Boolean))
    : sub('An owner. Who owns the install is changed at the panel, with the owner\'s '
      + 'password.'));
}

export async function staffTab(body, repaint) {
  const data = await api.get('/api/config/staff');
  const staff = data.staff.filter((m) => m.managed);
  mount(body, page('Staff',
    'Everybody who can open a business address. Billing and support staff are made '
    + 'here and nowhere else; the panel neither lists them nor can change them. Every '
    + 'change needs a fresh code.',
    h('div.btnrow', button('Add a member of staff', () => addMember(data, repaint),
      { kind: 'primary', glyph: 'plus' })),
    staff.length ? null : note('No staff yet. Until there are, the dashboard and the '
      + 'support desk are yours alone.'),
    ...data.staff.map((m) => memberCard(m, data, repaint))));
}

/* --- the log -------------------------------------------------------- */

const DOOR_WORDS = {
  config: 'config', dash: 'dashboard', support: 'support', console: 'console',
  home: 'storefront',
};

function entryDetail(e) {
  const changed = e.before || e.after;
  return h('div.cf-two',
    h('span', e.detail || ''),
    changed ? h('details.cf-more', h('summary', 'Before and after'),
      h('pre.cf-json', JSON.stringify({ before: e.before ?? null, after: e.after ?? null },
        null, 2))) : null);
}

export async function logTab(body) {
  const filter = { door: '', action: '', q: '', bare: false };
  const list = h('div');
  const load = async () => {
    const params = new URLSearchParams({ limit: '300' });
    for (const key of ['door', 'action', 'q']) if (filter[key]) params.set(key, filter[key]);
    if (filter.bare) params.set('bare', '1');
    const data = await api.get(`/api/config/log?${params}`);
    mount(list, table(['When', 'Who', 'Where', 'What', 'Said', ''],
      data.items.map((e) => [
        h('span.cf-when', { title: day(e.at) }, ago(e.at)), e.actor, DOOR_WORDS[e.door] || e.door,
        h('code.cf-hint', e.action), entryDetail(e),
        actions(e.ok ? null : state('refused', 'bad')),
      ]), 'Nothing matches.'));
    return data;
  };
  const first = await load();
  const again = () => load().catch(() => {});
  const where = selectInput('', [['', 'Every address'],
    ...first.doors.map((d) => [d, DOOR_WORDS[d] || d])]);
  const what = selectInput('', [['', 'Everything'], ...first.actions.map((a) => [a, a])]);
  const find = textInput('', { placeholder: 'Search', max: 80 });
  const bare = check('Also show the bare request beside each change', false);
  where.addEventListener('change', () => { filter.door = where.value; again(); });
  what.addEventListener('change', () => { filter.action = what.value; again(); });
  bare.input.addEventListener('change', () => { filter.bare = bare.input.checked; again(); });
  let wait = null;
  find.addEventListener('input', () => {
    clearTimeout(wait);
    wait = setTimeout(() => { filter.q = find.value.trim(); again(); }, 280);
  });
  mount(body, page('The log',
    'What was done at the business addresses and at the customers\', newest first: '
    + 'who changed a price, who was given room, who signed in. The panel\'s own log '
    + 'stays at the panel.',
    card({ icon: 'log', title: 'Entries' },
      h('div.cf-filters', field('Address', where), field('Kind', what),
        field('Search', find)),
      bare, list)));
}
