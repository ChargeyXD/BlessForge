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

   These things can be done here, and only these:

     Compare     read one subscription from Stripe now and make
                 the record match. Changes nothing Stripe does
                 not say.
     More time   move a late subscription's dates later. The
                 customer is mailed the new ones. Takes a fresh
                 code: it keeps a server nobody is paying for.
     New price   move one subscription to another price of its
                 own plan, from its next renewal (a plan's old
                 price stays with whoever bought it until then).
                 The customer is mailed at once. Takes a code.
     Call off    a change of plan or price that is waiting
                 (app/planchange.py) is undone at Stripe; the
                 customer is told. Takes a code.
     Refund      any part of one paid invoice back to the card
                 it was paid with, as a credit note at Stripe,
                 and if wanted the subscription ended now
                 (app/refunds.py). Never more than is left of the
                 invoice, counting refunds made in Stripe. The
                 dialog shows every refund, withdrawal and
                 dispute of it first. Takes a code.

   A customer changes their own plan, takes back their first
   order and withdraws at the console. Chargebacks and fraud
   warnings have their own page (config/disputes.js).

   Built from views/config/kit.js only: no file here sets a
   colour, a size or a margin.
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, table, twoLine, actions, button, state, field,
  selectInput, numberInput, textInput, check, formDialog, change, day, ago, plural, toast,
  toastError, price, toMinor,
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
  disputed: 'a dispute with the bank was lost',
};

/* Why money went back, and where it stands. */
const BACK = {
  first_order: 'first order taken back', withdrawal: 'withdrawal', owner: 'by you',
  fraud: 'after a fraud warning', outside: 'made in Stripe', setup_failed: 'never set up',
};
const BACK_STATE = {
  done: ['done', 'ok'], due: ['waiting for Stripe', 'warn'], failed: ['failed', 'bad'],
};

const capital = (words) => words[0].toUpperCase() + words.slice(1);
const PER = { month: 'a month', quarter: 'every 3 months', year: 'a year' };

/* A change that is waiting, in a few words. */
function changeSaid(c) {
  const then = `${price(c.then_minor, c.price.currency, c.price.decimals)} `
    + `${PER[c.price.term] || ''}`;
  if (c.state === 'paying') return `moving up to ${c.plan.name}, its charge not paid yet`;
  if (c.kind === 'price') return `new price ${then} from ${day(c.applies_at)}`;
  return `moves to ${c.plan.name} (${then}) on ${day(c.applies_at)}`;
}

/* The order it began with, the plan, and how fresh what is shown is. */
function named(s) {
  return twoLine(s.order || `#${s.id}`, [s.plan,
    s.checked ? `read from Stripe ${ago(s.checked)}` : 'not read from Stripe yet']
    .filter(Boolean).join(' · '));
}

