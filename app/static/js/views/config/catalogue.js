/* ============================================================
   config/catalogue — what is sold, what it costs, and what may
   be taken off.

   A plan is a size: memory, CPU, disk. It has a price per
   currency and term, and a price is never edited: saying what a
   plan costs "from now on" retires the price on offer and makes
   a new one, so whoever pays the old price is not moved and the
   past stays readable (app/catalogue.py).

   A coupon takes a percentage or an amount off. None can bring
   a price under the floor, which is one setting on this page.
   ============================================================ */

import {
  h, api, field, page, card, sub, note, facts, table, actions, twoLine, button, state,
  textInput, numberInput, selectInput, check, formDialog, shownOnce, change, sure, noteUnlock,
  money, toMinor, day, ago, plural, toLocalInput, fromLocalInput, toast, toastError, mount,
} from './kit.js';

const gb = (mb) => `${(Number(mb || 0) / 1024).toFixed(1).replace(/\.0$/, '')} GB`;
const TERM_WORDS = { month: 'a month', quarter: 'every 3 months', year: 'a year' };
const term = (key) => TERM_WORDS[key] || key;

/* --- plans ------------------------------------------------------ */

function planFields(plan, bounds) {
  const span = (key) => ({ min: bounds[key]?.[0], max: bounds[key]?.[1] });
  const f = {
    code: textInput(plan?.code, { max: 32, mono: true, placeholder: 'fox-4' }),
    name: textInput(plan?.name, { max: 64, placeholder: 'Fox 4' }),
    blurb: textInput(plan?.blurb, { max: 200, placeholder: 'One line for the storefront' }),
    ram: numberInput(plan ? plan.ram_mb / 1024 : 4, {
      min: (bounds.ram_mb?.[0] || 1024) / 1024, max: (bounds.ram_mb?.[1] || 262144) / 1024,
      step: 0.5 }),
    cpu: numberInput(plan?.cpu_pct ?? 100, { ...span('cpu_pct'), step: 25 }),
    disk: numberInput(plan?.disk_gb ?? 10, span('disk_gb')),
    backups: numberInput(plan?.backup_slots ?? 3, span('backup_slots')),
    databases: numberInput(plan?.max_databases ?? 0, span('max_databases')),
    position: numberInput(plan?.position ?? 0, span('position')),
  };
  const nodes = [
    plan ? null : field('Code', f.code,
      'Short, lower case, no spaces. It names the plan in links and in the log, and '
      + 'is not changed later.'),
    field('Name', f.name, 'What customers see.'),
    field('One line about it', f.blurb),
    h('div.cf-row',
      field('Memory (GB)', f.ram),
      field('CPU (%)', f.cpu, '100 is one core.'),
      field('Disk (GB)', f.disk)),
    h('div.cf-row',
      field('Backups kept', f.backups),
      field('Databases', f.databases),
      field('Place in the list', f.position, 'Lower comes first.')),
  ];
  const read = () => ({
    ...(plan ? {} : { code: f.code.value.trim() }),
    name: f.name.value.trim(),
    blurb: f.blurb.value.trim(),
    ram_mb: Math.round(Number(f.ram.value) * 1024),
    cpu_pct: Number(f.cpu.value),
    disk_gb: Number(f.disk.value),
    backup_slots: Number(f.backups.value),
    max_databases: Number(f.databases.value),
    position: Number(f.position.value),
  });
  return { nodes, read };
}

function newPlan(data, repaint) {
  const form = planFields(null, data.bounds);
  formDialog({
    title: 'New plan',
    lead: 'A plan is a size. It has no price until you give it one, and nothing can '
      + 'be bought until it has.',
    fields: form.nodes, button: 'Make the plan', repaint,
    send: () => api.post('/api/config/plans', form.read()),
    done: (a) => `${a.plan.name} was made`,
  });
}

function editPlan(plan, data, repaint) {
  const form = planFields(plan, data.bounds);
  formDialog({
    title: `Change ${plan.name}`,
    lead: plan.holders
      ? `${plural(plan.holders, 'customer holds', 'customers hold')} room given by this `
        + 'plan. They keep the size it had when it was given; a change here is for '
        + 'whoever comes next.'
      : 'A change here applies to whoever is given or buys this plan from now on.',
    fields: form.nodes, repaint,
    send: () => api.put(`/api/config/plans/${plan.id}`, form.read()),
    done: (a) => (a.changed.length ? `${plan.name} was changed` : 'Nothing was different'),
  });
}

