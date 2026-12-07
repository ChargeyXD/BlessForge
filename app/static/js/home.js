/* ============================================================
   home — the public home page: what is for sale, read live.

   Nobody signs in here and nothing is paid here. The page reads
   /api/home (app/storefront.py) and shows:

     #/               the plans on offer, their prices in the
                      chosen currency, "sold out", and an Order
                      link to the console with the plan chosen
     #/about          who sells: the business's name, address,
                      email and numbers, as the owner set them
     #/legal/<doc>    the current version of a legal document
     #/report         reporting abuse: a server breaking the law
                      or the acceptable use policy (app/abuse.py)

   with the owner's announcements on top and the legal links at
   the foot. When ordering is closed the plans say so and Order
   is off. Everything shown is what the server said; the
   console works the order out again from scratch.

   This is the page WORKING, not its look: the look of the
   public site is being designed on its own and will be laid
   over these same parts. So it is built from the kit the
   business screens use and the `site-` rules in shrine.css,
   and nothing in this file sets a colour, a size or a margin.
   ============================================================ */

import { h, hl, mount, api, applyTheme, readTheme } from './core.js';
import { noticeBanner } from './notices.js';
import {
  page, card, sub, note, nothing, facts, state, field, selectInput, price, day, textInput,
  textArea, tick, button, refusal,
} from './views/config/kit.js';
import { personCheck } from './person.js';
import { TERM, sizes, countryName } from './views/plans.js';

const main = document.getElementById('home');
const STALE_MS = 30000;

let data = null;
let readAt = 0;
let currency = '';

const CLOSED = {
  maintenance: 'We are doing maintenance, so nothing can be ordered for the moment. '
    + 'Servers that are already running are not affected.',
  closed: 'Orders are not open yet.',
};

const MOJANG = 'Not an official Minecraft product. Not approved by or associated with '
  + 'Mojang or Microsoft.';

const list = (words) => (words.length < 2 ? words.join('')
  : `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`);

/* --- the frame: name, menu, announcements, the foot ------------- */

function frame(where, ...body) {
  const link = (label, href, key) => h('a.cfg-tab', {
    href, 'aria-current': where === key ? 'page' : null,
  }, label);
  return h('div.sp-wrap.site',
    h('header.site-top',
      h('a.site-brand', { href: '#/' }, h('b', data.brand)),
      h('nav.site-nav', { 'aria-label': 'The site' },
        link('Plans', '#/', 'plans'), link('About us', '#/about', 'about')),
      data.console ? h('a.btn.ghost.sm', { href: `${data.console}/` },
        hl(), h('span', 'Sign in')) : null),
    noticeBanner(data.notices),
    ...body,
    h('footer.site-foot',
      h('nav.site-links', { 'aria-label': 'Legal' },
        ...data.legal.map((d) => h('a', { href: `#/legal/${d.document}` }, d.name)),
        h('a', { href: '#/about' }, 'About us'),
        h('a', { href: '#/report' }, 'Report abuse')),
      h('p', MOJANG)));
}

/* --- the plans ---------------------------------------------------- */

function orderHref(plan) {
  const q = new URLSearchParams({ plan: plan.code, currency });
  return `${data.console}/?${q}`;
}

function planCard(plan) {
  const offered = plan.prices.filter((p) => p.currency === currency);
  const can = data.open && plan.in_stock && offered.length > 0 && !!data.console;
  const label = plan.in_stock ? 'Order' : 'Sold out';
  return h('div.site-plan', card({
    title: plan.name, actions: plan.in_stock ? null : state('sold out', 'ghost'),
  },
  plan.blurb ? sub(plan.blurb) : null,
  h('p.site-sizes', sizes(plan)),
  offered.length
    ? h('ul.site-prices', ...offered.map((p) => h('li',
      h('span', TERM[p.term] || p.term),
      h('b.site-price', price(p.amount_minor, p.currency, p.decimals)))))
    : nothing('Not sold in this currency.'),
  h('div.btnrow',
    can ? h('a.btn.primary', { href: orderHref(plan) }, hl(), h('span', label))
      : h('button.btn.primary', { type: 'button', disabled: true }, hl(), h('span', label)))));
}

function taxLine() {
  if (!data.tax) return null;
  return data.tax_inclusive ? 'Prices include tax where it applies.'
    : 'Tax is added on the payment page where it applies.';
}

function plansView() {
  const currencies = [...new Set(data.plans.flatMap((p) => p.prices.map((x) => x.currency)))];
  if (!currencies.includes(currency)) currency = currencies[0] || '';

  const where = [
    data.countries.length
      ? `We sell to customers in ${list(data.countries.map(countryName).sort())}.` : null,
    data.regions.length ? `Servers run in ${list(data.regions)}.` : null,
    taxLine(),
  ].filter(Boolean);

  let pickCurrency = null;
  if (currencies.length > 1) {
    const select = selectInput(currency, currencies.map((c) => [c, c.toUpperCase()]));
    select.addEventListener('change', () => { currency = select.value; paint(); });
    pickCurrency = h('div.site-pick', field('Prices in', select));
  }

  return frame('plans', page('Plans',
    'Minecraft servers, ready the moment they are paid for. You sign in, or make an '
    + 'account, on the next page, and pay on Stripe\'s.',
    !data.open ? note(CLOSED[data.why] || CLOSED.closed, 'warn')
      : data.test ? note('Ordering is being tested: only test accounts can order for now, '
        + 'with test cards.') : null,
    !data.console && data.open ? note('Ordering is not set up at this address yet.', 'warn')
      : null,
    pickCurrency,
    data.plans.length ? h('div.site-plans', ...data.plans.map(planCard))
      : nothing('No plans are on offer yet.'),
    where.length ? h('div.site-where', ...where.map((line) => sub(line))) : null));
}

