/* ============================================================
   console/planchange — "Change plan" on the Billing page.

   A bigger plan is had at once, once it is paid for: the quote
   says what is charged now (Stripe works it out for the time
   left) and the server gets its new memory at its next start.
   A charge the bank wants the customer for, or that is turned
   down, can be paid on Stripe's page for half an hour; then it
   is called off by itself and nothing changes.

   A smaller plan is had from the next renewal: nothing is
   charged, the server's files must fit its disk, and at the
   renewal a running server is restarted once to move to its
   new size. "Keep my plan" takes it back until then.

   Nothing here decides anything: what can be moved to, every
   amount and every date is the server's (app/planchange.py),
   and "yes" sends back the figure that was shown, so a figure
   that has changed meanwhile is refused, not charged.

   Built from views/config/kit.js only: no colour, size or
   margin is set in this file.
   ============================================================ */

import {
  h, api, mount, sub, note, facts, button, choice, price, day, modal, refusal, toast,
  toastError, leaveFor,
} from '../config/kit.js';

const PER = { month: 'a month', quarter: 'every 3 months', year: 'a year' };
const gb = (mb) => `${(Number(mb || 0) / 1024).toFixed(1).replace(/\.0$/, '')} GB`;
const cores = (pct) => {
  const n = Number(pct || 0) / 100;
  return `${String(n).replace(/\.0+$/, '')} CPU ${n === 1 ? 'core' : 'cores'}`;
};
const sizes = (p) => [`${gb(p.ram_mb)} memory`, cores(p.cpu_pct),
  `${p.storage_gb} GB disk`, `${p.backup_slots} backups kept`].join(' · ');
const at = (epoch) => (epoch ? new Date(epoch * 1000).toLocaleTimeString(undefined, {
  hour: '2-digit', minute: '2-digit',
}) : '');
const pathOf = (s) => `/api/console/billing/${encodeURIComponent(s.order)}`;

/* What a change costs, in the change's own currency. */
const money = (c, minor) => price(minor, c.price.currency, c.price.decimals);
const renews = (c) => `${money(c, c.then_minor)} ${PER[c.price.term] || ''}`;

/* The note for a change that is being paid for or waits for the renewal.
   `press(path, done)` is the Billing page's: it sends, then paints again. */
export function changeNote(s, press) {
  const c = s.change;
  const path = pathOf(s);
  if (c.state === 'paying') {
    return h('div.note.warn', { role: 'status' },
      h('b', `Your move to ${c.plan.name} is waiting for its payment`),
      `${money(c, c.due_minor)} is due for it now. Pay it by ${at(c.pay_until)} and the `
      + 'bigger plan is yours at once. If it is not paid by then, it is called off and '
      + 'nothing changes.',
      h('div.btnrow.cf-note-act',
        button('Pay', () => press(`${path}/change/pay`, (answer) => {
          if (leaveFor(answer.url)) return true;
          // Paid, or called off, meanwhile: the page painted next says which.
          return answer;
        }), { kind: 'primary', glyph: 'shield' }),
        button('Never mind', () => press(`${path}/change/withdraw`, (answer) => {
          toast('Called off. Nothing changes.', 'ok');
          return answer;
        }), { kind: 'ghost' })));
  }
  if (c.kind === 'price') {
    return h('div.note', { role: 'status' },
      h('b', `A new price from ${day(c.applies_at)}`),
      `From your renewal on ${day(c.applies_at)}, this costs ${renews(c)}. `
      + 'Nothing else changes. If you would rather not, you can cancel before then.');
  }
  return h('div.note', { role: 'status' },
    h('b', `Moves to ${c.plan.name} on ${day(c.applies_at)}`),
    `From then it costs ${renews(c)}, and the server has ${gb(c.plan.ram_mb)} of memory `
    + `and ${c.plan.storage_gb} GB of disk. If it is running at that moment, it is `
    + 'restarted once to move to its new size.',
    h('div.btnrow.cf-note-act',
      button('Keep my plan', () => press(`${path}/change/withdraw`, (answer) => {
        toast(`You stay on ${c.was.name}.`, 'ok');
        return answer;
      }), { kind: 'ghost' })));
}

