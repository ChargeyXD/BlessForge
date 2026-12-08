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

import {
  h, mount, api, applyTheme, readTheme, icon, brand, brandMark, mascot, petalsArt, toriiArt,
  segmented, seal, lanternMeter,
} from './core.js';
import { noticeBanner } from './notices.js';
import {
  page, card, sub, note, nothing, facts, field, selectInput, price, day, textInput,
  textArea, tick, button, refusal,
} from './views/config/kit.js';
import { personCheck } from './person.js';
import { TERM, PER, gb, cores, countryName } from './views/plans.js';

const main = document.getElementById('home');
const STALE_MS = 30000;
const SVG_NS = 'http://www.w3.org/2000/svg';

let data = null;
let readAt = 0;
let currency = '';
let term = 'month';

const CLOSED = {
  maintenance: ['Maintenance.', 'Ordering is paused for now. Servers that are already '
    + 'running are not affected.', 'warn'],
  closed: ['Orders are not open yet.', 'You can read the plans; Order switches on the '
    + 'day we open.', 'info'],
};

const MOJANG = 'Not an official Minecraft product. Not approved by or associated with '
  + 'Mojang or Microsoft.';

const LOADERS = [
  ['Paper', 'loader-paper.png'], ['Purpur', 'loader-purpur.png'],
  ['Fabric', 'loader-fabric.png'], ['Forge', 'loader-forge.png'],
  ['NeoForge', 'loader-neoforge.png'], ['Quilt', 'loader-quilt-light.png'],
  ['Spigot', 'loader-spigot.png'], ['Bukkit', 'loader-bukkit.png'],
  ['Folia', 'loader-folia.webp'], ['Vanilla', 'loader-vanilla.svg'],
];

const list = (words) => (words.length < 2 ? words.join('')
  : `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`);

function svg(viewBox, cls, ...parts) {
  const el = document.createElementNS(SVG_NS, 'svg');
  el.setAttribute('viewBox', viewBox);
  if (cls) el.setAttribute('class', cls);
  el.setAttribute('aria-hidden', 'true');
  el.setAttribute('focusable', 'false');
  for (const [tag, attrs] of parts) {
    const part = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) part.setAttribute(k, v);
    el.append(part);
  }
  return el;
}

const ic = (name) => icon(name, 18, { class: 'k-i' });
const eyebrow = (text) => h('span.k-eyebrow', h('span.k-petal-dot'), text);
const arrow = () => h('span.k-btn-ic', icon('arrowRight', 14));

