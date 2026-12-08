/* ============================================================
   auth — who is signed in, and what the interface may offer.

   The gate is the SERVER. Everything here is about not showing
   somebody a button that will only tell them no: the middleware
   in main.py is what actually refuses, and this file could be
   deleted without opening a single hole.

   That order matters. A front end that hides a control is a
   courtesy; a front end that is the only thing stopping an
   action is a decoration over an open door.
   ============================================================ */

import {
  h, hl, icon, api, mount, clear, toast, toastError, mascot, brand, toriiArt, petalsArt,
} from './core.js';

export const session = {
  authenticated: false,
  user: null,
  defaultPasswordInUse: false,
  roles: {},
  sessionDays: 30,
  // Which address this page was served at (app/surfaces.py). A session
  // belongs to one of them and is not a session at any other.
  door: 'panel',
  // A new install with no accounts: the panel asks for the setup code from
  // the server's log instead of a sign-in.
  setupRequired: false,
  // Signed in at an address that does nothing until two-factor sign-in is
  // on (config, dashboard, support): the page shows the setup and no more.
  twoFactorRequired: false,
};

const listeners = new Set();
export function onSession(fn) { listeners.add(fn); return () => listeners.delete(fn); }
function emit() { listeners.forEach((fn) => { try { fn(); } catch (e) { console.error(e); } }); }

export async function refreshSession() {
  try {
    const data = await api.get('/api/auth/session');
    session.authenticated = !!data.authenticated;
    session.user = data.user || null;
    session.defaultPasswordInUse = !!data.default_password_in_use;
    session.roles = data.roles || {};
    session.sessionDays = data.session_days || 30;
    session.door = data.door || 'panel';
    session.setupRequired = !!data.setup_required;
    session.twoFactorRequired = !!data.two_factor_required;
  } catch {
    // An unreachable server is not the same as a rejected session, and
    // guessing "signed out" here would throw somebody back to the login
    // screen every time the container restarts under them.
    session.authenticated = false;
    session.user = null;
  }
  emit();
  return session;
}

/* What the signed-in user may do. Both of these answer FALSE when nobody
   is signed in, so a screen that renders before the session lands shows
   the smaller version rather than flashing controls and taking them
   away. */
export const may = (permission, serverId) => {
  if (!session.user) return false;
  if ((session.user.permissions || []).includes(permission)) return true;
  // A per-server grant (Gate › Keepers) adds permissions on that one server
  // on top of the role -- a guest can run the server they were given.
  return !!serverId
    && (session.user.server_permissions?.[serverId] || []).includes(permission);
};

export const isAdmin = () => !!session.user && session.user.is_admin;

export function inScope(serverId) {
  const scope = session.user?.scope;
  if (!session.user) return false;
  if (session.user.is_admin || scope?.all) return true;
  if (session.user.server_permissions?.[serverId]) return true;
  return (scope?.servers || []).includes(serverId);
}

export async function logout() {
  try { await api.post('/api/auth/logout'); } catch { /* going anyway */ }
  session.authenticated = false;
  session.user = null;
  emit();
  location.reload();
}

/* --- the gate -------------------------------------------------
   The sign-in is the first thing anybody sees of an address, so it
   is a page and not a box: the torii and the falling petals on one
   side, the form on the other. Every address uses the same one. */

const DOOR_NAMES = {
  panel: 'House panel', console: 'Console', config: 'Config',
  dash: 'Dashboard', support: 'Support',
};

/* The gate itself, without a form. The panel's sign-in fills it below; the
   console's own screens (views/console.js) fill it with theirs. `fill` may
   be called again to put another form in the same place.
   `name` is the brand over the door; `door` the word under it. */
export function gateFrame({ mode = 'login', name = 'Kitsuden Hosting', door = '',
  title = 'Sign in' } = {}) {
  const node = h('div#gate.k-gate', { 'data-mode': mode });
  const fox = mascot('wave', 64, { cls: 'gate-fox' });
  const look = (which) => { fox.dataset.mascot = which; };
  const head = h('h1.k-display.gate-title', title);
  const sub = h('p.gate-sub');
  const said = h('div.gate-said');
  const slot = h('div.gate-slot');
  const foot = h('p.gate-foot');
  mount(node,
    h('div.k-gate-art',
      petalsArt(),
      toriiArt('k-torii gate-torii'),
      h('div.gate-art-words',
        brand(door || DOOR_NAMES[session.door] || '', { full: name }),
        h('p.k-display.gate-art-line', 'Past this gate, your servers are waiting.'))),
    h('div.k-gate-form',
      h('div.k-gate-card.gate-box',
        h('div.gate-head', fox, h('div.gate-head-words', head, sub)),
        said, slot, foot)));
  return {
    node, slot, look,
    /* Something everyone at this door is told before they sign in:
       maintenance, an announcement. Nothing, and the space closes. */
    say(notice) { mount(said, notice || null); },
    fill({ title: t, line, form, footer } = {}) {
      if (t !== undefined) head.textContent = t;
      if (line !== undefined) mount(sub, line);
      if (form !== undefined) mount(slot, form);
      if (footer !== undefined) mount(foot, ...[].concat(footer ?? []));
    },
    shake() {
      node.classList.remove('shaking');
      void node.offsetWidth;                 // restart, not resume
      node.classList.add('shaking');
    },
  };
}

