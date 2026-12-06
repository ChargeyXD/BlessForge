/* ============================================================
   config/disputes — when a customer's bank takes a payment back.

   Three things land here, newest first (app/refunds.py):

     a chargeback   the bank has taken the money back while it
                    decides. The server was suspended at once
                    (its room kept), Stripe stopped charging it,
                    and the account may not order. Won: all of it
                    is back as it was. Lost: the subscription has
                    ended and the deletion clock runs.
     an inquiry     the bank asks before taking anything. Nothing
                    was stopped; you were told.
     a fraud        the card network says the card may have been
       warning      stolen. Nothing was stopped. "Refund and end"
                    gives the payment back before it becomes a
                    chargeback, ends the subscription and stops
                    the account ordering. Takes a code.

   A chargeback is answered in Stripe's dashboard, by its date:
   BlessForge does not send evidence by itself. "Facts" shows
   what banks usually ask for: the order as it was agreed (every
   box ticked, when, and from where), the account's sign-ins,
   and what was done with the server.

   Built from views/config/kit.js only: no file here sets a
   colour, a size or a margin.
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, facts, table, twoLine, actions, button, state,
  formDialog, modal, day, ago, toastError, price,
} from './kit.js';

const KIND = { dispute: 'Chargeback', warning: 'Fraud warning' };
const STATUS = {
  needs_response: ['needs your answer', 'bad'],
  under_review: ['with the bank', 'warn'],
  won: ['won', 'ok'],
  lost: ['lost', 'ghost'],
  warning_needs_response: ['inquiry: needs your answer', 'warn'],
  warning_under_review: ['inquiry: with the bank', 'warn'],
  warning_closed: ['inquiry closed', 'ghost'],
  prevented: ['prevented', 'ok'],
  actionable: ['open', 'warn'],
  not_actionable: ['for your information', 'ghost'],
};
const HELD = {
  suspended: 'server suspended, Stripe not charging it',
  alerted: 'nothing stopped; you were told',
  restored: 'back as it was',
  ended: 'subscription ended; server deleted on its date',
  refunded: 'refunded and ended',
};
const REASON = {
  fraudulent: 'the card holder says they did not make it',
  made_with_stolen_card: 'made with a stolen card',
  made_with_lost_card: 'made with a lost card',
  unrecognized: 'the card holder does not recognise it',
  subscription_canceled: 'the card holder says they had cancelled',
  product_not_received: 'the card holder says nothing was received',
  product_unacceptable: 'the card holder says it was not as described',
  duplicate: 'the card holder says it was charged twice',
  credit_not_processed: 'the card holder says a refund was promised',
  general: 'no reason given',
};

const when = (epoch) => (epoch ? new Date(epoch * 1000).toLocaleString(undefined, {
  year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
}) : '—');
const words = (key, map) => map[key] || String(key || '').replace(/_/g, ' ');
const money = (d) => price(d.amount_minor, d.currency, d.decimals);

/* Dealt with here: nothing more for the owner to do about it. */
const settled = (d) => !!d.closed || ['refunded', 'restored', 'ended'].includes(d.held);

function standing(d) {
  const [said, tone] = d.held === 'refunded' && !d.closed ? ['dealt with', 'ok']
    : STATUS[d.status] || [words(d.status, {}), ''];
  return h('div.cf-two',
    h('span.cf-states', state(said, tone), d.test ? state('test', 'ghost') : null),
    h('span.cf-under', [HELD[d.held], d.closed ? `closed ${ago(d.closed)}` : '']
      .filter(Boolean).join(' · ')));
}

