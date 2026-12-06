/* ============================================================
   config/subscriptions — who is paying, and who has stopped.

   A subscription is what a paid order becomes (app/billing.py):
   Stripe charges it again each term, and BlessForge follows what
   Stripe says. When a payment is missed the customer is told
   three dates once, and those dates run by themselves:
   suspended, last warning, deleted. A customer can cancel their
   own (it ends when its paid time is up, and its server is then
   kept, stopped, for a while); that is theirs to do, at the
   console, not here.

   Two things can be done here, and only these two:

     Compare     read one subscription from Stripe now and make
                 the record match. Changes nothing Stripe does
                 not say.
     More time   move a late subscription's dates later. The
                 customer is mailed the new ones. Takes a fresh
                 code: it keeps a server nobody is paying for.

   Money is not moved on this page; that happens at Stripe.

   Built from views/config/kit.js only: no file here sets a
   colour, a size or a margin.
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, table, twoLine, actions, button, state, field,
  selectInput, numberInput, formDialog, change, day, ago, plural, toast, toastError,
} from './kit.js';

/* A subscription's state, in the owner's words. */
const STATES = {
  active: ['paid', 'ok'],
  past_due: ['payment missed', 'warn'],
  suspended: ['suspended', 'bad'],
  ending: ['being taken down', 'bad'],
  ended: ['ended', 'ghost'],
  failed: ['never set up', 'ghost'],
  // Over by its customer's wish (or a refund): its server may be kept a while.
  cancelled: ['cancelled', 'ghost'],
};

/* Why a late one is late. */
const WHY = {
  failed: 'the payment did not go through',
  action: 'the bank wants the customer to confirm the payment',
  ended: 'Stripe has ended the subscription',
};

const capital = (words) => words[0].toUpperCase() + words.slice(1);

/* The order it began with, the plan, and how fresh what is shown is. */
function named(s) {
  return twoLine(s.order || `#${s.id}`, [s.plan,
    s.checked ? `read from Stripe ${ago(s.checked)}` : 'not read from Stripe yet']
    .filter(Boolean).join(' · '));
}

function standing(s) {
  const [words, tone] = STATES[s.status] || [s.status, ''];
  const under = [];
  if (s.unpaid) under.push(WHY[s.unpaid.why] || s.unpaid.why);
  if (s.ends_at) under.push(`set to end ${day(s.ends_at)}`);
  if (s.pay_method && s.status !== 'ended') under.push(`paid with ${s.pay_method}`);
  if (s.note) under.push(s.note);
  return h('div.cf-two',
    h('span.cf-states', state(words, tone),
      s.test ? state('test', 'ghost') : null,
      s.needs_you ? state('needs a look', 'bad') : null),
    under.length ? h('span.cf-under', under.join(' · ')) : null);
}

/* The dates a late one is waiting for; for the rest, until when it is paid. */
function dates(s) {
  if (s.status === 'ended') return twoLine('Ended', s.ended ? day(s.ended) : '');
  if (s.status === 'cancelled') {
    return twoLine(s.ended ? `Ended ${day(s.ended)}` : 'Ended', s.kept
      ? `server kept until ${day(s.kept.until)}` : 'no server kept');
  }
  if (!s.unpaid) {
    return s.status === 'active' && s.paid_until
      ? twoLine('Paid until', day(s.paid_until)) : h('span.muted', '—');
  }
  const u = s.unpaid;
  const lines = [];
  if (!u.suspended) lines.push(`suspended ${day(u.suspend_at)}`);
  lines.push(`deleted ${day(u.delete_at)}`);
  if (s.warned) lines.push(`last warning sent ${ago(s.warned)}`);
  return twoLine(u.suspended ? 'Suspended' : `Late since ${day(u.since)}`,
    lines.join(' · '));
}

const late = (s) => !!s.unpaid && (s.status === 'past_due' || s.status === 'suspended');

