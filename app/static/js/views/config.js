/* ============================================================
   config — the owner's address.

   This file is the frame every section sits in (the list of
   sections is at the bottom) and the two that came first: how
   each machine's memory is shared between your own servers and
   the ones that are sold (app/pools.py), and the customers: who
   has an account and the room each has been given to make a
   server in (app/allowances.py). The rest are under
   views/config/, built from views/config/kit.js.

   The split decides whose memory is whose, and an allowance
   promises some of it away, so changing either asks for a new
   code from the authenticator app every time. A machine's size
   is never typed: its agent is asked.

   No file here sets a colour, a size or a margin: the screens
   say what a thing is and the stylesheet says how it looks.
   ============================================================ */

import {
  h, hl, mount, icon, api, toast, toastError, modal, field, pill, bar, ago,
} from '../core.js';
import { lockBadge, noteUnlock, change, check } from './config/kit.js';

const gb = (mb) => `${(Number(mb || 0) / 1024).toFixed(1).replace(/\.0$/, '')} GB`;
const toMb = (value) => Math.round(Number(value) * 1024);
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

function kpi(label, value, sub, tone = '') {
  return h('div.kpi',
    h('div.lbl', label),
    h(`div.v${tone ? `.${tone}` : ''}.tnum`, value),
    sub && h('div.sub', sub));
}

function codeField(onInput) {
  return field('Code from your authenticator app', h('input.inp', {
    type: 'text', inputmode: 'numeric', autocomplete: 'one-time-code',
    oninput: (e) => onInput(e.target.value.trim()),
  }), 'A new one each time: the code that signed you in does not count.');
}

/* What stands in the way of a change, in the server's own words plus the
   servers it named. */
function refusal(e) {
  const servers = e?.body?.servers || [];
  return h('div.cfg-refusal', { role: 'alert' },
    e?.message || 'That did not work.',
    servers.length ? h('ul',
      ...servers.map((s) => h('li', `${s.name || s.server} (${gb(s.memory_mb)})`))) : null);
}

/* Say why not where it will be seen: the form is taller than most screens. */
function show(problem, e) {
  mount(problem, refusal(e));
  problem.scrollIntoView({ block: 'nearest' });
}

function splitForm(n, repaint) {
  const total = n.live_total_mb || n.total_mb || 0;
  const held = n.pools;
  const first = !n.configured;
  const v = {
    system: first ? 2 : n.system_mb / 1024,
    headroom: first ? Math.max(1, Math.round(total / 1024 * 0.05)) : n.headroom_mb / 1024,
    house: first
      ? Math.max(held.house.largest_mb, Math.min(held.house.allotted_mb, total / 2)) / 1024
      : n.house_mb / 1024,
    weight: n.commercial_cpu_weight || 200,
    code: '',
  };
  const left = h('p.cfg-sum.tnum');
  const problem = h('div');
  const sums = () => {
    const sell = total - toMb(v.system) - toMb(v.headroom) - toMb(v.house);
    left.textContent = sell >= 0
      ? `Left to sell: ${gb(sell)} of ${gb(total)}`
      : `That is ${gb(-sell)} more than this machine has.`;
    left.classList.toggle('over', sell < 0);
  };
  const number = (key, step, min) => h('input.inp', {
    type: 'number', step: String(step), min: String(min), value: String(v[key]),
    oninput: (e) => { v[key] = e.target.value; sums(); },
  });
  let busy = false;
  const { close: shut } = modal({
    title: `${first ? 'Share out' : 'Change the split of'} ${n.name}`,
    body: h('div.adm-form',
      h('p.cf-sub',
        `This machine reports ${gb(total)} installed. Everything below comes out of that, `
        + 'and what is left over is what may be sold.'),
      field('Kept for the system (GB)', number('system', 0.5, 1),
        'Linux, Docker and the agent, and on a one-machine install the panel and its '
        + 'database too. At least 1 GB.'),
      field('Safety headroom (GB)', number('headroom', 0.5, 0),
        'Handed to nobody, so a busy moment has somewhere to go.'),
      field('Your own servers (GB)', number('house', 0.5, 0),
        held.house.servers
          ? `You have ${plural(held.house.servers, 'server')} here; the largest holds `
            + `${gb(held.house.largest_mb)}, so this cannot be less.`
          : 'Yours and your friends\'. They may not all fit at once; what is checked is '
            + 'what is running.'),
      left,
      field('CPU share of sold servers', number('weight', 25, 25),
        'When the machine is busy, sold servers get this many shares of the CPU for '
        + 'every 100 your own get. 25 to 1000.'),
      codeField((code) => { v.code = code; }),
      held.commercial.allotted_mb + (held.commercial.promised_mb || 0)
        ? h('p.cfg-note',
          `${gb(held.commercial.allotted_mb + (held.commercial.promised_mb || 0))} is already `
          + 'sold or promised on this machine, so at least that much has to be left to sell.')
        : null,
      problem),
    footer: h('div.btnrow',
      h('button.btn.ghost', { onclick: () => shut() }, h('span', 'Cancel')),
      h('button.btn.primary', {
        onclick: async () => {
          if (busy) return;
          busy = true;
          try {
            const res = await api.put(`/api/config/pools/${encodeURIComponent(n.node)}`, {
              system_mb: toMb(v.system), headroom_mb: toMb(v.headroom),
              house_mb: toMb(v.house), commercial_cpu_weight: Number(v.weight),
              code: v.code,
            });
            toast(res.agent?.told === false
              ? `Saved. ${res.agent.detail}`
              : `${n.name}: ${gb(res.after.house_mb)} for your own servers, `
                + `${gb(res.after.commercial_mb)} to sell.`,
            res.agent?.told === false ? 'warn' : 'ok');
            shut();
            repaint();
          } catch (e) {
            if (e?.status === 401) { shut(); repaint(); return; }
            show(problem, e);
          } finally { busy = false; }
        },
      }, hl(), h('span', first ? 'Share it out' : 'Save the split'))),
  });
  sums();
}