/* In-page links glide to their section; with reduced motion they jump. */
function jump(e) {
  const id = (e.currentTarget.getAttribute('href') || '').replace(/^#\/?/, '');
  const el = id && document.getElementById(id);
  if (!el) return;
  e.preventDefault();
  const calm = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
  const top = Math.max(0, window.scrollY + el.getBoundingClientRect().top - 84);
  window.scrollTo({ top, behavior: calm ? 'auto' : 'smooth' });
}

/* --- the frame: the bar on top, announcements, the foot --------- */

function navPill(onHome) {
  const to = (label, id) => (onHome
    ? h('a', { href: `#${id}`, onclick: jump }, label)
    : h('a', { href: '#/' }, label));
  return h('header.k-navpill.site-nav',
    h('a.k-brand', { href: '#/', 'aria-label': `${data.brand}, home` },
      brandMark(), h('span.k-brand-name', data.brand)),
    h('nav.k-navlinks', { 'aria-label': 'Site' },
      to('Plans', 'plans'), to('What you get', 'features'), to('Questions', 'questions'),
      h('a', { href: '#/about' }, 'About us')),
    data.console ? h('a.btn.sm', { href: `${data.console}/` }, h('span', 'Sign in')) : null);
}

function foot() {
  const col = (title, ...links) => h('nav.site-foot-col', { 'aria-label': title },
    h('span.k-label-mono', title),
    h('ul.k-foot-col', ...links.filter(Boolean).map(([label, href, glide]) => h('li',
      h('a', { href, onclick: glide ? jump : null }, label)))));
  return h('footer.k-foot',
    h('div.k-wrap.site-foot',
      h('div.k-foot-cols',
        h('div.site-foot-brand',
          h('span.k-brand', brandMark(), h('span.k-brand-name', data.brand)),
          h('p.k-p', 'Minecraft Java servers, tended by a small crew.')),
        col('The site', ['Plans', '#/'], ['About us', '#/about']),
        col('Your servers',
          data.console ? ['Sign in to the console', `${data.console}/`] : null,
          ['Report abuse', '#/report']),
        col('Legal', ...data.legal.map((d) => [d.name, `#/legal/${d.document}`]))),
      h('hr.k-rope'),
      h('p.site-mojang', MOJANG)));
}

/* A page that is not the front page: About us, a legal document, the
   report form. The same bar and foot, the page between them. */
function frame(where, ...body) {
  return h('div.site.is-page',
    navPill(false),
    h('main.k-wrap.site-page', noticeBanner(data.notices), ...body),
    foot());
}

/* --- the plans ---------------------------------------------------- */

function orderHref(plan) {
  const q = new URLSearchParams({ plan: plan.code, currency });
  return `${data.console}/?${q}`;
}

const offeredIn = (plan) => plan.prices.filter((p) => p.currency === currency);

function planCard(plan) {
  const offered = offeredIn(plan);
  const shown = offered.find((p) => p.term === term) || offered[0];
  const can = data.open && plan.in_stock && !!shown && !!data.console;
  const ram = gb(plan.ram_mb).replace(' GB', '');
  return h(`article.k-hang${plan.in_stock ? '' : '.is-out'}`, h('div.k-hang-in',
    h('div.k-ema', h('div.k-ema-face.k-planc',
      h('div.k-planc-top',
        h('span.k-planc-gb', ram), h('span.k-label-mono', 'GB memory')),
      h('h3.k-planc-name', plan.name),
      h('p.k-p.k-planc-blurb', plan.blurb || ''),
      h('ul.k-planc-specs',
        h('li', ic('cpu'), cores(plan.cpu_pct)),
        h('li', ic('server'), `${plan.disk_gb} GB disk`),
        h('li', ic('shield'), `${plan.backup_slots} backup${plan.backup_slots === 1 ? '' : 's'} kept`)),
      shown
        ? h('div.k-planc-price',
          h('span.k-plan-amount', price(shown.amount_minor, shown.currency, shown.decimals)),
          h('span.site-per', PER[shown.term] || TERM[shown.term] || shown.term))
        : h('div.k-planc-price', h('span.site-per', 'Not sold in this currency')),
      can
        ? h('a.btn.primary', { href: orderHref(plan) }, h('span', 'Order'), arrow())
        : h('button.btn', { type: 'button', disabled: true },
          h('span', plan.in_stock ? 'Order' : 'Sold out')),
      plan.in_stock ? null : h('span.k-hanko', { 'aria-hidden': 'true' }, '売切')))));
}

function taxLine() {
  if (!data.tax) return null;
  return data.tax_inclusive ? 'Prices include tax where it applies'
    : 'Tax is added on the payment page where it applies';
}

function lanternString() {
  const grad = (id, a, b, c) => {
    const g = document.createElementNS(SVG_NS, 'radialGradient');
    g.setAttribute('id', id); g.setAttribute('cx', '50%'); g.setAttribute('cy', '46%');
    g.setAttribute('r', '62%');
    [['0', a], ['.5', b], ['1', c]].forEach(([at, colour]) => {
      const stop = document.createElementNS(SVG_NS, 'stop');
      stop.setAttribute('offset', at); stop.setAttribute('stop-color', colour);
      g.append(stop);
    });
    return g;
  };
  const defs = svg('0 0 0 0', 'site-defs');
  const d = document.createElementNS(SVG_NS, 'defs');
  d.append(grad('kLanWarm', '#FFF6DC', '#F8CD8E', '#D8734A'),
    grad('kLanRose', '#FFF3F6', '#F7BDD0', '#C5688C'));
  defs.append(d);
  const lantern = (rose) => svg('0 0 60 104', `k-chochin${rose ? ' is-rose' : ''}`,
    ['path', { class: 'c-cord', d: 'M30 0v12' }],
    ['rect', { class: 'c-cap', x: '19', y: '11', width: '22', height: '7', rx: '2.5' }],
    ['path', { class: 'c-body', fill: `url(#${rose ? 'kLanRose' : 'kLanWarm'})`,
      d: 'M30 17c-14 0-23 11-23 26s9 26 23 26 23-11 23-26-9-26-23-26Z' }],
    ['path', { class: 'c-ribs', d: 'M12.6 26q17.4 4 34.8 0M8.3 34.5q21.7 4.6 43.4 0M7 43q23 5 '
      + '46 0M8.3 51.5q21.7 4.6 43.4 0M12.6 60q17.4 4 34.8 0' }],
    ['rect', { class: 'c-cap', x: '19', y: '68', width: '22', height: '7', rx: '2.5' }],
    ['path', { class: 'c-cord', d: 'M30 75v7' }],
    ['path', { class: 'c-tassel', d: 'M26.5 82h7l1.6 17h-10.2Z' }],
    ['path', { class: 'c-strand', d: 'M28 86v12M30 86v13M32 86v12' }]);
  const rope = () => {
    const el = svg('0 0 100 30', 'k-string-rope',
      ['path', { class: 'r1', d: 'M0 4Q50 30 100 4' }],
      ['path', { class: 'r2', d: 'M0 4Q50 30 100 4' }]);
    el.setAttribute('preserveAspectRatio', 'none');
    return el;
  };
  return h('div.k-string', { 'aria-hidden': 'true' }, defs,
    ...[0, 1, 0, 1, 0].map((rose) => h('div.k-string-c', rope(), lantern(!!rose))));
}

function hero(from) {
  return h('section.k-hero', { 'aria-labelledby': 'hero-h' },
    h('div.k-hero-art', h('div.k-hero-v',
      h('img.k-hero-img', { src: '/static/img/home/hero.webp', alt: '',
        width: 1920, height: 1009 }))),
    h('div.k-hero-scrim'),
    petalsArt(),
    h('div.k-wrap.k-hero-row',
      h('div.k-hero-copy.k-stagger',
        eyebrow('Minecraft Java server hosting'),
        h('h1#hero-h.k-display.k-hero-h', 'Your world, kept like a shrine.'),
        h('p.k-lead', 'A live console, one-click mods and modpacks from Modrinth and '
          + 'CurseForge, world backups and a crash reader that says what went wrong. '
          + 'Every server runs on its own closed network.'),
        h('ul.k-checks',
          h('li', ic('check'), 'Mods and modpacks in one click'),
          h('li', ic('check'), 'A console that streams live'),
          h('li', ic('check'), 'A closed network per server')),
        from ? h('p.k-live.site-from', h('span.k-lamp.is-live'),
          h('span', 'Plans from ', h('b', from), ' a month, read live')) : null,
        h('div.site-hero-acts',
          h('a.btn.primary.site-big', { href: '#plans', onclick: jump },
            h('span', 'See the plans'), arrow()),
          h('a.btn.ghost.site-big', { href: '#features', onclick: jump },
            h('span', 'What you get'))))));
}

function plansSection() {
  const currencies = [...new Set(data.plans.flatMap((p) => p.prices.map((x) => x.currency)))];
  if (!currencies.includes(currency)) currency = currencies[0] || '';
  const terms = ['month', 'quarter', 'year'].filter((t) => data.plans.some(
    (p) => offeredIn(p).some((x) => x.term === t)));
  if (!terms.includes(term)) term = terms[0] || 'month';

  const where = [
    data.countries.length
      ? ['globe', `We sell to customers in ${list(data.countries.map(countryName).sort())}`]
      : null,
    data.regions.length ? ['node', `Servers run in ${list(data.regions)}`] : null,
    taxLine() ? ['info', taxLine()] : null,
  ].filter(Boolean);
  const shut = !data.open ? (CLOSED[data.why] || CLOSED.closed) : null;

  return h('section#plans.k-sec.site-plans-sec', { 'aria-labelledby': 'plans-h' },
    petalsArt('is-faint'),
    h('div.k-wrap',
      lanternString(),
      h('div.k-sec-h.k-reveal.site-plans-h',
        h('div.site-sec-words', eyebrow('Plans'),
          h('h2#plans-h.k-display', 'Pick the memory. We light the lanterns.')),
        h('div.site-picks',
          currencies.length > 1 ? segmented(currencies.map((c) => ({
            value: c, label: c.toUpperCase() })), currency,
          (v) => { currency = v; paint(); }, 'Currency') : null,
          terms.length > 1 ? segmented(terms.map((t) => ({
            value: t, label: { month: 'Monthly', quarter: '3 months', year: 'Yearly' }[t] })),
          term, (v) => { term = v; paint(); }, 'Paid every') : null)),
      shut ? h(`div.note.${shut[2]}.site-shut`, { role: 'status' },
        h('b', shut[0]), ` ${shut[1]}`) : null,
      data.open && data.test ? note('Ordering is being tested: only test accounts can order '
        + 'for now, with test cards.') : null,
      !data.console && data.open ? note('Ordering is not set up at this address yet.', 'warn')
        : null,
      data.plans.length
        ? h('div.k-hangs.is-plans', ...data.plans.map(planCard))
        : h('div.k-bezel', h('div.k-core.k-empty',
          mascot('placeblock', 72),
          h('h3.k-h2', 'No plans yet'),
          h('p.k-p', 'The shelves are still being stocked. Plans appear here the moment '
            + 'they are published.'),
          h('a.btn', { href: '#questions', onclick: jump },
            h('span', 'Read the questions meanwhile')))),
      data.plans.length ? h('ul.site-where.k-reveal',
        ...where.map(([glyph, line]) => h('li', ic(glyph), line)),
        h('li', h('span.k-lamp.is-live'),
          'Stock and prices are read again every 60 seconds')) : null));
}

function loadersSection() {
  const group = (dup) => h(`ul.k-marquee-g${dup ? '.is-dup' : ''}`,
    { 'aria-hidden': dup ? 'true' : null },
    ...LOADERS.map(([name, file]) => h('li.k-chip',
      h('img', { src: `/assets/${file}`, alt: '', width: 36, height: 36, loading: 'lazy' }),
      name)));
  return h('section.k-sec.site-loaders', { 'aria-labelledby': 'soft-h' },
    h('div.k-wrap.k-reveal.site-loaders-h',
      h('h2#soft-h.k-h2', 'Runs the loader you already play on'),
      h('p.k-p', 'You choose the loader and the Minecraft version when you create the '
        + 'server, and can change both later.')),
    h('div.k-marquee-wrap', h('div.k-marquee', group(false), group(true))),
    h('p.k-wrap.site-fine', 'Each logo belongs to its own project and is shown unaltered.'));
}

function stepsSection() {
  const step = (n, glyph, title, text, extra) => h('li.k-step.k-reveal',
    h('span.k-step-n', { 'aria-hidden': 'true' }, glyph),
    h('div.site-step-words',
      h('span.k-label-mono', `Step ${n}`), h('h3', title), h('p.k-p', text), extra));
  return h('section.k-sec.site-steps', { 'aria-labelledby': 'steps-h' },
    petalsArt('is-faint'),
    h('div.k-wrap', h('div.k-split',
      h('div.site-sec-words.k-reveal', eyebrow('From order to first join'),
        h('h2#steps-h.k-display.site-h2', 'Three steps up the path.'),
        h('p.k-lead', 'No sales call and no setup ticket. You pick, you pay, you name it.')),
      h('ol.k-steps.site-steps-list',
        step(1, '壱', 'Pick a plan', 'The plans and their stock are read live, so what you '
          + 'see can be ordered. Order carries your choice straight into the console.'),
        step(2, '弐', 'Pay for the plan', 'Check out once for the plan you picked. You come '
          + 'back to a page that says exactly what happened to the order.'),
        step(3, '参', 'Name it and choose the loader', 'Pick the loader and the Minecraft '
          + 'version, give the server a name, and watch it being built. The console opens '
          + 'when it is done.',
        h('div.site-step-demo', seal('installing', { size: 'sm' }),
          h('div.bar.busy', { role: 'img', 'aria-label': 'A build in progress' },
            h('i.site-demo-bar'))))))));
}

function featuresSection() {
  const tile = (span, glyph, title, text, ...extra) => h(`div.k-bezel.${span}.k-reveal`,
    h('div.k-core.k-tile',
      h('span.k-tile-ic', icon(glyph, 20)), h('h3', title), h('p.k-p', text),
      extra.length ? h('div.site-tile-foot', ...extra) : null));
  const line = (stamp, words, cls = '') => h('span.k-ll',
    h('span.l-dim', `[${stamp}] `), cls ? h(`span.${cls}`, words) : words);
  return h('section#features.k-sec', { 'aria-labelledby': 'feat-h' },
    petalsArt('is-faint'),
    h('div.k-wrap',
      h('div.k-sec-h.k-reveal',
        h('div.site-sec-words', eyebrow('What the server comes with'),
          h('h2#feat-h.k-display', 'Less tending, more playing.')),
        h('p.k-lead.site-lead-narrow', 'Everything below is in the panel today. Nothing '
          + 'here is a promise for later.')),
      h('div.k-bento',
        tile('c7', 'terminal', 'A live console, not a log you refresh',
          'The log streams as it happens and takes commands on the line below it.',
          h('pre.k-log.site-log', { 'aria-hidden': 'true' },
            line('14:02:11', '[Server thread/INFO]: Done (8.412s)! For help, type "help"'),
            line('14:02:36', 'Mizore_ joined the game', 'l-ok'),
            line('14:03:02', 'Can\'t keep up! Running 2114ms behind', 'l-warn'),
            h('span.k-ll', '> whitelist add Tachibana', h('span.k-caret', '_')))),
        tile('c5', 'box', 'Mods, modpacks and plugins in one click',
          'Search both catalogues from inside the panel and install without touching a '
          + 'zip file.',
          h('span.k-chip', h('img', { src: '/assets/src-modrinth.png', alt: '',
            width: 30, height: 30, loading: 'lazy' }), 'Modrinth'),
          h('span.k-chip', h('img', { src: '/assets/src-curseforge.png', alt: '',
            width: 30, height: 30, loading: 'lazy' }), 'CurseForge')),
        tile('c4', 'wrench', 'A crash reader that says why',
          'Diagnose reads the crash and points at the cause, so you are not left reading '
          + 'a stack trace at midnight.',
          seal('crashed', { size: 'sm' }), icon('arrowRight', 16),
          seal('running', { size: 'sm' })),
        tile('c4', 'shield', 'World backups you can put back',
          'Back up before a risky change and restore when it goes wrong. Each plan says '
          + 'how many it keeps.',
          h('span.pill.ok', 'Back up'), h('span.pill.ok', 'Restore'),
          h('span.pill.ghost', 'Scheduled tasks')),
        tile('c4', 'lock', 'A network of its own',
          'Every server sits on its own closed network, with hard limits on memory and '
          + 'disk. A noisy neighbour stays next door.',
          h('div.site-meters', { 'aria-hidden': 'true' },
            lanternMeter(60), lanternMeter(30, { warn: 20 }))))));
}

function vistaSection() {
  return h('section.k-vista', { 'aria-labelledby': 'vista-h' },
    h('div.k-vista-art', h('img', { src: '/static/img/home/vista.webp', alt: '',
      width: 1919, height: 1079, loading: 'lazy' })),
    petalsArt(),
    h('div.k-wrap.site-vista',
      h('div.site-vista-words.k-reveal',
        eyebrow('Past the gate'),
        h('h2#vista-h.k-display.site-vista-h', 'Your world awaits you.'),
        h('p.k-lead', 'Hills nobody has climbed, a valley waiting for its first roof. Build '
          + 'it with friends tonight; it will still be standing tomorrow.'),
        h('a.btn.site-big', { href: '#plans', onclick: jump },
          h('span', 'Choose a plan'), arrow()))));
}

function questionsSection() {
  const refund = data.legal.find((d) => /refund/i.test(`${d.document} ${d.name}`));
  const q = (title, open, ...answer) => h('details.k-faq', { open: open || null },
    h('summary', title, h('span.k-faq-x', { 'aria-hidden': 'true' })),
    h('div', ...answer));
  return h('section#questions.k-sec.site-questions', { 'aria-labelledby': 'faq-h' },
    petalsArt('is-faint'),
    h('div.k-wrap', h('div.k-split',
      h('div.site-sec-words.k-reveal', eyebrow('Questions'),
        h('h2#faq-h.k-display.site-h2', 'Asked before the first order.'),
        h('p.k-lead', 'Anything else goes through a ticket in the console, answered by the '
          + 'people who run the machines.')),
      h('div.site-faq.k-reveal',
        q('Can I run a modpack?', true, 'Yes. Mods, modpacks and plugins install in one '
          + `click from Modrinth and CurseForge. ${data.brand} hosts Minecraft Java only.`),
        q('Can I change my plan later?', false, 'Yes. Billing has a Change plan button, '
          + 'and it shows what is charged now or at renewal before you pay anything.'),
        q('Are my worlds backed up?', false, 'Each plan keeps a set number of world '
          + 'backups, shown on its plaque above, and a backup can be restored from the '
          + 'console.'),
        q('What if I change my mind?', false, 'First orders and the right of withdrawal '
          + 'are covered in the ',
        refund ? h('a', { href: `#/legal/${refund.document}` }, refund.name)
          : 'refund policy',
        '. That page is the answer; this one will not paraphrase it.'),
        data.regions.length ? q('Where do the servers run?', false,
          `Servers run in ${list(data.regions)}. The order page names the region before `
          + 'you pay.') : null))));
}

function closingSection() {
  return h('section.k-sec.site-closing', { 'aria-labelledby': 'cta-h' },
    h('div.k-wrap', h('div.k-bezel.k-reveal', h('div.k-cta',
      petalsArt(),
      toriiArt('k-cta-torii'),
      h('div.k-cta-copy',
        eyebrow('Ready when you are'),
        h('h2#cta-h.k-display.site-cta-h', 'The gate is open. Bring your world.'),
        h('p.k-lead', 'Pick a plan, pay once on Stripe\'s page, and your server is being '
          + 'built a moment later.'),
        h('div.site-hero-acts',
          h('a.btn.primary.site-big', { href: '#plans', onclick: jump },
            h('span', 'See the plans'), arrow()),
          data.console ? h('a.btn.ghost.site-big', { href: `${data.console}/` },
            h('span', 'Sign in')) : null))))));
}

function plansView() {
  const currencies = [...new Set(data.plans.flatMap((p) => p.prices.map((x) => x.currency)))];
  if (!currencies.includes(currency)) currency = currencies[0] || '';
  const monthly = data.plans.flatMap((p) => offeredIn(p).filter((x) => x.term === 'month'));
  const least = monthly.sort((a, b) => a.amount_minor - b.amount_minor)[0];
  return h('div.site',
    h('a.skiplink', { href: '#plans', onclick: jump }, 'Skip to the plans'),
    navPill(true),
    h('main#top',
      hero(least ? price(least.amount_minor, least.currency, least.decimals) : ''),
      data.notices?.length ? h('div.k-wrap.site-notices', noticeBanner(data.notices)) : null,
      plansSection(),
      loadersSection(),
      stepsSection(),
      featuresSection(),
      vistaSection(),
      questionsSection(),
      closingSection()),
    foot());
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
      mascot('idle', 96),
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
    : where === 'legal' ? `${data.brand}` : `${data.brand}: Minecraft Java server hosting`;
  // A repaint on the front page (a new price, a currency picked) keeps the
  // place the visitor had scrolled to.
  const kept = window.scrollY;
  mount(main, view);
  if (!where) window.scrollTo(0, kept);
}

applyTheme(readTheme());
window.addEventListener('hashchange', async () => {
  const route = location.hash.replace(/^#\/?/, '');
  // An in-page link on the front page (#plans) is a place, not a page.
  if (route && !route.includes('/') && document.getElementById(route)
      && !['about', 'report'].includes(route)) return;
  await paint();
  window.scrollTo(0, 0);
});
setTimeout(() => document.documentElement.classList.add('js-motion'), 0);
// The plans are read again now and then, so "sold out" and the prices
// follow what the owner sets while the page stays open.
setInterval(() => {
  if (document.visibilityState === 'visible' && location.hash.replace(/^#\/?/, '') === '') {
    read(true).then((ok) => { if (ok) paint(); });
  }
}, 60000);
paint();
