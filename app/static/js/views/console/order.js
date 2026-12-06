/* ============================================================
   console/order — ordering a server, and what became of an order.

   Two screens:

     #/order            choose a plan, see what it comes to, tick
                        what has to be agreed, press "Pay".
     #/bring/<SERVER>   the same, to bring back one of the
                        customer's servers that is kept after its
                        subscription ended (app/billing.py).
     #/order/<NUMBER>   one order: waiting for its payment, paid,
                        lapsed, or refunded.

   Nothing on these screens decides anything. The price shown is
   the server's quote; "Pay" sends the choice back together with
   the price that was shown, and the server works everything out
   again and refuses if any of it has changed (app/orders.py). A
   card number is never typed here: paying happens on Stripe's
   own page, and coming back from it proves nothing. This screen
   then ASKS whether the payment has arrived, and shows what the
   server says.

   Built from views/config/kit.js, the same parts the business
   screens use, and nothing else: no colour, size or margin is
   set in this file, so a new look is a change to the stylesheet.
   ============================================================ */

import {
  h, api, mount, page, card, sub, note, facts, button, state, field, selectInput,
  textInput, tick, choice, price, day, modal, refusal, sure, toastError, leaveFor,
} from '../config/kit.js';

const TERM = { month: 'Every month', quarter: 'Every 3 months', year: 'Every year' };
const PER = { month: 'a month', quarter: 'every 3 months', year: 'a year' };
const gb = (mb) => `${(Number(mb || 0) / 1024).toFixed(1).replace(/\.0$/, '')} GB`;

function countryName(code) {
  try {
    return new Intl.DisplayNames(undefined, { type: 'region' }).of(code) || code;
  } catch {
    return code;
  }
}

const cores = (pct) => {
  const n = Number(pct || 0) / 100;
  return `${String(n).replace(/\.0+$/, '')} CPU ${n === 1 ? 'core' : 'cores'}`;
};

const sizes = (plan) => [`${gb(plan.ram_mb)} memory`, cores(plan.cpu_pct),
  `${plan.disk_gb} GB disk`, `${plan.backup_slots} backups kept`].join(' · ');

/* --- a legal document, to read before agreeing ----------------- */

async function readDocument(doc) {
  try {
    const shown = await api.get(
      `/api/console/legal/${encodeURIComponent(doc.document)}?version=${doc.version}`);
    modal({
      title: `${shown.title} (version ${shown.version})`, wide: true,
      body: h('div.adm-form',
        sub(`Published ${day(shown.published)}.`),
        h('pre.cf-document', shown.body)),
    });
  } catch (e) {
    toastError(e, 'That document could not be opened');
  }
}

/* --- choosing --------------------------------------------------- */

const CLOSED = {
  maintenance: 'We are doing maintenance, so nothing can be ordered for the moment. '
    + 'Servers that are already running are not affected.',
  closed: 'Orders are not open right now.',
};

/* The kept server this order is to bring back, as the Billing page knows
   it ({server_id, name, until}); null when it cannot come back any more. */
async function keptServer(id) {
  const subs = (await api.get('/api/console/billing')).subscriptions || [];
  return subs.map((s) => s.kept).find((k) => k && k.server_id === id) || null;
}