function moreTime(s, most, repaint) {
  const days = numberInput(7, { min: 1, max: most });
  formDialog({
    title: `More time for ${s.order || `#${s.id}`}`,
    lead: `${s.email || 'This customer'} is mailed the new dates. Every date this `
      + 'subscription is waiting for moves later by this much; nothing else changes, '
      + 'and paying still ends it at once.',
    fields: [
      field('Days', days, `Between 1 and ${most}.`),
      note(s.unpaid.suspended
        ? `Now: deleted ${day(s.unpaid.delete_at)}. The server stays suspended.`
        : `Now: suspended ${day(s.unpaid.suspend_at)}, deleted ${day(s.unpaid.delete_at)}.`),
    ],
    button: 'Give more time',
    needsCode: true,
    send: (code) => api.post(`/api/config/subscriptions/${s.id}/more-time`,
      { days: Number(days.value), code }),
    done: (answer) => `Moved. Deleted ${day(answer.subscription.unpaid.delete_at)} `
      + 'unless it is paid.',
    repaint,
  });
}

export async function subscriptionsTab(body) {
  const filter = { status: '' };
  let shown = [];
  let next = null;
  let most = 60;
  const list = h('div');

  const load = async (older) => {
    const query = new URLSearchParams();
    if (filter.status) query.set('status', filter.status);
    if (older && next) query.set('before', String(next));
    const answer = await api.get(`/api/config/subscriptions?${query}`);
    shown = older ? shown.concat(answer.subscriptions) : answer.subscriptions;
    next = answer.more ? answer.next : null;
    most = answer.more_time_max || most;
    paint();
  };
  const reload = () => load(false).catch(toastError);

  const compare = async (s) => {
    try {
      const answer = await change(() => api.post(
        `/api/config/subscriptions/${s.id}/compare`, {}));
      const [words] = STATES[answer.subscription.status] || [answer.subscription.status];
      toast(`Read from Stripe: ${words}.`, 'ok');
      shown = shown.map((row) => (row.id === s.id ? answer.subscription : row));
      paint();
    } catch (e) { toastError(e); }
  };

  function paint() {
    const waiting = shown.filter((s) => s.needs_you);
    mount(list,
      waiting.length ? note(`${plural(waiting.length, 'subscription needs',
        'subscriptions need')} a look: marked below, with why.`, 'bad') : null,
      table(['Subscription', 'Customer', 'Where it stands', 'Dates', ''],
        shown.map((s) => [
          named(s),
          s.email || h('span.muted', 'account removed'),
          standing(s),
          dates(s),
          actions(
            late(s) ? button('More time', () => moreTime(s, most, reload),
              { kind: 'ghost' }) : null,
            s.stripe_id && s.status !== 'ended'
              ? button('Compare', () => compare(s), {
                kind: 'ghost',
                title: 'Read this one from Stripe now and make the record match',
              }) : null),
        ]),
        filter.status ? 'Nothing matches.'
          : 'No subscriptions yet. The first appears here when an order is paid.'),
      next ? sub(button('Show older', () => load(true).catch(toastError),
        { kind: 'ghost' })) : null);
  }

  const what = selectInput('', [['', 'Everything'],
    ...Object.entries(STATES).map(([key, [words]]) => [key, capital(words)])]);
  what.addEventListener('change', () => { filter.status = what.value; reload(); });

  mount(body, page('Subscriptions',
    'Every server that is being paid for, newest first. Stripe charges each one again '
    + 'when its term is up. When a payment is missed the customer is told once when '
    + 'the server will be suspended and when it will be deleted, and those dates run '
    + 'by themselves; paying at any moment before deletion brings everything back.',
    card({
      icon: 'log', title: 'Subscriptions',
      actions: [button('Refresh', reload, { kind: 'ghost' })],
    },
    sub('The timings are under Selling. Nothing is suspended or deleted without '
      + 'Stripe having been asked first, and nothing is deleted without its last '
      + 'warning. "Compare" reads one from Stripe now; "More time" moves a late '
      + 'one\'s dates later and mails the customer the new ones.'),
    h('div.cf-filters', field('Show', what)),
    list)));
  await load(false);
}
