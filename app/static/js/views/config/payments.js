/* ============================================================
   config/payments — the connection to Stripe.

   Stripe keeps two worlds, test and live, and each has its own
   key (set under Keys). A saved key is not yet a connection:
   CONNECT asks Stripe whose key it is, and registers the
   address payment notices are sent to, with its signing secret
   put straight into the sealed store. Nobody copies a signing
   secret by hand, and none is ever shown here.

   Looking is free. Asking Stripe again needs the session
   unlocked; connecting needs a fresh code of its own, because
   it stores a secret (app/stripelink.py).

   Below the two connections is the NOTICES LOG: every notice
   Stripe sent, what kind, about which thing, and what became
   of it. Never what it said: that holds names and addresses
   and stays on the server (app/paynotices.py). Then THE BILLING
   RULES: the last daily check of the five (app/billingcheck.py).
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, facts, table, actions, button, state, field,
  selectInput, formDialog, change, ago, day, plural, toast, toastError,
} from './kit.js';
import { readyCard } from './orders.js';

const NAMES = { test: 'Test mode', live: 'Live mode' };
const SHORT = { test: 'Test', live: 'Live' };
/* A notice's state, in the owner's words. */
const BECAME = {
  received: ['waiting', 'info'], applied: ['applied', 'ok'],
  ignored: ['nothing to do', 'ghost'], failed: ['failed', 'bad'],
};

/* What the last connect in this visit could not do, per mode: shown on the
   card until the next attempt, since a toast is gone in a moment. */
const said = {};

function accountFacts(m) {
  const a = m.account;
  if (!a) return state(m.key ? 'not read yet' : 'no key', 'ghost');
  return h('span.cf-states',
    h('b', a.name || 'An account with no name'),
    h('code.cf-hint', a.id),
    a.stale ? state('from an earlier key', 'warn')
      : state(a.charges ? 'can take payments' : 'cannot take payments yet',
        a.charges ? 'ok' : 'warn'));
}

function addressFacts(m) {
  if (!m.address) return state('this install has no console address', 'ghost');
  const e = m.endpoint;
  return h('span.cf-states',
    h('code.cf-hint', m.address),
    e && m.notice_secret ? state(`registered ${ago(e.registered_at)}`, 'ok')
      : m.notice_secret ? state('signing secret typed in by hand', 'info')
        : state('not registered', 'ghost'));
}

/* How Stripe Tax is set up in this mode, as last read (app/taxes.py): on or
   not, where its head office is, and the countries it has registrations
   for. Changed only in Stripe; read again at Connect, at "Ask Stripe
   again", when Stripe says it changed, and once a day. */
function taxFacts(m) {
  const t = m.tax;
  if (!t) return state(m.account ? 'not read yet' : 'read once connected', 'ghost');
  if (t.error === 'forbidden') return state('this key may not read it', 'warn');
  if (t.error) return h('span.cf-states', state('not available', 'warn'),
    t.said ? h('span.cf-under', t.said) : null);
  const regs = t.registrations || [];
  const kinds = { oss_union: 'one-stop shop', oss_non_union: 'one-stop shop, non-EU',
    ioss: 'import one-stop shop', standard: '', simplified: 'simplified' };
  return h('div.cf-two',
    h('span.cf-states',
      t.status === 'active' ? state('set up', 'ok') : state('not finished', 'warn'),
      t.head_office ? h('span', `head office in ${t.head_office}`) : null,
      state(regs.length ? `${plural(regs.length, 'registration')} active`
        : 'no registration', regs.length ? 'info' : 'warn')),
    regs.length ? h('span.cf-under', regs.map((r) => r.country
      + (kinds[r.type] ? ` (${kinds[r.type]})` : '')).join(', ')) : null);
}

function connect(m, repaint) {
  formDialog({
    title: `Connect Stripe: ${NAMES[m.mode].toLowerCase()}`,
    lead: 'Stripe is asked whose key this is, and the address for payment notices is '
      + 'registered there. Its signing secret goes straight into the sealed store: it '
      + 'is never shown. Running this again when all is in order changes nothing.',
    needsCode: true, button: 'Connect', repaint,
    send: (code) => api.post(`/api/config/payments/${m.mode}/connect`, { code }),
    after: (answer) => {
      said[m.mode] = answer.endpoint.ok ? (answer.note || '') : (
        `The account was read, but the notice address could not be registered. `
        + `${answer.endpoint.detail || ''}`);
    },
    done: (answer) => (answer.endpoint.ok
      ? `${NAMES[m.mode]} is connected` : `${NAMES[m.mode]}: the account was read`),
  });
}