/* Everything a bank may want to see, for one of them. */
async function showFacts(d, repaint) {
  let f;
  try {
    f = await api.get(`/api/config/disputes/${d.id}`);
  } catch (e) { toastError(e); return; }
  const o = f.order;
  const body = h('div.adm-form',
    f.kind === 'dispute' && f.due_by && !f.closed
      ? note(`Answer it in Stripe's dashboard by ${when(f.due_by)}. Stripe's reference for `
        + `it is ${f.stripe_id}.`, 'bad')
      : sub(`Stripe's reference for it: ${f.stripe_id}.`),
    facts([
      ['What', `${KIND[f.kind] || f.kind} of ${money(f)}: ${words(f.reason, REASON)}`],
      o ? ['The order', `${o.number}, ${o.plan}`] : null,
      o ? ['Ordered', `${when(o.created)}${o.ip ? `, from ${o.ip}` : ''}`
        + `${o.country ? ` (${o.country})` : ''}`] : null,
      o ? ['Paid', `${when(o.paid)}: ${price(o.paid_minor, o.currency, f.decimals)}`
        + `${f.paid_with ? `, with ${f.paid_with}` : ''}`] : null,
      ['The account', `${f.email || 'removed'}${f.account_made
        ? `, made ${when(f.account_made)}` : ''}`],
      f.subscription ? ['Now', `subscription ${f.subscription.status}`] : null,
    ]),
    h('h4', 'What was agreed to'),
    table(['Document', 'Version', 'When', 'From'], f.consents.map((c) => [
      c.document, c.version, when(c.at), c.ip || '—']), 'Nothing recorded.'),
    h('h4', 'Sign-ins'),
    table(['Signed in', 'Last seen', 'From', 'Where', 'Browser'], f.signins.map((x) => [
      when(x.at), when(x.last), x.ip || '—', x.door || '', x.agent || '']),
    'None recorded.'),
    h('h4', 'What was done with the server'),
    table(['When', 'Who', 'What'], f.activity.map((a) => [
      when(a.at), a.actor, twoLine(a.action, a.detail)]), 'Nothing recorded.'));
  const { close: shut } = modal({
    title: `${KIND[f.kind] || f.kind}${o ? `: order ${o.number}` : ''}`,
    wide: true,
    body,
    footer: h('div.btnrow',
      f.can_refund ? button('Refund and end', () => { shut(); refundAndEnd(f, repaint); },
        { kind: 'danger', small: false }) : null,
      button('Close', () => shut(), { kind: 'primary', small: false })),
  });
}

function refundAndEnd(d, repaint) {
  formDialog({
    title: `Refund and end${d.order ? ` order ${d.order.number || d.order}` : ''}`,
    lead: `${money(d)} goes back to the card, the subscription ends now (its server is `
      + 'stopped and kept for a while), and the account may not order again until you '
      + 'let it under Customers. Giving it back now stops it becoming a chargeback.',
    button: 'Refund and end',
    danger: true,
    needsCode: true,
    send: (code) => api.post(`/api/config/disputes/${d.id}/refund-and-end`, { code }),
    done: () => 'Refunded and ended. The account may not order.',
    repaint,
  });
}

export async function disputesTab(body) {
  let shown = [];
  let next = null;
  const list = h('div');

  const load = async (older) => {
    const query = new URLSearchParams();
    if (older && next) query.set('before', String(next));
    const answer = await api.get(`/api/config/disputes?${query}`);
    shown = older ? shown.concat(answer.disputes) : answer.disputes;
    next = answer.more ? answer.next : null;
    paint();
  };
  const reload = () => load(false).catch(toastError);

  function paint() {
    const open = shown.filter((d) => !settled(d) && ['needs_response',
      'warning_needs_response', 'actionable'].includes(d.status));
    mount(list,
      open.length ? note(`${open.length === 1 ? 'One needs' : `${open.length} need`} your `
        + 'answer: see below.', 'bad') : null,
      table(['Opened', 'Order', 'What', '#Amount', 'Where it stands', 'Answer by', ''],
        shown.map((d) => [
          day(d.opened),
          twoLine(d.order || '—', d.email || ''),
          twoLine(KIND[d.kind] || d.kind, words(d.reason, REASON)),
          money(d),
          standing(d),
          d.kind === 'dispute' && d.due_by && !d.closed ? when(d.due_by) : '—',
          actions(
            button('Facts', () => showFacts(d, reload), { kind: 'ghost' }),
            d.kind === 'warning' && d.held !== 'refunded'
              ? button('Refund and end', () => refundAndEnd(d, reload), { kind: 'ghost' })
              : null),
        ]),
        'Nothing yet. A chargeback, an inquiry or a fraud warning shows here the moment '
        + 'Stripe tells us.'),
      next ? sub(button('Show older', () => load(true).catch(toastError),
        { kind: 'ghost' })) : null);
  }

  mount(body, page('Disputes',
    'When a customer\'s bank takes a payment back, asks about one, or warns that a card '
    + 'may have been stolen. A chargeback suspends the server at once and stops Stripe '
    + 'charging it; won, everything is back as it was.',
    card({
      icon: 'shield', title: 'Disputes and warnings',
      actions: [button('Refresh', reload, { kind: 'ghost' })],
    },
    sub('Answer a chargeback in Stripe\'s dashboard (Payments, then Disputes) before its '
      + 'date; BlessForge does not answer for you. "Facts" shows what banks usually ask '
      + 'for. After a fraud warning, "Refund and end" gives the money back before it '
      + 'becomes a chargeback, which costs a fee.'),
    list)));
  await load(false);
}
