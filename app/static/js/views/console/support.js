/* ============================================================
   console/support — a customer's tickets, and support's access.

   #/support                 their tickets, newest first, and "New ticket"
   #/support/new[/<server>]  asking something (about a server, if named)
   #/support/log             everything support did on their servers
   #/support/<number>        one ticket: the conversation, a reply, and,
                             when it is about a server, the access switch

   The ACCESS SWITCH is how support gets into a server: the customer
   picks how much (its console; its console and files; full control)
   and switches it on, for a few days at most, and can switch it off
   at any time. Closing the ticket switches it off too. Everything
   support does while it is on is written down, and shown here.

   Nothing here decides anything: which tickets are theirs, whether
   support may come in, and until when, are the server's
   (app/support.py), and every message is drawn as plain text.

   Built from views/config/kit.js only: no colour, size or margin is
   set in this file.
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, facts, table, actions, twoLine, button, state,
  day, sure, toast, toastError, refusal, field, textInput, selectInput, textArea, choice,
  talk, nothing, plural,
} from '../config/kit.js';

const STATUS = {
  open: ['Waiting for us', 'warn'],
  answered: ['Answered', 'ok'],
  closed: ['Closed', ''],
};
const status = (t) => state(...(STATUS[t.status] || [t.status, '']));

// What each level lets support do, in the customer's words. The server
// holds the real list (support.LEVELS); these only describe it.
const CAN = {
  console: 'Read the console and type commands in it.',
  files: 'The console, and read and change the server\'s files and settings.',
  full: 'The console and files, and start, stop and restart it, and manage its players.',
};

const who = (m) => (m.who === 'customer' ? 'You'
  : m.who === 'staff' ? `${m.name || 'Support'} (support)` : 'BlessForge');
const actor = (line) => (line.who === 'you' ? 'You' : line.who);

/* Where `#/support...` leads. `rest` is what follows `#/support/`. */
export async function supportView(el, rest, { go, leaving }) {
  const [first, second] = rest.split('/').map((p) => decodeURIComponent(p || ''));
  if (first === 'new') return newTicket(el, second, { go });
  if (first === 'log') return logView(el);
  if (first) return ticketView(el, first, { go, leaving });
  return listView(el, { go });
}

/* --- the list --------------------------------------------------- */

async function listView(el, { go }) {
  const got = await api.get('/api/console/tickets');
  const open = got.tickets.filter((t) => t.status !== 'closed').length;
  const full = open >= got.most_open;
  mount(el, page('Support',
    'Ask us anything about your servers, your billing or your account. We answer here, '
      + 'and send you an email when we do.',
    card({
      icon: 'chat',
      title: 'Your tickets',
      count: got.tickets.length || null,
      actions: [
        button('What support did', () => go('#/support/log'), { kind: 'ghost', glyph: 'log' }),
        full ? null : button('New ticket', () => go('#/support/new'),
          { kind: 'primary', glyph: 'plus' }),
      ].filter(Boolean),
    },
    full ? note(`You have ${plural(open, 'open ticket')}, as many as can be open at once. `
      + 'Close one you no longer need to open another.', 'warn') : null,
    table(['Ticket', 'About', 'Status', 'Last change', ''],
      got.tickets.map((t) => [
        twoLine(t.subject, t.number),
        t.server || got.categories[t.category] || t.category,
        h('span.cf-states', status(t),
          t.asked && t.status !== 'closed' ? state('Asks for access', 'warn') : null),
        h('span.cf-when', day(t.updated)),
        actions(button('Open', () => go(`#/support/${encodeURIComponent(t.number)}`))),
      ]),
      'No tickets yet. If something is wrong, or you are not sure how to do something, '
        + 'open one and we will help.'))));
}

/* --- a new ticket ----------------------------------------------- */