async function chooseView(el, ctx) {
  const shop = await api.get('/api/console/shop');
  const back = ctx.back ? await keptServer(ctx.back) : null;
  if (shop.waiting?.length && (!shop.open || shop.waiting.length >= (shop.limit || 1))) {
    // One unpaid order at a time: the one that is waiting is the page.
    ctx.go(`#/order/${shop.waiting[0].number}`);
    return;
  }
  if (!shop.open) {
    mount(el, page('Order a server', null,
      note(CLOSED[shop.why] || CLOSED.closed, 'warn')));
    return;
  }

  const plans = shop.plans;
  const byCode = Object.fromEntries(plans.map((p) => [p.code, p]));
  const pick = {
    plan: (plans.find((p) => p.in_stock) || plans[0]).code,
    currency: plans[0].prices[0].currency, term: '', coupon: '',
  };
  let quote = null;
  let asking = 0;

  const pricesOf = (plan) => plan.prices.filter((p) => p.currency === pick.currency);
  const summary = h('div');
  const problem = h('div.cf-order-problem');
  const couponSaid = h('div');

  // What each plan costs is shown in the chosen currency, at its
  // shortest term; the term is chosen below it.
  const planSide = (plan) => {
    const offered = pricesOf(plan);
    if (!offered.length) return null;
    const p = offered.find((x) => x.term === 'month') || offered[0];
    return `${price(p.amount_minor, p.currency, p.decimals)} ${PER[p.term]}`;
  };
  const planBox = h('div');
  const termSelect = selectInput('', []);
  const termField = field('Paid', termSelect);
  termSelect.addEventListener('change', () => { pick.term = termSelect.value; requote(); });

  function paintPlans() {
    mount(planBox, choice('plan', plans.map((p) => ({
      value: p.code, title: p.name,
      under: [p.blurb, sizes(p), p.in_stock ? '' : 'Sold out right now'],
      side: planSide(p), off: !p.in_stock || !pricesOf(p).length,
    })), pick.plan, (code) => { pick.plan = code; paintTerms(); requote(); }));
  }

  function paintTerms() {
    const offered = pricesOf(byCode[pick.plan]).map((p) => p.term);
    if (!offered.includes(pick.term)) pick.term = offered.includes('month') ? 'month' : offered[0];
    mount(termSelect, ...offered.map((t) => h('option',
      { value: t, selected: t === pick.term }, TERM[t] || t)));
    termField.hidden = offered.length < 2;
  }

  const currencies = [...new Set(plans.flatMap((p) => p.prices.map((x) => x.currency)))];
  const currencySelect = selectInput(pick.currency, currencies.map((c) => [c, c.toUpperCase()]));
  const currencyField = field('Currency', currencySelect);
  currencyField.hidden = currencies.length < 2;
  currencySelect.addEventListener('change', () => {
    pick.currency = currencySelect.value;
    if (!pricesOf(byCode[pick.plan]).length) {
      pick.plan = (plans.find((p) => p.in_stock && pricesOf(p).length) || plans[0]).code;
    }
    paintPlans();
    paintTerms();
    requote();
  });

  const countries = shop.countries.map((c) => [c, countryName(c)])
    .sort((a, b) => a[1].localeCompare(b[1]));
  const country = selectInput(shop.countries.includes(shop.country) ? shop.country : '',
    [['', 'Choose your country'], ...countries]);
  // A server that comes back stays on its own machine: no choosing where.
  const region = shop.regions?.length && !back
    ? selectInput('', [['', 'Wherever there is room'], ...shop.regions.map((r) => [r.code, r.name])])
    : null;

  const code = textInput('', { max: 32, mono: true, placeholder: 'If you have one' });
  const applyCode = () => { pick.coupon = code.value.trim(); requote(); };
  code.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); applyCode(); }
  });

  const boxes = [
    ...shop.legal.map((doc) => ({
      key: doc.document, version: doc.version,
      node: tick('I have read and agree to the ',
        h('a', {
          href: '#', onclick: (e) => { e.preventDefault(); readDocument(doc); },
        }, doc.name), ` (version ${doc.version}).`),
    })),
    ...shop.checks.map((c) => ({
      key: c.key, version: c.version,
      node: tick(c.text, c.link ? ' ' : null, c.link
        ? h('a', { href: c.link, target: '_blank', rel: 'noopener noreferrer' }, 'Read it')
        : null),
    })),
  ];

  function paintSummary() {
    if (!quote) { mount(summary, sub('Working it out...')); return; }
    const q = quote;
    const money_ = (minor) => price(minor, q.price.currency, q.price.decimals);
    const taxWords = !shop.tax ? ''
      : shop.tax_inclusive ? ' Tax is included.'
        : ' Tax is added on the payment page, where your address is known.';
    mount(summary, facts([
      ['Plan', h('div.cf-two', h('b', q.plan.name), h('span.cf-under', sizes(q.plan)))],
      ['Price', `${money_(q.price.amount_minor)} ${PER[q.price.term]}`],
      q.coupon ? ['Discount', h('div.cf-two',
        h('b', `${money_(q.coupon.off_minor)} off with ${q.coupon.code}`),
        h('span.cf-under', (q.coupon.payments === 0 ? 'On every payment.'
          : q.coupon.payments === 1 ? 'On the first payment.'
            : `On the first ${q.coupon.payments} payments.`)
          + (q.coupon.held_back ? ' The code is worth more than we can take off this '
            + 'price, so part of it is not used.' : '')))] : null,
      ['You pay now', h('div.cf-two', h('span.cf-sum', money_(q.first_minor)),
        taxWords ? h('span.cf-under', taxWords.trim()) : null)],
      ['After that', `${money_(q.then_minor)} ${PER[q.price.term]}, next on `
        + `${new Date(q.renews * 1000).toLocaleDateString(undefined,
          { year: 'numeric', month: 'long', day: 'numeric' })}, until you cancel.`],
    ]));
  }

  async function requote() {
    const mine = ++asking;
    mount(couponSaid);
    try {
      const answer = await api.post('/api/console/shop/quote', {
        plan: pick.plan, term: pick.term, currency: pick.currency,
        ...(pick.coupon ? { coupon: pick.coupon } : {}),
      });
      if (mine !== asking) return;      // a newer choice has been made since
      quote = answer;
      if (pick.coupon && !answer.coupon) {
        mount(couponSaid, note(answer.coupon_error || 'That code cannot be used.', 'warn'));
        pick.coupon = '';
      }
    } catch (e) {
      if (mine !== asking) return;
      if (pick.coupon) {
        // The code is what was refused (too many tries, say): the price
        // without it still stands.
        mount(couponSaid, note(e?.message || 'That code cannot be used.', 'warn'));
        pick.coupon = '';
        requote();
        return;
      }
      quote = null;
      mount(problem, refusal(e));
    }
    paintSummary();
  }

  let paying = false;
  async function pay() {
    if (paying) return;
    mount(problem);
    if (!quote) { mount(problem, refusal({ message: 'There is no price to pay yet.' })); return; }
    if (!country.value) {
      mount(problem, refusal({ message: 'Choose your country first.' }));
      country.focus();
      return;
    }
    const open = boxes.find((b) => !b.node.input.checked);
    if (open) {
      mount(problem, refusal({ message: 'Every box has to be ticked before paying.' }));
      open.node.input.focus();
      return;
    }
    paying = true;
    try {
      const made = await api.post('/api/console/orders', {
        plan: pick.plan, term: pick.term, currency: pick.currency, country: country.value,
        ...(region?.value ? { region: region.value } : {}),
        ...(quote.coupon ? { coupon: quote.coupon.code } : {}),
        ...(back ? { bring_back: back.server_id } : {}),
        // What this page showed. The server refuses anything else.
        expect: { first_minor: quote.first_minor },
        agree: Object.fromEntries(boxes.map((b) => [b.key, b.version])),
      });
      if (!leaveFor(made.url)) ctx.go(`#/order/${made.order.number}`);
    } catch (e) {
      const what = e?.body?.error;
      if (what === 'order_waiting' && e.body.order) {
        ctx.go(`#/order/${e.body.order}`);
        return;
      }
      if (what === 'price_changed' && e.body.quote) {
        quote = e.body.quote;
        paintSummary();
      } else if (what === 'legal_changed' || what === 'sold_out' || what === 'closed'
        || what === 'bring_back') {
        // What is on offer, or what has to be agreed to, is not what
        // this page was drawn from any more: draw it again.
        await chooseView(el, ctx);
        mount(el.querySelector('.cf-order-problem') || problem, refusal(e));
        return;
      }
      mount(problem, refusal(e));
    } finally { paying = false; }
  }

  paintPlans();
  paintTerms();
  paintSummary();
  mount(el, page(back ? `Bring back ${back.name}` : 'Order a server',
    back ? 'Choose a plan and pay for it. The moment the payment arrives the server is '
      + 'yours again, as it was, with all its files, and runs on the plan you chose.'
      : 'Choose a plan and pay for it. The server is yours to set up the moment the '
      + 'payment arrives.',
    back ? note(`${back.name} is kept until ${day(back.until)}. Pay before then and it `
      + 'comes back; after that it is deleted.', 'warn') : null,
    ctx.back && !back ? note('That server can no longer be brought back. You can order '
      + 'a new one here.', 'warn') : null,
    shop.test ? note('Test mode: this order goes through Stripe\'s test system. No real '
      + 'money is taken, and the server you get is real.', 'warn') : null,
    card({ icon: 'box', title: 'The plan' },
      planBox,
      h('div.cf-row', termField, currencyField)),
    card({ icon: 'users', title: 'About you' },
      h('div.cf-row',
        field('Country', country, 'Where you live or your business is. Your address is '
          + 'asked for on the payment page.'),
        region ? field('Where the server runs', region) : null)),
    card({ icon: 'tag', title: 'A code' },
      h('div.cf-row',
        field('Discount code', code),
        h('div.btnrow', button('Apply', applyCode, { small: false }))),
      couponSaid),
    card({ icon: 'file', title: 'What it comes to' },
      summary,
      h('div.cf-stack', ...boxes.map((b) => b.node)),
      problem,
      h('div.btnrow', button('Pay', pay, { kind: 'primary', small: false, glyph: 'shield' })),
      sub(`You pay on Stripe's secure page, and have ${shop.pay_minutes} minutes to do `
        + 'it. Room for your server is kept for you meanwhile. We never see your card.'))));
  await requote();
}

