/* ============================================================
   console — a customer's own address.

   Everything a customer sees is here: asking for an account, the
   page an emailed link opens, signing in, and then their servers
   and nothing else. It talks to /api/account/*, /api/console/*,
   the sign-in routes, and the per-server routes the console door
   opens (power, live numbers, the console itself, and the server's
   tools in views/console/server.js: files, settings, players, mods
   and plugins, the world and its backups, schedules). Billing
   (views/console/billing.js), ordering (views/console/order.js) and
   support (views/console/support.js)
   are screens of their own.

   As everywhere in this front end, nothing here is what keeps one
   customer out of another's server: the server decides that on
   every request (app/wall.py). This file only decides what to
   draw.

   An emailed link carries its key after the `#`, which a browser
   never sends to a server. The key is taken out of the address
   bar the moment the page reads it, so it is not left in the
   history or on screen while a password is typed.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, modal, field, pill, seal, bar,
  mascot, copyText, ago, duration, confirmDialog, loadingFox, brand, loaderArt,
} from '../core.js';
import { session, refreshSession, logout, gateFrame } from '../auth.js';
import { noticeBanner } from '../notices.js';
import { paintLate, keptNote, billingView } from './console/billing.js';
import { rememberPlan, chosenPlan } from './plans.js';
import { personCheck as askPerson, widgetLoaded } from '../person.js';
import {
  serverTabs, toolsCtx, openTab, heldNote, readOnlyNote,
} from './console/server.js';

let host = null;
let options = { signup: false, reset: false, turnstile: null, brand: 'Kitsuden Hosting' };
// What the screen on show set going (timers, the console's socket). Called
// before the next screen is drawn.
let leave = null;
let asked = null;       // the catalogue of server kinds, asked once a visit
let cameBack = false;   // Stripe's card page has just sent the customer back

const gb = (mb) => `${(Number(mb || 0) / 1024).toFixed(1).replace(/\.0$/, '')} GB`;
const gbOf = (bytes) => gb(Number(bytes || 0) / 1048576);
const ACTIVE = (job) => job.status === 'pending' || job.status === 'running';

export async function consoleDoor(main) {
  host = main;
  try {
    options = { ...options, ...(await api.get('/api/account/options')) };
  } catch { /* the defaults: a sign-in and nothing else */ }
  document.title = `Your servers · ${options.brand}`;
  window.addEventListener('hashchange', () => { route(); });
  await route();
}

/* --- where to ------------------------------------------------ */

function takeLink() {
  const found = /^#\/(finish|reset)\/([A-Za-z0-9_-]{20,200})$/.exec(location.hash);
  if (!found) return null;
  history.replaceState(null, '', location.pathname + location.search);
  return { kind: found[1], token: found[2] };
}

/* Stripe's payment page sends the customer back to `/?order=<number>`,
   and its card page to `/?billing=card`. Neither address proves anything
   and both are kept out of the history: the page each leads to asks the
   server what became of the order, or of the card. */
function takeReturn() {
  const params = new URLSearchParams(location.search);
  // "Order" on the home page: the plan chosen there (views/plans.js).
  if (params.has('plan')) {
    rememberPlan(params.get('plan'), params.get('currency'));
    history.replaceState(null, '', `${location.pathname}#/order`);
    return;
  }
  if (params.get('billing') === 'card') {
    cameBack = true;
    history.replaceState(null, '', `${location.pathname}#/billing`);
    return;
  }
  const number = params.get('order');
  if (!number) return;
  const clean = /^[A-Za-z0-9]{4}(-[A-Za-z0-9]{4}){2}$/.test(number)
    ? `#/order/${number.toUpperCase()}` : location.hash;
  history.replaceState(null, '', location.pathname + clean);
}

/* The order screens are loaded when they are first opened. */
const orderScreen = (number, back = null) => async (el) => {
  const { orderView } = await import('./console/order.js');
  await orderView(el, number, { go, leaving: (fn) => { leave = fn; }, back });
};

/* The support screens: tickets, the access switch, and what support did
   (views/console/support.js). `rest` is what follows `#/support/`. */
const supportScreen = (rest) => async (el) => {
  const { supportView } = await import('./console/support.js');
  await supportView(el, rest, { go, leaving: (fn) => { leave = fn; } });
};

const billingScreen = async (el) => {
  const back = cameBack;
  cameBack = false;
  await billingView(el, { go, leaving: (fn) => { leave = fn; }, cameBack: back });
};

