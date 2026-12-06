/* ============================================================
   config/orders — what was ordered, and what became of it.

   An order is one customer buying room for one server
   (app/orders.py). This page is for looking: who ordered what,
   for how much, in which of Stripe's modes, and whether it was
   paid, lapsed, or had to be refunded. Nothing here changes an
   order; money moves at Stripe, and an order follows what
   Stripe says.

   Above the list is what stands between each mode and an order
   being taken at all, in plain words, so a closed shop is never
   a mystery. The same card is on the Payments page.

   Built from views/config/kit.js only: no file here sets a
   colour, a size or a margin.
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, facts, table, twoLine, button, state, field,
  selectInput, money, day, ago, plural, toastError,
} from './kit.js';

/* An order's state, in the owner's words. */
const STATES = {
  awaiting_payment: ['waiting to be paid', 'info'],
  paid: ['paid', 'ok'],
  set_up: ['paid, server made', 'ok'],
  expired: ['not paid', 'ghost'],
  setup_failed: ['paid, could not be set up', 'bad'],
  refunded: ['refunded in full', 'warn'],
};
const TERMS = { month: 'monthly', quarter: 'every three months', year: 'yearly' };
const MODES = { test: 'Test mode', live: 'Live mode' };

/* What is in the way of an order, per mode. `ready` is what the server
   says: {mode, test: [...], live: [...], notes: {test: [...], live: [...]}};
   a note is worth knowing and stands in nobody's way. */
export function readyCard(ready) {
  const line = (mode) => {
    const missing = ready[mode] || [];
    const notes = (ready.notes || {})[mode] || [];
    const using = ready.mode === mode;
    return [
      h('span.cf-states', h('span', MODES[mode]),
        using ? state('the shop uses this one', 'info') : null),
      missing.length || notes.length
        ? h('div.cf-stack',
          missing.length ? missing.map((m) => note(m, 'warn'))
            : h('span.cf-states', state('orders can be taken', 'ok')),
          ...notes.map((m) => note(m, 'info')))
        : state('orders can be taken', 'ok'),
    ];
  };
  return card({ icon: 'shield', title: 'Can anything be ordered?' },
    sub('Everything an order needs, checked now. While the shop uses test mode only '
      + 'accounts you marked as testers (under Customers) can order; everybody else '
      + 'finds the shop closed.'),
    facts([line('test'), line('live')]));
}

function amount(o) {
  const first = money(o.first_minor, o.currency, o.decimals);
  const under = [];
  if (o.coupon) under.push(`${o.coupon}: ${money(o.discount_minor, o.currency, o.decimals)} off`);
  if (o.paid_minor !== null && o.paid_minor !== undefined) {
    under.push(`charged ${money(o.paid_minor, o.currency, o.decimals)}`
      + (o.tax_minor ? `, ${money(o.tax_minor, o.currency, o.decimals)} of it tax` : ''));
  }
  // Tax follows the billing address typed on Stripe's page, which may not
  // be the country the customer said here.
  if (o.billing_country && o.billing_country !== o.country) {
    under.push(`said ${o.country}, billed in ${o.billing_country}`);
  }
  return twoLine(first, under.join(' · '));
}

function became(o) {
  const [words, tone] = STATES[o.state] || [o.state, ''];
  const refund = o.refund && o.refund.state !== 'done'
    ? `refund ${o.refund.state}${o.refund.tries ? `, tried ${plural(o.refund.tries, 'time')}` : ''}`
      + `${o.refund.note ? `: ${o.refund.note}` : ''}`
    : '';
  return h('div.cf-two',
    h('span.cf-states', state(words, tone),
      o.test ? state('test', 'ghost') : null,
      o.needs_you ? state('needs a look', 'bad') : null),
    o.note || refund ? h('span.cf-under', [o.note, refund].filter(Boolean).join(' · '))
      : null);
}

export async function ordersTab(body) {
  const filter = { state: '' };
  let shown = [];
  let next = null;
  const list = h('div');
  const ready = h('div');

  const load = async (older) => {
    const query = new URLSearchParams();
    if (filter.state) query.set('state', filter.state);
    if (older && next) query.set('before', String(next));
    const answer = await api.get(`/api/config/orders?${query}`);
    shown = older ? shown.concat(answer.orders) : answer.orders;
    next = answer.more ? answer.next : null;
    mount(ready, readyCard(answer.ready));
    const waiting = shown.filter((o) => o.needs_you);
    mount(list,
      waiting.length ? note(`${plural(waiting.length, 'order needs', 'orders need')} a `
        + 'look: marked below, with why.', 'bad') : null,
      table(['Order', 'Customer', '#First payment', 'What became of it', 'When'],
        shown.map((o) => [
          twoLine(o.number, `${o.plan?.name || 'A plan'}, ${TERMS[o.term] || o.term}`),
          o.email || h('span.muted', 'account removed'),
          amount(o),
          became(o),
          h('span.cf-when', { title: day(o.created) }, ago(o.created)),
        ]),
        filter.state ? 'Nothing matches.'
          : 'No orders yet. The first appears here the moment somebody presses "Pay".'),
      next ? sub(button('Show older', () => load(true).catch(toastError),
        { kind: 'ghost' })) : null);
  };
  const reload = () => load(false).catch(toastError);

  const what = selectInput('', [['', 'Everything'],
    ...Object.entries(STATES).filter(([key]) => key !== 'set_up')
      .map(([key, [words]]) => [key, words[0].toUpperCase() + words.slice(1)])]);
  what.addEventListener('change', () => { filter.state = what.value; reload(); });

  mount(body, page('Orders',
    'Every order, newest first: what was agreed when the customer pressed "Pay", and '
    + 'what became of it. An order is paid only when Stripe says so, and an unpaid one '
    + 'gives its room back by itself.',
    ready,
    card({
      icon: 'log', title: 'Orders',
      actions: [button('Refresh', reload, { kind: 'ghost' })],
    },
    h('div.cf-filters', field('Show', what)),
    list)));
  await load(false);
}