function standing(s) {
  const [words, tone] = STATES[s.status] || [s.status, ''];
  const under = [];
  if (s.disputed) under.push('a payment is disputed with the bank: suspended');
  if (s.unpaid) under.push(WHY[s.unpaid.why] || s.unpaid.why);
  if (s.ends_at) under.push(`set to end ${day(s.ends_at)}`);
  if (s.change) under.push(changeSaid(s.change));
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
const movable = (s) => s.status === 'active' && !s.unpaid && !s.ends_at && !s.change
  && !!s.stripe_id;

async function newPrice(s, repaint) {
  let offer;
  try {
    offer = await api.get(`/api/config/subscriptions/${s.id}/prices`);
  } catch (e) { toastError(e); return; }
  const show = (minor) => `${price(minor, offer.currency, offer.decimals)} `
    + `${PER[offer.term] || ''}`;
  if (!offer.prices.length) {
    toast(`Its plan has no other price on offer in ${offer.currency.toUpperCase()}, `
      + `${PER[offer.term] || ''}. Set one under Plans first.`, 'warn');
    return;
  }
  const pick = selectInput(String(offer.prices[0].id),
    offer.prices.map((p) => [String(p.id), show(p.amount_minor)]));
  formDialog({
    title: `New price for ${s.order || `#${s.id}`}`,
    lead: `It pays ${show(offer.current.amount_minor)} now. It moves to the price chosen `
      + `from its next renewal${s.paid_until ? `, on ${day(s.paid_until)}` : ''}; nothing `
      + `is charged or credited now. ${s.email || 'Its customer'} is mailed at once, and `
      + 'can cancel before then.',
    fields: [field('New price', pick, 'The prices of its own plan on offer now.')],
    button: 'Move to this price',
    needsCode: true,
    send: (code) => api.post(`/api/config/subscriptions/${s.id}/move`,
      { price_id: Number(pick.value), code }),
    done: (answer) => `Set: ${changeSaid(answer.change)}. The customer has been mailed.`,
    repaint,
  });
}

function callOff(s, repaint) {
  formDialog({
    title: `Call off the change of ${s.order || `#${s.id}`}`,
    lead: `Waiting now: ${changeSaid(s.change)}. It is undone at Stripe, and `
      + `${s.email || 'its customer'} is told it was called off.`,
    button: 'Call it off',
    danger: true,
    needsCode: true,
    send: (code) => api.post(`/api/config/subscriptions/${s.id}/call-off`, { code }),
    done: () => 'Called off. The customer has been told.',
    repaint,
  });
}

/* What has gone back already, and why: shown above the refund form. */
function history(m) {
  const show = (minor, currency) => price(minor, currency || m.currency, m.decimals);
  const out = [];
  if (m.withdrawal) {
    const w = m.withdrawal;
    out.push(note(`Withdrawn by ${w.name} (${w.email}) on ${day(w.received_at)}: `
      + `${show(w.refund_minor)} back, ${w.worked}.`, 'warn'));
  }
  for (const d of m.disputes) {
    out.push(note(`${d.kind === 'warning' ? 'Fraud warning' : 'Dispute'} of `
      + `${show(d.amount_minor, d.currency)}, opened ${day(d.opened)}: `
      + `${d.status.replace(/_/g, ' ')}. See Disputes.`, 'bad'));
  }
  out.push(table(['When', 'Why', '#Amount', 'Where it stands'], m.refunds.map((r) => {
    const [words, tone] = BACK_STATE[r.state] || [r.state, ''];
    const pending = r.state === 'done' && r.stripe_status === 'pending';
    return [
      day(r.done || r.created),
      twoLine(BACK[r.reason] || r.reason, [r.ends ? 'ended it' : '',
        r.reason === 'outside' ? '' : r.detail].filter(Boolean).join(' · ')),
      show(r.amount_minor ?? r.asked_minor, r.currency),
      twoLine(state(pending ? 'on its way' : words, pending ? 'warn' : tone), r.note),
    ];
  }), 'Nothing has gone back yet.'));
  return out;
}

async function refund(s, repaint) {
  let m;
  try {
    m = await api.get(`/api/config/subscriptions/${s.id}/money`);
  } catch (e) { toastError(e); return; }
  const show = (minor) => price(minor, m.currency, m.decimals);
  const open = m.invoices.filter((i) => i.left_minor > 0);
  if (!open.length && !m.can_end) {
    toast('Nothing paid is left to refund, and it is not running.', 'warn');
    return;
  }
  const pick = selectInput(open.length ? open[open.length - 1].invoice_id : '',
    open.map((i) => [i.invoice_id, `Paid ${day(i.paid_at)}: ${show(i.paid_minor)}, `
      + `${show(i.left_minor)} left`]));
  const howMuch = textInput('', { placeholder: '0.00', mode: 'decimal', max: 16 });
  const why = textInput('', { max: 200 });
  const end = check('End the subscription now', false,
    'Stripe stops charging it, and its server is stopped and kept with its files for a '
    + 'while, as after a cancellation. Its customer is mailed.');
  formDialog({
    title: `Refund ${s.order || `#${s.id}`}`,
    lead: 'Money goes back to the card it was paid with, as a credit note on the invoice '
      + `at Stripe. ${s.email || 'Its customer'} is mailed how much.`,
    wide: true,
    fields: [
      ...history(m),
      open.length ? field('From the invoice', pick) : note('Nothing paid is left to refund.'),
      open.length ? field('Amount', howMuch, 'Up to what is left of that invoice. Leave it '
        + 'empty to only end the subscription.') : null,
      field('Why', why, 'Kept with the refund, for your own record. The customer does not '
        + 'see it.'),
      m.can_end ? end : null,
    ],
    button: 'Refund',
    danger: true,
    needsCode: true,
    send: (code) => {
      const minor = howMuch.value.trim() ? toMinor(howMuch.value, m.decimals) : 0;
      if (minor === null) throw new Error('That is not an amount.');
      return api.post(`/api/config/subscriptions/${s.id}/refund`, {
        invoice_id: open.length ? pick.value : null, amount_minor: minor,
        end: m.can_end ? end.input.checked : false, reason: why.value.trim(), code,
      });
    },
    done: (answer) => {
      const last = answer.money.refunds[0];
      return last && last.state === 'due'
        ? 'Recorded. Stripe could not be reached just now; it is tried again by itself.'
        : 'Done. The customer has been mailed.';
    },
    repaint,
  });
}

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
            movable(s) ? button('New price', () => newPrice(s, reload),
              { kind: 'ghost', title: 'Move it to another price of its plan, from its '
                + 'next renewal' }) : null,
            s.change ? button('Call off', () => callOff(s, reload), {
              kind: 'ghost', title: 'Undo the change of plan or price that is waiting',
            }) : null,
            s.stripe_id && s.status !== 'failed' ? button('Refund', () => refund(s, reload), {
              kind: 'ghost', title: 'Give back some or all of a payment, and end it if '
                + 'wanted; shows what has gone back already',
            }) : null,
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
      + 'one\'s dates later and mails the customer the new ones; "New price" moves one '
      + 'to another price of its plan from its renewal; "Call off" undoes a change of '
      + 'plan or price that is waiting; "Refund" gives back some or all of a payment.'),
    h('div.cf-filters', field('Show', what)),
    list)));
  await load(false);
}