function removeForm(n, repaint) {
  let code = '';
  const problem = h('div');
  const { close: shut } = modal({
    title: `Remove the split of ${n.name}?`,
    body: h('div.adm-form',
      h('p.cf-sub',
        'The whole machine goes back to being for your own servers, as it was before '
        + 'it was shared out, and nothing on it can be sold until it is split again.'),
      codeField((value) => { code = value; }),
      problem),
    footer: h('div.btnrow',
      h('button.btn.ghost', { onclick: () => shut() }, h('span', 'Cancel')),
      h('button.btn.danger', {
        onclick: async () => {
          try {
            await api.del(`/api/config/pools/${encodeURIComponent(n.node)}`,
              { body: { code } });
            toast(`${n.name} is all yours again`, 'ok');
            shut();
            repaint();
          } catch (e) {
            if (e?.status === 401) { shut(); repaint(); return; }
            show(problem, e);
          }
        },
      }, hl(), h('span', 'Remove the split'))),
  });
}

/* The closed network a machine's sold servers run on (agent/soldnet.py),
   as its agent knows it. The agent starts no sold server until it has
   proven the wall from inside a container; this is where the owner reads
   what it found, and why not. `n.network` is null from an agent that does
   not say (one from before there was a closed network). */
function wallOf(n) {
  const net = n.network;
  if (!net) return { tone: 'bad', ok: false, text: 'Its agent does not say whether sold '
    + 'servers are walled in: it is from before that. Update the agent.' };
  if (net.enforced === false) return { tone: 'info', ok: true, text: 'Development only: '
    + 'this machine runs servers as plain processes, and nothing about them is isolated.' };
  if (net.closed === true) return { tone: 'ok', ok: true, text: 'Sold servers here are '
    + 'walled in: they cannot reach this machine, your network or each other'
    + (net.checked ? ` (checked from inside ${ago(net.checked)}).` : '.') };
  if (net.closed === false) return { tone: 'bad', ok: false, text: 'Sold servers will not '
    + `start on this machine yet: ${net.why || 'their network is not closed'}.` };
  return { tone: 'info', ok: null, text: 'Whether sold servers are walled in here has not '
    + 'been checked yet.' };
}