async function route() {
  leave?.();
  leave = null;
  const link = takeLink();
  if (link) { await linkScreen(link); return; }
  takeReturn();
  if (!session.authenticated) { gate(signInForm); return; }
  const [where, id, sub] = location.hash.replace(/^#\/?/, '').split('/');
  // Signed in (or just made an account) with a plan chosen on the home
  // page: its order page, once (it forgets the plan when it opens).
  if (!where && chosenPlan()) { go('#/order'); return; }
  if (where === 'server' && id) {
    await shell('servers', (el) => serverView(el, decodeURIComponent(id),
      sub ? decodeURIComponent(sub) : 'overview'));
  } else if (where === 'order') {
    await shell('order', orderScreen(id ? decodeURIComponent(id) : ''));
  } else if (where === 'bring' && id) {
    // Ordering again, to bring back a server kept after its subscription ended.
    await shell('order', orderScreen('', decodeURIComponent(id)));
  } else if (where === 'billing') {
    await shell('billing', billingScreen);
  } else if (where === 'support') {
    await shell('support', supportScreen(
      location.hash.replace(/^#\/?support\/?/, '')));
  } else if (where === 'account') {
    await shell('account', accountView);
  } else {
    await shell('servers', overview);
  }
}

const go = (hash) => {
  if (location.hash === hash) route();
  else location.hash = hash;
};

/* --- "are you a person" --------------------------------------
   Cloudflare's widget, when this install has it set up (person.js).
   A token works once, so every form resets its widget after sending
   one. */

const personCheck = () => askPerson(options.turnstile);

/* --- the gate: signed out ------------------------------------ */

function gate(form, carry) {
  const frame = gateFrame({ name: options.brand });
  frame.say(noticeBanner(options.notices));
  mount(host, frame.node);
  form(frame, carry);
}

const alertBox = () => h('div.gate-err', { role: 'alert', hidden: true });

function emailBox(value = '', autocomplete = 'email') {
  return h('input.inp', {
    type: 'email', name: 'email', autocomplete, value,
    placeholder: 'Email address', 'aria-label': 'Email address',
    autocapitalize: 'none', spellcheck: 'false', required: true,
  });
}

function passwordBox(label, autocomplete, name = 'password') {
  return h('input.inp', {
    type: 'password', name, autocomplete, placeholder: label, 'aria-label': label,
    required: true,
  });
}

const link = (text, onclick) => h('button.linkish', { type: 'button', onclick }, text);

function failing(frame, err) {
  return (message, locked = false) => {
    err.textContent = message;
    err.hidden = false;
    frame.look(locked ? 'shake' : 'hurt');
    frame.shake();
  };
}

function entered(frame) {
  frame.node.classList.add('opening', 'is-opening');
  frame.look('celebrate');
  // The length of the gate's opening; a timer, so a stalled animation
  // cannot strand anybody outside.
  setTimeout(async () => {
    if (widgetLoaded()) {
      // Cloudflare's script was loaded for the check. The signed-in pages
      // do not need it, so they start from a fresh load without it.
      location.replace(location.pathname);
      return;
    }
    await refreshSession();
    go('#/');
  }, 520);
}

function signInForm(frame, { email = '', note = '' } = {}) {
  const err = alertBox();
  const fail = failing(frame, err);
  const mail = emailBox(email, 'username');
  const pass = passwordBox('Password', 'current-password');
  const submit = h('button.btn.primary.block', { type: 'submit' }, hl(), h('span', 'Sign in'));
  const personSlot = h('div');
  let person = null;

  const form = h('form.gate-form', {
    onsubmit: async (e) => {
      e.preventDefault();
      err.hidden = true;
      submit.classList.add('busy');
      frame.look('run');
      try {
        const data = await api.post('/api/auth/login', {
          email: mail.value.trim(), password: pass.value,
          turnstile: person?.token() || undefined,
        });
        submit.classList.remove('busy');
        if (data.two_factor) {
          codeForm(frame, data.challenge, mail.value.trim());
          return;
        }
        entered(frame);
      } catch (ex) {
        submit.classList.remove('busy');
        person?.reset();
        if (ex.status === 429 && ex.body?.challenge && options.turnstile && !person) {
          // Proving you are a person stands in for the wait.
          person = personCheck();
          mount(personSlot,
            h('p.gate-step', icon('shieldCheck', 15),
              h('span', 'Or confirm you are a person below, and try again now.')),
            person.node);
        }
        fail(ex.message || 'That did not work.', ex.status === 429);
        pass.value = '';
        pass.focus();
      }
    },
  },
    note ? h('p.gate-step', icon('check', 15), h('span', note)) : null,
    mail, pass, personSlot, err, submit);

  frame.fill({
    line: 'Sign in to your servers',
    form,
    footer: [
      options.signup
        ? link('New here? Ask for an account', () => askForm(frame))
        : 'Accounts here are made by invitation.',
      options.reset ? h('br') : null,
      options.reset
        ? link('Forgotten your password?', () => forgotForm(frame, mail.value.trim()))
        : null,
    ],
  });
  frame.look('wave');
  setTimeout(() => (email ? pass : mail).focus(), 60);
}

/* The second step, for an account with two-factor sign-in on. */
function codeForm(frame, challenge, email) {
  const err = alertBox();
  const fail = failing(frame, err);
  let recovery = false;
  const code = h('input.inp.code-inp', {
    type: 'text', name: 'one-time-code', autocomplete: 'one-time-code',
    inputmode: 'numeric', maxlength: 11, placeholder: '123 456',
    'aria-label': 'The six-digit code from your authenticator app',
    autocapitalize: 'none', spellcheck: 'false',
  });
  const submit = h('button.btn.primary.block', { type: 'submit' },
    hl(), h('span', 'Check the code'));
  const swap = link('Use a recovery code instead', () => {
    recovery = !recovery;
    code.value = '';
    code.inputMode = recovery ? 'text' : 'numeric';
    code.placeholder = recovery ? 'abcde-fghjk' : '123 456';
    swap.textContent = recovery ? 'Use the authenticator app instead'
      : 'Use a recovery code instead';
    code.focus();
  });
  const back = () => signInForm(frame, { email });
  frame.fill({
    line: 'One more step',
    form: h('form.gate-form', {
      onsubmit: async (e) => {
        e.preventDefault();
        err.hidden = true;
        submit.classList.add('busy');
        frame.look('run');
        try {
          await api.post('/api/auth/login/2fa', { challenge, code: code.value.trim() });
          entered(frame);
        } catch (ex) {
          submit.classList.remove('busy');
          fail(ex.message || 'That code did not work.', ex.status === 429);
          code.select();
          if (ex.status === 401 && /expired|not valid/i.test(ex.message || '')) {
            setTimeout(back, 1600);
          }
        }
      },
    },
      h('p.gate-step', icon('shieldCheck', 15),
        h('span', 'Two-factor sign-in is on for this account. Type the code your '
          + 'authenticator app shows now.')),
      code, err, submit),
    footer: [swap, h('br'), link('Start again', back)],
  });
  frame.look('nod');
  setTimeout(() => code.focus(), 40);
}

/* Asking for an account and asking for a new password are the same form:
   an address, and a link is sent to it. The answer is the same sentence
   whether or not the address has an account, on purpose. */
function mailForm(frame, { line, path, button, foot, email = '' }) {
  const err = alertBox();
  const fail = failing(frame, err);
  const mail = emailBox(email);
  const person = options.turnstile ? personCheck() : null;
  const submit = h('button.btn.primary.block', { type: 'submit' }, hl(), h('span', button));
  frame.fill({
    line,
    form: h('form.gate-form', {
      onsubmit: async (e) => {
        e.preventDefault();
        err.hidden = true;
        if (person && !person.token()) {
          fail('Confirm you are a person first.');
          return;
        }
        submit.classList.add('busy');
        frame.look('run');
        try {
          const data = await api.post(path, {
            email: mail.value.trim(), turnstile: person?.token() || undefined,
          });
          sentNote(frame, data.detail);
        } catch (ex) {
          submit.classList.remove('busy');
          person?.reset();
          fail(ex.message || 'That did not work.', ex.status === 429);
        }
      },
    }, mail, person?.node, err, submit),
    footer: [foot, h('br'), link('Back to sign in', () => signInForm(frame))],
  });
  frame.look('idle');
  setTimeout(() => mail.focus(), 60);
}

const askForm = (frame) => mailForm(frame, {
  line: 'Ask for an account',
  path: '/api/account/signup',
  button: 'Email me the link',
  foot: 'You choose your password on the page the link opens.',
});

const forgotForm = (frame, email) => mailForm(frame, {
  line: 'Set a new password',
  path: '/api/account/reset',
  button: 'Email me the link',
  foot: 'The link works once, for one hour.',
  email,
});

function sentNote(frame, detail) {
  frame.fill({
    line: 'Check your mail',
    form: h('div.gate-form',
      h('p.gate-step', icon('send', 15), h('span', detail)),
      h('button.btn.ghost.block', {
        type: 'button', onclick: () => signInForm(frame),
      }, hl(), h('span', 'Back to sign in'))),
    footer: ['Nothing after a few minutes? Look in the spam folder, then ask again.'],
  });
  frame.look('nod');
}

/* --- the page an emailed link opens --------------------------- */

async function linkScreen({ kind, token }) {
  const frame = gateFrame({ name: options.brand });
  mount(host, frame.node);
  frame.fill({ line: 'Checking the link', form: h('div.gate-form') });
  frame.look('run');
  let info;
  try {
    info = await api.post('/api/account/link', { token });
  } catch (ex) {
    const again = kind === 'reset' ? options.reset && forgotForm : options.signup && askForm;
    frame.fill({
      line: 'That link cannot be used',
      form: h('div.gate-form',
        h('div.gate-err', { role: 'alert' }, ex.message || 'That link did not work.'),
        again ? h('button.btn.primary.block', {
          type: 'button', onclick: () => again(frame),
        }, hl(), h('span', 'Ask for a new one')) : null,
        h('button.btn.ghost.block', {
          type: 'button', onclick: () => signInForm(frame),
        }, hl(), h('span', 'Go to sign in'))),
      footer: [],
    });
    frame.look('shake');
    return;
  }
  // What the link is for is the server's to say, not the address bar's.
  if (info.purpose === 'signup') finishForm(frame, token, info);
  else newPasswordForm(frame, token, info);
}

function twoPasswords(fail) {
  const next = passwordBox('Password', 'new-password', 'new-password');
  const again = passwordBox('Password again', 'new-password', 'confirm-password');
  return {
    next, again,
    ok() {
      if (next.value === again.value) return true;
      fail('The two passwords do not match.');
      again.focus();
      return false;
    },
  };
}

/* A password manager files what it saves under the username field it finds
   beside the password. The address is not typed here, so it is put there
   read-only. */
const knownAddress = (email) => h('input.inp', {
  type: 'email', name: 'email', autocomplete: 'username', value: email,
  readOnly: true, 'aria-label': 'Your email address', tabIndex: -1,
});

function finishForm(frame, token, info) {
  const err = alertBox();
  const fail = failing(frame, err);
  const name = h('input.inp', {
    type: 'text', name: 'name', autocomplete: 'nickname', maxlength: 60,
    placeholder: 'Your name (optional)', 'aria-label': 'What to call you (optional)',
  });
  const two = twoPasswords(fail);
  const submit = h('button.btn.primary.block', { type: 'submit' },
    hl(), h('span', 'Make my account'));
  frame.fill({
    line: 'Choose your password',
    form: h('form.gate-form', {
      onsubmit: async (e) => {
        e.preventDefault();
        err.hidden = true;
        if (!two.ok()) return;
        submit.classList.add('busy');
        frame.look('run');
        try {
          await api.post('/api/account/finish', {
            token, password: two.next.value, display: name.value.trim(),
          });
          entered(frame);
        } catch (ex) {
          submit.classList.remove('busy');
          fail(ex.message || 'That did not work.', ex.status === 429);
        }
      },
    }, knownAddress(info.email), name, two.next, two.again, err, submit),
    footer: ['At least 10 characters. A few words in a row is a good password.'],
  });
  frame.look('wave');
  setTimeout(() => name.focus(), 60);
}

function newPasswordForm(frame, token, info) {
  const err = alertBox();
  const fail = failing(frame, err);
  const two = twoPasswords(fail);
  const submit = h('button.btn.primary.block', { type: 'submit' },
    hl(), h('span', 'Set the password'));
  frame.fill({
    line: 'Set a new password',
    form: h('form.gate-form', {
      onsubmit: async (e) => {
        e.preventDefault();
        err.hidden = true;
        if (!two.ok()) return;
        submit.classList.add('busy');
        frame.look('run');
        try {
          await api.post('/api/account/reset/finish', { token, password: two.next.value });
          // Every device was signed out by that, this one included.
          await refreshSession();
          signInForm(frame, {
            email: info.email,
            note: 'Your password is set, and every device was signed out. Sign in with it.',
          });
        } catch (ex) {
          submit.classList.remove('busy');
          fail(ex.message || 'That did not work.', ex.status === 429);
        }
      },
    }, knownAddress(info.email), two.next, two.again, err, submit),
    footer: ['At least 10 characters. Setting it signs every device out.'],
  });
  frame.look('idle');
  setTimeout(() => two.next.focus(), 60);
}

/* --- signed in: the frame around every screen ----------------- */

/* What the owner wants said at the top of every page: maintenance, and
   announcements. Asked again now and then, so a page left open hears of
   maintenance without being reloaded. */
let noticesAt = Date.now();

function notices() {
  const slot = h('div');
  mount(slot, noticeBanner(options.notices));
  if (Date.now() - noticesAt > 60000) {
    noticesAt = Date.now();
    api.get('/api/account/options').then((fresh) => {
      options = { ...options, ...fresh };
      if (slot.isConnected) mount(slot, noticeBanner(options.notices));
    }).catch(() => {});
  }
  return slot;
}

async function shell(tab, view) {
  const who = session.user?.email || session.user?.display || '';
  const body = h('div.con-body');
  const nav = (key, label, hash) => h('a.con-tab', {
    href: hash, 'aria-current': tab === key ? 'page' : null,
  }, label);
  mount(host, h('div.con',
    h('header.k-top.con-top',
      h('a.con-brand', { href: '#/', 'aria-label': `${options.brand}: your servers` },
        brand('Console')),
      h('nav.seg.con-nav', { 'aria-label': 'Sections' },
        nav('servers', 'Servers', '#/'), nav('order', 'Order', '#/order'),
        nav('billing', 'Billing', '#/billing'), nav('support', 'Support', '#/support'),
        nav('account', 'Account', '#/account')),
      h('div.con-who',
        h('span.con-mail.mono', { title: who }, who),
        h('button.btn.sm', { onclick: () => logout() }, h('span', 'Sign out')))),
    h('div.con-page', notices(), body)));
  try {
    await view(body);
  } catch (e) {
    if (e?.status === 401) {
      // Signed out from somewhere else since this page was drawn.
      await refreshSession();
      gate(signInForm, { email: who });
      return;
    }
    mount(body, h('div.empty', mascot('hurt', 110),
      h('h3', 'That could not be shown'),
      h('p', e?.message || 'Something went wrong on our side.'),
      h('div.btnrow.cf-centre',
        h('button.btn.primary', { onclick: () => route() }, hl(), h('span', 'Try again')))));
  }
}

/* --- the kinds of server that can be made --------------------- */

async function catalogue() {
  asked ||= api.get('/api/console/loaders').then((d) => d.items || [])
    .catch((e) => { asked = null; throw e; });
  return asked;
}

/* The two choices a server is made from. Returns the fields and a way to
   read them. */
function kindPicker(items, { loader, minecraft } = {}) {
  const first = items.find((i) => i.key === loader)
    || items.find((i) => i.key === 'paper') || items[0];
  const kind = h('select.inp', { 'aria-label': 'Kind of server' },
    ...items.map((i) => h('option', { value: i.key, selected: i === first }, i.title)));
  const version = h('select.inp', { 'aria-label': 'Minecraft version' });
  const blurb = h('div.help');
  const fill = (keep) => {
    const item = items.find((i) => i.key === kind.value) || first;
    blurb.textContent = item.blurb || '';
    mount(version, ...item.versions.map((v) => h('option', {
      value: v, selected: v === keep,
    }, v)));
  };
  kind.addEventListener('change', () => fill(version.value));
  fill(minecraft);
  return {
    fields: [
      h('div.field', h('label', 'Kind of server'), kind, blurb),
      field('Minecraft version', version, 'The newest is first.'),
    ],
    value: () => ({ loader: kind.value, minecraft: version.value }),
  };
}

function createForm(room, after) {
  const problem = h('div');
  const name = h('input.inp', {
    type: 'text', maxlength: 60, placeholder: 'My server', autocomplete: 'off',
  });
  const picked = h('div', h('p.muted', 'Reading what can be made…'));
  let picker = null;
  let busy = false;
  const { close: shut } = modal({
    title: `Create a server (${gb(room.memory_mb)})`,
    body: h('div.adm-form',
      field('Name', name, 'Yours to choose; you can see it, players cannot.'),
      picked, problem),
    footer: h('div.btnrow',
      h('button.btn.ghost', { onclick: () => shut() }, h('span', 'Cancel')),
      h('button.btn.primary', {
        onclick: async () => {
          if (busy || !picker) return;
          busy = true;
          try {
            const made = await api.post(`/api/console/allowances/${room.id}/server`,
              { name: name.value, ...picker.value() });
            shut();
            after(made.job_id);
          } catch (e) {
            mount(problem, h('div.cfg-refusal', { role: 'alert' },
              e?.message || 'That did not work.'));
          } finally { busy = false; }
        },
      }, hl(), h('span', 'Create it'))),
  });
  catalogue().then((items) => {
    if (!items.length) throw new Error('nothing');
    picker = kindPicker(items);
    mount(picked, ...picker.fields);
  }).catch(() => {
    mount(picked, h('div.cfg-refusal', { role: 'alert' },
      'The list of server kinds could not be read just now. Close this and try again '
      + 'in a minute.'));
  });
}

/* --- servers: what you have ---------------------------------- */

const POWER = {
  start_server: ['Start', 'play', 'Starting'],
  stop_server: ['Stop', 'stop', 'Stopping'],
  restart_server: ['Restart', 'restart', 'Restarting'],
  kill_server: ['Force stop', 'power', 'Stopped'],
};

async function power(server, action) {
  if (action === 'kill_server') {
    const sure = await confirmDialog({
      title: `Force ${server.name} to stop?`,
      message: 'It is stopped at once, without saving first. Anything since the last '
        + 'save is lost. Use Stop unless the server is stuck.',
      confirmLabel: 'Force stop', danger: true,
    });
    if (!sure) return false;
  }
  try {
    await api.post(`/api/instances/${encodeURIComponent(server.server_id)}/action/${action}`);
    toast(`${POWER[action][2]} ${server.name}`, 'ok');
    return true;
  } catch (e) {
    toastError(e, `${server.name} did not ${POWER[action][0].toLowerCase()}`);
    // Suspended since this page was drawn: draw it again, as it is now.
    return e?.body?.error === 'suspended';
  }
}

function powerButtons(server, after, { all = false } = {}) {
  const up = server.state === 'running' || server.state === 'starting';
  const press = (action, kind = 'ghost') => h(`button.btn.sm.${kind}`, {
    onclick: async () => { if (await power(server, action)) after(); },
  }, hl(), icon(POWER[action][1], 14), h('span', POWER[action][0]));
  if (server.installing) return [];
  // A suspended server can be stopped and nothing else (app/billing.py),
  // and so can one we have stopped after a report (app/abuse.py).
  const may = !server.suspended && !server.stopped_by_us;
  return [
    up || !may ? null : press('start_server', 'primary'),
    up ? press('stop_server') : null,
    up && may ? press('restart_server') : null,
    up && all ? press('kill_server', 'danger') : null,
  ];
}

const suspendedPill = () => pill('suspended', 'bad',
  'Its payment is missing. Paying brings it back.');

/* Kept after its subscription ended: stopped, its files there until a date. */
const keptPill = () => pill('kept', 'warn',
  'Its subscription has ended. Ordering again brings it back.');

/* Stopped by us after a report: it cannot be started until we lift it. */
const stoppedPill = (server) => pill('stopped by us', 'bad', server.stopped_why
  || 'We stopped it after a report. Open a ticket in Support to ask why.');

const heldPill = (server) => (server.stopped_by_us ? stoppedPill(server)
  : server.kept_until ? keptPill() : server.suspended ? suspendedPill() : null);

/* Why a server we stopped is stopped, and where to ask about it. */
function stoppedNote(server) {
  return h('div.note.bad', { role: 'status' },
    h('b', `We have stopped ${server.name}`),
    `It cannot be started until we lift this. Why: ${server.stopped_why || 'see the email '
      + 'we sent you.'} Its files are kept. If you think this is a mistake, or you have put `
      + 'it right, tell us in a ticket.',
    h('div.btnrow.cf-note-act',
      h('a.btn.sm', { href: `#/support/new/${encodeURIComponent(server.server_id)}` },
        hl(), icon('chat', 14), h('span', 'Open a ticket'))));
}

function addressLine(server) {
  if (!server.address) return h('span.muted', `Port ${server.port}`);
  return h('button.k-addr.con-addr', {
    type: 'button', title: 'Copy the address players join by',
    onclick: () => copyText(server.address, 'Address'),
  }, h('span.mono', server.address), icon('copy', 13));
}

const describe = (server) => {
  const kind = String(server.loader || '');
  return `${kind.charAt(0).toUpperCase()}${kind.slice(1)} ${server.minecraft || ''} · `
    + `${gb(server.memory_mb)}`;
};

const STATE_WORDS = {
  stopped: 'Stopped', starting: 'Starting…', crashed: 'It stopped by itself (crashed)',
  unknown: 'Not answering just now',
};

/* What the server is doing, in words: the seal beside its name is one
   glyph, and not everybody reads those. */
function stateLine(server) {
  if (server.kept_until) {
    return `Its subscription has ended. Kept, stopped, with its files until `
      + `${new Date(server.kept_until * 1000).toLocaleDateString()}.`;
  }
  if (server.installing) return 'Being made. This takes a minute or two.';
  if (server.stopped_by_us && server.state !== 'running') {
    return 'Stopped by us after a report. It cannot be started.';
  }
  if (server.suspended && server.state !== 'running') {
    return 'Suspended until it is paid for. It cannot be started.';
  }
  if (server.state === 'crashed' && server.why === 'memory') {
    return 'It ran out of memory and stopped';
  }
  if (server.state !== 'running') return STATE_WORDS[server.state] || 'Stopped';
  return `Running · ${server.online || 0}${server.max ? ` of ${server.max}` : ''} `
    + `player${server.online === 1 && !server.max ? '' : 's'} online`;
}

/* Something hung from the rail: a server, or room for one. */
function hung(kind, ...kids) {
  return h('div.k-hang', h('div.k-hang-in',
    h(`article.k-ema${kind ? `.${kind}` : ''}`, h('div.k-ema-face', ...kids))));
}

function serverCard(server, repaint) {
  const state = server.installing ? 'installing' : server.state;
  const art = loaderArt(server.loader);
  return hung('',
    h('div.con-plaque-top',
      h('span.con-plaque-art', art ? h('img', { src: art, alt: '', width: 24, height: 24 })
        : icon('server', 18)),
      h('div.con-plaque-id',
        h('h3.k-ema-name', server.name),
        h('span.con-plaque-what', describe(server))),
      state === 'unknown' ? pill('not answering', 'warn',
        'We could not reach this server\'s machine just now.') : seal(state, { size: 'md' })),
    addressLine(server),
    heldPill(server) ? h('div.con-plaque-held', heldPill(server)) : null,
    h('p.con-line.tnum', stateLine(server)),
    h('div.btnrow.con-plaque-acts',
      h(`a.btn.sm${server.state === 'running' ? '.primary' : ''}`, {
        href: `#/server/${encodeURIComponent(server.server_id)}`,
      }, h('span', 'Open')),
      server.kept_until ? h('a.btn.sm', {
        href: `#/bring/${encodeURIComponent(server.server_id)}`,
      }, icon('plus', 14), h('span', 'Order again')) : null,
      ...powerButtons(server, () => setTimeout(repaint, 900))));
}

function roomCard(room, onCreate) {
  return hung('is-empty',
    h('div.con-plaque-top',
      mascot('idle', 44),
      h('div.con-plaque-id',
        h('h3.k-ema-name', 'Room for a server'),
        h('span.con-plaque-what', `${gb(room.memory_mb)}, paid for and empty`)),
      room.suspended ? suspendedPill() : null),
    h('p.con-line', room.suspended
      ? 'Suspended until it is paid for. Nothing can be made in it until then.'
      : 'Pick the loader, the Minecraft version and a name. It is built while you watch.'),
    room.suspended ? null : h('div.btnrow.con-plaque-acts',
      h('button.btn.primary.sm', { onclick: () => onCreate(room) },
        icon('plus', 14), h('span', 'Create a server'))));
}

function jobCard(job) {
  const pct = Number(job.percent);
  return h('div.con-job', { role: 'status' },
    mascot('placeblock', 44),
    h('div.con-job-words',
      h('b', job.title || 'Working'),
      h('span.muted', job.step || (job.status === 'pending' ? 'Waiting its turn' : 'Working')),
      bar(Number.isFinite(pct) ? pct : 4, 'busy')));
}

async function overview(el) {
  let timer = null;
  let gone = false;
  let watching = new Set();       // jobs seen running, to say how each ended
  leave = () => { gone = true; clearTimeout(timer); };

  const jobsBox = h('div.con-jobs');
  const grid = h('div.k-hangs.is-servers.con-grid');
  // An order still on the payment page, said once per visit to this page.
  const waitingBox = h('div.con-news');
  // A payment that was missed: what happens when, and "Pay now".
  const lateBox = h('div.con-news.cf-stack');
  api.get('/api/console/orders').then((d) => {
    const waiting = (d.orders || []).filter((o) => o.state === 'awaiting_payment');
    if (gone || !waiting.length) return;
    mount(waitingBox, h('div.note.warn',
      'You have an order that is waiting to be paid. ',
      h('a', { href: `#/order/${waiting[0].number}` }, 'Go to it')));
  }).catch(() => {});

  async function paint() {
    const [data, jobs] = await Promise.all([
      api.get('/api/console/overview'),
      api.get('/api/console/jobs').then((d) => d.items || []).catch(() => []),
    ]);
    if (gone) return;
    const active = jobs.filter(ACTIVE);
    for (const job of jobs) {
      if (!watching.has(job.id) || ACTIVE(job)) continue;
      watching.delete(job.id);
      if (job.status === 'done') toast(`${job.title}: done`, 'ok');
      else {
        toast(job.error || 'It did not finish.', 'bad',
          { title: `${job.title} did not finish`, timeout: 12000 });
      }
    }
    watching = new Set([...watching, ...active.map((j) => j.id)]);
    mount(jobsBox, ...active.map(jobCard));
    paintLate(lateBox, { after: repaint });

    const rooms = data.allowances.filter((a) => !a.used);
    const building = active.length > 0;
    if (!data.servers.length && !rooms.length) {
      grid.classList.remove('k-hangs');
      mount(grid, h('div.empty', mascot('idle', 120),
        h('h3', 'No servers yet'),
        h('p', 'Your account is ready. Order a server and it is made here, in the '
          + 'room that comes with it.'),
        h('div.btnrow.cf-centre', h('a.btn.primary', { href: '#/order' },
          hl(), icon('plus', 14), h('span', 'Order a server')))));
    } else {
      grid.classList.add('k-hangs');
      mount(grid,
        ...data.servers.map((s) => serverCard(s, repaint)),
        // While something is being made the room it is being made in is
        // still "unused" for a moment; it is not offered twice.
        ...(building ? [] : rooms.map((r) => roomCard(r, (room) => createForm(room, (id) => {
          watching.add(id);
          repaint();
        })))));
    }
    clearTimeout(timer);
    const busy = building || data.servers.some((s) => s.installing || s.state === 'starting');
    timer = setTimeout(repaint, busy ? 2000 : 15000);
  }

  function repaint() {
    if (gone) return;
    paint().catch((e) => {
      if (e?.status === 401) { route(); return; }
      clearTimeout(timer);
      timer = setTimeout(repaint, 15000);
    });
  }

  mount(el,
    h('header.con-head',
      h('div',
        h('h1.k-display.con-title', 'Your servers'),
        h('p.con-lede', 'Everything on this page is yours, and only you can see it.')),
      h('a.btn', { href: '#/order' }, icon('plus', 15), h('span', 'Order a server'))),
    lateBox, waitingBox, jobsBox, grid);
  await paint();
}

/* --- one server ----------------------------------------------- */

function startOverForm(server, after) {
  const problem = h('div');
  const picked = h('div', h('p.muted', 'Reading what can be made…'));
  const typed = h('input.inp', {
    type: 'text', autocomplete: 'off', placeholder: server.name,
    'aria-label': `Type ${server.name} to confirm`,
  });
  let picker = null;
  let busy = false;
  const { close: shut } = modal({
    title: `Start ${server.name} over?`,
    body: h('div.adm-form',
      h('div.note.bad.cf-below',
        'The server and everything in it is deleted: the world, the settings, every '
        + 'file. A new, empty one is made in its place, with the same address. '
        + 'This cannot be undone.'),
      picked,
      field(`Type ${server.name} to confirm`, typed),
      problem),
    footer: h('div.btnrow',
      h('button.btn.ghost', { onclick: () => shut() }, h('span', 'Cancel')),
      h('button.btn.danger', {
        onclick: async () => {
          if (busy || !picker) return;
          busy = true;
          try {
            const made = await api.post(
              `/api/console/servers/${encodeURIComponent(server.server_id)}/start-over`,
              { confirm: typed.value, name: server.name, ...picker.value() });
            shut();
            after(made.job_id);
          } catch (e) {
            mount(problem, h('div.cfg-refusal', { role: 'alert' },
              e?.message || 'That did not work.'));
          } finally { busy = false; }
        },
      }, hl(), h('span', 'Delete it and start over'))),
  });
  catalogue().then((items) => {
    if (!items.length) throw new Error('nothing');
    picker = kindPicker(items, server);
    mount(picked, ...picker.fields);
  }).catch(() => {
    mount(picked, h('div.cfg-refusal', { role: 'alert' },
      'The list of server kinds could not be read just now. Close this and try again '
      + 'in a minute.'));
  });
}

function tile(label, value, sub) {
  return h('div.kpi', h('div.lbl', label), h('div.v.tnum', value), sub && h('div.sub', sub));
}

/* What memory last did to this server, for a day after it happened: it was
   restarted just before it ran out, or it ran out and was stopped
   (agent/memory.py). Said in terms of what its owner can do about it -- a
   customer cannot change how the memory is split, and is never told to. */
const MEMORY_NEWS_FOR = 24 * 3600;

function memoryNote(stats, server) {
  const event = stats?.memory_event;
  if (!event || !event.at || Date.now() / 1000 - event.at > MEMORY_NEWS_FOR) return null;
  const when = ago(event.at);
  const killed = event.kind === 'kill';
  const lowered = event.heap_after_mb && event.heap_before_mb
    && event.heap_after_mb < event.heap_before_mb;
  const words = [
    killed
      ? `It used more than its ${gb(event.limit_mb || server.memory_mb)} ${when} and was `
        + `stopped. ${stats.running ? 'It was started again by itself.' : ''}`
      : `It was almost out of memory ${when}, so it was saved and restarted before `
        + 'anything could be lost.',
    lowered
      ? `Of its ${gb(event.limit_mb || server.memory_mb)}, the game now gets `
        + `${gb(event.heap_after_mb)} (it had ${gb(event.heap_before_mb)}): the rest is `
        + 'what Java itself needs, and it needed more.'
      : '',
    event.at_floor
      ? 'What this server runs needs more memory than it has. Fewer or lighter mods and '
        + 'plugins, a shorter view distance, or a bigger server would stop this happening.'
      : '',
  ].filter(Boolean).join(' ');
  return h(`div.note.${killed ? 'bad' : 'warn'}`, { role: 'status' },
    h('b', killed ? 'This server ran out of memory' : 'Restarted to free memory'), words);
}

/* The line under the memory figure: what the server has in all, how much
   of that is the game's (Java's heap), and how full that is. */
function memoryLine(stats, server) {
  const heap = stats?.memory;
  const parts = [`of ${gb(server.memory_mb)}`];
  if (stats?.running && stats.heap_max) parts.push(`${gbOf(stats.heap_max)} for the game`);
  if (heap?.heap_percent != null) parts.push(`heap ${Math.round(heap.heap_percent)}% full`);
  return parts.join(' · ');
}

async function serverView(el, id, tab = 'overview') {
  let timer = null;
  let gone = false;
  let pane = null;
  let tool = null;
  let server = null;
  leave = () => { gone = true; clearTimeout(timer); pane?.dispose(); tool?.dispose?.(); };

  const path = `/api/console/servers/${encodeURIComponent(id)}`;
  try {
    server = (await api.get(path)).server;
  } catch (e) {
    if (e?.status !== 404) throw e;
    mount(el, h('div.empty', mascot('shake', 110),
      h('h3', 'No such server'),
      h('p', 'There is no server of yours at that address.'),
      h('div.btnrow.cf-centre',
        h('a.btn.primary', { href: '#/' }, hl(), h('span', 'Your servers')))));
    return;
  }
  const may = (what) => (server.may || []).includes(what);

  const head = h('div.con-head');
  const news = h('div.con-news');
  // This server's missed payment, if it has one, with "Pay now".
  const late = h('div.con-news.cf-stack');
  // ...or, kept after its subscription ended, until when, and "Order again".
  const owed = () => (server.stopped_by_us ? mount(late, stoppedNote(server))
    : server.kept_until ? mount(late, keptNote(server, go))
      : paintLate(late, { server: id, after: soon }));
  const tiles = h('div.kpis');
  const paneBox = h('div.con-pane');
  const tabsBox = h('nav.con-servertabs', { 'aria-label': 'This server' });
  const toolBox = h('div.con-toolbox');
  const ctx = toolsCtx(server, {
    go,
    reload: async () => {
      server = (await api.get(path)).server;
      ctx.server = server;
      paintHead();
    },
  });

  function paintHead() {
    const state = server.installing ? 'installing' : server.state;
    mount(head,
      h('div',
        h('h2', server.name, ' ',
          state === 'unknown' ? pill('not answering', 'warn') : seal(state, { size: 'sm' }),
          heldPill(server)),
        h('p.con-line', describe(server), ' · ', addressLine(server))),
      h('div.btnrow', ...(may('server.power')
        ? powerButtons(server, soon, { all: may('server.kill') }) : [])));
  }

  function paintTiles(stats) {
    const running = !!stats?.running;
    mount(news, memoryNote(stats, server));
    mount(tiles,
      tile('Players', running ? `${stats.online || 0}${stats.max ? ` / ${stats.max}` : ''}` : '—',
        running ? 'online now' : 'not running'),
      tile('CPU', running && stats.cpu != null ? `${Math.round(stats.cpu)}%` : '—',
        'of what this server may use'),
      tile('Memory', running && stats.mem != null ? gbOf(stats.mem) : '—',
        memoryLine(stats, server)),
      tile('Up for', running && stats.uptime_s ? duration(stats.uptime_s) : '—',
        server.created ? `made ${ago(server.created)}` : ''));
  }

  async function tick() {
    if (gone) return;
    try {
      const [fresh, stats] = await Promise.all([
        api.get(path).then((d) => d.server),
        api.get(`/api/instances/${encodeURIComponent(id)}/stats`).catch(() => null),
      ]);
      if (gone) return;
      const was = server.state;
      const held = `${!!server.suspended}${!!server.stopped_by_us}`;
      server = fresh;
      ctx.server = fresh;
      paintHead();
      paintTiles(stats);
      if (held !== `${!!server.suspended}${!!server.stopped_by_us}`) owed();
      if (was !== server.state) pane?.onRunningChanged(server.state === 'running');
    } catch (e) {
      if (e?.status === 401 || e?.status === 404) { route(); return; }
    }
    clearTimeout(timer);
    const moving = server.installing || server.state === 'starting';
    timer = setTimeout(tick, moving ? 2000 : 6000);
  }
  function soon() {
    clearTimeout(timer);
    timer = setTimeout(tick, 900);
  }

  // The tabs: a tab whose permission the customer lacks is not drawn; the
  // server's tools wait while it is being made, and stay shut while it is
  // stopped by us (views/console/server.js).
  const tabs = serverTabs(server).filter((t) => !t.needs || may(t.needs));
  const open = tabs.find((t) => t.key === tab) || tabs[0];
  mount(tabsBox, ...tabs.map((t) => h('a.con-tab', {
    href: `#/server/${encodeURIComponent(id)}${t.key === 'overview' ? '' : `/${t.key}`}`,
    'aria-current': t === open ? 'page' : null,
  }, icon(t.icon, 14), h('span', t.label))));

  const overview = open.key === 'overview';
  mount(el,
    h('a.con-back', { href: '#/' }, icon('arrowLeft', 14), h('span', 'Your servers')),
    head, late, news, tabsBox,
    overview ? tiles : null,
    overview ? h('div.panel',
      h('header', icon('terminal', 15), h('h3', 'Console')),
      h('div.pad', paneBox)) : null,
    overview ? h('div.panel',
      h('header', icon('chat', 15), h('h3', 'Support')),
      h('div.pad',
        h('p.con-line', 'Something wrong, or not sure how to do something? Ask us. If you '
          + 'want, you can let support into this server from the ticket, for as long as you '
          + 'choose; everything they do there is written down.'),
        h('div.btnrow',
          h('a.btn.sm', { href: `#/support/new/${encodeURIComponent(id)}` },
            hl(), icon('chat', 14), h('span', 'Ask support')),
          h('a.btn.ghost.sm', { href: '#/support/log' },
            hl(), icon('log', 14), h('span', 'What support did'))))) : null,
    overview ? null : toolBox);
  paintHead();
  paintTiles(null);
  owed();

  if (!overview) {
    if (open.tools && server.stopped_by_us) {
      mount(toolBox, heldNote());
    } else if (open.tools && server.installing) {
      mount(toolBox, h('p.muted', 'This opens once the server has been made.'));
    } else {
      mount(toolBox, loadingFox('Opening'));
      try {
        tool = await openTab(open.key, ctx, {
          server, catalogue, kindPicker,
          // Starting over needs the room a kept server no longer has, and is
          // not for a server we stopped after a report.
          startOver: () => startOverForm(server, () => {
            toast('Starting over. The new server appears on your servers page.', 'ok');
            go('#/');
          }),
          after: () => ctx.reload().catch(() => {}),
        });
      } catch (e) {
        if (gone) return;
        mount(toolBox, h('div.note.bad', e?.message || 'That could not be opened.'));
        tool = null;
      }
      if (gone) { tool?.dispose?.(); return; }
      if (tool) mount(toolBox, open.tools && ctx.readOnly ? readOnlyNote() : null, tool.node);
    }
    await tick();
    return;
  }

  if (may('console.read') && !server.installing) {
    const { render } = await import('./tab-console.js');
    if (gone) return;
    pane = await render({ id, running: server.state === 'running', customer: true });
    if (gone) { pane.dispose(); return; }
    mount(paneBox, pane.node);
  } else {
    mount(paneBox, h('p.muted', server.installing
      ? 'The console opens once the server has been made.' : 'Not available.'));
  }
  await tick();
}

/* --- the account ---------------------------------------------- */

function deviceName(agent) {
  const text = String(agent || '');
  const browser = /Edg\//.test(text) ? 'Edge' : /OPR\//.test(text) ? 'Opera'
    : /Firefox\//.test(text) ? 'Firefox' : /Chrome\//.test(text) ? 'Chrome'
      : /Safari\//.test(text) ? 'Safari' : '';
  const system = /Windows/.test(text) ? 'Windows' : /Android/.test(text) ? 'Android'
    : /iPhone|iPad|iOS/.test(text) ? 'iPhone or iPad' : /Mac OS X|Macintosh/.test(text) ? 'Mac'
      : /Linux/.test(text) ? 'Linux' : '';
  if (browser && system) return `${browser} on ${system}`;
  return browser || system || 'A browser';
}

async function accountView(el) {
  const user = session.user || {};
  const devicesBox = h('div');

  async function paintDevices() {
    let items = [];
    try {
      items = (await api.get('/api/auth/devices')).items || [];
    } catch (e) {
      mount(devicesBox, h('p.muted', e?.message || 'Could not read that.'));
      return;
    }
    const others = items.filter((d) => !d.current);
    mount(devicesBox,
      h('ul.con-devices', ...items.map((d) => h('li',
        icon('monitor', 16),
        h('div',
          h('b', deviceName(d.agent)),
          d.current ? pill('this one', 'ok') : null,
          h('div.muted', `Signed in ${ago(d.created)}`
            + (d.last_seen ? ` · last used ${ago(d.last_seen)}` : '')
            + (d.ip ? ` · ${d.ip}` : ''))),
        d.current ? null : h('button.btn.ghost.sm', {
          onclick: async () => {
            try {
              await api.del(`/api/auth/devices/${encodeURIComponent(d.id)}`);
              toast('That device is signed out', 'ok');
            } catch (e) { toastError(e, 'It could not be signed out'); }
            paintDevices();
          },
        }, hl(), h('span', 'Sign out'))))),
      others.length > 1 ? h('div.btnrow.cf-gap',
        h('button.btn.ghost.sm', {
          onclick: async () => {
            try {
              const done = await api.post('/api/auth/devices/end-others');
              toast(`${done.ended} other device${done.ended === 1 ? '' : 's'} signed out`, 'ok');
            } catch (e) { toastError(e, 'They could not be signed out'); }
            paintDevices();
          },
        }, hl(), h('span', 'Sign out everywhere else'))) : null);
  }

  const problem = h('div');
  const current = passwordBox('Current password', 'current-password', 'current-password');
  const next = passwordBox('New password', 'new-password', 'new-password');
  const again = passwordBox('New password again', 'new-password', 'confirm-password');
  const save = h('button.btn.primary.sm', { type: 'submit' }, hl(), h('span', 'Change it'));
  const passwordForm = h('form.con-form', {
    onsubmit: async (e) => {
      e.preventDefault();
      mount(problem);
      if (next.value !== again.value) {
        mount(problem, h('div.cfg-refusal', { role: 'alert' },
          'The two new passwords do not match.'));
        return;
      }
      save.classList.add('busy');
      try {
        await api.post('/api/auth/password', { current: current.value, password: next.value });
        current.value = next.value = again.value = '';
        toast('Password changed. Every other device was signed out.', 'ok');
        paintDevices();
      } catch (ex) {
        mount(problem, h('div.cfg-refusal', { role: 'alert' },
          ex?.message || 'That did not work.'));
      } finally { save.classList.remove('busy'); }
    },
  },
    field('Email address', knownAddress(user.email || '')),
    field('Current password', current),
    field('New password', next, 'At least 10 characters.'),
    field('New password again', again),
    problem,
    h('div.btnrow', save));

  mount(el,
    h('div.cfg-head', h('div',
      h('h2', 'Your account'),
      h('p.muted', user.email ? `You sign in as ${user.email}.` : ''))),
    h('div.cfg-list',
      h('div.panel',
        h('header', icon('key', 15), h('h3', 'Password')),
        h('div.pad', passwordForm)),
      h('div.panel',
        h('header', icon('monitor', 15), h('h3', 'Where you are signed in')),
        h('div.pad',
          h('p.con-line.muted', 'Every browser that is signed in to your account. Sign out '
            + 'any you do not recognise, then change your password.'),
          devicesBox))));
  await paintDevices();
}