/* What a quote says, before "yes". */
function quoteSaid(q) {
  if (q.kind === 'up') {
    return [
      facts([
        ['Charged now', `${money(q, q.due_minor)}, for the time left until your renewal`],
        ['Then', renews(q)],
        ['The server', `${sizes(q.plan)}, from its next start`],
      ]),
      sub('It is charged to the card your subscription is paid with. If your bank asks '
        + 'you to confirm it, Stripe\'s page opens for that.'),
    ];
  }
  const used = q.files ? q.files.used_bytes / 1024 ** 3 : null;
  return [
    facts([
      ['From', `your renewal on ${day(q.applies_at)}`],
      ['Then', renews(q)],
      ['The server', sizes(q.plan)],
      used !== null ? ['Its files now',
        `${used.toFixed(1).replace(/\.0$/, '')} GB of the ${q.files.storage_gb} GB it `
        + 'will have'] : null,
    ]),
    sub('Nothing is charged now, and you keep what you have until then. If the files '
      + 'grow past the smaller disk before the renewal, the change is called off and '
      + 'you are told.'),
  ];
}

/* "Change plan": the plans this subscription can move to, a quote for the
   one picked, and "yes". `after()` repaints the Billing page. */
export async function changePlan(s, after) {
  const path = pathOf(s);
  let offer;
  try {
    offer = await api.get(`${path}/plans`);
  } catch (e) {
    toastError(e, 'The plans could not be read');
    return;
  }
  const problem = h('div');
  const said = h('div.cf-stack');
  // "Yes", made again with each quote's figure in it. Pressed only once
  // `confirm`, below, exists.
  const yes = h('span');
  const paintYes = (label, on) => {
    const node = button(label, () => confirm(), { kind: 'primary', small: false });
    node.disabled = !on;
    mount(yes, node);
  };
  paintYes('Choose a plan', false);
  let quote = null;
  let asking = 0;
  let busy = false;

  const fresh = (q) => {
    quote = q;
    mount(said, ...quoteSaid(q));
    paintYes(q.kind === 'up' ? `Pay ${money(q, q.due_minor)} and upgrade`
      : 'Change at renewal', true);
  };

  const ask = async (code) => {
    const mine = ++asking;
    quote = null;
    paintYes('Working it out...', false);
    mount(problem);
    mount(said, sub('Working out what it comes to...'));
    try {
      const answer = await api.post(`${path}/quote`, { plan: code });
      if (mine === asking) fresh(answer.quote);
    } catch (e) {
      if (mine !== asking) return;
      mount(said);
      paintYes('Choose a plan', false);
      mount(problem, refusal(e));
    }
  };

  const confirm = async () => {
    if (busy || !quote) return;
    busy = true;
    mount(problem);
    const figure = quote.kind === 'up' ? { due_minor: quote.due_minor }
      : { then_minor: quote.then_minor };
    try {
      const answer = await api.post(`${path}/change`, { change: quote.number, expect: figure });
      if (leaveFor(answer.url)) return;
      shut();
      const c = answer.change;
      toast(c.state === 'done' ? `Done: you are on ${c.plan.name}. The server has its new `
        + 'memory from its next start.'
        : c.state === 'waiting' ? `Set: it moves to ${c.plan.name} on ${day(c.applies_at)}.`
          : 'It is waiting for its payment.', 'ok');
      after?.();
    } catch (e) {
      mount(problem, refusal(e));
      // A figure or a quote that is out of date: what it comes to now.
      if (['price_changed', 'quote_old', 'quote_gone'].includes(e?.body?.error)) {
        const code = quote.plan.code;
        await ask(code);
        mount(problem, refusal(e));
      }
    } finally { busy = false; }
  };

  const current = offer.current;
  const body = [
    sub(`Now: ${current.name}, ${price(current.amount_minor, offer.currency, offer.decimals)} `
      + `${PER[offer.term] || ''}. A bigger plan is yours as soon as it is paid for; a `
      + `smaller one from your renewal on ${day(offer.renews)}.`),
  ];
  if (offer.why_not) {
    body.push(note(offer.why_not, 'warn'));
  } else if (!offer.plans.length) {
    body.push(note('There is no other plan to move to right now.'));
  } else {
    body.push(choice('plan', offer.plans.map((p) => ({
      value: p.code, title: p.name,
      under: [p.blurb, sizes(p),
        p.kind === 'up' ? 'Bigger: from now, once paid for' : 'Smaller: from your renewal',
        p.fits ? '' : 'No room for it on your server\'s machine right now'],
      side: `${price(p.amount_minor, offer.currency, offer.decimals)} ${PER[offer.term] || ''}`,
      off: !p.fits,
    })), null, ask), said);
  }
  body.push(problem);
  const { close: shut } = modal({
    title: `Change the plan of ${s.server_name || s.plan}`, wide: true,
    body: h('div.adm-form', ...body),
    footer: h('div.btnrow',
      button('Not now', () => shut(), { kind: 'ghost', small: false }),
      offer.why_not || !offer.plans.length ? null : yes),
  });
}
