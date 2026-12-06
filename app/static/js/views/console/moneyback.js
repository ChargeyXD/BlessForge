/* ============================================================
   console/moneyback — money going back, on the Billing page.

   Two things a customer can do, each shown only while the
   server (app/refunds.py) says it can be done, and until when:

     Refund      a customer's first order, in full, for a few
                 days after it was paid (the owner sets how
                 long). The subscription ends at once; its
                 server is stopped and kept, with its files,
                 for a while.
     Withdraw    the 14 days a consumer has to withdraw from a
                 contract made online. "Withdraw from contract
                 here" opens the statement: their name, the
                 contract, and where the confirmation goes.
                 "Confirm withdrawal" sends it, and nothing
                 else does. What comes back is shown before the
                 press, and the receipt after it, with the date
                 and time it was received; the same is mailed
                 at once.

   And the note on a subscription whose payment is disputed with
   the customer's bank (`disputedNote`).

   Nothing here decides anything: whether it can be done, how
   much and until when are the server's, worked out again at the
   press.

   Built from views/config/kit.js only: no colour, size or
   margin is set in this file.
   ============================================================ */

import {
  h, api, mount, sub, note, facts, field, button, textInput, price, modal, refusal, sure,
  toast,
} from '../config/kit.js';

const name = (s) => s.server_name || s.plan || `Order ${s.order}`;
const pathOf = (s) => `/api/console/billing/${encodeURIComponent(s.order)}`;
const amount = (s, minor, currency) => price(minor, currency || s.price?.currency,
  s.price?.decimals ?? 2);
/* A day and a time: these windows close at an hour, not at midnight. */
const when = (epoch) => (epoch ? new Date(epoch * 1000).toLocaleString(undefined, {
  year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
}) : '');

/* --- the first order's refund ----------------------------------- */

/* The note offering it. `press(path, done)` is the Billing page's: it
   sends, then paints the page again with what the server says. */
export function refundNote(s, press) {
  const r = s.refund;
  const back = amount(s, r.amount_minor, r.currency);
  const ask = async () => {
    const yes = await sure({
      title: `Refund ${name(s)}?`,
      message: `All you paid for it, ${back}, goes back to the card it was paid with. `
        + 'The subscription ends now: the server is stopped at once, and its files are '
        + 'kept for a while, so ordering again brings it back as it is. This cannot be '
        + 'taken back.',
      button: 'Refund and end it',
    });
    if (!yes) return;
    press(`${pathOf(s)}/refund`, () => {
      toast(`Done. ${back} is on its way back to your card; banks usually take 5 to 10 `
        + 'days to show it. We have mailed you the same.', 'ok');
    });
  };
  return h('div.note', { role: 'status' },
    h('b', 'Not what you hoped for?'),
    `This is your first order, so you can have all of it back, ${back}, until `
    + `${when(r.until)}. The server is stopped at once and kept with its files for a while.`,
    h('div.btnrow.cf-note-act', button('Refund my order', ask, { glyph: 'undo' })));
}

/* --- withdrawing from the contract ------------------------------ */

/* "Withdraw from contract here": the statement, then a summary with
   "Confirm withdrawal", then the receipt. `after()` repaints the page. */
export function withdraw(s, after) {
  const w = s.withdraw;
  const path = pathOf(s);
  const who = textInput(w.name || '', { max: 200 });
  who.autocomplete = 'name';
  const mail = textInput(w.email || '', { max: 254, type: 'email' });
  mail.autocomplete = 'email';
  const body = h('div.adm-form');
  const footer = h('div.btnrow');
  const problem = h('div');
  let busy = false;
  let changed = false;

  const back = w.rule === 'full'
    ? `All you paid, ${amount(s, w.amount_minor, w.currency)}`
    : `About ${amount(s, w.amount_minor, w.currency)}: what you paid, less the days used `
      + 'so far. It is worked out again at the moment you confirm, always in your favour.';

  const statement = () => {
    mount(problem);
    mount(body,
      sub(`You can withdraw from this contract until ${when(w.until)}, without giving `
        + 'a reason. Tell us who you are and where to send the confirmation.'),
      field('Your name', who),
      facts([['Contract', w.contract], ['For', s.plan || name(s)]]),
      field('Send the confirmation to', mail,
        'We confirm it by mail at once, with the date and time we received it. We also '
        + 'send a copy to your account\'s address.'),
      problem);
    mount(footer,
      button('Cancel', () => shut(), { kind: 'ghost', small: false }),
      button('Continue', summary, { kind: 'primary', small: false }));
    who.focus();
  };

  const summary = () => {
    const theName = who.value.trim();
    const theMail = mail.value.trim();
    if (!theName || !theMail.includes('@')) {
      mount(problem, refusal({
        message: !theName ? 'Please give your name.' : 'Please give an email address '
          + 'for the confirmation.',
      }));
      return;
    }
    mount(problem);
    mount(body,
      sub('Please check, then confirm.'),
      note(`I, ${theName}, withdraw from my contract for ${s.plan || name(s)} `
        + `(contract ${w.contract}).`),
      facts([
        ['What happens', 'The subscription ends now. The server is stopped at once, and '
          + 'its files are kept for a while.'],
        ['What comes back', back],
        ['Confirmation to', theMail],
      ]),
      problem);
    mount(footer,
      button('Back', statement, { kind: 'ghost', small: false }),
      button('Confirm withdrawal', () => confirm(theName, theMail),
        { kind: 'primary', small: false }));
  };

  const confirm = async (theName, theMail) => {
    if (busy) return;
    busy = true;
    mount(problem);
    try {
      const answer = await api.post(`${path}/withdraw`, { name: theName, email: theMail });
      changed = true;
      receipt(answer.withdrawal);
    } catch (e) {
      mount(problem, refusal(e));
    } finally { busy = false; }
  };

  const receipt = (got) => {
    mount(body,
      note('Your withdrawal was received.', 'ok'),
      facts([
        ['Received', when(got.received_at)],
        ['Contract', got.contract],
        ['Comes back', amount(s, got.amount_minor, got.currency)],
        ['Confirmation sent to', got.email],
      ]),
      sub('The money goes back to the card it was paid with; banks usually take 5 to 10 '
        + 'days to show it. The server is stopped, and its files are kept for a while, '
        + 'so you can still download them.'));
    mount(footer, button('Done', () => shut(), { kind: 'primary', small: false }));
  };

  const { close: shut } = modal({
    title: 'Withdraw from your contract',
    body,
    footer,
    onClose: () => { if (changed) after?.(); },
  });
  statement();
}

/* --- a payment disputed with the bank --------------------------- */

export function disputedNote(s) {
  return h('div.note.bad', { role: 'status' },
    h('b', `${name(s)} is suspended`),
    'A payment for it is disputed with your bank. While the bank decides, the server is '
    + 'stopped and nothing more is charged; nothing has been deleted. If the bank decides '
    + 'for us, everything is back as it was. If you did not mean to dispute it, please '
    + 'get in touch.');
}
