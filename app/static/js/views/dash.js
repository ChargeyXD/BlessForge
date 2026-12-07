/* ============================================================
   dash — the dashboard address: how the business is doing,
   read only (app/dashboard.py).

   Every sold server's health, the machines' memory and disk,
   revenue with a side-by-side against Stripe's own lists, the
   orders that could not be set up, and the alerts. Which of
   these an account sees is its role's (the owner all of it;
   an admin no money; billing no servers; support the servers):
   the address says which, and the sections follow.

   Nothing here changes anything, so there is no unlock and no
   code to ask for. Like every business screen it is made of
   views/config/kit.js, and sets no colour, size or margin of
   its own: a new look is the stylesheet's.
   ============================================================ */

import {
  h, hl, mount, api, toastError, ago,
  page, card, sub, note, nothing, facts, table, twoLine, button, state, money,
  plural, kpi, kpis,
} from './config/kit.js';
import { bar } from '../core.js';

const SECTION_NAMES = {
  servers: 'Servers', machines: 'Machines', revenue: 'Revenue', orders: 'Failed orders',
  alerts: 'Alerts',
};
const REFRESH_MS = 30000;

const gb = (mb) => (mb === null || mb === undefined ? '—'
  : `${(Number(mb) / 1024).toFixed(1).replace(/\.0$/, '')} GB`);
const mbOf = (bytes) => (bytes ? Number(bytes) / 1048576 : 0);
const pct = (part, whole) => (whole ? Math.round((100 * part) / whole) : 0);
const when = (epoch) => (epoch ? new Date(epoch * 1000).toLocaleString() : '—');

let timer = null;

function every(fn) {
  clearInterval(timer);
  timer = setInterval(() => {
    if (document.visibilityState === 'visible') fn();
  }, REFRESH_MS);
}

/* --- servers ---------------------------------------------------- */

const STATE_TONES = {
  running: 'ok', stopped: 'ghost', installing: 'info', suspended: 'warn', kept: 'ghost',
  'crash loop': 'bad', 'machine not answering': 'bad',
};

function serverRow(s) {
  const players = s.players === null ? '—'
    : `${s.players}${s.max_players ? ` / ${s.max_players}` : ''}`;
  const memory = s.mem ? `${gb(mbOf(s.mem))} of ${gb(mbOf(s.mem_limit))}` : '—';
  const disk = s.disk_mb === null || s.disk_mb === undefined ? '—'
    : `${gb(s.disk_mb)}${s.disk_limit_mb ? ` of ${gb(s.disk_limit_mb)}` : ''}`;
  return [
    twoLine(s.name, s.customer),
    twoLine(s.plan || '—', s.machine),
    state(s.state, STATE_TONES[s.state] || ''),
    players,
    s.cpu === null ? '—' : `${s.cpu}%`,
    memory,
    disk,
    s.look.length ? h('ul.cf-list', ...s.look.map((why) => h('li', why))) : '—',
  ];
}

async function serversTab(body) {
  const data = await api.get('/api/dash/servers');
  const c = data.counts;
  mount(body, page('Servers',
    'Every sold server, as its machine last reported it. A reading older than ten '
    + 'minutes is not shown as now. What needs a look comes first.',
    kpis(
      kpi('Sold servers', String(c.all)),
      kpi('Running', String(c.running)),
      kpi('Need a look', String(c.look), null, c.look ? 'warn' : 'ok')),
    card({ icon: 'server', title: 'Sold servers', count: c.all },
      table(['Server', 'Plan and machine', 'State', '#Players', '#CPU', '#Memory', '#Disk',
        'Lately'], data.servers.map(serverRow),
      'Nothing is sold yet.'),
      sub(`Read ${ago(data.at)}. Refreshed every half minute while this page is open.`))));
}

/* --- machines --------------------------------------------------- */

