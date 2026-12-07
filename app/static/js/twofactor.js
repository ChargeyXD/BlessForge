/* ============================================================
   twofactor — setting up two-factor sign-in, and looking after
   it, on whichever address the account is signed in at.

   Two pieces:

     * `twoFactorSetup` is the walk from "off" to "on": the
       password again, a code to scan (or a key to type), the six
       digits typed back, and the recovery codes, shown once. The
       config, dashboard and support addresses put it in front of
       everything else for an account that has it off, because
       they do nothing for such an account (app/surfaces.py
       TWO_FACTOR_DOORS). The panel offers it under Settings.
     * `twoFactorPanel` is the card for an account's own settings:
       whether it is on, new recovery codes, turning it off.

   Nothing here styles anything: the `tf-` and shared classes
   are in shrine.css.
   ============================================================ */

import { h, hl, mount, icon, api, field, modal, toast, toastError, pill, ago } from './core.js';

const button = (label, onclick, kind = '') => h(`button.btn${kind ? `.${kind}` : ''}`,
  { type: 'button', onclick }, hl(), h('span', label));

const grouped = (secret) => String(secret || '').replace(/(.{4})/g, '$1 ').trim();

function passwordInput(label = 'Your password') {
  const input = h('input.inp', { type: 'password', autocomplete: 'current-password' });
  const node = field(label, input);
  node.input = input;
  return node;
}

function codeInput(help) {
  const input = h('input.inp.cf-code', {
    type: 'text', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 32,
  });
  const node = field('Code from your authenticator app', input, help);
  node.input = input;
  return node;
}

/* The codes to keep, and a way to take them away. */
function recoveryCodes(codes) {
  const text = codes.join('\n');
  return h('div.tf-steps',
    h('p.cf-sub', 'Each of these signs you in once if you lose the phone. They are '
      + 'shown this once: keep them somewhere that is not the phone.'),
    h('ul.tf-codes', ...codes.map((c) => h('li', c))),
    h('div.btnrow', button('Copy them', async () => {
      try { await navigator.clipboard.writeText(text); toast('Copied', 'ok'); } catch {
        toast('Select them and copy by hand.', 'warn');
      }
    }, 'sm')));
}

/* The walk. `onDone` runs once two-factor is on and the codes have been
   seen; `intro` is a line said above the first step. */
export function twoFactorSetup({ onDone, intro } = {}) {
  const node = h('div.tf-steps');
  const problem = h('div');
  const say = (e) => mount(problem, h('div.cfg-refusal', { role: 'alert' },
    e?.message || 'That did not work.'));

  const finish = (codes) => {
    mount(node, recoveryCodes(codes),
      h('div.btnrow', button('I have saved them', () => onDone?.(), 'primary')));
  };

  const scan = (setup) => {
    const code = codeInput('The six digits it shows for this account now.');
    let busy = false;
    const send = async () => {
      if (busy) return;
      busy = true;
      mount(problem);
      try {
        const done = await api.post('/api/auth/2fa/enable', { code: code.input.value.trim() });
        finish(done.recovery_codes || []);
      } catch (e) { say(e); code.input.select(); } finally { busy = false; }
    };
    mount(node,
      h('p.cf-sub', 'Scan this with an authenticator app (Aegis, Google Authenticator, '
        + '1Password and the like), or type the key into it.'),
      setup.qr_svg ? h('img.tf-qr', {
        alt: 'The code to scan with an authenticator app',
        src: `data:image/svg+xml;base64,${btoa(setup.qr_svg)}`,
      }) : null,
      h('code.tf-key', grouped(setup.secret)),
      h('form', { onsubmit: (e) => { e.preventDefault(); send(); } }, code, problem,
        h('div.btnrow', button('Turn it on', send, 'primary'))));
    code.input.focus();
  };

  const start = () => {
    const password = passwordInput('Your password, once more');
    let busy = false;
    const send = async () => {
      if (busy) return;
      busy = true;
      mount(problem);
      try {
        scan(await api.post('/api/auth/2fa/setup', { password: password.input.value }));
      } catch (e) { say(e); } finally { busy = false; }
    };
    mount(node,
      intro ? h('p.cf-sub', intro) : null,
      h('form', { onsubmit: (e) => { e.preventDefault(); send(); } }, password, problem,
        h('div.btnrow', button('Continue', send, 'primary'))));
  };

  start();
  return node;
}

/* A dialog that asks for the password and a code, for the two things that
   need both: new recovery codes, and turning two-factor off. */
function withBoth({ title, lead, label, danger, send, after }) {
  const password = passwordInput();
  const code = codeInput('Or one of your recovery codes.');
  const problem = h('div');
  let busy = false;
  const go = async () => {
    if (busy) return;
    busy = true;
    try {
      const answer = await send(password.input.value, code.input.value.trim());
      sheet.close();
      after(answer);
    } catch (e) {
      mount(problem, h('div.cfg-refusal', { role: 'alert' }, e?.message || 'That did not work.'));
    } finally { busy = false; }
  };
  const sheet = modal({
    title,
    body: h('form.adm-form', { onsubmit: (e) => { e.preventDefault(); go(); } },
      h('p.cf-sub', lead), password, code, problem),
    footer: h('div.btnrow',
      button('Cancel', () => sheet.close(), 'ghost'),
      button(label, go, danger ? 'danger' : 'primary')),
  });
}

/* The card for an account's own settings page. */
export function twoFactorPanel() {
  const body = h('div.pad');
  const paint = async () => {
    let status;
    try { status = await api.get('/api/auth/2fa'); } catch (e) {
      mount(body, h('div.note.bad', e.message));
      return;
    }
    if (!status.enabled) {
      mount(body,
        h('p.cf-sub', 'A second step when you sign in: a code from an app on your '
          + 'phone, as well as your password. The config, dashboard and support '
          + 'addresses do not open without it.'),
        h('div.btnrow', button('Turn it on', () => {
          const sheet = modal({
            title: 'Two-factor sign-in',
            body: h('div.adm-form', twoFactorSetup({
              onDone: () => { toast('Two-factor sign-in is on', 'ok'); sheet.close(); },
            })),
            onClose: paint,
          });
        }, 'primary')));
      return;
    }
    mount(body,
      h('p.cf-sub', `On since ${ago(status.enabled_at)}. `
        + `${status.recovery_left} recovery ${status.recovery_left === 1 ? 'code' : 'codes'} left.`),
      h('div.btnrow',
        button('New recovery codes', () => withBoth({
          title: 'New recovery codes',
          lead: 'The old ones stop working.', label: 'Make new ones',
          send: (password, code) => api.post('/api/auth/2fa/recovery', { password, code }),
          after: (a) => {
            const sheet = modal({
              title: 'Your new recovery codes',
              body: h('div.adm-form', recoveryCodes(a.recovery_codes || [])),
              footer: h('div.btnrow', button('I have saved them', () => sheet.close(), 'primary')),
              onClose: paint,
            });
          },
        }), 'sm'),
        button('Turn it off', () => withBoth({
          title: 'Turn two-factor sign-in off',
          lead: 'Your password alone will sign you in again, and the config, dashboard '
            + 'and support addresses will ask you to set this up before they open.',
          label: 'Turn it off', danger: true,
          send: (password, code) => api.post('/api/auth/2fa/disable', { password, code }),
          after: () => { toast('Two-factor sign-in is off', 'warn'); paint(); },
        }), 'sm ghost')));
  };
  paint().catch(toastError);
  return h('div.panel',
    h('header', icon('shield', 15), h('h3', 'Two-factor sign-in'),
      h('span.sp', pill('recommended', 'ghost'))),
    body);
}