async function askAgain(m, repaint) {
  try {
    const answer = await change(() => api.post(`/api/config/payments/${m.mode}/check`, {}));
    said[m.mode] = answer.note || '';
    toast(answer.account ? `Stripe says: ${answer.account.name || answer.account.id}`
      : 'Stripe was asked', 'ok');
    repaint();
  } catch (e) { toastError(e); }
}

function modeCard(m, active, repaint) {
  return card({
    icon: 'key', title: NAMES[m.mode],
    actions: [
      active === m.mode ? state('the one in use', 'ok') : null,
      m.key ? button('Ask Stripe again', () => askAgain(m, repaint), { kind: 'ghost' }) : null,
      m.key ? button('Connect', () => connect(m, repaint), { kind: 'primary' }) : null,
    ].filter(Boolean),
  },
  facts([
    ['Secret key', m.key ? state('in place', 'ok')
      : h('span.cf-states', state('not set', 'ghost'),
        h('a', { href: '#/keys' }, 'Set it under Keys'))],
    ['Account', accountFacts(m)],
    ['Payment notices', addressFacts(m)],
    ['Stripe Tax', taxFacts(m)],
  ]),
  said[m.mode] ? note(said[m.mode], 'warn') : null);
}

/* --- the notices log ---------------------------------------------- */

function became(n) {
  const again = n.state === 'received' && n.attempts > 0;
  const [word, tone] = BECAME[n.state] || [n.state, ''];
  const under = again && n.next_try_at
    ? `${n.note || 'not applied'}; next try ${n.next_try_at * 1000 > Date.now()
      ? `at ${day(n.next_try_at)}` : 'now'}`
    : n.note;
  return h('div.cf-two',
    h('span', again ? state(`trying again, ${plural(n.attempts, 'try', 'tries')} so far`, 'warn')
      : state(word, tone)),
    under ? h('span.cf-under', under) : null);
}

function heard(mode, counts, connected, missed) {
  const asked = counts.asked;
  const turned = counts.refused || {};
  return h('span.cf-states',
    counts.failed ? state(`${counts.failed} failed`, 'bad') : null,
    turned.count ? state(`${plural(turned.count, 'call')} refused`, 'warn') : null,
    counts.waiting ? state(`${counts.waiting} waiting`, counts.retrying ? 'warn' : 'info') : null,
    !counts.failed && !counts.waiting ? state('nothing waiting', 'ok') : null,
    h('span.cf-under', counts.last_received
      ? `Last notice ${ago(counts.last_received)}.` : 'No notice yet.',
    asked ? (asked.error ? ` Stripe could not be asked ${ago(asked.at)}.`
      : ` Stripe was last asked ${ago(asked.at)}.`) : '',
    turned.count ? ` A call to the address without Stripe's signature was last refused `
      + `${ago(turned.last)}; nothing it said was taken.` : ''),
    connected ? button('Ask for missed notices', () => missed(mode), { kind: 'ghost' }) : null);
}

function noticesCard(data) {
  const connected = Object.fromEntries(
    data.modes.map((m) => [m.mode, m.key && m.notice_secret]));
  const filter = { mode: '', state: '' };
  const summary = h('div');
  const list = h('div');
  let shown = [];
  let next = null;

  const load = async (older) => {
    const params = new URLSearchParams();
    if (filter.mode) params.set('mode', filter.mode);
    if (filter.state) params.set('state', filter.state);
    if (older && next) params.set('before', String(next));
    const answer = await api.get(`/api/config/payments/notices?${params}`);
    shown = older ? shown.concat(answer.notices) : answer.notices;
    next = answer.more ? answer.next : null;
    mount(summary, facts(Object.keys(NAMES).map((mode) => [
      NAMES[mode], heard(mode, answer.status.modes[mode], connected[mode], missed)])));
    mount(list,
      table(['When', 'Notice', 'What became of it', ''],
        shown.map((n) => [
          h('div.cf-two',
            h('span.cf-when', { title: day(n.received_at) }, ago(n.received_at)),
            h('span.cf-under', SHORT[n.mode] || n.mode)),
          about(n),
          became(n),
          actions(n.can_run_again ? button('Run again', () => runAgain(n)) : null),
        ]),
        filter.mode || filter.state ? 'Nothing matches.'
          : 'No notices yet. They appear here as soon as Stripe has something to report.'),
      next ? h('p.cf-sub', button('Show older', () => load(true).catch(toastError),
        { kind: 'ghost' })) : null);
  };
  const reload = () => load(false).catch(toastError);

  async function missed(mode) {
    try {
      const answer = await change(() => api.post(`/api/config/payments/${mode}/missed`, {}));
      toast(answer.new ? `Stripe had ${plural(answer.new, 'notice')} we did not`
        : 'Nothing was missed', 'ok');
      reload();
    } catch (e) { toastError(e); }
  }

  async function runAgain(n) {
    try {
      await change(() => api.post(`/api/config/payments/notices/${n.id}/again`, {}));
      toast('Back in the queue', 'ok');
      reload();
    } catch (e) { toastError(e); }
  }

  const which = selectInput('', [['', 'Both modes'], ['test', 'Test'], ['live', 'Live']]);
  const what = selectInput('', [['', 'Everything'], ['failed', 'Failed'],
    ['received', 'Waiting'], ['applied', 'Applied'], ['ignored', 'Nothing to do']]);
  which.addEventListener('change', () => { filter.mode = which.value; reload(); });
  what.addEventListener('change', () => { filter.state = what.value; reload(); });

  const built = card({
    icon: 'log', title: 'Payment notices',
    actions: [button('Refresh', reload, { kind: 'ghost' })],
  },
  sub('Each notice is checked, stored and then applied. One that cannot be applied is '
    + 'tried again for about two days, then left here as failed. What a notice said is '
    + `not shown, and is cleared ${data.notices.keep_days} days after it was dealt with.`),
  summary,
  h('div.cf-filters', field('Mode', which), field('State', what)),
  list);
  return load(false).then(() => built);
}