function wallLine(n, repaint) {
  const sells = n.commercial_mb > 0 || n.pools.commercial.servers > 0;
  if (!sells || !n.answering) return null;
  const wall = wallOf(n);
  const outside = n.network?.outside || 0;
  let busy = false;
  const again = h('button.btn.ghost.sm', {
    title: 'Have the machine check from inside a container, now. Takes a few seconds.',
    onclick: async () => {
      if (busy) return;
      busy = true;
      again.disabled = true;
      try {
        const res = await api.post(`/api/config/pools/${encodeURIComponent(n.node)}/network`);
        const now = wallOf({ network: res.network });
        toast(now.text, now.ok === false ? 'warn' : 'ok');
        repaint();
      } catch (e) {
        if (e?.status === 401) { repaint(); return; }
        toastError(e);
        again.disabled = false;
      } finally { busy = false; }
    },
  }, hl(), h('span', 'Check again'));
  return h('div.cfg-wall',
    h(`p.cfg-note${wall.ok === false ? '.cfg-refusal' : ''}`,
      icon(wall.ok === false ? 'alert' : 'shield', 13), ' ', wall.text),
    outside ? h('p.cfg-note.cfg-refusal',
      `${plural(outside, 'sold server')} running here ${outside === 1 ? 'was' : 'were'} `
      + 'started outside the wall. Restart '
      + `${outside === 1 ? 'it' : 'them'} to bring ${outside === 1 ? 'it' : 'them'} inside.`)
      : null,
    n.network && n.network.enforced !== false ? again : null);
}

function machine(n, repaint) {
  const answering = !!n.live_total_mb;
  const held = n.pools;
  const state = !answering ? pill('not answering', 'bad')
    : n.kernel ? pill('kernel holds the two apart', 'ok',
      'Linux itself keeps each side inside its share. One of your own servers can be '
      + 'started past your share: only your own servers are squeezed for it.')
      : pill('counted at every start', 'info',
        'The machine adds up what is running before it starts anything. Its kernel is '
        + 'not also holding the two apart, so your own servers cannot be started past '
        + 'their share here.');
  const promised = held.commercial.promised_mb || 0;
  const soldPct = n.commercial_mb
    ? 100 * (held.commercial.allotted_mb + promised) / n.commercial_mb : 0;
  const grown = n.configured && answering && n.live_total_mb !== n.total_mb;
  return h('div.panel',
    h('header', icon('cpu', 15), h('h3', n.name), state),
    h('div.pad',
      n.configured ? h('div',
        h('div.kpis',
          kpi('Installed', gb(n.total_mb), 'when this was set'),
          kpi('System', gb(n.system_mb), 'Linux, Docker, the agent'),
          kpi('Headroom', gb(n.headroom_mb), 'handed to nobody'),
          kpi('Your own servers', gb(n.house_mb),
            `${plural(held.house.servers, 'server')} · ${gb(held.house.running_mb)} running`),
          kpi('To sell', gb(n.commercial_mb),
            `${gb(held.commercial.allotted_mb)} sold · `
            + (promised ? `${gb(promised)} promised · ` : '')
            + `${gb(held.commercial.free_mb)} left`,
            n.commercial_mb && !held.commercial.free_mb ? 'warn' : '')),
        n.commercial_mb ? h('div.cf-gap',
          bar(soldPct, soldPct >= 100 ? 'warn' : 'ok'),
          h('p.cfg-note',
            `${plural(held.commercial.servers, 'sold server')}. Sold memory is never `
            + 'promised twice: every sold server can run at the same time'
            + (promised ? ', and room given to a customer is kept for them until they '
              + 'use it.' : '.'))) : null,
        grown ? h(`p.cfg-note${n.live_total_mb < n.total_mb ? '.cfg-refusal' : ''}`,
          n.live_total_mb < n.total_mb
            ? `This machine now reports only ${gb(n.live_total_mb)}: less than was `
              + 'shared out. Save the split again so nothing is promised that is not there.'
            : `This machine now reports ${gb(n.live_total_mb)}. Save the split again to `
              + 'share out the difference.') : null,
        n.memory_mode === 'soft' ? h('p.cfg-note',
          'Its servers have no hard memory limit (memory_mode = "soft"), so nothing '
          + 'here can be sold.') : null,
        // The agent says, in a sentence, what is between this machine and its
        // kernel holding the pools (often: the installer was not run on it).
        answering && !n.kernel && n.kernel_why ? h('p.cfg-note',
          `Linux is not holding the two apart here: ${n.kernel_why}.`) : null,
        wallLine(n, repaint))
        : h('p.cf-nothing',
          answering
            ? `${gb(n.live_total_mb)} installed, and not shared out yet: all of it is `
              + 'for your own servers, and nothing on this machine can be sold.'
            : 'Not shared out yet. Its agent has to be online to do that.'),
      h('div.btnrow.cf-gap',
        h('button.btn.primary', {
          disabled: !answering,
          title: answering ? null : 'The machine has to be answering.',
          onclick: () => splitForm(n, repaint),
        }, hl(), h('span', n.configured ? 'Change the split' : 'Share out its memory')),
        n.configured ? h('button.btn.ghost', {
          onclick: () => removeForm(n, repaint),
        }, hl(), h('span', 'Remove the split')) : null)));
}

