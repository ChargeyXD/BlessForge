/* ============================================================
   console/billing — the customer's own subscriptions.

   #/billing     every subscription of theirs: what it costs, until
                 when it is paid, what it is paid with, and what can
                 be done with it (cancel, resume, change the card,
                 order a kept server back); and their invoices.

   And, on the other pages, the notes that belong to billing: a
   payment that was missed with "Pay now" (`paintLate`), and a
   server kept after its subscription ended (`keptNote`).

   Nothing here decides anything. Every date, every "can" and
   every amount is the server's (app/billing.py), shown as it is
   kept; a press asks the server, and the page then shows what
   the server says became of it. A card number is never typed on
   a BlessForge page: "Change" opens Stripe's own page, and coming
   back from it proves nothing; the card shown is read back from
   Stripe. An invoice's PDF is Stripe's, asked for at each press.
   "Change plan" and the note of a change that is waiting are in
   views/console/planchange.js; the first order's refund, the
   withdrawal form and the note of a disputed payment are in
   views/console/moneyback.js.

   Built from views/config/kit.js only: no colour, size or
   margin is set in this file.
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, facts, table, actions, twoLine, button, state,
  price, day, sure, toast, toastError, leaveFor, refusal,
} from '../config/kit.js';
import { changeNote, changePlan } from './planchange.js';
import { disputedNote, refundNote, withdraw } from './moneyback.js';

const name = (s) => s.server_name || s.plan || `Order ${s.order}`;

/* [title, what is said, tone] for one late subscription. */
function words(s) {
  const u = s.unpaid;
  const what = name(s);
  const gone = `on ${day(u.delete_at)} the server and all its files are deleted`;
  if (s.status === 'ending') {
    return [`${what} is being removed`,
      'It was not paid for by the date we gave, so the server and its files are being '
      + 'deleted.', 'bad'];
  }
  if (u.why === 'ended') {
    return u.suspended
      ? [`${what} is suspended`,
        `Its subscription has ended, and ${gone}. Download what you want to keep `
        + 'before then.', 'bad']
      : ['A subscription has ended',
        `The subscription for ${what} has ended and nothing more is charged for it. `
        + `The server is suspended on ${day(u.suspend_at)}, and ${gone}. Download what `
        + 'you want to keep before then.', 'warn'];
  }
  if (u.why === 'disputed') {
    return [`${what} is suspended`,
      'Its payment was disputed with your bank, and the bank has taken it back, so its '
      + `subscription has ended and ${gone}. Download what you want to keep before then.`,
      'bad'];
  }
  if (u.suspended) {
    return [`${what} is suspended`,
      'Its payment is still missing, so it has been stopped and cannot be started. '
      + 'Nothing has been deleted: pay, and it can be started again at once. If it '
      + `stays unpaid, ${gone}.`, 'bad'];
  }
  const dates = `If it is still unpaid on ${day(u.suspend_at)} the server is suspended; `
    + `if it stays unpaid after that, ${gone}.`;
  return u.why === 'action'
    ? ['Your bank wants you to confirm a payment',
      `The payment for ${what} is waiting for you to confirm it. ${dates}`, 'warn']
    : ['A payment did not go through',
      `The payment for ${what} failed. Pay it and nothing changes. ${dates}`, 'warn'];
}

function lateNote(s, after) {
  const [title, said, tone] = words(s);
  let busy = false;
  const pay = async () => {
    if (busy) return;
    busy = true;
    try {
      const answer = await api.post(
        `/api/console/billing/${encodeURIComponent(s.order)}/pay`, {});
      if (leaveFor(answer.url)) return;
      // Paid meanwhile, or no longer payable: the server says which.
      toast(answer.subscription?.unpaid ? 'This can no longer be paid here.'
        : 'It is paid. Thank you.', answer.subscription?.unpaid ? 'warn' : 'ok');
      after?.();
    } catch (e) {
      toastError(e, 'The payment page could not be opened');
    } finally { busy = false; }
  };
  return h(`div.note.${tone}`, { role: 'status' },
    h('b', title), said,
    s.unpaid.can_pay && s.order
      ? h('div.btnrow.cf-note-act',
        button('Pay now', pay, { kind: 'primary', glyph: 'shield' }))
      : null);
}

/* What each box shows now, so a repaint with nothing new leaves the
   button somebody may be about to press alone. */
const showing = new WeakMap();

/* Paint the late-payment notes into `box`: all of this customer's, or
   only the one for `server`. `after` runs when a press changed something. */
export async function paintLate(box, { server = null, after } = {}) {
  let subs;
  try {
    subs = (await api.get('/api/console/billing')).subscriptions || [];
  } catch { return; }
  const late = subs.filter((s) => s.unpaid && (!server || s.server_id === server));
  const key = JSON.stringify(late);
  if (showing.get(box) === key) return;
  showing.set(box, key);
  mount(box, ...late.map((s) => lateNote(s, after)));
}

