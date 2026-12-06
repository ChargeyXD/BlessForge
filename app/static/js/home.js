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
  page, card, sub, note, nothing, facts, state, field, selectInput, price, day,
} from './views/config/kit.js';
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
        h('a', { href: '#/about' }, 'About us')),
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
  else view = plansView();
  document.title = where === 'about' ? `About us · ${data.brand}`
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
