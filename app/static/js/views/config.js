/* ============================================================
   config — the owner's address.

   One thing lives here so far: how each machine's memory is
   shared between your own servers and the ones that are sold
   (app/pools.py). Plans, prices, payment settings and staff
   join it later.

   The split decides whose memory is whose, so changing it asks
   for a new code from the authenticator app every time, and the
   machine's size is never typed: its agent is asked.
   ============================================================ */

import { h, hl, mount, icon, api, toast, toastError, modal, field, pill, bar } from '../core.js';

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
      h('p.muted', { style: { fontSize: '13px', marginBottom: '12px' } },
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
      h('p.muted', { style: { fontSize: '13px', marginBottom: '12px' } },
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
        n.commercial_mb ? h('div', { style: { marginTop: '14px' } },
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
          `Linux is not holding the two apart here: ${n.kernel_why}.`) : null)
        : h('p', { style: { margin: '0' } },
          answering
            ? `${gb(n.live_total_mb)} installed, and not shared out yet: all of it is `
              + 'for your own servers, and nothing on this machine can be sold.'
            : 'Not shared out yet. Its agent has to be online to do that.'),
      h('div.btnrow', { style: { marginTop: '14px' } },
        h('button.btn.primary', {
          disabled: !answering,
          title: answering ? null : 'The machine has to be answering.',
          onclick: () => splitForm(n, repaint),
        }, hl(), h('span', n.configured ? 'Change the split' : 'Share out its memory')),
        n.configured ? h('button.btn.ghost', {
          onclick: () => removeForm(n, repaint),
        }, hl(), h('span', 'Remove the split')) : null)));
}

export async function configView(host, { who, signOut }) {
  const repaint = () => configView(host, { who, signOut });
  let data;
  try {
    data = await api.get('/api/config/pools');
  } catch (e) {
    toastError(e, 'Could not read the machines');
    data = { nodes: [] };
  }
  mount(host, h('div.sp-wrap',
    h('div.cfg-head',
      h('div',
        h('h2', 'Memory'),
        h('p.muted',
          'How each machine\'s memory is shared between your own servers and the ones '
          + 'that are sold. Neither side can take the other\'s.')),
      h('div.btnrow',
        h('span.muted', { style: { fontSize: '13px' } }, `Signed in as ${who}`),
        h('button.btn.ghost.sm', { onclick: signOut }, hl(), h('span', 'Sign out')))),
    data.nodes.length
      ? h('div.cfg-list', ...data.nodes.map((n) => machine(n, repaint)))
      : h('div.empty', h('h3', 'No machines yet'),
        h('p', 'Register a machine at the panel address first. It shows up here to be '
          + 'shared out.'))));
}