function machineCard(m) {
  const sold = m.sold;
  const given = sold.allotted_mb + sold.promised_mb;
  const diskUsed = m.disk_total_mb ? m.disk_total_mb - m.disk_free_mb : null;
  const answering = m.answering === null ? state('no agent', 'ghost')
    : state(m.answering ? 'answering' : 'not answering', m.answering ? 'ok' : 'bad');
  return card({ icon: 'cpu', title: m.name, actions: answering },
    m.shared ? h('div',
      kpis(
        kpi('To sell', gb(sold.size_mb), `${plural(m.servers_sold, 'sold server')}`),
        kpi('Given', gb(sold.allotted_mb),
          sold.promised_mb ? `${gb(sold.promised_mb)} held for orders being paid` : null),
        kpi('Free', gb(sold.free_mb), null, sold.size_mb && !sold.free_mb ? 'warn' : ''),
        kpi('Running', gb(sold.running_mb), 'of what is sold'),
        kpi('Your own', gb(m.house.size_mb), `${gb(m.house.running_mb)} running`)),
      sold.size_mb ? bar(pct(given, sold.size_mb), given >= sold.size_mb ? 'warn' : 'ok')
        : null)
      : note('This machine is not shared out: nothing is sold on it.'),
    facts([
      ['Disk', m.disk_total_mb
        ? `${gb(m.disk_free_mb)} free of ${gb(m.disk_total_mb)}` : 'not known'],
      ['Disk limits', diskLimits(m.disk_limits)],
      ['Last heard from', ago(m.last_seen)],
      m.region ? ['Region', m.region] : null,
    ]),
    diskUsed !== null ? bar(pct(diskUsed, m.disk_total_mb),
      pct(diskUsed, m.disk_total_mb) >= 90 ? 'warn' : 'ok') : null);
}

/* How each server's disk limit is kept on the machine: by the kernel (a
   server can never write past it), or only watched (stopped soon after). */
function diskLimits(d) {
  if (!d) return 'not known';
  if (d.mode === 'kernel') return 'kept by the kernel';
  if (d.mode === 'none') return 'not kept';
  return d.why ? `watched only: ${d.why}` : 'watched only';
}

async function machinesTab(body) {
  const data = await api.get('/api/dash/machines');
  mount(body, page('Machines',
    'Each machine\'s memory as it is shared out, what is sold and free on it, and its '
    + 'disk. A machine that stops answering is in the alerts.',
    data.machines.length ? h('div.cf-stack', ...data.machines.map(machineCard))
      : nothing('No machines yet.')));
}

/* --- revenue ---------------------------------------------------- */

function figures(currencies, render) {
  const names = Object.keys(currencies);
  if (!names.length) return [nothing('Nothing in this mode yet.')];
  return names.map((cur) => render(cur, currencies[cur]));
}

function comparison(result) {
  if (result.stripe !== 'read' && result.stripe !== 'read in part') {
    return note(`Stripe ${result.stripe}: nothing was compared.`, 'warn');
  }
  const rows = Object.entries(result.currencies).map(([cur, c]) => [
    cur,
    `${c.ours_bills} · ${money(c.ours_paid_minor, cur)}`,
    `${c.stripe_bills} · ${money(c.stripe_paid_minor, cur)}`,
    state(c.bills_match ? 'the same' : 'differ', c.bills_match ? 'ok' : 'bad'),
    `${money(c.ours_refunded_minor, cur)} / ${money(c.stripe_refunded_minor, cur)}`,
    state(c.refunds_match ? 'the same' : 'differ', c.refunds_match ? 'ok' : 'bad'),
  ]);
  return h('div.cf-stack',
    note(result.match
      ? `Billing's books and Stripe agree for ${result.month}.`
      : `Billing's books and Stripe do not agree for ${result.month}: look at each bill `
        + 'below in Stripe\'s dashboard.', result.match ? 'ok' : 'warn'),
    table(['Currency', 'Bills paid here', 'Bills paid at Stripe', '', 'Sent back here / at '
      + 'Stripe', ''], rows, 'No money moved this month.'),
    result.differ.length ? table(['Bill', '#Here', '#At Stripe', 'Why'],
      result.differ.map((d) => [
        twoLine(d.number || d.invoice, d.invoice),
        d.ours_minor === null ? '—' : money(d.ours_minor, d.currency),
        d.stripe_minor === null ? '—' : money(d.stripe_minor, d.currency),
        d.why,
      ])) : null,
    result.not_ours ? sub(`${plural(result.not_ours, 'payment')} at Stripe this month `
      + 'for no subscription made here (taken by hand in Stripe\'s dashboard, or '
      + 'another shop): not counted.') : null,
    result.stripe === 'read in part' ? note('Stripe had more than could be read at once: '
      + 'the oldest were not compared.', 'warn') : null);
}