/* --- customers, and the room each has been given -------------- */

/* One form for the three things that need a fresh code: it asks for the
   code (and whatever else `fields` holds), sends, and says why not in
   place. A 401 means the session ended while the form was open. */
function codedForm({ title, lead, fields = [], button, danger, send, done, repaint }) {
  let code = '';
  let busy = false;
  const problem = h('div');
  const { close: shut } = modal({
    title,
    body: h('div.adm-form',
      lead ? h('p.cf-sub', lead) : null,
      ...fields,
      codeField((value) => { code = value; }),
      problem),
    footer: h('div.btnrow',
      h('button.btn.ghost', { onclick: () => shut() }, h('span', 'Cancel')),
      h(`button.btn.${danger ? 'danger' : 'primary'}`, {
        onclick: async () => {
          if (busy) return;
          busy = true;
          try {
            const answer = await send(code);
            toast(done(answer), 'ok');
            shut();
            repaint();
          } catch (e) {
            if (e?.status === 401) { shut(); repaint(); return; }
            show(problem, e);
          } finally { busy = false; }
        },
      }, hl(), h('span', button))),
  });
}

function grantForm(customer, data, machines, repaint) {
  const sellable = machines.filter((n) => n.commercial_mb > 0);
  if (!sellable.length) {
    modal({
      title: 'Nothing to give yet',
      body: h('p', 'No machine has memory set aside to sell. Share a machine\'s memory '
        + 'out under Memory first; what is left to sell there is what can be given.'),
    });
    return;
  }
  const free = (n) => n.pools.commercial.free_mb;
  const v = { node: (sellable.find((n) => free(n) >= data.sizes.min_mb) || sellable[0]).node,
    gb: 4, note: '' };
  const room = h('p.cfg-sum.tnum');
  const wall = h('p.cfg-note.cfg-refusal');
  const sums = () => {
    const n = sellable.find((x) => x.node === v.node);
    const left = free(n) - toMb(v.gb);
    room.textContent = left >= 0
      ? `Left to sell on ${n.name} afterwards: ${gb(left)}`
      : `${n.name} has only ${gb(free(n))} left to sell.`;
    room.classList.toggle('over', left < 0);
    // Room on a machine whose sold servers would not start is refused by
    // the server too; said here before a code is spent on it.
    const state = n.answering ? wallOf(n) : { ok: true };
    wall.textContent = state.ok === false ? state.text : '';
    wall.hidden = state.ok !== false;
  };
  codedForm({
    title: `Give ${customer.email} room for a server`,
    lead: 'Room for one server of this size on this machine. The memory is kept for '
      + 'them from now on, whether or not they have made the server yet.',
    fields: [
      field('Machine', h('select.inp', {
        onchange: (e) => { v.node = e.target.value; sums(); },
      }, ...sellable.map((n) => h('option', { value: n.node, selected: n.node === v.node },
        `${n.name} (${gb(free(n))} left to sell)`)))),
      field('Memory (GB)', h('input.inp', {
        type: 'number', step: '0.5', min: String(data.sizes.min_mb / 1024),
        max: String(data.sizes.max_mb / 1024), value: String(v.gb),
        oninput: (e) => { v.gb = e.target.value; sums(); },
      }), 'The whole of what the server may use, as the customer will see it.'),
      room,
      wall,
      field('Note (optional)', h('input.inp', {
        type: 'text', maxlength: 200, oninput: (e) => { v.note = e.target.value; },
      }), 'For you. The customer does not see it.'),
    ],
    button: 'Give the room',
    send: (code) => api.post('/api/config/allowances', {
      customer_id: customer.id, node: v.node, memory_mb: toMb(v.gb), note: v.note, code,
    }),
    done: (res) => `${customer.email} has room for a ${gb(res.allowance.memory_mb)} server`,
    repaint,
  });
  sums();
}