function priceForm(plan, data, current, repaint) {
  const codes = Object.keys(data.currencies);
  const currency = selectInput(current?.currency || codes[0],
    codes.map((c) => [c, c.toUpperCase()]));
  const every = selectInput(current?.term || 'month',
    Object.keys(data.terms).map((t) => [t, term(t)]));
  const places = () => data.currencies[currency.value]?.decimals ?? 2;
  const amount = textInput(
    current ? (current.amount_minor / 10 ** current.decimals).toFixed(current.decimals) : '',
    { mode: 'decimal', placeholder: '0.00' });
  amount.classList.add('cf-figure');
  if (current) { currency.disabled = true; every.disabled = true; }
  formDialog({
    title: current ? `Change what ${plan.name} costs` : `A price for ${plan.name}`,
    lead: current
      ? `It costs ${money(current.amount_minor, current.currency, current.decimals)} `
        + `${term(current.term)} now. That price is kept and retired; this is a new one `
        + 'from now on, and nobody already paying is moved to it.'
      : 'One price per currency and term. Changing it later makes a new price and '
        + 'keeps this one.',
    fields: [
      h('div.cf-row', field('Currency', currency), field('Charged', every)),
      field('Amount', amount, 'In whole units, such as 5 or 5.50.'),
    ],
    button: current ? 'Set the new price' : 'Set the price', repaint,
    send: () => {
      const minor = toMinor(amount.value, places());
      if (minor === null) {
        throw new Error(`That is not an amount in ${currency.value.toUpperCase()}.`);
      }
      return api.put(`/api/config/plans/${plan.id}/prices`, {
        currency: currency.value, term: every.value, amount_minor: minor });
    },
    done: (a) => (a.changed
      ? `${plan.name} costs ${money(a.price.amount_minor, a.price.currency, a.price.decimals)} `
        + `${term(a.price.term)} from now on`
      : 'That is what it costs already'),
  });
}

/* A change made by a button on the page, not a form. `ask` is put to the
   owner first when the change cannot be taken back. */
async function act(send, words, repaint, ask) {
  if (ask && !(await sure(ask))) return;
  try {
    await change(send);
    if (words) toast(words, 'ok');
  } catch (e) {
    if (e?.status === 401) { location.reload(); return; }
    toastError(e);
  }
  repaint();
}

function planCard(plan, data, repaint) {
  const prices = table(['Currency', 'Charged', '#Price', 'Since', 'Copy at Stripe', ''],
    plan.prices.map((p) => [
      p.currency.toUpperCase(), term(p.term),
      money(p.amount_minor, p.currency, p.decimals), ago(p.since),
      // Made there the first time somebody orders at this price.
      p.in_stripe ? ['test', 'live'].filter((m) => p.stripe?.[m]).join(' and ')
        : h('span.muted', 'not yet'),
      actions(
        button('Change', () => priceForm(plan, data, p, repaint)),
        button('Stop offering', () => act(
          () => api.del(`/api/config/prices/${p.id}`),
          `${plan.name} is no longer offered ${term(p.term)} in ${p.currency.toUpperCase()}`,
          repaint, {
            title: 'Stop offering this price?',
            message: `${plan.name} can no longer be bought ${term(p.term)} in `
              + `${p.currency.toUpperCase()}. Whoever pays this price already keeps it. `
              + 'To offer it again you set a price again.',
            button: 'Stop offering', danger: false,
          }), { kind: 'ghost' })),
    ]), 'No price yet, so it cannot be bought.');
  const past = plan.past_prices.length ? h('details.cf-more',
    h('summary', `${plural(plan.past_prices.length, 'earlier price')}`),
    table(['Currency', 'Charged', '#Price', 'From', 'Until'],
      plan.past_prices.map((p) => [
        p.currency.toUpperCase(), term(p.term),
        money(p.amount_minor, p.currency, p.decimals), day(p.since), day(p.retired)]))) : null;
  return card({
    icon: 'box', title: plan.name, count: plan.code,
    actions: [
      state(plan.active ? 'on offer' : 'off offer', plan.active ? 'ok' : 'ghost'),
      button('Change', () => editPlan(plan, data, repaint)),
      button(plan.active ? 'Take off offer' : 'Put on offer', () => act(
        () => api.put(`/api/config/plans/${plan.id}`, { active: !plan.active }),
        `${plan.name} is ${plan.active ? 'off' : 'on'} offer`, repaint), { kind: 'ghost' }),
      button('Remove', () => act(
        () => api.del(`/api/config/plans/${plan.id}`), `${plan.name} was removed`, repaint, {
          title: `Remove ${plan.name}?`,
          message: 'The plan and its prices go for good. A plan somebody was ever given '
            + 'or sold cannot be removed, only taken off offer.',
        }),
      { kind: 'ghost', glyph: 'trash', title: 'Only a plan nobody was ever given or sold' }),
    ],
  },
  plan.blurb ? sub(plan.blurb) : null,
  facts([
    ['Memory', gb(plan.ram_mb)],
    ['CPU', `${plan.cpu_pct}%`],
    ['Disk', `${plan.disk_gb} GB`],
    ['Backups kept', String(plan.backup_slots)],
    ['Databases', String(plan.max_databases)],
    ['Held by', plan.holders || plan.subscribers
      ? `${plural(plan.holders, 'customer')}, ${plural(plan.subscribers, 'subscription')}`
      : 'nobody yet'],
  ]),
  prices,
  h('div.btnrow', button('Add a price', () => priceForm(plan, data, null, repaint),
    { glyph: 'plus' })),
  past);
}

