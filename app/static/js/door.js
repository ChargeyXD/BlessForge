/* ============================================================
   door — the way in to the console's, config's, the
   dashboard's and support's addresses. The home address has a page of its own
   (home.js) and never loads this one.

   Each address is its own front door with its own sign-in and
   its own session (app/surfaces.py). Until the interface behind
   one exists, this is what answers there: the sign-in for that
   door, and a plain statement of who is signed in. It is enough
   to see that a session at one address is not a session at the
   next, which is the point of having separate addresses.

   The config address has its first screens: the machines' memory, and
   customers and the room each has been given (views/config.js). The
   console has all of its own (views/console.js), and so have the
   dashboard (views/dash.js) and support (views/support.js).

   The panel address never serves this; it has the full shell.
   ============================================================ */

import { h, hl, mount, mascot, applyTheme, readTheme } from './core.js';
import { session, refreshSession, loginScreen, logout, gateFrame } from './auth.js';

const DOORS = {
  console: ['Your servers', ''],
  config: ['Configuration', 'Memory, and later plans, prices and payment settings.'],
  dash: ['Dashboard', 'Every sold server, the machines, revenue and alerts.'],
  support: ['Support', 'Customers\' tickets, and their servers when they let support in.'],
};

const main = document.getElementById('door');

function card(title, line, ...more) {
  return h('div.sp-wrap', h('div.empty',
    mascot('idle', 120),
    h('h3', title),
    h('p', line),
    ...more));
}

async function paint() {
  await refreshSession();
  const [title, line] = DOORS[session.door] || ['BlessForge', 'There is nothing at this address.'];
  document.title = `${title} · BlessForge`;

  if (!DOORS[session.door]) {
    mount(main, card(title, line));
    return;
  }
  if (session.door === 'console') {
    // A customer's address has its own screens from the first one on: an
    // email address instead of a username, asking for an account, and the
    // pages an emailed link opens.
    const { consoleDoor } = await import('./views/console.js');
    await consoleDoor(main);
    return;
  }
  const changing = session.authenticated && session.user?.must_change_password;
  if (!session.authenticated || changing) {
    mount(main, loginScreen({
      mustChangeFor: changing ? session.user.username : null,
      onSignedIn: paint,
    }));
    return;
  }
  const who = session.user.display || session.user.username;
  if (session.twoFactorRequired) {
    // The business addresses do nothing for an account without two-factor
    // sign-in except let it be set up, so that is the whole page until it is.
    const { twoFactorSetup } = await import('./twofactor.js');
    const frame = gateFrame({ mode: 'change', title: 'One more step' });
    frame.fill({
      line: `Signed in as ${who}. This address opens once two-factor sign-in is on.`,
      form: twoFactorSetup({
        intro: 'It takes a minute and an authenticator app on your phone.',
        onDone: paint,
      }),
      footer: h('button.btn.ghost.sm', { onclick: async () => { await logout(); } },
        hl(), h('span', 'Sign out')),
    });
    mount(main, frame.node);
    return;
  }
  if (session.door === 'dash') {
    // How the business is doing, read only: sections by role.
    const { dashView } = await import('./views/dash.js');
    await dashView(main, { who, signOut: async () => { await logout(); } });
    return;
  }
  if (session.door === 'support') {
    // Customers' tickets, and a customer's server under their grant.
    const { supportView } = await import('./views/support.js');
    await supportView(main, { who, signOut: async () => { await logout(); } });
    return;
  }
  if (session.door === 'config') {
    // The first of the owner's screens: the machines' memory. Loaded only
    // here, after signing in.
    const { configView } = await import('./views/config.js');
    await configView(main, { who, signOut: async () => { await logout(); } });
    return;
  }
  mount(main, card(title, line,
    h('p.muted', `Signed in as ${who}, at this address only.`),
    h('div.btnrow.cf-centre.cf-gap',
      h('button.btn.ghost', {
        onclick: async () => { await logout(); },
      }, hl(), h('span', 'Sign out')))));
}

applyTheme(readTheme());
setTimeout(() => document.documentElement.classList.add('js-motion'), 0);
paint();