/* --- the daily check of the billing rules ------------------------ */

const LOOKED = { read: 'ok', 'not connected': 'ghost' };

function rulesCard(first) {
  const body = h('div');
  const paint = (c) => mount(body,
    facts([
      ['Last checked', c.at ? h('span', { title: day(c.at) }, ago(c.at))
        : state('not yet', 'ghost')],
      ...Object.entries(c.rules).map(([n, words]) => [`${n}. ${words}`,
        !c.at ? state('not checked yet', 'ghost')
          : c.counts[n] ? state(`${plural(c.counts[n], 'thing')} to look at`, 'bad')
            : state('holds', 'ok')]),
      ['Read at Stripe', h('span.cf-states', ...Object.entries(c.stripe).map(([mode, said]) =>
        state(`${SHORT[mode] || mode}: ${said}`, LOOKED[said] || 'warn')))],
    ]),
    c.findings.length ? table(['Since', 'Rule', 'What does not add up'],
      c.findings.map((f) => [
        h('span.cf-when', { title: day(f.since) }, ago(f.since)), String(f.rule), f.text]))
      : null);
  paint(first);

  async function now() {
    try {
      const answer = await change(() => api.post('/api/config/payments/rules', {}));
      paint(answer.check);
      toast(answer.check.ok ? 'All five rules hold' : 'Some things do not add up',
        answer.check.ok ? 'ok' : 'warn');
    } catch (e) { toastError(e); }
  }

  return card({
    icon: 'log', title: 'The billing rules',
    actions: [button('Check now', now, { kind: 'ghost' })],
  },
  sub('Once a day the books, and Stripe in each connected mode, are checked against the '
    + 'five rules billing keeps. Nothing is changed: what does not add up is listed here, '
    + 'and said once in the log the day it is found.'),
  body);
}

/* The kind of notice; under it the thing it is about and Stripe's id for the
   notice itself, which is what to search for at Stripe. */
const about = (n) => h('div.cf-two', h('span', h('code.cf-hint', n.kind)),
  h('span.cf-under.cf-mono', [n.about, n.event].filter(Boolean).join(' \u00b7 ')));

export async function paymentsTab(body, repaint) {
  const data = await api.get('/api/config/payments');
  mount(body, page('Payments',
    'The connection to Stripe, once for test and once for live. Customers pay on '
    + 'Stripe\'s own pages; what reaches this program is a signed notice of what '
    + 'happened, sent to the address shown here.',
    ...data.modes.map((m) => modeCard(m, data.active, repaint)),
    data.orders ? readyCard(data.orders) : null,
    await noticesCard(data),
    data.check ? rulesCard(data.check) : null,
    card({ icon: 'key', title: 'How the two are kept apart' },
      sub('Nothing made in test exists in live. Each mode has its own key, its own '
        + 'address for notices and its own signing secret, and a notice marked for one '
        + 'mode is refused at the other\'s address.'),
      facts([
        ['Stripe API version', h('code.cf-hint', data.version)],
        ['Kinds of notice asked for', String(data.kinds)],
        ['Which mode is in use', h('a', { href: '#/selling' }, 'Chosen under Selling')],
      ]))));
}