export async function plansTab(body, repaint) {
  const data = await api.get('/api/config/plans');
  noteUnlock(data.unlock);
  mount(body, page('Plans and prices',
    'What can be bought, and what each costs. A price is never edited: a change makes '
    + 'a new price and keeps the old one, so nobody already paying is moved.',
    h('div.btnrow', button('New plan', () => newPlan(data, repaint),
      { kind: 'primary', glyph: 'plus' })),
    ...(data.plans.length
      ? data.plans.map((p) => planCard(p, data, repaint))
      : [note('No plans yet. Until there is one with a price, room is given by hand '
          + 'under Customers.')])));
}

/* --- coupons ----------------------------------------------------- */

const COUPON_STATES = {
  on: ['works', 'ok'], off: ['switched off', 'ghost'],
  expired: ['expired', 'warn'], used_up: ['used up', 'warn'],
};

const worth = (c) => (c.kind === 'percent' ? `${c.value}% off`
  : `${money(c.value, c.currency, c.decimals)} off`);

/* How many payments it comes off: 0 is every one. */
const lasts = (c) => (c.payments === 0 ? 'every payment'
  : c.payments === 1 ? 'the first payment only' : `the first ${c.payments} payments`);

function newCoupon(data, repaint) {
  const kind = selectInput('percent', [['percent', 'A percentage'], ['amount', 'An amount']]);
  const value = textInput('', { mode: 'decimal', placeholder: '20' });
  value.classList.add('cf-figure');
  const currency = selectInput('usd', data.currencies.map((c) => [c, c.toUpperCase()]));
  const code = textInput('', { max: 32, mono: true, placeholder: 'Made up if left empty' });
  const uses = numberInput('', { min: 1, max: 1000000 });
  const until = h('input.inp', { type: 'datetime-local' });
  const memo = textInput('', { max: 200, placeholder: 'What it is for' });
  const span = selectInput('1', [['1', 'The first payment only'],
    ['n', 'The first few payments'], ['0', 'Every payment']]);
  const count = numberInput(3, { min: 2, max: data.max_payments || 36 });
  const countField = field('How many payments', count);
  const currencyField = field('Currency', currency,
    'An amount is in one currency and only applies to prices in it.');
  const sync = () => {
    currencyField.hidden = kind.value !== 'amount';
    countField.hidden = span.value !== 'n';
  };
  kind.addEventListener('change', sync);
  span.addEventListener('change', sync);
  sync();
  formDialog({
    title: 'New coupon',
    lead: `No discount may bring a price under ${data.floor_pct}% of its list price, `
      + `so a percentage can be at most ${data.most_percent}. What a coupon is worth, `
      + 'and how many payments it comes off, are fixed once it exists.',
    fields: [
      h('div.cf-row', field('Takes off', kind), field('How much', value), currencyField),
      h('div.cf-row',
        field('Comes off', span, 'A customer pays every month, quarter or year. This '
          + 'says how many of those payments are discounted.'),
        countField),
      field('Code', code, 'What the customer types. Letters and digits.'),
      h('div.cf-row',
        field('Can be used', uses, 'Times in all. Empty for no limit.'),
        field('Until', until, 'Empty for no end date.')),
      field('Note', memo, 'Only you see it.'),
    ],
    button: 'Make the coupon',
    send: () => {
      const amount = kind.value === 'amount';
      const places = data.decimals?.[currency.value] ?? 2;
      const number = amount ? toMinor(value.value, places) : Number(value.value);
      if (number === null || !Number.isInteger(number)) {
        throw new Error(amount ? 'That is not an amount.' : 'A percentage is a whole number.');
      }
      return api.post('/api/config/coupons', {
        kind: kind.value, value: number,
        payments: span.value === 'n' ? Number(count.value) : Number(span.value),
        ...(amount ? { currency: currency.value } : {}),
        ...(code.value.trim() ? { code: code.value.trim() } : {}),
        ...(uses.value ? { max_redemptions: Number(uses.value) } : {}),
        ...(until.value ? { expires: fromLocalInput(until.value) } : {}),
        ...(memo.value.trim() ? { note: memo.value.trim() } : {}),
      });
    },
    after: (a) => shownOnce({
      title: 'The coupon',
      lead: `${worth(a.coupon)}, on ${lasts(a.coupon)}. This is the code to hand out; `
        + 'it stays in the list.',
      value: a.coupon.code, after: repaint,
    }),
  });
}

