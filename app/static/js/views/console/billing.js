/* ============================================================
   console/billing — a payment that was missed, and "Pay now".

   When a renewal is not paid the customer is told, once, when
   the server will be suspended and when it will be deleted
   (app/billing.py). Those two dates are shown here exactly as
   the server keeps them; this file works nothing out.

   "Pay now" asks the server where Stripe's page for the waiting
   invoice is and goes there. A card number is never typed on a
   BlessForge page, and coming back from Stripe proves nothing:
   the note goes away when the server says it was paid.

   Built from views/config/kit.js only: no colour, size or
   margin is set in this file.
   ============================================================ */

import { h, api, mount, button, day, toast, toastError, leaveFor } from '../config/kit.js';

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