async function revenueTab(body, repaint, query) {
  const mode = query.get('mode') || '';
  const month = query.get('month') || '';
  const args = new URLSearchParams();
  if (mode) args.set('mode', mode);
  if (month) args.set('month', month);
  const data = await api.get(`/api/dash/revenue?${args}`);
  const go = (changes) => {
    const next = new URLSearchParams({ mode: data.mode, month: data.month, ...changes });
    location.hash = `#/revenue?${next}`;
  };
  const picker = h('input.inp', {
    type: 'month', value: data.month, onchange: (e) => e.target.value && go({ month: e.target.value }),
  });
  const compared = h('div');
  const compare = async () => {
    mount(compared, sub('Asking Stripe...'));
    try {
      const got = await api.get(`/api/dash/revenue/compare?mode=${data.mode}&month=${data.month}`);
      mount(compared, comparison(got));
    } catch (e) {
      mount(compared, note(e?.message || 'Stripe could not be asked.', 'warn'));
    }
  };
  const now = data.now;
  const moved = data.in_month;
  mount(body, page('Revenue',
    'From billing\'s own copies of Stripe\'s invoices, one mode at a time. Monthly '
    + 'recurring revenue is each paying subscription\'s last whole bill before tax, '
    + 'per month: a discount counts while it lasts, an upgrade from its first full bill.',
    h('div.btnrow',
      button('Test mode', () => go({ mode: 'test' }),
        { kind: data.mode === 'test' ? 'primary' : 'ghost' }),
      button('Live mode', () => go({ mode: 'live' }),
        { kind: data.mode === 'live' ? 'primary' : 'ghost' }),
      picker),
    data.mode === 'test' ? note('Test mode: no real money.') : null,
    card({ icon: 'chart', title: 'Now' },
      ...figures(now.currencies, (cur, c) => kpis(
        kpi(`Monthly recurring, ${cur}`, money(c.mrr_minor || 0, cur),
          `${plural(c.paying || 0, 'paying subscription')}`),
        kpi('Late', String(c.late || 0),
          c.owed_minor ? `${money(c.owed_minor, cur)} owed` : null, c.late ? 'warn' : ''),
        kpi('Set to end', String(c.ending || 0)),
        kpi('Disputed', String(c.disputes_open || 0),
          c.disputed_minor ? money(c.disputed_minor, cur) : null,
          c.disputes_open ? 'bad' : ''))),
      facts([
        ['Suspended', String(now.suspended)],
        ['Refunds waiting', `${now.refunds_due}${now.refunds_failed
          ? `, and ${now.refunds_failed} Stripe could not make` : ''}`],
      ])),
    card({ icon: 'calendar', title: data.month },
      ...figures(moved.currencies, (cur, c) => kpis(
        kpi(`Paid, ${cur}`, money(c.paid_minor || 0, cur), plural(c.bills || 0, 'bill')),
        kpi('Before tax', money(c.before_tax_minor || 0, cur),
          `${money(c.tax_minor || 0, cur)} tax`),
        kpi('Sent back', money(c.refunded_minor || 0, cur), plural(c.refunds || 0, 'refund')))),
      facts([
        ['New subscriptions', String(moved.begun)],
        ['Cancelled', String(moved.cancelled)],
        ['Ended unpaid', String(moved.lost_unpaid)],
        ['Failed payments', `${moved.failed_payments} (${plural(moved.failed_bills, 'bill')})`],
        ['New disputes', String(moved.disputes_new)],
      ])),
    card({ icon: 'chart', title: 'Paid, month by month' },
      table(['Currency', ...data.trend.months.map((m) => `#${m}`)],
        Object.entries(data.trend.paid).map(([cur, row]) => [
          cur, ...row.map((v) => money(v, cur))]),
        'Nothing paid in these months.')),
    card({
      icon: 'shield', title: 'Beside Stripe',
      actions: button('Compare with Stripe', compare, { glyph: 'refresh' }),
    },
    sub(`Puts ${data.month}'s bills paid and money sent back beside Stripe's own lists, `
      + 'bill by bill. It only reads.'),
    compared)));
}

/* --- failed orders ---------------------------------------------- */