export function loginScreen({ onSignedIn, mustChangeFor = null, setup = false } = {}) {
  const changing = !!mustChangeFor;
  const frame = gateFrame({ mode: changing ? 'change' : setup ? 'setup' : 'login' });
  const { node } = frame;

  const err = h('div.gate-err', { role: 'alert', hidden: true });
  const user = h('input.inp', {
    type: 'text', name: 'username', autocomplete: 'username',
    'data-keep': 'gate-user', placeholder: 'Username',
    'aria-label': 'Username', autocapitalize: 'none', spellcheck: 'false',
  });
  const pass = h('input.inp', {
    type: 'password', name: 'password',
    autocomplete: changing ? 'current-password' : 'current-password',
    'data-keep': 'gate-pass', placeholder: 'Password', 'aria-label': 'Password',
  });
  const next = h('input.inp', {
    type: 'password', name: 'new-password', autocomplete: 'new-password',
    'data-keep': 'gate-next', placeholder: 'New password',
    'aria-label': 'New password',
  });
  const again = h('input.inp', {
    type: 'password', name: 'confirm-password', autocomplete: 'new-password',
    'data-keep': 'gate-again', placeholder: 'New password again',
    'aria-label': 'Confirm the new password',
  });

  // First run, when the install ships no account: the code from the
  // server's log, and the name and password the owner wants.
  const code = h('input.inp', {
    type: 'text', name: 'setup-code', autocomplete: 'off',
    placeholder: 'Setup code', 'aria-label': 'The setup code from the server log',
    autocapitalize: 'none', spellcheck: 'false',
  });

  const submit = h('button.btn.primary.block', { type: 'submit' },
    hl(), h('span', changing ? 'Set it and continue'
      : setup ? 'Create the owner account' : 'Sign in'));

  /* The mascot at the gate says what is happening without a word: waving
     while it waits, running while the password is checked, hurt when it
     was wrong, shaking its head when the account is locked. */
  const { look } = frame;

  const fail = (message, locked = false) => {
    err.textContent = message;
    err.hidden = false;
    look(locked ? 'shake' : 'hurt');
    frame.shake();
  };

  const enter = (data) => {
    node.classList.add('opening', 'is-opening');
    look('celebrate');
    // Let the rope finish parting before the app replaces the screen.
    // 520ms is the length of the animation; if the timeline is stalled
    // the timer still fires, so this cannot strand anybody.
    setTimeout(() => {
      onSignedIn?.(data.user);
      if (typeof data.recovery_left === 'number') {
        toast(`Signed in with a recovery code. ${data.recovery_left} left -- make new `
          + 'ones in Settings if that is running low.', data.recovery_left <= 2 ? 'warn' : 'ok',
        { title: 'Recovery code used', timeout: 9000 });
      }
    }, 520);
  };

  /* The second step. The password step answered with a challenge rather
     than a session; this trades it and a code for the session. One field
     takes either the six digits from the app or a recovery code. */
  function codeStep(challenge) {
    let recovery = false;
    const code = h('input.inp.code-inp', {
      type: 'text', name: 'one-time-code', autocomplete: 'one-time-code',
      inputmode: 'numeric', maxlength: 11, placeholder: '123 456',
      'aria-label': 'The six-digit code from your authenticator app',
      autocapitalize: 'none', spellcheck: 'false',
    });
    const go = h('button.btn.primary.block', { type: 'submit' }, hl(), h('span', 'Check the code'));
    const swap = h('button.linkish', {
      type: 'button',
      onclick: () => {
        recovery = !recovery;
        code.value = '';
        code.inputMode = recovery ? 'text' : 'numeric';
        code.placeholder = recovery ? 'abcde-fghjk' : '123 456';
        code.setAttribute('aria-label', recovery ? 'One of your recovery codes'
          : 'The six-digit code from your authenticator app');
        swap.textContent = recovery ? 'Use the authenticator app instead'
          : 'Use a recovery code instead';
        code.focus();
      },
    }, 'Use a recovery code instead');
    const back = h('button.linkish', {
      type: 'button', onclick: () => { mount(slot, form); look('wave'); pass.value = ''; pass.focus(); },
    }, 'Start again');
    const step = h('form.gate-form', {
      onsubmit: async (e) => {
        e.preventDefault();
        err.hidden = true;
        go.classList.add('busy');
        look('run');
        try {
          const data = await api.post('/api/auth/login/2fa',
            { challenge, code: code.value.trim() });
          enter(data);
        } catch (ex) {
          go.classList.remove('busy');
          fail(ex.message || 'That code did not work.', ex.status === 429);
          code.select();
          if (ex.status === 401 && /expired|not valid/i.test(ex.message || '')) {
            setTimeout(() => back.click(), 1600);
          }
        }
      },
    },
      h('p.gate-step', icon('shieldCheck', 15),
        h('span', 'Two-factor sign-in is on for this account. Type the code your '
          + 'authenticator app shows now.')),
      code, err, go,
      h('div.gate-links', swap, back));
    mount(slot, step);
    look('nod');
    setTimeout(() => code.focus(), 40);
  }

  async function signIn(e) {
    e.preventDefault();
    err.hidden = true;
    submit.classList.add('busy');
    look('run');
    try {
      const body = { username: user.value.trim(), password: pass.value };
      const data = await api.post('/api/auth/login', body);
      submit.classList.remove('busy');
      if (data.two_factor) { codeStep(data.challenge); return; }
      enter(data);
    } catch (ex) {
      submit.classList.remove('busy');
      fail(ex.message || 'That did not work.', ex.status === 429);
      pass.value = '';
      pass.focus();
    }
  }

  async function change(e) {
    e.preventDefault();
    err.hidden = true;
    if (next.value !== again.value) {
      fail('The two new passwords do not match.');
      again.focus();
      return;
    }
    submit.classList.add('busy');
    try {
      await api.post('/api/auth/password', {
        current: pass.value, password: next.value,
      });
      node.classList.add('opening', 'is-opening');
      look('celebrate');
      setTimeout(() => onSignedIn?.(null), 520);
    } catch (ex) {
      submit.classList.remove('busy');
      fail(ex.message || 'That did not work.');
    }
  }

  async function setUp(e) {
    e.preventDefault();
    err.hidden = true;
    if (next.value !== again.value) {
      fail('The two passwords do not match.');
      again.focus();
      return;
    }
    submit.classList.add('busy');
    look('run');
    try {
      const data = await api.post('/api/auth/setup', {
        code: code.value.trim(), username: user.value.trim(), password: next.value,
      });
      submit.classList.remove('busy');
      enter(data);
    } catch (ex) {
      submit.classList.remove('busy');
      fail(ex.message || 'That did not work.');
    }
  }

  const form = setup
    ? h('form.gate-form', { onsubmit: setUp }, code, user, next, again, err, submit)
    : h('form.gate-form', { onsubmit: changing ? change : signIn },
      changing ? null : user,
      pass,
      changing ? next : null,
      changing ? again : null,
      err,
      submit);
  // The form's place on the card: the code step replaces it there.
  const { slot } = frame;

  if (changing) {
    pass.placeholder = 'Current password';
    pass.setAttribute('aria-label', 'Current password');
  }
  if (setup) {
    next.placeholder = 'Password';
    next.setAttribute('aria-label', 'Password');
    again.placeholder = 'Password again';
    again.setAttribute('aria-label', 'Confirm the password');
  }

  frame.fill({
    line: changing
      ? `Set a password for ${mustChangeFor}. This one cannot be skipped.`
      : setup ? 'A new install. Make the owner account.'
        : 'Every server, and the tools that run them, are behind this gate.',
    title: changing ? 'Set a password' : setup ? 'Set up' : 'Sign in',
    form,
    footer: changing
      ? ['At least 10 characters. It cannot be the default.']
      : setup ? [
        'The setup code was printed in the server log when the panel started. ',
        h('br'),
        'The password needs at least 10 characters.']
        : [
          'No account? There is no sign-up here: an admin makes accounts. ',
          h('br'),
          'Forgotten it? An admin can set you a new one.'],
  });

  // Focus the first thing you would type in, once the screen exists.
  setTimeout(() => (changing ? pass : setup ? code : user).focus(), 60);
  return node;
}