function editCoupon(c, repaint) {
  const uses = numberInput(c.max_redemptions ?? '', { min: 1, max: 1000000 });
  const until = h('input.inp', { type: 'datetime-local', value: toLocalInput(c.expires) });
  const memo = textInput(c.note, { max: 200 });
  const on = check('It can be used', c.active);
  formDialog({
    title: `Change ${c.code}`,
    lead: `${worth(c)} on ${lasts(c)}, used ${plural(c.redeemed, 'time')}. What it is `
      + 'called, what it is worth and how long it lasts stay as they are: switch it '
      + 'off and make another for that.',
    fields: [
      on,
      h('div.cf-row',
        field('Can be used', uses, 'Times in all. Empty for no limit.'),
        field('Until', until, 'Empty for no end date.')),
      field('Note', memo),
    ],
    repaint,
    send: () => api.put(`/api/config/coupons/${c.id}`, {
      active: on.input.checked,
      max_redemptions: uses.value ? Number(uses.value) : null,
      expires: until.value ? fromLocalInput(until.value) : null,
      note: memo.value.trim(),
    }),
    done: (a) => (a.changed.length ? `${c.code} was changed` : 'Nothing was different'),
  });
}

function floorForm(data, repaint) {
  const floor = numberInput(data.floor_pct, { min: 0, max: 100 });
  formDialog({
    title: 'The floor',
    lead: 'The lowest a discount may bring a price to, as a share of the list price. '
      + '100 allows no discount at all; 0 allows giving a plan away. It is held when a '
      + 'coupon is made and again when one is used.',
    fields: [field('Percent of the list price', floor)],
    repaint,
    send: () => api.put('/api/config/settings', {
      changes: { 'discount.floor_pct': Number(floor.value) } }),
    done: () => `No discount goes under ${floor.value}% of the list price now`,
  });
}

export async function couponsTab(body, repaint) {
  const data = await api.get('/api/config/coupons');
  noteUnlock(data.unlock);
  const rows = data.coupons.map((c) => {
    const [words, tone] = COUPON_STATES[c.state] || [c.state, ''];
    return [
      twoLine(c.code, c.note),
      twoLine(worth(c), lasts(c)),
      c.max_redemptions ? `${c.redeemed} of ${c.max_redemptions}` : String(c.redeemed),
      c.expires ? day(c.expires) : 'no end date',
      h('span.cf-states', state(words, tone),
        c.held_back ? state('held by the floor', 'warn') : null,
        c.no_price ? state(`nothing on offer in ${c.currency.toUpperCase()}`, 'warn') : null),
      actions(
        button('Change', () => editCoupon(c, repaint)),
        button('Remove', () => act(() => api.del(`/api/config/coupons/${c.id}`),
          `${c.code} was removed`, repaint, {
            title: `Remove ${c.code}?`,
            message: 'The code stops working and leaves the list. A coupon somebody has '
              + 'used cannot be removed, only switched off.',
          }),
        { kind: 'ghost', glyph: 'trash', title: 'Only a coupon nobody has used' })),
    ];
  });
  mount(body, page('Coupons',
    'A code that takes a percentage or an amount off. None of them can bring a price '
    + 'under the floor.',
    card({
      icon: 'shield', title: 'The floor',
      actions: button('Change', () => floorForm(data, repaint)),
    }, facts([
      ['A discounted price is at least', `${data.floor_pct}% of the list price`],
      ['So a percentage coupon is at most', `${data.most_percent}%`],
    ])),
    card({
      icon: 'tag', title: 'Coupons', count: data.coupons.length,
      actions: button('New coupon', () => newCoupon(data, repaint),
        { kind: 'primary', glyph: 'plus' }),
    }, table(['Code', 'Worth', '#Used', 'Until', 'State', ''], rows,
      'No coupons yet.'))));
}
