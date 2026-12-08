/* ============================================================
   config/kit — what every one of the owner's screens is made of.

   The screens under views/config/ say WHAT is on the page: a
   section, a card, a table of things, a form. How any of it
   looks is the stylesheet's business (the `cf-` rules in
   shrine.css, drawn from the tokens in theme.css). Nothing in
   these files sets a colour, a size or a margin, and no view
   builds its own one-off layout: a new look for the business
   screens is a change to the stylesheet and to this file, not
   to the screens.

   It also holds the two things every change here goes through:

     * the UNLOCK. Most edits need the session unlocked with a
       fresh two-factor code, for ten minutes. `change()` sends a
       request and, if the answer is "locked", asks for a code in
       place, unlocks, and sends it again.
     * the CODE. A few changes (keys, staff, the Stripe mode)
       need a code of their own every time; `formDialog` asks for
       it with the rest of the form.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, modal, field, pill, ago, confirmDialog, brand,
} from '../../core.js';

export const plural = (n, word, many) => `${n} ${n === 1 ? word : (many || `${word}s`)}`;

/* --- words for values ----------------------------------------- */

export function money(minor, currency, decimals = 2) {
  const amount = (Number(minor || 0) / 10 ** decimals).toFixed(decimals);
  return `${amount} ${String(currency || '').toUpperCase()}`;
}

/* An amount as this reader's own language writes it ("€3.00", "3,00 €"),
   for the customer's pages; `money` is the plain form the business screens
   use. */
export function price(minor, currency, decimals = 2) {
  try {
    return new Intl.NumberFormat(undefined, {
      style: 'currency', currency: String(currency).toUpperCase(),
    }).format(Number(minor || 0) / 10 ** decimals);
  } catch {
    return money(minor, currency, decimals);
  }
}

/* What somebody typed as an amount, in the currency's smallest unit; null
   if it is not an amount. "5", "5.5" and "5,50" all mean what they look
   like; "5.555" in a two-decimal currency is not an amount. */
export function toMinor(text, decimals = 2) {
  const clean = String(text ?? '').trim().replace(',', '.');
  if (!/^\d+(\.\d+)?$/.test(clean)) return null;
  const [whole, part = ''] = clean.split('.');
  if (part.length > decimals) return null;
  return Number(whole) * 10 ** decimals + Number(part.padEnd(decimals, '0') || 0);
}

/* Leave for a page somewhere else: Stripe's, to pay. Only an https address
   is ever followed, and the server is the one that says which. */
export function leaveFor(url) {
  if (typeof url === 'string' && /^https:\/\//.test(url)) {
    location.assign(url);
    return true;
  }
  return false;
}

