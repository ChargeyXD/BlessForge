/* ============================================================
   support/abuse — reports of abuse, and the owner's emergency
   access, at the support address. The owner and admins only
   (app/abuse.py says so; this only draws).

   #/reports[/decided]    the reports waiting, or decided
   #/report/<number>      one report: what was reported and by whom,
                          finding the server it is about, deciding
                          (nothing, a warning, or stopping the
                          server), and lifting a stop
   #/find                 a sold server by its port or name, and the
                          owner's emergency access to it

   A report is typed by anybody and is drawn as plain text. What
   the customer is mailed is the statement written here.

   Made of views/config/kit.js; no colour, size or margin here.
   ============================================================ */

import {
  h, mount, api, toast, toastError, page, card, sub, note, nothing, facts, table, actions, twoLine,
  button, state, day, sure, refusal, field, textInput, textArea, selectInput, choice,
  codeField,
} from '../config/kit.js';

const DECISION_WORDS = {
  no_action: 'nothing to do', warned: 'warned', held: 'server stopped',
};
const GROUNDS = [['law', 'The law'], ['terms', 'Our acceptable use policy']];

export async function reportsView(body, decided) {
  const data = await api.get(`/api/support/reports?state=${decided ? 'decided' : 'new'}`);
  mount(body, page(decided ? 'Decided reports' : 'New reports',
    decided ? 'Reports decided, the latest first.'
      : 'Reports of abuse made on the home page, the longest waiting first. A person '
        + 'decides each one; the customer is told why, and so is whoever reported it.',
    card({ icon: 'alert', title: 'Reports', count: data.reports.length },
      table(['Report', 'About', 'Received', 'State', ''], data.reports.map((r) => [
        twoLine(r.target, r.number),
        r.kind,
        h('span.cf-when', day(r.created)),
        h('span.cf-states', r.decision ? state(DECISION_WORDS[r.decision] || r.decision,
          r.decision === 'held' ? 'bad' : r.decision === 'warned' ? 'warn' : '')
          : state('new', 'warn'), r.linked ? null : state('server not found yet', 'ghost')),
        actions(button('Open', () => {
          location.hash = `#/report/${encodeURIComponent(r.number)}`;
        })),
      ]), decided ? 'Nothing decided yet.' : 'No reports are waiting.'))));
}

/* --- one report ------------------------------------------------------- */

export async function reportView(body, number) {
  const path = `/api/support/reports/${encodeURIComponent(number)}`;
  let r;
  try {
    r = await api.get(path);
  } catch (e) {
    if (e?.status !== 404) throw e;
    mount(body, page('No such report', null, nothing('There is no report with that number.')));
    return;
  }
  const paint = (fresh) => {
    r = fresh;
    mount(body, page(`Report ${r.number}`, null,
      h('a.con-back', { href: '#/reports' }, h('span', 'The reports')),
      card({ icon: 'alert', title: 'What was reported' },
        facts([
          ['Received', day(r.created)],
          ['Kind', r.kind],
          ['Where', r.target],
          ['Reported by', r.reporter.name || r.reporter.email
            ? twoLine(r.reporter.name || '(no name)', r.reporter.email || 'no address')
            : 'not named'],
        ]),
        h('p.cf-say-body', r.body)),
      serverCard(r, path, paint),
      r.state === 'new' ? decideCard(r, path, paint) : decidedCard(r, path, paint),
      r.owner && r.server ? emergencyCard(r.server, r.emergency, () => api.get(path).then(paint))
        : null));
  };
  paint(r);
}

function serverFacts(x) {
  return facts([
    ['Server', h('span.cf-states', x.name, x.held ? state('stopped by us', 'bad') : null,
      x.suspended ? state('suspended', 'warn') : null)],
    ['Customer', x.customer],
    ['Port', String(x.port)],
    ['Machine', x.machine || '—'],
    x.held ? ['Why it is stopped', x.held_why] : null,
  ]);
}

/* Which sold server it is about: found by port or name, and linked. */
function serverCard(r, path, paint) {
  const link = async (serverId) => {
    try {
      paint(await api.post(`${path}/link`, { server_id: serverId }));
    } catch (e) {
      toastError(e, 'That did not work');
    }
  };
  if (r.server) {
    return card({
      icon: 'server',
      title: 'The server it is about',
      actions: r.state === 'new' ? button('Not this one', () => link(null), { kind: 'ghost' })
        : null,
    }, serverFacts(r.server));
  }
  if (r.state !== 'new') {
    return card({ icon: 'server', title: 'The server it is about' },
      nothing('No server was found for it.'));
  }
  const results = h('div');
  return card({ icon: 'server', title: 'Find the server it is about' },
    sub('By the port players join on (the number after the colon in its address), or '
      + 'part of its name.'),
    finder(results, (x) => button('This one', () => link(x.id), { kind: 'primary' })),
    results);
}

/* A search box for sold servers; `pick(server)` is the button on each. */
function finder(results, pick) {
  const words = textInput('', { max: 60, placeholder: '25565, or a name' });
  const look = async () => {
    try {
      const { servers } = await api.get(`/api/support/servers?find=${
        encodeURIComponent(words.value.trim())}`);
      mount(results, table(['Server', 'Customer', '#Port', 'Machine', ''], servers.map((x) => [
        h('span.cf-states', x.name, x.held ? state('stopped by us', 'bad') : null),
        x.customer, String(x.port), x.machine || '—', actions(pick(x)),
      ]), 'No sold server matches.'));
    } catch (e) {
      mount(results, refusal(e));
    }
  };
  return h('form.cf-form', { onsubmit: (e) => { e.preventDefault(); look(); } },
    h('div.cf-row', field('Port or name', words)),
    h('div.btnrow', button('Find', look, { glyph: 'search' })));
}