/* --- a server kept after its subscription ended ----------------- */

/* The note for one of the customer's servers that is KEPT: stopped, with
   its files, until a date, after which it is deleted. Ordering again
   brings it back. */
export function keptNote(server, go) {
  return h('div.note.warn', { role: 'status' },
    h('b', `${server.name} is kept until ${day(server.kept_until)}`),
    'Its subscription has ended, so it is stopped and cannot be started. Its files are '
    + 'all still here: download what you want to keep, or order again to bring the '
    + 'server back as it is. After that date it is deleted.',
    h('div.btnrow.cf-note-act',
      button('Order again', () => go(`#/bring/${encodeURIComponent(server.server_id)}`),
        { kind: 'primary', glyph: 'plus' })));
}

/* --- the Billing page ------------------------------------------------ */

const PER = { month: 'a month', quarter: 'every 3 months', year: 'a year' };
const REASON = {
  subscription_create: 'First payment', subscription_cycle: 'Renewal',
  subscription_update: 'Change of plan',
};
/* Why an invoice's tax is what it is, when Stripe said more than "the rate":
   its own words for it (app/taxes.py). Only the ones a customer can act on
   or should know are named. */
const TAX_NOTE = {
  reverse_charge: 'no tax: reverse charge, you account for it',
  customer_exempt: 'no tax: exempt',
  zero_rated: 'tax at zero',
  not_collecting: 'no tax charged',
  not_subject_to_tax: 'no tax charged',
};
const taxNote = (b) => (b.tax_note || '').split(',').map((r) => TAX_NOTE[r]).filter(Boolean)[0]
  || '';
const INVOICE_STATE = {
  paid: ['paid', 'ok'], open: ['to pay', 'warn'], void: ['cancelled', ''],
  uncollectible: ['not paid', 'bad'], draft: ['draft', ''],
};
const STATUS = {
  active: ['active', 'ok'], past_due: ['payment missing', 'warn'],
  suspended: ['suspended', 'bad'], ending: ['being removed', 'bad'],
  cancelled: ['ended', ''],
};

function cost(s) {
  return s.price ? `${price(s.price.minor, s.price.currency, s.price.decimals)} `
    + `${PER[s.price.term] || ''}, before tax` : '';
}

/* One subscription, and what can be done with it. `press(path, done)`
   sends a press and paints the page again with what the server says. */
function subscriptionCard(s, { press, go, repaint }) {
  const path = `/api/console/billing/${encodeURIComponent(s.order)}`;
  const [word, tone] = STATUS[s.status] || [s.status, ''];
  const badges = [state(word, tone), s.test ? state('test', 'warn') : null];

  const changeCard = s.can_change_card
    ? button('Change', () => press(`${path}/card`, (answer) => leaveFor(answer.url)),
      { glyph: 'edit' })
    : null;
  const payWith = s.pay_method || (s.can_change_card ? 'Not known yet' : null);
  const lines = facts([
    s.plan ? ['Plan', s.plan] : null,
    s.price ? ['Price', cost(s)] : null,
    s.ends_at ? ['Ends on', day(s.ends_at)]
      : s.paid_until && s.status === 'active' ? ['Renews on', day(s.paid_until)]
        : s.ended_at ? ['Ended on', day(s.ended_at)] : null,
    payWith ? ['Paid with', h('div.btnrow', h('span', payWith), changeCard)] : null,
  ]);

  const body = [];
  if (s.disputed) body.push(disputedNote(s));
  if (s.unpaid) body.push(lateNote(s, repaint));
  if (s.kept) {
    body.push(keptNote({ ...s.kept, server_id: s.kept.server_id,
      kept_until: s.kept.until }, go));
  } else if (s.status === 'cancelled') {
    body.push(note('This subscription has ended.'));
  }
  if (s.ends_at && s.can_resume) {
    body.push(note(`This is set to end on ${day(s.ends_at)}. Your server runs until then `
      + 'and nothing more is charged. After that it is stopped and its files are kept '
      + 'for a while before they are deleted. Changed your mind? Resume it, and it goes '
      + 'on as before.', 'warn'));
  }
  if (s.change) body.push(changeNote(s, press));
  if (s.refund) body.push(refundNote(s, press));
  body.push(lines);

  const buttons = [];
  if (s.can_change) {
    buttons.push(button('Change plan', () => changePlan(s, repaint), { glyph: 'edit' }));
  }
  if (s.can_resume) {
    buttons.push(button('Resume', () => press(`${path}/resume`, (answer) => {
      toast('It goes on as before.', 'ok');
      return answer;
    }), { kind: 'primary', glyph: 'play' }));
  }
  if (s.can_cancel) {
    buttons.push(button('Cancel subscription', async () => {
      const sure_ = await sure({
        title: `Cancel ${name(s)}?`,
        message: `It keeps running until ${day(s.paid_until)} and nothing more is `
          + 'charged. Until then you can take this back. After that the server is '
          + 'stopped and kept, with its files, for a while; ordering again brings it '
          + 'back. Then it is deleted.',
        button: 'Cancel subscription',
      });
      if (!sure_) return;
      press(`${path}/cancel`, (answer) => {
        toast(`Set to end on ${day(answer.subscription?.ends_at)}.`, 'ok');
        return answer;
      });
    }, { kind: 'ghost' }));
  }
  if (s.withdraw) {
    buttons.push(button('Withdraw from contract here', () => withdraw(s, repaint), {
      kind: 'ghost', title: 'You can withdraw from this contract within 14 days of making '
        + 'it, without giving a reason',
    }));
  }
  if (s.server_id && !s.kept) {
    buttons.push(button('Open the server',
      () => go(`#/server/${encodeURIComponent(s.server_id)}`), { glyph: 'terminal' }));
  }
  if (buttons.length) body.push(h('div.btnrow', ...buttons));
  return card({ icon: 'server', title: name(s), actions: badges.filter(Boolean) }, ...body);
}