function takeBackForm(a, repaint) {
  codedForm({
    title: `Take back ${gb(a.memory_mb)} from ${a.email}?`,
    lead: `Nothing has been made in it. The memory goes back to what ${a.node_name} `
      + 'has left to sell.',
    button: 'Take it back', danger: true,
    send: (code) => api.del(`/api/config/allowances/${a.id}`, { body: { code } }),
    done: () => 'Taken back',
    repaint,
  });
}

function endServerForm(a, repaint) {
  let typed = '';
  codedForm({
    title: `End ${a.server_name}?`,
    lead: `${a.email}'s server is stopped and deleted, with its world and every file `
      + 'in it. This cannot be undone. Their room stays, empty, until you take it back.',
    fields: [
      field(`Type ${a.server_name} to confirm`, h('input.inp', {
        type: 'text', autocomplete: 'off', placeholder: a.server_name,
        oninput: (e) => { typed = e.target.value; },
      })),
    ],
    button: 'End the server', danger: true,
    send: (code) => api.del(`/api/config/allowances/${a.id}/server`,
      { body: { confirm: typed, code } }),
    done: () => `${a.server_name} is gone`,
    repaint,
  });
}

/* How an account is billed: a tester pays with Stripe's test cards and
   gets real servers for it, so the switch takes a code of its own. */
function billingForm(c, repaint) {
  const tester = check('Tester', c.tester,
    'Their orders go through Stripe\'s test mode, whatever the shop is set to: no '
    + 'real money is taken and the server they get is real. For your own rehearsals.');
  const flagged = check('May not order', c.flagged,
    'New orders are refused for this account. What they already have is untouched, '
    + 'and an order already on the payment page can still be paid.');
  const why = h('input.inp', {
    type: 'text', maxlength: 200, value: c.flag_note || '',
    placeholder: 'Why (only you see it)',
  });
  codedForm({
    title: `How ${c.email} is billed`,
    fields: [tester, flagged, field('Reason for "may not order"', why)],
    button: 'Save',
    send: (code) => api.post(`/api/config/customers/${c.id}/billing`, {
      tester: tester.input.checked, flagged: flagged.input.checked,
      note: why.value.trim(), code,
    }),
    done: () => `${c.email} was changed`,
    repaint,
  });
}

function inviteRow(data, repaint) {
  const cannot = data.signup.problem;
  const address = h('input.inp', {
    type: 'email', placeholder: 'their@address', autocomplete: 'off',
    'aria-label': 'The address to invite', disabled: !!cannot,
  });
  const send = h('button.btn.primary', { type: 'submit', disabled: !!cannot },
    hl(), icon('send', 14), h('span', 'Send the invitation'));
  return h('form.cfg-invite', {
    onsubmit: async (e) => {
      e.preventDefault();
      if (!address.value.trim()) { address.focus(); return; }
      send.classList.add('busy');
      try {
        const sent = await change(() => api.post('/api/config/customers/invite',
          { email: address.value.trim() }));
        toast(`A link to make an account is on its way to ${sent.email}. It works for `
          + 'two days.', 'ok');
        address.value = '';
        repaint();
      } catch (ex) {
        toastError(ex, 'The invitation was not sent');
      } finally { send.classList.remove('busy'); }
    },
  }, address, send);
}

function mailNote(mail) {
  if (!mail.configured) return h('div.note.warn', mail.problem || 'Mail is not set up.');
  if (mail.retrying) {
    return h('div.note.warn',
      `${plural(mail.retrying, 'mail')} could not be sent and will be tried again.`
      + (mail.last_error ? ` The mail server said: ${mail.last_error}` : ''));
  }
  return null;
}

/* Who a customer is for tax, as Stripe last said (app/taxes.py): the
   country of their billing address, and a business's tax number with what
   Stripe's check of it said. */
const VAT_STATE = {
  verified: 'checked, valid', pending: 'being checked', unavailable: 'could not be checked',
  unverified: 'not valid',
};
function taxLine(t) {
  if (!t || (!t.country && !t.vat_id)) return null;
  return h('span.cf-under', [t.country ? `billed in ${t.country}` : '',
    t.vat_id ? `business, tax number ${t.vat_id}`
      + (VAT_STATE[t.vat_state] ? ` (${VAT_STATE[t.vat_state]})` : '') : '']
    .filter(Boolean).join(' · '));
}