/* --- one order -------------------------------------------------- */

/* Minutes and seconds until `until`, counting down while it is on the page. */
function clock(until, onEnd) {
  const node = h('span.cf-clock', { role: 'timer' });
  const paint = () => {
    const left = Math.max(0, Math.round(until - Date.now() / 1000));
    node.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
    return left;
  };
  paint();
  const timer = setInterval(() => {
    if (!node.isConnected) { clearInterval(timer); return; }
    if (!paint()) { clearInterval(timer); onEnd?.(); }
  }, 1000);
  return node;
}

function orderFacts(o) {
  const money_ = (minor) => price(minor, o.currency, o.decimals);
  return facts([
    ['Order', h('span.cf-states', h('code.cf-hint', o.number),
      o.test ? state('test mode', 'warn') : null)],
    ['Plan', h('div.cf-two', h('b', o.plan.name), h('span.cf-under', sizes(o.plan)))],
    ['Price', `${money_(o.list_minor)} ${PER[o.term] || ''}`],
    o.coupon ? ['Discount', `${money_(o.discount_minor)} off with ${o.coupon}`] : null,
    o.paid_minor !== null && o.paid_minor !== undefined
      ? ['Paid', money_(o.paid_minor) + (o.tax_minor ? `, ${money_(o.tax_minor)} of it tax` : '')]
      : ['To pay', money_(o.first_minor)],
    ['Ordered', day(o.created)],
  ]);
}