function decideCard(r, path, paint) {
  const decision = choice(`decision-${r.number}`, [
    { value: 'no_action', title: 'Nothing to do',
      under: 'It does not break the law or the policy, or it could not be found.' },
    { value: 'warned', title: 'Warn the customer', off: !r.server,
      under: 'They are mailed what is wrong; nothing is stopped.' },
    { value: 'held', title: 'Stop the server', off: !r.server,
      under: 'It is stopped and cannot be started until it is lifted. Its files are kept.' },
  ], 'no_action', () => explain());
  const ground = selectInput('law', GROUNDS);
  const groundField = field('What it breaks', ground);
  const words = textArea('', { rows: 6, max: 3000 });
  const wordsHelp = h('div.help');
  const problem = h('div');
  const explain = () => {
    const acting = decision.value !== 'no_action';
    groundField.hidden = !acting;
    wordsHelp.textContent = acting
      ? 'The statement of reasons: what is wrong and why. The customer is mailed it as '
        + 'written, with what it breaks, and how to disagree.'
      : 'What you found. Kept here; whoever reported it is told only that nothing was done.';
  };
  explain();
  const go = async () => {
    mount(problem);
    const what = decision.value;
    if (what === 'held' && !await sure({
      title: `Stop ${r.server.name}?`,
      message: 'It is stopped now and cannot be started until the stop is lifted. The '
        + 'customer is mailed your statement.',
      button: 'Stop the server',
    })) return;
    try {
      paint(await api.post(`${path}/decide`, {
        decision: what, ground: what === 'no_action' ? '' : ground.value,
        statement: words.value,
      }));
      toast('Decided.', 'ok');
    } catch (e) {
      mount(problem, refusal(e));
    }
  };
  return card({ icon: 'shield', title: 'Decide' },
    r.server ? null : note('Find the server first to warn its customer or stop it.'),
    decision,
    h('div.cf-row', groundField),
    h('div.field', h('label', 'Reasons'), words, wordsHelp),
    problem,
    h('div.btnrow', button('Decide', go, { kind: 'primary', small: false })));
}

function decidedCard(r, path, paint) {
  const lifted = r.decision === 'held' && r.server && !r.server.held;
  const out = [facts([
    ['Decided', `${DECISION_WORDS[r.decision] || r.decision}, ${day(r.decided)}`
      + `${r.decided_by ? ` by ${r.decided_by}` : ''}`],
    r.ground ? ['It breaks', r.ground === 'law' ? 'the law' : 'the acceptable use policy']
      : null,
    ['Reasons', h('span.cf-say-body', r.statement)],
    r.released ? ['Stop lifted', day(r.released)] : null,
  ])];
  if (r.decision === 'held' && r.server?.held) {
    const words = textArea('', { rows: 4, max: 3000 });
    const problem = h('div');
    const lift = async () => {
      mount(problem);
      try {
        paint(await api.post(`${path}/release`, { statement: words.value }));
        toast('The stop is lifted. The customer is mailed.', 'ok');
      } catch (e) {
        mount(problem, refusal(e));
      }
    };
    out.push(field('Why it is lifted', words, 'Mailed to the customer as written.'),
      problem, h('div.btnrow', button('Lift the stop', lift, { small: false })));
  } else if (lifted) {
    out.push(sub('The server is no longer stopped.'));
  }
  return card({ icon: 'shield', title: 'What was decided' }, ...out);
}

/* --- the owner's emergency access -------------------------------------- */

export function emergencyCard(server, live, after) {
  if (live) {
    const end = async () => {
      try {
        await api.post('/api/support/emergency/end', { server_id: server.id });
        toast('Emergency access ended.', 'ok');
        after();
      } catch (e) {
        toastError(e, 'That did not work');
      }
    };
    return card({ icon: 'key', title: 'Emergency access' },
      note(`On until ${day(live.until)}: ${live.reason}`, 'warn'),
      h('div.btnrow',
        button('Open the server', () => {
          location.hash = `#/server/${encodeURIComponent(server.id)}`;
        }, { kind: 'primary', small: false, glyph: 'server' }),
        button('End it now', end, { kind: 'ghost', small: false })));
  }
  const reason = textArea('', { rows: 3, max: 1000 });
  const code = codeField();
  const problem = h('div');
  const open = async () => {
    mount(problem);
    try {
      await api.post('/api/support/emergency', {
        server_id: server.id, reason: reason.value, code: code.input.value.trim(),
      });
      toast('Emergency access is on. The customer is mailed the reason.', 'ok');
      location.hash = `#/server/${encodeURIComponent(server.id)}`;
    } catch (e) {
      code.input.value = '';
      mount(problem, refusal(e));
    }
  };
  return card({ icon: 'key', title: 'Emergency access' },
    sub('For something that cannot wait for the customer: full control of this server for '
      + 'an hour. The customer is mailed the reason at once, and everything done is in '
      + 'their log.'),
    field('The reason', reason, 'Mailed to the customer as written.'),
    code,
    problem,
    h('div.btnrow', button('Open with emergency access', open,
      { kind: 'danger', small: false, glyph: 'key' })));
}

/* --- finding a server ---------------------------------------------------- */

export async function findView(body, owner) {
  const results = h('div');
  const chosen = h('div');
  const pick = (x) => button(owner ? 'Emergency access' : 'Show', () => {
    mount(chosen, card({ icon: 'server', title: x.name }, serverFacts(x)),
      owner ? emergencyCard(x, null, () => {}) : null);
  });
  mount(body, page('Find a server',
    'A sold server, by the port players join on or part of its name.'
      + (owner ? ' From here the owner can open it with emergency access.' : ''),
    card({ icon: 'search', title: 'Find' }, finder(results, pick), results),
    chosen));
}