async function customersTab(body, repaint) {
  const [data, pools] = await Promise.all([
    api.get('/api/config/customers'),
    api.get('/api/config/pools').catch(() => ({ nodes: [] })),
  ]);
  const signup = data.signup;
  const door = signup.open ? 'Anyone can ask for an account at the console address.'
    : signup.switch ? `New accounts are switched on, but closed for now: ${signup.problem}`
      : 'New accounts are by invitation only (CUSTOMER_SIGNUP is off).';

  const people = data.customers.length ? h('div.cfg-scroll', h('table.cfg-table',
    h('thead', h('tr', h('th', 'Customer'), h('th', 'Joined'), h('th', 'Last signed in'),
      h('th', 'Holds'), h('th', ''))),
    h('tbody', ...data.customers.map((c) => h('tr',
      h('td', h('b', c.email), c.display && c.display !== c.handle
        ? h('span.cf-under', c.display) : null,
      c.disabled ? pill('disabled', 'bad') : null,
      c.tester ? pill('tester', 'warn') : null,
      c.flagged ? pill('may not order', 'bad') : null,
      c.tax && c.tax.vat_state === 'unverified' ? pill('tax number not valid', 'warn') : null,
      c.flagged && c.flag_note ? h('span.cf-under', c.flag_note) : null,
      taxLine(c.tax)),
      h('td', ago(c.created)),
      h('td', c.last_login ? ago(c.last_login) : 'never'),
      h('td.tnum', c.allowances
        ? `${plural(c.servers, 'server')} · room for ${c.allowances} (${gb(c.allowance_mb)})`
        : 'nothing yet'),
      h('td.act',
        h('button.btn.sm.ghost', { onclick: () => billingForm(c, repaint) },
          hl(), h('span', 'Billing')),
        h('button.btn.sm', {
          onclick: () => grantForm(c, data, pools.nodes || [], repaint),
        }, hl(), icon('plus', 14), h('span', 'Give room'))))))))
    : h('p.cf-nothing',
      'Nobody yet. Invite somebody above; they appear here once they have opened the '
      + 'link and chosen a password.');

  const rooms = data.allowances.length ? h('div.cfg-scroll', h('table.cfg-table',
    h('thead', h('tr', h('th', 'Customer'), h('th', 'Machine'), h('th', 'Memory'),
      h('th', 'Server'), h('th', 'Given'), h('th', ''))),
    h('tbody', ...data.allowances.map((a) => h('tr',
      h('td', a.email, a.note
        ? h('span.cf-under', a.note) : null),
      h('td', a.node_name),
      h('td.tnum', gb(a.memory_mb)),
      // Room kept for an order on the payment page is nobody's yet: it
      // becomes the customer's when the payment arrives and comes back by
      // itself if it does not, so there is nothing to take back by hand.
      h('td', a.held ? pill('kept for an order being paid', 'warn')
        : a.used ? (a.server_name || 'a server') : h('span.muted', 'not made yet')),
      h('td', ago(a.created)),
      h('td.act', a.held ? null : a.used
        ? h('button.btn.sm.danger', { onclick: () => endServerForm(a, repaint) },
          hl(), h('span', 'End its server'))
        : h('button.btn.sm.ghost', { onclick: () => takeBackForm(a, repaint) },
          hl(), h('span', 'Take back'))))))))
    : h('p.cf-nothing',
      'No room has been given to anybody yet.');

  mount(body,
    h('div.cfg-head', h('div',
      h('h2', 'Customers'),
      h('p.muted', 'Who has an account at the console address, and the room each has '
        + 'been given to make a server in. They never see your own servers, and the '
        + 'panel never sees theirs.'))),
    h('div.cfg-list',
      mailNote(data.mail),
      h('div.panel',
        h('header', icon('send', 15), h('h3', 'Invite somebody')),
        h('div.pad',
          inviteRow(data, repaint),
          h('p.cfg-note', signup.problem
            ? `No link can be sent yet: ${signup.problem}`
            : 'They are emailed a link, and choose their own password on the page it '
              + 'opens. You never see or set it.'),
          h('p.cfg-note', door))),
      h('div.panel',
        h('header', icon('users', 15), h('h3', 'Accounts'),
          h('span.sp', String(data.customers.length))),
        h('div.pad', people)),
      h('div.panel',
        h('header', icon('box', 15), h('h3', 'Room given or kept'),
          h('span.sp', String(data.allowances.length))),
        h('div.pad', rooms))));
}