async function statusView(el, number, ctx) {
  let gone = false;
  let timer = null;
  let shown = '';
  const started = Date.now();
  ctx.leaving(() => { gone = true; clearTimeout(timer); });
  const box = h('div.cf-stack');
  const problem = h('div');
  const path = `/api/console/orders/${encodeURIComponent(number)}`;

  const act = async (send) => {
    mount(problem);
    try {
      const answer = await send();
      if (answer.url && leaveFor(answer.url)) return;
      render(answer.order);
    } catch (e) {
      mount(problem, refusal(e));
    }
  };

  function render(o) {
    if (gone) return;
    if (o.state !== shown) {
      shown = o.state;
      mount(box, ...screen(o));
    }
    clearTimeout(timer);
    if (o.state === 'awaiting_payment') {
      // Quick while somebody is likely to be watching, then slower. Each
      // look costs the server a read; it asks Stripe far less often.
      const wait = Date.now() - started < 120000 ? 4000 : 15000;
      timer = setTimeout(() => look().catch(() => {}), wait);
    }
  }

  async function look() {
    try {
      render((await api.post(`${path}/check`, {})).order);
    } catch (e) {
      if (gone) return;
      if (e?.status === 404 || e?.status === 401) throw e;
      timer = setTimeout(() => look().catch(() => {}), 15000);   // try again quietly
    }
  }

  function screen(o) {
    const again = h('div.btnrow', button('Order a server', () => ctx.go('#/order'),
      { small: false }));
    if (o.state === 'awaiting_payment') {
      return [
        card({ icon: 'clock', title: 'Waiting for your payment' },
          sub('If you have just paid, this page says so within a few seconds; there is '
            + 'nothing to press. If you have not, the room for your server is kept '
            + 'until the time below runs out.'),
          facts([['Time left to pay', o.pay_until ? clock(o.pay_until, () => look().catch(() => {}))
            : 'a few minutes']]),
          problem,
          h('div.btnrow',
            button('Go to the payment page', () => act(() => api.post(`${path}/pay`, {})),
              { kind: 'primary', small: false, glyph: 'shield' }),
            button('Cancel this order', async () => {
              if (await sure({
                title: 'Cancel this order?',
                message: 'Its payment page is closed and the room kept for it is given '
                  + 'up. Nothing is charged.',
                button: 'Cancel the order',
              })) act(async () => ({ order: (await api.post(`${path}/cancel`, {})).order }));
            }, { kind: 'ghost', small: false }))),
        card({ icon: 'file', title: 'The order' }, orderFacts(o)),
      ];
    }
    if (o.state === 'paid' || o.state === 'set_up') {
      return [
        card({ icon: 'shield', title: 'Paid. Thank you' },
          note(o.state === 'set_up' && o.bring_back && o.server_id === o.bring_back
            ? 'Your server is back, as it was, with all its files. Start it when you like.'
            : o.state === 'set_up' ? 'Your server has been made.'
              : 'Your room is ready. Choose what to install in it and your server is '
                + 'made in a minute or two.', 'ok'),
          h('div.btnrow', o.state === 'set_up' && o.server_id
            ? button('Open your server',
              () => ctx.go(`#/server/${encodeURIComponent(o.server_id)}`),
              { kind: 'primary', small: false })
            : button('Create your server', () => ctx.go('#/'),
              { kind: 'primary', small: false, glyph: 'plus' })),
          sub('The invoice comes by email from Stripe.')),
        card({ icon: 'file', title: 'The order' }, orderFacts(o)),
      ];
    }
    if (o.state === 'setup_failed' || o.state === 'refunded') {
      const done = o.state === 'refunded';
      // Paid from a billing address in a country we do not sell to yet: said
      // as it is, since the customer can do something about it.
      const where = o.refused_country
        ? `Your billing address is in a country we do not sell to yet (${countryName(
          o.refused_country)}), so no server was set up. `
        : '';
      return [
        card({ icon: 'file', title: done ? 'Refunded in full'
          : o.refused_country ? 'We do not sell there yet' : 'We could not set your server up' },
          note(where
            ? where + (done ? 'The whole amount has been sent back. It can take a few '
              + 'days to show on your statement.'
              : 'The whole amount is being sent back; you do not need to do anything.')
            : done
              ? 'Your payment arrived, but we could not set your server up, so the whole '
                + 'amount has been sent back. It can take a few days to show on your '
                + 'statement.'
              : 'Your payment arrived, but we could not set your server up. The whole '
                + 'amount is being sent back; you do not need to do anything.', 'warn'),
          again),
        card({ icon: 'file', title: 'The order' }, orderFacts(o)),
      ];
    }
    return [
      card({ icon: 'file', title: 'This order was not paid' },
        note('It was closed and the room kept for it was given up. Nothing was charged.'),
        again),
      card({ icon: 'file', title: 'The order' }, orderFacts(o)),
    ];
  }

  mount(el, page('Your order', null, box));
  try {
    await look();
  } catch (e) {
    if (e?.status !== 404) throw e;
    mount(box, noSuchOrder(ctx));
  }
}

function noSuchOrder(ctx) {
  return card({ icon: 'file', title: 'No such order' },
    sub('There is no order with that number on this account.'),
    h('div.btnrow', button('Order a server', () => ctx.go('#/order'), { small: false })));
}

/* What an order's number looks like. Anything else in the address bar is
   not asked about at all: it is no such order, without a request. */
const NUMBER = /^[A-Z0-9]{4}(-[A-Z0-9]{4}){2}$/;

export async function orderView(el, number, ctx) {
  if (!number) { await chooseView(el, ctx); return; }
  const wanted = String(number).toUpperCase();
  if (NUMBER.test(wanted)) { await statusView(el, wanted, ctx); return; }
  mount(el, page('Your order', null, noSuchOrder(ctx)));
}
