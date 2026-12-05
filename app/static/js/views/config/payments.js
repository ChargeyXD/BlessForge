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
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, facts, button, state, formDialog, change, ago,
  toast, toastError,
} from './kit.js';

const NAMES = { test: 'Test mode', live: 'Live mode' };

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
  ]),
  said[m.mode] ? note(said[m.mode], 'warn') : null);
}

export async function paymentsTab(body, repaint) {
  const data = await api.get('/api/config/payments');
  mount(body, page('Payments',
    'The connection to Stripe, once for test and once for live. Customers pay on '
    + 'Stripe\'s own pages; what reaches this program is a signed notice of what '
    + 'happened, sent to the address shown here.',
    ...data.modes.map((m) => modeCard(m, data.active, repaint)),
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