async function newTicket(el, serverId, { go }) {
  const got = await api.get('/api/console/tickets');
  const servers = got.servers || [];
  const onServer = servers.some((x) => x.id === serverId) ? serverId : '';
  const category = selectInput(onServer ? 'server' : '',
    [['', 'Pick one'], ...Object.entries(got.categories)]);
  const server = selectInput(onServer,
    [['', 'None of them'], ...servers.map((x) => [x.id, x.name])]);
  const subject = textInput('', { max: 120, placeholder: 'In a few words' });
  const body = textArea('', { rows: 8, max: 5000 });
  const problem = h('div');
  let busy = false;

  const send = async () => {
    if (busy) return;
    busy = true;
    mount(problem);
    try {
      const t = await api.post('/api/console/tickets', {
        category: category.value, server_id: server.value || null,
        subject: subject.value, body: body.value,
      });
      toast(`Ticket ${t.number} opened. We will answer here.`, 'ok');
      go(`#/support/${encodeURIComponent(t.number)}`);
    } catch (e) {
      mount(problem, refusal(e));
    } finally { busy = false; }
  };

  mount(el, page('New ticket', null,
    h('a.con-back', { href: '#/support' }, h('span', 'Your tickets')),
    card({ icon: 'chat', title: 'What can we help with?' },
      h('form.cf-form', { onsubmit: (e) => { e.preventDefault(); send(); } },
        h('div.cf-row',
          field('It is about', category),
          servers.length ? field('Which server', server,
            'If it is about a server, name it: then you can let support into it, '
              + 'if you want to.') : null),
        field('Subject', subject),
        field('What is happening', body,
          'What you did, what you expected, and what happened instead. Never send a '
            + 'password: we will not ask for one.'),
        problem,
        h('div.btnrow.cf-form-foot',
          button('Cancel', () => go('#/support'), { kind: 'ghost', small: false }),
          button('Send', send, { kind: 'primary', small: false, glyph: 'send' }))))));
  (onServer ? subject : category).focus();
}

/* --- one ticket ------------------------------------------------- */

async function ticketView(el, number, { go, leaving }) {
  const path = `/api/console/tickets/${encodeURIComponent(number)}`;
  let t;
  try {
    t = await api.get(path);
  } catch (e) {
    if (e?.status !== 404) throw e;
    mount(el, page('No such ticket', null,
      nothing('There is no ticket of yours with that number.'),
      h('div.btnrow', button('Your tickets', () => go('#/support'), { kind: 'primary' }))));
    return;
  }

  const head = h('div');
  const access = h('div');
  const said = h('div');
  const answer = h('div');
  const done = h('div');
  let timer = null;
  let gone = false;
  let shown = '';
  let shownStatus = '';
  leaving(() => { gone = true; clearTimeout(timer); });

  const paint = (fresh) => {
    t = fresh;
    const key = JSON.stringify([t.status, t.messages.length, t.grant, t.asked, t.log.length]);
    if (key === shown) return;
    shown = key;
    mount(head, facts([
      ['Ticket', t.number],
      ['Status', h('span.cf-states', status(t))],
      ['About', t.server ? t.server.name : t.category],
      ['Opened', day(t.created)],
      t.closed ? ['Closed', day(t.closed)] : null,
    ]));
    mount(access, t.server ? accessCard(t, changed) : null);
    mount(said, card({ icon: 'chat', title: 'Conversation', count: t.messages.length },
      talk(t.messages, who)));
    mount(done, t.log.length ? card({ icon: 'log', title: 'What support did on this ticket' },
      sub('Written down as it happened, newest first.'),
      logTable(t.log, false)) : null);
    if (shownStatus !== t.status) {
      shownStatus = t.status;
      mount(answer, t.status === 'closed'
        ? note('This ticket is closed. If you need more help, open a new one.')
        : replyCard());
    }
  };

  const changed = (fresh) => { if (!gone) paint(fresh); };

  function replyCard() {
    const text = textArea('', { rows: 5, max: 5000 });
    const problem = h('div');
    let busy = false;
    const send = async () => {
      if (busy) return;
      busy = true;
      mount(problem);
      try {
        const fresh = await api.post(`${path}/reply`, { body: text.value });
        text.value = '';
        changed(fresh);
      } catch (e) {
        mount(problem, refusal(e));
      } finally { busy = false; }
    };
    const close = async () => {
      const yes = await sure({
        title: 'Close this ticket?',
        message: 'Close it if your question is answered. If support can reach a server '
          + 'through it, that ends too. You cannot write in it again once it is closed.',
        button: 'Close ticket',
        danger: false,
      });
      if (!yes) return;
      try {
        changed(await api.post(`${path}/close`, {}));
        toast('Ticket closed.', 'ok');
      } catch (e) {
        toastError(e, 'It could not be closed');
      }
    };
    return card({ icon: 'send', title: 'Write back' },
      h('form.cf-form', { onsubmit: (e) => { e.preventDefault(); send(); } },
        field('Your message', text),
        problem,
        h('div.btnrow.cf-form-foot',
          button('Close ticket', close, { kind: 'ghost', small: false }),
          button('Send', send, { kind: 'primary', small: false, glyph: 'send' }))));
  }

  const look = async () => {
    if (gone) return;
    try {
      const fresh = await api.get(path);
      if (!gone) paint(fresh);
    } catch (e) {
      if (e?.status === 401 || e?.status === 404) return;
    }
    clearTimeout(timer);
    if (!gone && t.status !== 'closed') timer = setTimeout(look, 15000);
  };

  mount(el, page(t.subject, null,
    h('a.con-back', { href: '#/support' }, h('span', 'Your tickets')),
    head, access, said, answer, done));
  paint(t);
  timer = setTimeout(look, 15000);
}