/* --- who sells ------------------------------------------------------ */

function aboutView() {
  const b = data.business;
  const rows = [
    ['Business', b.name], ['Address', b.address],
    ['Email', b.email ? h('a', { href: `mailto:${b.email}` }, b.email) : ''],
    ['Company number', b.number], ['VAT number', b.tax_number],
  ].filter(([, value]) => value);
  return frame('about', page('About us', null,
    card({ title: 'Who you buy from' },
      rows.length ? facts(rows) : nothing('The business\'s details are not filled in yet.')),
    sub(MOJANG)));
}

/* --- a legal document ------------------------------------------------ */

async function legalView(name) {
  let shown;
  try {
    shown = await api.get(`/api/home/legal/${encodeURIComponent(name)}`);
  } catch (e) {
    return frame('legal', page('Not published', null,
      nothing(e.status === 404 ? 'There is no such document here yet.'
        : 'It could not be read just now. Try again in a moment.')));
  }
  return frame('legal', page(shown.title,
    `${shown.name}, version ${shown.version}, published ${day(shown.published)}.`,
    card({ title: shown.name }, h('pre.cf-document', shown.body))));
}

/* --- reporting abuse ------------------------------------------------ */

async function reportView() {
  let form;
  try {
    form = await api.get('/api/home/report');
  } catch {
    return frame('report', page('Report abuse', null,
      nothing('The form could not be read just now. Try again in a moment.')));
  }
  const kinds = Object.entries(form.categories);
  const category = selectInput('', [['', 'Pick one'], ...kinds]);
  const target = textInput('', { max: form.most.target,
    placeholder: 'The server\'s address, e.g. play.example.org:25565' });
  const body = textArea('', { rows: 8, max: form.most.body });
  const name = textInput('', { max: form.most.name });
  const email = textInput('', { type: 'email', max: 254 });
  const faith = tick('I believe, in good faith, that what I report here is accurate and '
    + 'complete.');
  const person = form.turnstile ? personCheck(form.turnstile) : null;
  const problem = h('div');
  const nameless = h('p.cf-hint');
  const box = h('div');
  let busy = false;
  const explain = () => {
    nameless.textContent = form.nameless.includes(category.value)
      ? 'For this kind of report your name and address are not needed. If you give an '
        + 'address, we tell you what we decided.'
      : 'We need your name and an address, to tell you what we decided. We do not pass '
        + 'them to the customer.';
  };
  category.addEventListener('change', explain);
  explain();

  const send = async () => {
    if (busy) return;
    busy = true;
    mount(problem);
    try {
      const got = await api.post('/api/home/report', {
        category: category.value, target: target.value, body: body.value,
        name: name.value, email: email.value, good_faith: faith.input.checked,
        turnstile: person?.token() || undefined,
      });
      mount(box, card({ title: 'Thank you' },
        note(`We received your report ${got.number} on ${day(got.received)}.`, 'ok'),
        sub(email.value.trim() ? 'We have sent a receipt to the address you gave, and '
          + 'will tell you there what we decided.' : 'Keep the number if you want to refer '
          + 'to this report.')));
    } catch (e) {
      person?.reset();
      mount(problem, refusal(e));
    } finally { busy = false; }
  };

  mount(box, card({ title: 'What is wrong' },
    h('form.cf-form', { onsubmit: (e) => { e.preventDefault(); send(); } },
      field('What kind of problem', category),
      field('Where it is', target, 'The address players join, a server\'s name, or a web '
        + 'address: as exactly as you can, so that we can find it.'),
      field('What is wrong, and why', body, 'What you saw, when, and why you think it breaks '
        + 'the law or our acceptable use policy.'),
      h('div.cf-row', field('Your name', name), field('Your email address', email)),
      nameless,
      faith,
      person?.node || null,
      problem,
      h('div.btnrow.cf-form-foot',
        button('Send the report', send, { kind: 'primary', small: false })))));
  return frame('report', page('Report abuse',
    'Tell us about a server we host that breaks the law or our acceptable use policy. '
      + 'A person reads every report. To ask about your own server, sign in and use '
      + 'Support instead.',
    box));
}

/* --- reading and painting ------------------------------------------ */

async function read(force = false) {
  if (!force && data && Date.now() - readAt < STALE_MS) return true;
  try {
    data = await api.get('/api/home');
    readAt = Date.now();
    return true;
  } catch (e) {
    if (data) return true;          // what was read last is still shown
    mount(main, h('div.sp-wrap', h('div.empty',
      h('h3', e.status === 503 ? 'This site is not open yet' : 'The page could not be read'),
      h('p', 'Try again in a moment.'))));
    return false;
  }
}

async function paint() {
  if (!await read()) return;
  const [where, name] = location.hash.replace(/^#\/?/, '').split('/');
  let view;
  if (where === 'about') view = aboutView();
  else if (where === 'legal' && name) view = await legalView(decodeURIComponent(name));
  else if (where === 'report') view = await reportView();
  else view = plansView();
  document.title = where === 'about' ? `About us · ${data.brand}`
    : where === 'report' ? `Report abuse · ${data.brand}`
    : where === 'legal' ? `${data.brand}` : `Plans · ${data.brand}`;
  mount(main, view);
}

applyTheme(readTheme());
window.addEventListener('hashchange', () => { paint(); window.scrollTo(0, 0); });
// The plans are read again now and then, so "sold out" and the prices
// follow what the owner sets while the page stays open.
setInterval(() => {
  if (document.visibilityState === 'visible' && location.hash.replace(/^#\/?/, '') === '') {
    read(true).then((ok) => { if (ok) paint(); });
  }
}, 60000);
paint();