/* An invoice's date: the day is what an invoice is known by. */
const dateOf = (epoch) => (epoch ? new Date(epoch * 1000).toLocaleDateString(undefined, {
  year: 'numeric', month: 'short', day: 'numeric',
}) : '');

function invoiceRows(bills, press) {
  return bills.map((b) => {
    const [word, tone] = INVOICE_STATE[b.status] || [b.status, ''];
    const total = price(b.total_minor, b.currency, b.decimals);
    const under = [
      b.tax_minor ? `${price(b.tax_minor, b.currency, b.decimals)} of it tax` : taxNote(b),
      b.credited_minor ? `${price(b.credited_minor, b.currency, b.decimals)} credited` : '',
    ].filter(Boolean).join(' · ');
    const what = [REASON[b.reason], b.order ? `order ${b.order}` : ''].filter(Boolean)
      .join(' · ');
    return [
      dateOf(b.issued),
      twoLine(b.number || '—', what),
      under ? twoLine(total, under) : total,
      h('span', state(word, tone), b.test ? state('test', 'warn') : null),
      actions(button('PDF', () => press(`/api/console/billing/invoices/${b.id}/pdf`,
        (answer) => leaveFor(answer.url)), { glyph: 'download' })),
    ];
  });
}

/* The Billing page. `ctx`: { go, leaving, cameBack } -- `cameBack` when
   Stripe's card page has just sent the customer here. */
export async function billingView(el, ctx) {
  let gone = false;
  let timer = null;
  let busy = false;
  ctx.leaving(() => { gone = true; clearTimeout(timer); });
  const problem = h('div');
  const subsBox = h('div.cf-stack');
  const billsBox = h('div');

  async function press(path, done) {
    if (busy) return;
    busy = true;
    mount(problem);
    try {
      const answer = await api.post(path, {});
      if (done(answer) === true) return;           // leaving for Stripe
      await paint();
    } catch (e) {
      if (e?.status === 429 || !e?.body?.subscription) toastError(e, 'That did not work');
      else mount(problem, refusal(e));
      await paint().catch(() => {});
    } finally { busy = false; }
  }

  async function paint() {
    const [subs, bills] = await Promise.all([
      api.get('/api/console/billing').then((d) => d.subscriptions || []),
      api.get('/api/console/billing/invoices').then((d) => d.invoices || []),
    ]);
    if (gone) return;
    mount(subsBox, ...(subs.length
      ? subs.map((s) => subscriptionCard(s, { press, go: ctx.go, repaint: paint }))
      : [card({ icon: 'server', title: 'No subscriptions' },
        sub('You have nothing that is being paid for right now.'),
        h('div.btnrow', button('Order a server', () => ctx.go('#/order'),
          { kind: 'primary', glyph: 'plus' })))]));
    mount(billsBox, table(['Date', 'Invoice', '#Amount', 'Status', ''],
      invoiceRows(bills, press), 'No invoices yet.'));
  }

  mount(el, page('Billing',
    'What you pay for, what you pay with, and your invoices. Payments are taken by Stripe; '
    + 'we never see your card.',
    problem, subsBox,
    card({ icon: 'file', title: 'Invoices' }, billsBox,
      sub('Each invoice is also emailed to you by Stripe.'))));
  await paint();
  if (ctx.cameBack) {
    // The new card arrives here when Stripe tells us, usually in seconds.
    toast('Back from Stripe. A new card shows here as soon as Stripe confirms it.', 'ok');
    timer = setTimeout(() => { if (!gone) paint().catch(() => {}); }, 4000);
  }
}