/* The access switch, for a ticket about one of the customer's servers. */
function accessCard(t, changed) {
  const path = `/api/console/tickets/${encodeURIComponent(t.number)}/access`;
  const g = t.grant;
  const problem = h('div');
  let busy = false;
  const set = async (level) => {
    if (busy) return;
    busy = true;
    mount(problem);
    try {
      changed(await api.post(path, { level }));
      toast(level ? 'Support can come in now.' : 'Support\'s access is off.', 'ok');
    } catch (e) {
      mount(problem, refusal(e));
    } finally { busy = false; }
  };
  const name = t.server?.name || 'this server';
  if (g?.on) {
    return card({ icon: 'key', title: 'Support\'s access' },
      note(`Support can reach ${name} now: ${g.words}, until ${day(g.until)} at the latest.`,
        'warn'),
      sub('Switch it off whenever you like, and it ends at once. It also ends when this '
        + 'ticket is closed. What support does is written down below.'),
      problem,
      h('div.btnrow', button('Switch off', () => set(null),
        { kind: 'danger', small: false, glyph: 'lock' })));
  }
  if (t.status === 'closed') return null;
  const levels = Object.keys(t.levels || CAN);
  const picked = levels.includes(t.asked) ? t.asked : levels[0];
  const pick = choice(`level-${t.number}`, levels.map((key) => ({
    value: key,
    title: t.levels?.[key] ? `${t.levels[key][0].toUpperCase()}${t.levels[key].slice(1)}` : key,
    under: [CAN[key], t.asked === key ? 'This is what support asked for.' : null],
  })), picked);
  return card({ icon: 'key', title: 'Let support into the server' },
    t.asked ? note(`Support asks to be let into ${name}: ${t.levels?.[t.asked] || t.asked}.`,
      'warn') : null,
    sub(`Support cannot reach ${name} unless you let them. If you do, it is for `
      + `${plural(t.hours, 'hour')} at most, you can switch it off at any time, and `
      + 'everything support does is written down here.'),
    pick,
    problem,
    h('div.btnrow', button('Let support in', () => set(pick.value),
      { kind: 'primary', small: false, glyph: 'key' })));
}

/* --- what support did ------------------------------------------- */

function logTable(lines, withServer = true) {
  return table(
    withServer ? ['When', 'Server', 'Who', 'What'] : ['When', 'Who', 'What'],
    lines.map((line) => [
      h('span.cf-when', day(line.at)),
      withServer ? line.server || '' : null,
      actor(line),
      line.words,
    ].filter((cell) => cell !== null)),
    'Nothing yet.');
}

async function logView(el) {
  const got = await api.get('/api/console/tickets');
  const servers = got.servers || [];
  const pickServer = selectInput('', [['', 'All your servers'],
    ...servers.map((x) => [x.id, x.name])]);
  const box = h('div');
  const show = async () => {
    try {
      const q = pickServer.value ? `?server=${encodeURIComponent(pickServer.value)}` : '';
      const { lines } = await api.get(`/api/console/support-log${q}`);
      mount(box, logTable(lines));
    } catch (e) {
      mount(box, refusal(e));
    }
  };
  pickServer.addEventListener('change', show);
  mount(el, page('What support did',
    'Every time support was let into one of your servers, and everything they did there, '
      + 'newest first. Also when the owner used emergency access, and why.',
    h('a.con-back', { href: '#/support' }, h('span', 'Your tickets')),
    card({ icon: 'log', title: 'The log' },
      servers.length > 1 ? h('div.cf-filters', field('Server', pickServer)) : null,
      box)));
  await show();
}