async function ordersTab(body) {
  const data = await api.get('/api/dash/orders');
  const amounts = data.orders.some((o) => 'paid_minor' in o);
  mount(body, page('Failed orders',
    `Orders paid for that no server could be made for, in the last ${data.days} days. `
    + 'Each is refunded in full by itself; this is where to see that it was.',
    card({ icon: 'alert', title: 'Could not be set up', count: data.orders.length },
      table(['Order', 'Customer', 'Plan', 'Why', 'Refund', ...(amounts ? ['#Paid'] : [])],
        data.orders.map((o) => [
          twoLine(o.number, `${when(o.paid_at)}${o.mode === 'test' ? ' · test' : ''}`),
          o.customer || '—', o.plan || '—', o.why || '—',
          o.refund ? state(o.refund, o.refund === 'done' ? 'ok'
            : o.refund === 'failed' ? 'bad' : 'warn') : '—',
          ...(amounts ? [o.paid_minor === null ? '—' : money(o.paid_minor, o.currency)] : []),
        ]), 'None. Every paid order was set up.'))));
}

/* --- alerts ----------------------------------------------------- */

function whereTo(to) {
  if (!to) return null;
  const places = [to.email ? `mailed to ${to.email}` : null,
    to.discord ? 'posted to Discord' : null].filter(Boolean);
  return card({ icon: 'send', title: 'Where alerts go' },
    to.nowhere
      ? note('Nowhere yet: they are only here. Set an address at the config address '
        + 'under Mail, or a Discord webhook under Keys.', 'warn')
      : sub(`They are ${places.join(' and ')}, at most one message every `
        + `${plural(to.quiet, 'minute')}${to.money ? '' : ', servers and machines only'}.`),
    to.email && !to.mail_works ? note('Mail cannot be sent yet: see Mail at config.', 'warn')
      : null);
}

async function alertsTab(body, _repaint, _query, front) {
  const data = await api.get('/api/dash/alerts');
  mount(body, page('Alerts',
    `What needed a look in the last ${data.days} days, newest first: what is about `
    + 'the parts of the business you see.',
    whereTo(front.alerts_to),
    card({ icon: 'bell', title: 'Alerts', count: data.alerts.length },
      table(['When', 'What', 'Server', 'Said'], data.alerts.map((a) => [
        when(a.at),
        state(a.label, a.ok ? 'ok' : 'warn'),
        a.server || '—',
        a.detail,
      ]), 'Nothing needed a look.'))));
}

/* --- the shell ---------------------------------------------------- */

const TABS = {
  servers: serversTab, machines: machinesTab, revenue: revenueTab, orders: ordersTab,
  alerts: alertsTab,
};

let listening = false;

export async function dashView(host, { who, signOut }) {
  const repaint = () => dashView(host, { who, signOut });
  if (!listening) {
    listening = true;
    window.addEventListener('hashchange', repaint);
  }
  clearInterval(timer);
  const front = await api.get('/api/dash');
  const mine = [...front.sections, 'alerts'];
  const [path, search = ''] = location.hash.replace(/^#\/?/, '').split('?');
  const wanted = path.split('/')[0];
  const tab = mine.includes(wanted) ? wanted : mine[0];
  const body = h('div.cf-main');
  mount(host, h('div.sp-wrap.cf-shell',
    h('header.cf-top',
      h('h1.cf-title', 'Dashboard'),
      h('div.cf-top-side',
        h('span.cf-who', `Signed in as ${who}`),
        h('button.btn.ghost.sm', { onclick: signOut }, hl(), h('span', 'Sign out')))),
    h('nav.cf-nav', { 'aria-label': 'Sections' },
      h('div.cf-nav-group',
        h('span.cf-nav-title', 'The business'),
        ...mine.map((key) => h('a.cfg-tab', {
          href: key === mine[0] ? '#/' : `#/${key}`,
          'aria-current': key === tab ? 'page' : null,
        }, SECTION_NAMES[key])))),
    body));
  const paint = async () => {
    try {
      await TABS[tab](body, repaint, new URLSearchParams(search), front);
    } catch (e) {
      if (e?.status === 401) { location.reload(); return; }
      if (e?.status === 403 && e?.body?.error === 'two_factor_required') {
        location.reload();
        return;
      }
      mount(body, h('div.empty', h('h3', 'That could not be shown'),
        h('p', e?.message || 'Something went wrong.')));
      toastError(e, 'Could not read the dashboard');
    }
  };
  await paint();
  if (tab === 'servers' || tab === 'machines' || tab === 'alerts') every(paint);
}
