/* ============================================================
   support — the support address: customers' tickets, and a
   customer's server while they let support in.

   #/                    the tickets waiting on us (and the other
   #/list/<view>         lists: answered, mine, closed, all)
   #/ticket/<number>     one ticket: the conversation with internal
                         notes, a reply, priority and who has it, the
                         customer's plans (whether paid, never what
                         they cost), and asking to be let in
   #/server/<id>         the customer's server, under their grant:
                         its console, its files and its power buttons,
                         as far as the level they chose goes
   #/reports, #/report/<number>, #/find
                         reports of abuse and the owner's emergency
                         access, for the owner and admins
                         (views/support/abuse.js)

   Who sees what is the server's (app/support.py, app/wall.py): a
   server that its customer has not let support into is not there
   at all, and the buttons drawn for a grant are only the ones its
   level opens. Every message is drawn as plain text.

   Like every business screen it is made of views/config/kit.js,
   and sets no colour, size or margin of its own.
   ============================================================ */

import {
  h, hl, mount, api, toast, toastError, page, card, sub, note, nothing, facts, table,
  actions, twoLine, button, state, day, sure, refusal, field, textArea, selectInput, check,
  talk, plural, icon,
} from './config/kit.js';

const LISTS = {
  waiting: 'Waiting on us',
  answered: 'Waiting on the customer',
  mine: 'Given to me',
  closed: 'Closed',
  all: 'All tickets',
};
const STATUS = {
  open: ['waiting on us', 'warn'],
  answered: ['answered', 'ok'],
  closed: ['closed', ''],
};
const PRIORITY_TONES = { urgent: 'bad', high: 'warn', normal: '', low: 'ghost' };
const PLAN_TONES = {
  active: 'ok', past_due: 'warn', suspended: 'bad', ending: 'bad', ended: '', cancelled: '',
};
const RECHECK_MS = 15000;

const status = (t) => state(...(STATUS[t.status] || [t.status, '']));
const priority = (p) => state(p, PRIORITY_TONES[p] || '');

let listening = false;
let leave = null;