/* --- memory ---------------------------------------------------- */

async function memoryTab(body, repaint) {
  let data;
  try {
    data = await api.get('/api/config/pools');
  } catch (e) {
    toastError(e, 'Could not read the machines');
    data = { nodes: [] };
  }
  mount(body,
    h('div.cfg-head', h('div',
      h('h2', 'Memory'),
      h('p.muted',
        'How each machine\'s memory is shared between your own servers and the ones '
        + 'that are sold. Neither side can take the other\'s.'))),
    data.nodes.length
      ? h('div.cfg-list', ...data.nodes.map((n) => machine(n, repaint)))
      : h('div.empty', h('h3', 'No machines yet'),
        h('p', 'Register a machine at the panel address first. It shows up here to be '
          + 'shared out.')));
}

/* --- the shell --------------------------------------------------

   Every section of the owner's address, in the order the work goes:
   the machines and who is on them, what is sold, what customers are
   told, and the business's own keys, people and record. A section's
   screen is loaded when it is opened. */

const lazy = (file, name) => async (body, repaint) => {
  const module = await import(`./config/${file}.js`);
  return module[name](body, repaint);
};

const SECTIONS = [
  ['Hosting', [
    ['memory', 'Memory', memoryTab],
    ['customers', 'Customers', customersTab],
  ]],
  ['Selling', [
    ['plans', 'Plans and prices', lazy('catalogue', 'plansTab')],
    ['coupons', 'Coupons', lazy('catalogue', 'couponsTab')],
    ['selling', 'Selling', lazy('site', 'sellingTab')],
    ['payments', 'Payments', lazy('payments', 'paymentsTab')],
    ['orders', 'Orders', lazy('orders', 'ordersTab')],
    ['subscriptions', 'Subscriptions', lazy('subscriptions', 'subscriptionsTab')],
    ['disputes', 'Disputes', lazy('disputes', 'disputesTab')],
  ]],
  ['Customers are told', [
    ['mail', 'Mail', lazy('site', 'mailTab')],
    ['notices', 'Announcements', lazy('site', 'noticesTab')],
    ['legal', 'Legal documents', lazy('site', 'legalTab')],
  ]],
  ['The business', [
    ['keys', 'Keys', lazy('people', 'keysTab')],
    ['staff', 'Staff', lazy('people', 'staffTab')],
    ['log', 'The log', lazy('people', 'logTab')],
  ]],
];
const TABS = SECTIONS.flatMap(([, tabs]) => tabs);

let listening = false;
let badge = null;

export async function configView(host, { who, signOut }) {
  const repaint = () => configView(host, { who, signOut });
  if (!listening) {
    listening = true;
    window.addEventListener('hashchange', repaint);
  }
  const wanted = location.hash.replace(/^#\/?/, '').split('/')[0];
  const tab = TABS.find((t) => t[0] === wanted) || TABS[0];
  const body = h('div.cf-main');
  badge?.stop?.();
  badge = lockBadge();
  mount(host, h('div.sp-wrap.cf-shell',
    h('header.cf-top',
      h('h1.cf-title', 'Configuration'),
      h('div.cf-top-side',
        badge,
        h('span.cf-who', `Signed in as ${who}`),
        h('button.btn.ghost.sm', { onclick: signOut }, hl(), h('span', 'Sign out')))),
    h('nav.cf-nav', { 'aria-label': 'Sections' },
      ...SECTIONS.map(([title, tabs]) => h('div.cf-nav-group',
        h('span.cf-nav-title', title),
        ...tabs.map(([key, label]) => h('a.cfg-tab', {
          href: key === TABS[0][0] ? '#/' : `#/${key}`,
          'aria-current': key === tab[0] ? 'page' : null,
        }, label))))),
    body));
  try {
    // The lock is the session's, whatever section is open: ask once here so
    // the badge is right on sections that do not report it themselves.
    api.get('/api/config/unlock').then(noteUnlock).catch(() => {});
    await tab[2](body, repaint);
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