export function day(epoch) {
  if (!epoch) return '';
  return new Date(epoch * 1000).toLocaleString(undefined, {
    year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

/* A time as <input type="datetime-local"> wants it, and back. */
export function toLocalInput(epoch) {
  if (!epoch) return '';
  const d = new Date(epoch * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
    + `T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function fromLocalInput(value) {
  if (!value) return null;
  const at = new Date(value).getTime();
  return Number.isFinite(at) ? at / 1000 : null;
}

/* --- the page -------------------------------------------------- */

export function page(title, lead, ...children) {
  return h('section.cf-page',
    h('header.cf-page-head', h('h2', title), lead ? h('p.cf-lead', lead) : null),
    h('div.cf-stack', ...children));
}

export function card({ icon: glyph, title, count, actions }, ...body) {
  return h('div.panel.cf-card',
    h('header', glyph ? icon(glyph, 15) : null, h('h3', title),
      count !== undefined && count !== null ? h('span.sp', String(count)) : null,
      actions ? h('div.cf-card-actions', ...[].concat(actions)) : null),
    h('div.pad', ...body));
}

/* A figure with its name and a line under it: `tone` is ok, warn or bad. */
export function kpi(label, value, under, tone = '') {
  return h('div.kpi',
    h('div.lbl', label),
    h(`div.v${tone ? `.${tone}` : ''}.tnum`, value),
    under ? h('div.sub', under) : null);
}

export const kpis = (...items) => h('div.kpis', ...items.filter(Boolean));

export const sub = (...text) => h('p.cf-sub', ...text);
export const note = (text, tone = '') => h(`div.note${tone ? `.${tone}` : ''}`, text);
export const nothing = (text) => h('p.cf-nothing', text);

/* A list of name/value pairs. */
export function facts(pairs) {
  return h('dl.cf-facts', ...pairs.filter(Boolean).flatMap(([name, value]) => [
    h('dt', name), h('dd', value)]));
}

/* A table. `columns` are headings (a heading that starts with "#" is a
   column of figures); a row is an array of cells, the last of which may be
   `actions(...)`. */
export function table(columns, rows, empty) {
  if (!rows.length) return nothing(empty || 'Nothing yet.');
  const figures = columns.map((c) => String(c).startsWith('#'));
  return h('div.cfg-scroll', h('table.cfg-table',
    h('thead', h('tr', ...columns.map((c, i) => h(
      figures[i] ? 'th.cf-num' : 'th', String(c).replace(/^#/, ''))))),
    h('tbody', ...rows.map((cells) => h('tr', ...cells.map((cell, i) => (
      cell?.classList?.contains('act') ? cell
        : h(figures[i] ? 'td.cf-num.tnum' : 'td', cell))))))));
}

/* A conversation, oldest first: who said it and when, then what was said,
   as it was typed (text only, never markup). `author(m)` names who said
   it; a message has `who` (customer, staff or system) and may be an
   `internal` note, which only staff ever receive. */
export function talk(messages, author) {
  if (!messages.length) return nothing('Nothing has been said yet.');
  return h('ol.cf-talk', ...messages.map((m) => h(
    `li.cf-say.${m.who}${m.internal ? '.inside' : ''}`,
    h('div.cf-say-head', h('b', author(m)), h('span.cf-when', day(m.at)),
      m.internal ? pill('Internal note', 'warn') : null),
    h('div.cf-say-body', m.body))));
}

export const actions = (...buttons) => h('td.act', ...buttons.filter(Boolean));

/* Two lines in one cell: the thing, and a quieter line under it. */
export const twoLine = (main, under) => h('div.cf-two', h('b', main),
  under ? h('span.cf-under', under) : null);

export function button(label, onclick, { kind = '', glyph, small = true, title } = {}) {
  const cls = [small ? 'sm' : '', kind].filter(Boolean).map((c) => `.${c}`).join('');
  return h(`button.btn${cls}`, { type: 'button', onclick, title }, hl(),
    glyph ? icon(glyph, 14) : null, h('span', label));
}

export const state = (text, tone) => pill(text, tone || '');

/* --- inputs ---------------------------------------------------- */

export function textInput(value, { placeholder, max, mono, type = 'text', mode } = {}) {
  const input = h(`input.inp${mono ? '.cf-mono' : ''}`, {
    type, value: value ?? '', placeholder, maxlength: max || null,
    inputmode: mode || null, autocomplete: 'off',
  });
  input.spellcheck = false;
  return input;
}

export function numberInput(value, { min, max, step = 1 } = {}) {
  return h('input.inp.cf-figure', {
    type: 'number', value: value ?? '', min, max, step, inputmode: 'numeric',
  });
}

export function selectInput(value, options) {
  return h('select.inp', ...options.map((o) => {
    const [key, label] = Array.isArray(o) ? o : [o, o];
    return h('option', { value: key, selected: key === value }, label);
  }));
}

export function textArea(value, { rows = 8, max, mono } = {}) {
  return h(`textarea.inp.cf-area${mono ? '.cf-mono' : ''}`, {
    rows, maxlength: max || null, spellcheck: 'true',
  }, value ?? '');
}

export function check(label, checked, help) {
  const input = h('input', { type: 'checkbox', checked: !!checked });
  const node = h('label.switch', input, h('span.track'),
    h('span', label, help ? h('div.help', help) : null));
  node.input = input;
  return node;
}

/* A box to tick, with words that may hold links ("I agree to the ..."). */
export function tick(...words) {
  const input = h('input', { type: 'checkbox' });
  const node = h('label.cf-tick', input, h('span', ...words));
  node.input = input;
  return node;
}

/* One of a few things, each shown with what it is: `options` are
   {value, title, under, side, off}; one that is `off` cannot be picked.
   `node.value` is the choice, and `onPick(value)` hears each change. */
export function choice(name, options, value, onPick) {
  const node = h('div.cf-choices', { role: 'radiogroup' },
    ...options.map((o) => h(`label.cf-choice${o.off ? '.off' : ''}`,
      h('input', {
        type: 'radio', name, value: o.value, checked: o.value === value && !o.off,
        disabled: !!o.off, onchange: () => onPick?.(o.value),
      }),
      h('span.cf-choice-body', h('b', o.title),
        ...[].concat(o.under || []).filter(Boolean).map((line) => h('span.cf-under', line))),
      o.side ? h('span.cf-choice-side', o.side) : null)));
  Object.defineProperty(node, 'value', {
    get: () => node.querySelector('input:checked')?.value ?? null,
  });
  return node;
}

export function codeField() {
  const input = h('input.inp.cf-code', {
    type: 'text', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 32,
  });
  const node = field('Code from your authenticator app', input,
    'A new one each time: the code that signed you in does not count.');
  node.input = input;
  return node;
}

/* --- saying why not -------------------------------------------- */

export function refusal(e) {
  return h('div.cfg-refusal', { role: 'alert' }, e?.message || 'That did not work.');
}

function show(problem, e) {
  mount(problem, refusal(e));
  problem.scrollIntoView({ block: 'nearest' });
}

/* --- the unlock ------------------------------------------------- */

const lock = { until: 0, listeners: new Set() };

export function unlockedFor() {
  return Math.max(0, Math.round(lock.until - Date.now() / 1000));
}

export function noteUnlock(state_) {
  lock.until = state_?.unlocked ? Number(state_.until) || 0 : 0;
  for (const fn of lock.listeners) fn();
}

export function onUnlockChange(fn) {
  lock.listeners.add(fn);
  return () => lock.listeners.delete(fn);
}

/* Ask for a code and unlock. Resolves true once unlocked, false if the
   owner closed the dialog instead. */
export function askUnlock(why) {
  return new Promise((resolve) => {
    let done = false;
    let busy = false;
    const code = codeField();
    const problem = h('div');
    const send = async () => {
      if (busy) return;
      busy = true;
      try {
        noteUnlock(await api.post('/api/config/unlock', { code: code.input.value.trim() }));
        done = true;
        shut();
      } catch (e) {
        if (e?.status === 401) { location.reload(); return; }
        show(problem, e);
        code.input.select();
      } finally { busy = false; }
    };
    const { close: shut } = modal({
      title: 'Unlock changes',
      body: h('form.adm-form', { onsubmit: (e) => { e.preventDefault(); send(); } },
        sub(why || 'Changing things here needs a fresh code from your authenticator '
          + 'app. It unlocks this session for ten minutes.'),
        code, problem),
      footer: h('div.btnrow',
        button('Cancel', () => shut(), { kind: 'ghost', small: false }),
        button('Unlock', send, { kind: 'primary', small: false, glyph: 'key' })),
      onClose: () => resolve(done),
    });
  });
}

/* Send a change. If the session is locked, ask to unlock and send it once
   more; the caller sees one call that either worked or threw. */
export async function change(send) {
  try {
    return await send();
  } catch (e) {
    if (e?.status === 403 && e?.body?.error === 'locked') {
      noteUnlock(null);
      if (await askUnlock()) return send();
    }
    throw e;
  }
}

/* The lock, as the page's header shows it: locked with a button, or
   unlocked with the time left and a way to lock again. */
export function lockBadge() {
  const node = h('div.cf-lock', { role: 'status' });
  let timer = null;
  const paint = () => {
    const left = unlockedFor();
    clearInterval(timer);
    if (!left) {
      mount(node, icon('lock', 14), h('span', 'Locked'),
        button('Unlock', async () => { await askUnlock(); }, { kind: 'ghost' }));
      return;
    }
    const clock = h('span.tnum');
    const tick = () => {
      const now = unlockedFor();
      if (!now) { paint(); return; }
      clock.textContent = `${Math.floor(now / 60)}:${String(now % 60).padStart(2, '0')}`;
    };
    mount(node, icon('key', 14), h('span', 'Unlocked for '), clock,
      button('Lock', async () => {
        try { noteUnlock(await api.del('/api/config/unlock')); } catch { noteUnlock(null); }
      }, { kind: 'ghost' }));
    tick();
    timer = setInterval(() => { if (node.isConnected) tick(); else clearInterval(timer); }, 1000);
  };
  node.stop = onUnlockChange(paint);
  paint();
  return node;
}

/* --- a form in a dialog ----------------------------------------

   `fields` are nodes (use `field(label, input, help)`); `send(code)` does
   the work and returns the answer; `done(answer)` is what the toast says,
   or nothing for no toast. `after(answer)` runs once the dialog has closed.

   `needsCode` is for the changes that take a code every time: the field is
   always there and what was typed is passed to `send`. Every other change
   needs the session unlocked, and a locked session is unlocked HERE, with
   a code field in this same dialog, so what the owner has typed is still
   in front of them whether the code or the change itself is turned down. */
export function formDialog({
  title, lead, fields = [], button: label = 'Save', danger, needsCode, wide,
  send, done, after, repaint,
}) {
  let busy = false;
  const code = codeField();
  const unlockNote = h('p.cf-hint',
    'Changes are locked. This code unlocks them for ten minutes.');
  const problem = h('div');
  const needsUnlock = () => !needsCode && !unlockedFor();
  const askForCode = () => {
    const wanted = needsCode || needsUnlock();
    code.hidden = !wanted;
    unlockNote.hidden = needsCode || !wanted;
  };
  askForCode();
  const sendUnlocked = async () => {
    if (needsUnlock()) {
      noteUnlock(await api.post('/api/config/unlock', { code: code.input.value.trim() }));
      code.input.value = '';
      askForCode();
    }
    try {
      return await send();
    } catch (e) {
      if (e?.status === 403 && e?.body?.error === 'locked') {
        // The ten minutes ran out while the form was open.
        noteUnlock(null);
        askForCode();
        code.input.focus();
      }
      throw e;
    }
  };
  const go = async () => {
    if (busy) return;
    busy = true;
    try {
      const answer = needsCode
        ? await send(code.input.value.trim())
        : await sendUnlocked();
      const words = done?.(answer);
      if (words) toast(words, 'ok');
      shut();
      after?.(answer);
      repaint?.();
    } catch (e) {
      if (e?.status === 401) { shut(); location.reload(); return; }
      show(problem, e);
    } finally { busy = false; }
  };
  const { close: shut } = modal({
    title, wide,
    body: h('form.adm-form', { onsubmit: (e) => { e.preventDefault(); go(); } },
      lead ? sub(lead) : null, ...fields.filter(Boolean), unlockNote, code, problem,
      // Enter in a field sends the form; the button below does the same.
      h('button.cf-hidden-submit', { type: 'submit', tabindex: '-1', 'aria-hidden': 'true' })),
    footer: h('div.btnrow',
      button('Cancel', () => shut(), { kind: 'ghost', small: false }),
      button(label, go, { kind: danger ? 'danger' : 'primary', small: false })),
  });
}

/* Something shown once and never again: a made-up password, a new coupon
   code. The owner copies it; closing the dialog is the end of it. */
export function shownOnce({ title, lead, value, after }) {
  const box = h('code.cf-once', value);
  const sheet = modal({
    title,
    body: h('div.adm-form', sub(lead), box,
      h('div.btnrow', button('Copy', async () => {
        try { await navigator.clipboard.writeText(value); toast('Copied', 'ok'); } catch {
          const range = document.createRange();
          range.selectNodeContents(box);
          const sel = getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
        }
      }, { glyph: 'copy' }))),
    footer: h('div.btnrow',
      button('Done', () => sheet.close(), { kind: 'primary', small: false })),
    onClose: after,
  });
}

/* A change that cannot be taken back is asked about first. Resolves true
   when the owner says yes. */
export function sure({ title, message, button: confirmLabel = 'Remove', danger = true }) {
  return confirmDialog({ title, message, confirmLabel, danger });
}

export { h, hl, mount, icon, api, toast, toastError, field, pill, ago, modal };


/* The frame of a business address: the rail that names its sections, the
   bar across the top that says who is signed in, and the page under it.
   Config, the dashboard and support are all this, so they cannot drift.

   `groups` is [[title, [{ href, label, on, count, hot }]]]; `top` is
   whatever the address adds to the bar (config's lock). The body is
   returned, for the section to fill. */
export function deskShell(host, { door, title, groups, top = null, who, signOut }) {
  const body = h('div.cf-main');
  const rail = h('nav.k-side.desk-rail', { 'aria-label': 'Sections' },
    h('a.desk-brand', { href: '#/' }, brand(door)),
    ...groups.filter(Boolean).flatMap(([name, items]) => [
      h('div.k-nav-title', name),
      ...items.map((it) => h(`a.k-nav-item${it.on ? '.is-on' : ''}`, {
        href: it.href, 'aria-current': it.on ? 'page' : null,
      }, h('span', it.label),
      it.count ? h(`span.k-count${it.hot ? '.is-hot' : ''}`, String(it.count)) : null)),
    ]));
  const toggle = h('button.btn.icon.sm.ghost.desk-toggle', {
    type: 'button', 'aria-label': 'Sections', 'aria-expanded': 'false',
    onclick: () => {
      const open = shell.classList.toggle('rail-open');
      toggle.setAttribute('aria-expanded', String(open));
    },
  }, icon('menu', 18));
  const shell = h('div.k-shell.desk',
    rail,
    h('div.k-main',
      h('header.k-top.desk-top',
        toggle,
        h('h1.desk-title', title),
        h('div.desk-side',
          top,
          h('span.desk-who', 'Signed in as ', h('b', who)),
          h('button.btn.sm', { onclick: signOut }, h('span', 'Sign out')))),
      h('div.k-body.desk-body', body)));
  rail.addEventListener('click', (e) => {
    if (e.target.closest('a')) shell.classList.remove('rail-open');
  });
  mount(host, shell);
  return body;
}