export async function supportView(host, { who, signOut }) {
  const repaint = () => supportView(host, { who, signOut });
  if (!listening) {
    listening = true;
    window.addEventListener('hashchange', repaint);
  }
  leave?.();
  leave = null;
  const front = await api.get('/api/support');
  const [where = '', id = ''] = location.hash.replace(/^#\/?/, '').split('/')
    .map((p) => decodeURIComponent(p || ''));
  const list = where === 'list' && LISTS[id] ? id : (where ? '' : 'waiting');
  const reportsTab = where === 'reports' ? (id === 'decided' ? 'decided' : 'new')
    : where === 'report' ? 'new' : where === 'find' ? 'find' : '';
  const body = h('div.cf-main');
  const count = (key) => (key === 'waiting' ? front.counts.open
    : key === 'answered' ? front.counts.answered : null);
  mount(host, h('div.sp-wrap.cf-shell',
    h('header.cf-top',
      h('h1.cf-title', 'Support'),
      h('div.cf-top-side',
        h('span.cf-who', `Signed in as ${who}`),
        h('button.btn.ghost.sm', { onclick: signOut }, hl(), h('span', 'Sign out')))),
    h('nav.cf-nav', { 'aria-label': 'Lists' },
      h('div.cf-nav-group',
        h('span.cf-nav-title', 'Tickets'),
        ...Object.entries(LISTS).map(([key, label]) => h('a.cfg-tab', {
          href: key === 'waiting' ? '#/' : `#/list/${key}`,
          'aria-current': key === list ? 'page' : null,
        }, label, count(key) ? ` (${count(key)})` : ''))),
      front.reports ? h('div.cf-nav-group',
        h('span.cf-nav-title', 'Abuse'),
        ...[['new', '#/reports', `New reports${front.reports.new
          ? ` (${front.reports.new})` : ''}`],
        ['decided', '#/reports/decided', 'Decided'],
        ['find', '#/find', 'Find a server']].map(([key, href, label]) => h('a.cfg-tab', {
          href, 'aria-current': key === reportsTab ? 'page' : null,
        }, label))) : null),
    body));
  const ctx = { front, repaint, leaving: (fn) => { leave = fn; } };
  try {
    if (where === 'ticket' && id) await ticketView(body, id, ctx);
    else if (where === 'server' && id) await serverView(body, id, ctx);
    else if (front.reports && ['reports', 'report', 'find'].includes(where)) {
      const abuse = await import('./support/abuse.js');
      if (where === 'report' && id) await abuse.reportView(body, id);
      else if (where === 'find') await abuse.findView(body, !!front.me.owner);
      else await abuse.reportsView(body, id === 'decided');
    }
    else await listView(body, list || 'waiting', ctx);
  } catch (e) {
    if (e?.status === 401) { location.reload(); return; }
    if (e?.status === 403 && e?.body?.error === 'two_factor_required') {
      location.reload();
      return;
    }
    mount(body, h('div.empty', h('h3', 'That could not be shown'),
      h('p', e?.message || 'Something went wrong.')));
  }
}

/* --- a list of tickets -------------------------------------------- */

async function listView(body, view, { front }) {
  const data = await api.get(`/api/support/tickets?view=${encodeURIComponent(view)}`);
  const lead = {
    waiting: 'Tickets the customer is waiting on: the most urgent first, then whoever has '
      + 'waited longest.',
    answered: 'Tickets we have answered, waiting on the customer.',
    mine: 'Tickets given to you that are not closed, the most urgent first.',
    closed: 'Closed tickets, the latest first.',
    all: 'Every ticket, the latest change first.',
  }[view];
  mount(body, page(LISTS[view], lead,
    front.may_work ? null : note('Your role answers tickets but is never let into a '
      + 'customer\'s server.'),
    card({ icon: 'chat', title: LISTS[view], count: data.tickets.length },
      table(['Ticket', 'Customer', 'About', 'Status', 'Priority', 'Given to', 'Last change',
        ''], data.tickets.map((t) => [
        twoLine(t.subject, t.number),
        t.customer,
        t.server || front.categories[t.category] || t.category,
        h('span.cf-states', status(t),
          t.access ? state('let in', 'warn') : null,
          t.asked && !t.access ? state(`asked: ${t.asked}`, 'ghost') : null),
        priority(t.priority),
        t.assignee || '—',
        h('span.cf-when', day(t.updated)),
        actions(button('Open', () => {
          location.hash = `#/ticket/${encodeURIComponent(t.number)}`;
        })),
      ]), 'Nothing here.'))));
}

/* --- one ticket ----------------------------------------------------- */

async function ticketView(body, number, { front, leaving }) {
  const path = `/api/support/tickets/${encodeURIComponent(number)}`;
  let t;
  try {
    t = await api.get(path);
  } catch (e) {
    if (e?.status !== 404) throw e;
    mount(body, page('No such ticket', null, nothing('There is no ticket with that number.')));
    return;
  }
  const head = h('div');
  const tools = h('div');
  const access = h('div');
  const plans = h('div');
  const said = h('div');
  const answer = h('div');
  const done = h('div');
  let timer = null;
  let gone = false;
  let shown = '';
  let shownStatus = '';
  leaving(() => { gone = true; clearTimeout(timer); });

  const author = (m) => (m.who === 'customer' ? `${t.customer.name} (customer)`
    : m.who === 'staff' ? m.name || 'Support' : 'BlessForge');

  const paint = (fresh) => {
    t = fresh;
    const key = JSON.stringify([t.status, t.priority, t.assignee_id, t.messages.length,
      t.grant, t.asked, t.log.length, t.server]);
    if (key === shown) return;
    shown = key;
    const server = t.server;
    mount(head, facts([
      ['Ticket', t.number],
      ['Status', h('span.cf-states', status(t), priority(t.priority))],
      ['Customer', twoLine(t.customer.name, [
        t.customer.since ? `a customer since ${day(t.customer.since)}` : null,
        t.customer.other_tickets ? plural(t.customer.other_tickets, 'other ticket') : null,
      ].filter(Boolean).join(' · '))],
      ['About', server ? h('span.cf-states', server.name,
        server.held ? state('stopped by us', 'bad') : null,
        server.suspended ? state('suspended', 'warn') : null,
        server.kept ? state('kept', 'ghost') : null)
        : front.categories[t.category] || t.category],
      server?.held ? ['Why it was stopped', server.held_why || '—'] : null,
      ['Given to', t.assignee || 'nobody'],
      ['Opened', day(t.created)],
      t.closed ? ['Closed', `${day(t.closed)}${t.closed_by ? ` by the ${t.closed_by}` : ''}`]
        : null,
    ]));
    mount(tools, toolsCard(t, path, changed, front));
    mount(access, server ? accessCard(t, path, changed, front) : null);
    mount(plans, card({ icon: 'tag', title: 'The customer\'s plans' },
      sub('Where each stands. What they cost is billing\'s, and not shown here.'),
      table(['Plan', 'Stands', 'Renews', 'Ends'], t.plans.map((p) => [
        twoLine(p.plan || '—', p.mode === 'test' ? 'test mode' : null),
        h('span.cf-states', state(p.words, PLAN_TONES[p.status] || ''),
          p.disputed ? state('disputed', 'bad') : null,
          p.late_since ? state(`late since ${day(p.late_since)}`, 'warn') : null),
        p.renews ? h('span.cf-when', day(p.renews)) : '—',
        p.ends ? h('span.cf-when', day(p.ends)) : '—',
      ]), 'No plans.')));
    mount(said, card({ icon: 'chat', title: 'Conversation', count: t.messages.length },
      talk(t.messages, author)));
    mount(done, t.log.length ? card({ icon: 'log', title: 'What support did under this ticket' },
      sub('As the customer reads it, newest first.'),
      table(['When', 'Who', 'What'], t.log.map((line) => [
        h('span.cf-when', day(line.at)), line.who === 'you' ? 'the customer' : line.who,
        line.words,
      ]))) : null);
    if (shownStatus !== t.status) {
      shownStatus = t.status;
      mount(answer, t.status === 'closed' ? null : replyCard());
    }
  };
  const changed = (fresh) => { if (!gone) paint(fresh); };

  function replyCard() {
    const text = textArea('', { rows: 6, max: 5000 });
    const inside = check('Internal note',
      false, 'Only staff see it. The customer is not told.');
    const problem = h('div');
    let busy = false;
    const send = async () => {
      if (busy) return;
      busy = true;
      mount(problem);
      try {
        const fresh = await api.post(`${path}/reply`,
          { body: text.value, internal: inside.input.checked });
        text.value = '';
        toast(inside.input.checked ? 'Note added.' : 'Sent. The customer is mailed.', 'ok');
        changed(fresh);
      } catch (e) {
        mount(problem, refusal(e));
      } finally { busy = false; }
    };
    return card({ icon: 'send', title: 'Answer' },
      h('form.cf-form', { onsubmit: (e) => { e.preventDefault(); send(); } },
        field('Message', text, 'The customer reads it as typed. Never ask for a password.'),
        inside,
        problem,
        h('div.btnrow.cf-form-foot',
          button('Send', send, { kind: 'primary', small: false, glyph: 'send' }))));
  }

  const look = async () => {
    if (gone) return;
    try {
      const fresh = await api.get(path);
      if (!gone) paint(fresh);
    } catch { /* tried again in a moment */ }
    clearTimeout(timer);
    if (!gone) timer = setTimeout(look, RECHECK_MS);
  };

  mount(body, page(t.subject, null,
    h('a.con-back', { href: '#/' }, icon('arrowLeft', 14), h('span', 'The tickets')),
    head, tools, access, said, answer, plans, done));
  paint(t);
  timer = setTimeout(look, RECHECK_MS);
}

/* Priority, who has it, closing and opening again. */
function toolsCard(t, path, changed, front) {
  const set = async (what, words) => {
    try {
      changed(await api.post(`${path}/set`, what));
      if (words) toast(words, 'ok');
    } catch (e) {
      toastError(e, 'That did not change');
    }
  };
  const prio = selectInput(t.priority, front.priorities);
  prio.addEventListener('change', () => set({ priority: prio.value }, 'Priority changed.'));
  const people = [['', 'Nobody'], ...front.staff.map((p) => [String(p.id),
    `${p.name} (${p.role})`])];
  const given = selectInput(t.assignee_id ? String(t.assignee_id) : '', people);
  given.addEventListener('change', () => set({ assignee: given.value }, 'Given.'));
  const closeIt = async () => {
    const yes = await sure({
      title: 'Close this ticket?',
      message: 'The customer can no longer write in it, and if they let support into a '
        + 'server through it, that ends now.',
      button: 'Close ticket',
      danger: false,
    });
    if (yes) await set({ status: 'closed' }, 'Ticket closed.');
  };
  return card({
    icon: 'sliders',
    title: 'This ticket',
    actions: t.status === 'closed'
      ? button('Open again', () => set({ status: 'open' }, 'Opened again.'), { kind: 'ghost' })
      : button('Close ticket', closeIt, { kind: 'ghost' }),
  }, h('div.cf-row', field('Priority', prio), field('Given to', given)));
}

/* Whether support can reach the server, and asking to. */
function accessCard(t, path, changed, front) {
  const g = t.grant;
  const name = t.server.name;
  if (g?.on) {
    return card({ icon: 'key', title: 'Access to the server' },
      note(`${t.customer.name} let support into ${name}: ${g.words}, until `
        + `${day(g.until)} at the latest.`, 'ok'),
      front.may_work
        ? h('div.btnrow', button('Open the server', () => {
          location.hash = `#/server/${encodeURIComponent(t.server.id)}`;
        }, { kind: 'primary', small: false, glyph: 'server' }))
        : sub('Your role is not let in, even so.'));
  }
  const ended = g && !g.on
    ? sub(`The last access ended ${day(g.ended || g.until)}${g.ended_why
      ? ` (${g.ended_why})` : ''}.`) : null;
  if (t.status === 'closed') {
    return card({ icon: 'key', title: 'Access to the server' },
      nothing('The ticket is closed, so support cannot be let in through it.'), ended);
  }
  if (!front.may_work) {
    return card({ icon: 'key', title: 'Access to the server' },
      nothing(`Support cannot reach ${name}. Your role is never let into a customer's `
        + 'server; an admin or support can ask.'), ended);
  }
  const levels = Object.entries(front.levels);
  const level = selectInput(t.asked || levels[0][0], levels);
  const problem = h('div');
  const ask = async () => {
    mount(problem);
    try {
      changed(await api.post(`${path}/ask`, { level: level.value }));
      toast('Asked. The customer sees it in the ticket.', 'ok');
    } catch (e) {
      mount(problem, refusal(e));
    }
  };
  return card({ icon: 'key', title: 'Access to the server' },
    t.asked ? note(`Asked for: ${front.levels[t.asked] || t.asked}. Waiting for the `
      + 'customer to switch it on.', 'warn')
      : sub(`Support cannot reach ${name} until ${t.customer.name} lets you in, from this `
        + `ticket, for ${plural(front.hours, 'hour')} at most. Ask only for what you need.`),
    ended,
    h('div.cf-row', field('Ask for', level)),
    problem,
    h('div.btnrow', button(t.asked ? 'Ask again' : 'Ask to be let in', ask,
      { kind: t.asked ? 'ghost' : 'primary', small: false, glyph: 'key' })));
}

/* --- the customer's server, under their grant ---------------------- */

const POWER = {
  start_server: ['Start', 'play', 'Started'],
  stop_server: ['Stop', 'stop', 'Stopped'],
  restart_server: ['Restart', 'restart', 'Restarted'],
  kill_server: ['Force stop', 'power', 'Forced to stop'],
};

async function serverView(body, id, { leaving }) {
  const base = `/api/instances/${encodeURIComponent(id)}`;
  let s;
  try {
    s = await api.get(`${base}/support`);
  } catch (e) {
    if (e?.status !== 404) throw e;
    mount(body, page('Not let in', null,
      nothing('You are not let into that server now. Its customer lets support in from a '
        + 'ticket, and it ends when they switch it off, when the ticket closes, or when '
        + 'its time is up.')));
    return;
  }
  const may = (what) => (s.may || []).includes(what);
  let gone = false;
  let timer = null;
  let running = false;
  const panes = [];
  const banner = h('div');
  const head = h('div');
  const consoleBox = h('div');
  const filesBox = h('div');
  leaving(() => {
    gone = true;
    clearTimeout(timer);
    panes.forEach((p) => p.dispose?.());
  });

  const press = async (action) => {
    if (action === 'kill_server') {
      const yes = await sure({
        title: `Force ${s.name} to stop?`,
        message: 'It is stopped at once, without saving. Use Stop unless it is stuck. '
          + 'The customer reads that you did this.',
        button: 'Force stop',
      });
      if (!yes) return;
    }
    try {
      await api.post(`${base}/action/${action}`);
      toast(`${POWER[action][2]} ${s.name}.`, 'ok');
      setTimeout(tick, 1000);
    } catch (e) {
      toastError(e, `${s.name}: that did not work`);
    }
  };

  const paintBanner = () => {
    mount(banner, note(`${s.emergency ? 'Emergency access: you' : 'You'} are in `
      + `${s.customer}'s server ${s.name}, ${s.emergency ? 'as the owner'
        : 'because they let support in'}: ${s.words}, until ${day(s.until)} at the `
      + 'latest. Everything you do here is written in their log, in words they can read.',
    'warn'));
  };
  const paintHead = () => {
    const up = running;
    const power = may('server.power') && !s.installing ? [
      up || s.suspended || s.held ? null
        : button(POWER.start_server[0], () => press('start_server'),
          { kind: 'primary', glyph: POWER.start_server[1] }),
      up ? button(POWER.stop_server[0], () => press('stop_server'),
        { glyph: POWER.stop_server[1] }) : null,
      up && !s.suspended && !s.held ? button(POWER.restart_server[0],
        () => press('restart_server'), { glyph: POWER.restart_server[1] }) : null,
      up && may('server.kill') ? button(POWER.kill_server[0], () => press('kill_server'),
        { kind: 'danger', glyph: POWER.kill_server[1] }) : null,
    ].filter(Boolean) : [];
    mount(head, card({
      icon: 'server',
      title: s.name,
      actions: power.length ? power : null,
    }, facts([
      ['State', h('span.cf-states', state(s.installing ? 'being made'
        : running ? 'running' : 'stopped', running ? 'ok' : 'ghost'),
      s.held ? state('stopped by us', 'bad') : null,
      s.suspended ? state('suspended', 'warn') : null)],
      ['Kind', `${s.loader || '—'} ${s.minecraft || ''}`.trim()],
      ['Memory', s.memory_mb ? `${(s.memory_mb / 1024).toFixed(1).replace(/\.0$/, '')} GB`
        : '—'],
      ['Port', String(s.port || '—')],
      s.ticket ? ['Ticket', h('a', { href: `#/ticket/${encodeURIComponent(s.ticket.number)}` },
        `${s.ticket.number}: ${s.ticket.subject}`)] : ['Ticket', 'none (emergency access)'],
    ])));
  };

  const ended = () => {
    gone = true;
    clearTimeout(timer);
    panes.forEach((p) => p.dispose?.());
    mount(body, page('Access ended', null,
      note('The customer\'s access for support has ended: switched off, the ticket closed, '
        + 'or its time up. Nothing more can be done in this server.', 'warn'),
      s.ticket ? h('div.btnrow', button('Back to the ticket', () => {
        location.hash = `#/ticket/${encodeURIComponent(s.ticket.number)}`;
      }, { kind: 'primary' })) : null));
  };

  async function tick() {
    if (gone) return;
    try {
      const [fresh, stats] = await Promise.all([
        api.get(`${base}/support`),
        api.get(`${base}/stats`).catch(() => null),
      ]);
      if (gone) return;
      const was = running;
      const level = s.level;
      s = fresh;
      running = !!stats?.running;
      if (level !== s.level) { ended(); return; }   // a new grant: draw it again
      paintBanner();
      paintHead();
      if (was !== running) panes.forEach((p) => p.onRunningChanged?.(running));
    } catch (e) {
      if (e?.status === 404 || e?.status === 403) { ended(); return; }
    }
    clearTimeout(timer);
    timer = setTimeout(tick, RECHECK_MS);
  }

  mount(body, page(s.name, null,
    banner, head,
    card({ icon: 'terminal', title: 'Console' }, consoleBox),
    may('files.read') ? card({ icon: 'folder', title: 'Files' }, filesBox) : null));
  try {
    running = !!(await api.get(`${base}/stats`))?.running;
  } catch { running = false; }
  paintBanner();
  paintHead();
  if (may('console.read') && !s.installing) {
    const { render } = await import('./tab-console.js');
    const pane = await render({ id, running, customer: true });
    if (gone) { pane.dispose(); return; }
    panes.push(pane);
    mount(consoleBox, pane.node);
  } else {
    mount(consoleBox, nothing(s.installing ? 'The server is still being made.'
      : 'Not open at this level.'));
  }
  if (may('files.read')) {
    const { render } = await import('./tab-files.js');
    const pane = await render({ id, running });
    if (gone) return;
    panes.push(pane);
    mount(filesBox, pane.node);
  }
  timer = setTimeout(tick, RECHECK_MS);
}
