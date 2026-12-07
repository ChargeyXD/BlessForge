/* ============================================================
   config/site — how the business is set up: whether anything
   can be bought, tax, what happens when a payment fails, mail
   and its words, what customers are told at the top of the
   page, and the legal documents.

   Nearly all of it is settings (app/settings.py): the server
   says what each one is, what it may hold and what it holds,
   and `settingsCard` draws a form from that. A new setting on
   the server shows up here without a line of this file changing.
   ============================================================ */

import {
  h, api, field, page, card, sub, note, facts, table, actions, twoLine, button, state,
  textInput, numberInput, selectInput, textArea, check, formDialog, change, sure, noteUnlock,
  refusal, day, ago, plural, toLocalInput, fromLocalInput, toast, toastError, mount, modal,
} from './kit.js';
import { noticeBanner } from '../../notices.js';

/* --- a card of settings ------------------------------------------ */

/* One control for one setting. `read()` gives its value as the server
   wants it. */
function control(spec, value) {
  if (spec.kind === 'bool') {
    const node = check(spec.label, value, spec.help);
    return { node, read: () => node.input.checked };
  }
  let input;
  let read;
  if (spec.kind === 'int') {
    input = numberInput(value, { min: spec.min, max: spec.max });
    read = () => (input.value === '' ? null : Number(input.value));
  } else if (spec.kind === 'choice') {
    input = selectInput(value, spec.choices);
    read = () => input.value;
  } else {
    input = textInput(value, { max: spec.max_length });
    read = () => input.value.trim();
  }
  return { node: field(spec.label, input, spec.help), read, input };
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

/* Send changes to settings. One that moves money asks for a code of its
   own; the rest go through the unlock. */
function saveSettings(changes, specs, repaint, words) {
  const keys = Object.keys(changes);
  if (!keys.length) { toast('Nothing was different', 'ok'); return; }
  const coded = keys.filter((k) => specs[k]?.needs_code);
  if (coded.length) {
    formDialog({
      title: 'Confirm with a code',
      lead: `${coded.map((k) => specs[k].label).join(', ')}: this needs a fresh code `
        + 'of its own, whether or not the session is unlocked.',
      needsCode: true, button: 'Change it', repaint,
      send: (code) => api.put('/api/config/settings', { changes, code }),
      done: () => words || 'Saved',
    });
    return;
  }
  return change(() => api.put('/api/config/settings', { changes })).then((a) => {
    noteUnlock(a.unlock);
    toast(a.changed.length ? (words || 'Saved') : 'Nothing was different', 'ok');
    repaint();
  });
}

/* `presets` offers a ready-made value for a setting: {key: [label, value]}.
   Pressing one fills the field; nothing is saved until Save. */
export function settingsCard(data, group, { icon, title, lead, only, extra, presets } = {}) {
  const specs = Object.fromEntries(data.settings.map((s) => [s.key, s]));
  const mine = data.settings.filter((s) => s.group === group && s.kind !== 'template'
    && (!only || only.includes(s.key)));
  const controls = mine.map((spec) => ({ spec, ...control(spec, data.values[spec.key]) }));
  for (const c of controls) {
    const preset = presets?.[c.spec.key];
    if (preset && c.input) {
      c.node.append(h('div.btnrow', button(preset[0], () => {
        c.input.value = preset[1];
        c.input.focus();
      }, { kind: 'ghost' })));
    }
  }
  const problem = h('div');
  const save = async () => {
    const changes = {};
    for (const c of controls) {
      const now = c.read();
      if (!same(now, data.values[c.spec.key])) changes[c.spec.key] = now;
    }
    mount(problem);
    try {
      await saveSettings(changes, specs, data.repaint);
    } catch (e) {
      if (e?.status === 401) { location.reload(); return; }
      mount(problem, refusal(e));
    }
  };
  const last = mine.map((s) => data.changed[s.key]).filter(Boolean)
    .sort((a, b) => b.at - a.at)[0];
  return card({ icon, title },
    lead ? sub(lead) : null,
    h('form.cf-form', { onsubmit: (e) => { e.preventDefault(); save(); } },
      ...controls.map((c) => c.node),
      extra || null, problem,
      h('div.cf-form-foot',
        button('Save', save, { kind: 'primary' }),
        last ? h('span.cf-under', `Last changed ${ago(last.at)}`
          + `${last.by ? ` by ${last.by}` : ''}`) : null)));
}

export async function settings(repaint) {
  const data = await api.get('/api/config/settings');
  noteUnlock(data.unlock);
  data.repaint = repaint;
  return data;
}

/* --- selling ------------------------------------------------------ */

/* The twenty-seven, by their two-letter codes, for the "countries sold
   to" field. A starting point the owner can edit before saving. */
const EU = 'AT, BE, BG, HR, CY, CZ, DK, EE, FI, FR, DE, GR, HU, IE, IT, LV, LT, LU, MT, '
  + 'NL, PL, PT, RO, SK, SI, ES, SE';

export async function sellingTab(body, repaint) {
  const data = await settings(repaint);
  const live = data.values['stripe.mode'] === 'live';
  mount(body, page('Selling',
    'Whether anything can be bought, how it is paid for, tax, and what happens when '
    + 'a payment fails. Nothing here needs a restart.',
    data.values['checkout.open'] ? null
      : note('Checkout is closed: the storefront can show the plans, and nothing can '
        + 'be bought until you open it.', 'warn'),
    settingsCard(data, 'business', {
      icon: 'user', title: 'The business',
      lead: 'Who customers buy from. Shown on the home page under About us, with the tax '
        + 'number from Tax below.',
    }),
    settingsCard(data, 'shop', {
      icon: 'tag', title: 'The shop',
      presets: { 'orders.countries': ['Fill in the EU countries', EU] },
    }),
    settingsCard(data, 'payments', {
      icon: 'shield', title: 'Payments',
      lead: 'Stripe takes the money. Its secret keys are under Keys; these are the '
        + 'parts that may be shown.',
      extra: note(live ? 'Stripe is LIVE: real money is taken.'
        : 'Stripe is in test mode: no real money is taken.', live ? 'warn' : ''),
    }),
    settingsCard(data, 'tax', { icon: 'file', title: 'Tax' }),
    settingsCard(data, 'timings', {
      icon: 'clock', title: 'When a payment fails',
      lead: 'How long a server is kept running, then kept at all, after its payment '
        + 'failed.',
    }),
    settingsCard(data, 'refunds', {
      icon: 'undo', title: 'Money going back',
      lead: 'A customer\'s own refund of a first order, and what a withdrawal under the '
        + 'EU\'s 14-day rule gives back. Refunds you make yourself are under '
        + 'Subscriptions.',
    }),
    settingsCard(data, 'accounts', {
      icon: 'users', title: 'Customer accounts',
      extra: note(data.signup.open ? 'Anybody can ask for an account at the console address.'
        : data.signup.switch
          ? `New accounts are switched on, but closed for now: ${data.signup.problem}`
          : 'New accounts are by invitation only.'),
    })));
}

/* --- mail --------------------------------------------------------- */

function mailState(mail) {
  const from = mail.source === 'config' ? 'what is set on this page'
    : 'the environment (MAIL_FROM, SMTP_HOST and the rest)';
  return facts([
    ['Mail goes out through', mail.configured ? from : 'nothing yet'],
    mail.configured ? null : ['Why not', mail.problem || 'Mail is not set up.'],
    ['Waiting to be sent', String(mail.waiting || 0)],
    mail.retrying ? ['Being tried again', `${plural(mail.retrying, 'mail')}`
      + `${mail.last_error ? ` (${mail.last_error})` : ''}`] : null,
  ]);
}

function testMail(repaint) {
  const to = textInput('', { type: 'email', placeholder: 'you@example.com' });
  formDialog({
    title: 'Send a test mail',
    lead: 'One mail, now, to the address you type. The answer says whether the mail '
      + 'server took it.',
    fields: [field('Send it to', to)], button: 'Send', repaint,
    send: () => api.post('/api/config/mail/test', { to: to.value.trim() }),
    done: () => null,
    after: (a) => (a.ok ? toast('The mail server took it', 'ok')
      : toast(`It was not sent: ${a.problem}`, 'warn', { timeout: 9000 })),
  });
}

/* A test alert, now, to every place alerts go: the session's unlock is
   asked for in place if it has run out. */
async function testAlert() {
  try {
    const a = await change(() => api.post('/api/config/alerts/test', {}));
    if (!a) return;
    const places = [a.email ? `mailed to ${a.email}` : null,
      a.discord ? (a.posted ? 'posted to Discord' : 'waiting for Discord') : null];
    toast(`A test alert was ${places.filter(Boolean).join(' and ')}`, 'ok');
  } catch (e) {
    if (e?.status === 401) { location.reload(); return; }
    toastError(e, 'No test alert was sent');
  }
}

function textCard(spec, data) {
  const now = data.values[spec.key];
  const builtIn = same(now, spec.default);
  const subject = textInput(now.subject, { max: spec.max_subject });
  const words = textArea(now.body, { rows: 9, max: spec.max_body, mono: true });
  const problem = h('div');
  const send = async (value, said) => {
    mount(problem);
    try {
      await saveSettings({ [spec.key]: value },
        Object.fromEntries(data.settings.map((s) => [s.key, s])), data.repaint, said);
    } catch (e) {
      if (e?.status === 401) { location.reload(); return; }
      mount(problem, refusal(e));
    }
  };
  return card({
    icon: 'send', title: spec.label,
    actions: state(builtIn ? 'built-in text' : 'your text', builtIn ? 'ghost' : 'info'),
  },
  sub(spec.help, spec.needs?.length ? ` It has to hold ${spec.needs.map((n) => `{${n}}`)
    .join(' and ')}.` : ''),
  h('form.cf-form', {
    onsubmit: (e) => {
      e.preventDefault();
      send({ subject: subject.value, body: words.value }, 'The text was saved');
    },
  },
  field('Subject', subject), field('Text', words), problem,
  h('div.cf-form-foot',
    button('Save', () => send({ subject: subject.value, body: words.value },
      'The text was saved'), { kind: 'primary' }),
    builtIn ? null : button('Back to the built-in text',
      () => send(null, 'It is the built-in text again'), { kind: 'ghost' }))));
}

export async function mailTab(body, repaint) {
  const data = await settings(repaint);
  const texts = data.settings.filter((s) => s.kind === 'template');
  mount(body, page('Mail',
    'Where mail is sent from, and the words of each mail a customer gets.',
    card({
      icon: 'send', title: 'Right now',
      actions: button('Send a test mail', () => testMail(repaint), { glyph: 'send' }),
    }, mailState(data.mail)),
    settingsCard(data, 'mail', {
      icon: 'gear', title: 'The mail server',
      lead: 'Set a server here and everything about mail comes from this page; leave '
        + 'it empty and mail is as the environment has it. The two are never mixed: '
        + 'the password for a server typed here is the one under Keys, and no other.',
      extra: sub(h('a', { href: '#/keys' }, 'The mail password is set under Keys.')),
    }),
    settingsCard(data, 'alerts', {
      icon: 'bell', title: 'Staff alerts',
      lead: 'What the dashboard lists as needing a look, sent where somebody sees it: a '
        + 'sold server in a crash loop or out of disk, a machine that stops answering, and '
        + 'an order or payment that needs a look.',
      extra: h('div',
        sub(h('a', { href: '#/keys' }, 'A Discord channel\'s webhook is set under Keys.')),
        h('div.btnrow', button('Send a test alert', testAlert, { glyph: 'send' }))),
    }),
    ...texts.map((spec) => textCard(spec, data))));
}

/* --- announcements and maintenance -------------------------------- */

const SCOPE_WORDS = { console: 'the console', home: 'the storefront', all: 'both' };
const NOTICE_STATES = {
  showing: ['showing', 'ok'], scheduled: ['not yet', 'info'], ended: ['ended', 'ghost'],
};

function noticeForm(data, current, repaint) {
  const words = textInput(current?.text, { max: data.max_text });
  const where = selectInput(current?.scope || 'console',
    data.scopes.map((s) => [s, SCOPE_WORDS[s] || s]));
  const tone = selectInput(current?.tone || 'info',
    data.tones.map((t) => [t, t === 'warning' ? 'A warning' : 'A plain notice']));
  const from = h('input.inp', { type: 'datetime-local', value: toLocalInput(current?.starts) });
  const until = h('input.inp', { type: 'datetime-local', value: toLocalInput(current?.ends) });
  const read = () => ({
    text: words.value.trim(), scope: where.value, tone: tone.value,
    starts: fromLocalInput(from.value), ends: fromLocalInput(until.value),
  });
  formDialog({
    title: current ? 'Change the announcement' : 'New announcement',
    lead: 'One line of plain text at the top of the page. It is shown as typed: no '
      + 'links, no formatting.',
    fields: [
      field('What it says', words),
      h('div.cf-row', field('Shown at', where), field('As', tone)),
      h('div.cf-row',
        field('From', from, 'Empty for now.'),
        field('Until', until, 'Empty for until you remove it.')),
    ],
    button: current ? 'Save' : 'Announce it', repaint,
    send: () => (current
      ? api.put(`/api/config/notices/${current.id}`, read())
      : api.post('/api/config/notices', read())),
    done: () => (current ? 'The announcement was changed' : 'It is announced'),
  });
}

export async function noticesTab(body, repaint) {
  const [data, conf] = await Promise.all([api.get('/api/config/notices'), settings(repaint)]);
  noteUnlock(data.unlock);
  const remove = async (n) => {
    if (!(await sure({
      title: 'Remove this announcement?',
      message: 'It comes down from every page it is on, and leaves this list.',
    }))) return;
    try {
      await change(() => api.del(`/api/config/notices/${n.id}`));
      toast('The announcement was removed', 'ok');
    } catch (e) {
      if (e?.status === 401) { location.reload(); return; }
      toastError(e);
    }
    repaint();
  };
  const rows = data.announcements.map((n) => {
    const [label, tone] = NOTICE_STATES[n.state] || [n.state, ''];
    return [
      twoLine(n.text, n.tone === 'warning' ? 'a warning' : ''),
      SCOPE_WORDS[n.scope] || n.scope,
      n.starts ? day(n.starts) : 'at once',
      n.ends ? day(n.ends) : 'until removed',
      state(label, tone),
      actions(button('Change', () => noticeForm(data, n, repaint)),
        button('Remove', () => remove(n), { kind: 'ghost', glyph: 'trash' })),
    ];
  });
  const preview = (door) => noticeBanner(data.showing[door])
    || h('p.cf-nothing', 'Nothing.');
  mount(body, page('Announcements',
    'What customers are told at the top of the page: maintenance, and anything you '
    + 'want to announce.',
    settingsCard(conf, 'maintenance', {
      icon: 'wrench', title: 'Maintenance mode',
      lead: 'A banner at the storefront and the console, and checkout is closed while '
        + 'it is on. Servers keep running: it is a notice, not an outage.',
    }),
    card({ icon: 'eye', title: 'Showing right now' },
      h('div.cf-preview', h('h4', 'At the console'), preview('console')),
      h('div.cf-preview', h('h4', 'At the storefront'), preview('home'))),
    card({
      icon: 'bell', title: 'Announcements', count: data.announcements.length,
      actions: button('New announcement', () => noticeForm(data, null, repaint),
        { kind: 'primary', glyph: 'plus' }),
    }, table(['Says', 'Shown at', 'From', 'Until', 'State', ''], rows,
      'Nothing has been announced.'))));
}

/* --- legal documents ----------------------------------------------- */

async function readVersion(doc, version) {
  let data;
  try {
    data = await api.get(`/api/config/legal/${doc.document}?version=${version}`);
  } catch (e) { toastError(e); return; }
  const v = data.shown;
  modal({
    title: `${doc.label}, version ${v.version}`, wide: true,
    body: h('div.adm-form',
      facts([['Title', v.title], ['Published', `${day(v.published)}`],
        v.note ? ['What changed', v.note] : null]),
      h('pre.cf-document', v.body)),
  });
}

async function publishForm(doc, data, repaint) {
  let current = null;
  if (doc.current) {
    try {
      current = (await api.get(`/api/config/legal/${doc.document}`)).shown;
    } catch (e) { toastError(e); return; }
  }
  const title = textInput(current?.title || doc.label, { max: 120 });
  const words = textArea(current?.body || '', { rows: 18, max: data.max_body });
  const what = textInput('', { max: 200, placeholder: 'What changed in this version' });
  formDialog({
    title: `Publish ${doc.label.toLowerCase()}`, wide: true,
    lead: doc.current
      ? `This will be version ${doc.current.version + 1}. Version ${doc.current.version} `
        + 'stays exactly as it was published: there is no editing a version and no '
        + 'taking one back.'
      : 'This will be version 1. Once published a version is never edited or '
        + 'removed; a correction is a new version.',
    fields: [field('Title', title), field('The document', words, 'Plain text.'),
      field('Note', what, 'Kept with the version; customers do not see it.')],
    button: 'Publish', repaint,
    send: () => api.post(`/api/config/legal/${doc.document}`, {
      title: title.value, body: words.value, note: what.value }),
    done: (a) => `${doc.label}, version ${a.published.version}, is published`,
  });
}

async function versionsList(doc) {
  let data;
  try { data = await api.get(`/api/config/legal/${doc.document}`); } catch (e) {
    toastError(e); return;
  }
  modal({
    title: `${doc.label}: every version`, wide: true,
    body: table(['#Version', 'Title', 'Published', 'By', 'What changed', ''],
      data.versions.map((v) => [String(v.version), v.title, day(v.published), v.by || '',
        v.note, actions(button('Read', () => readVersion(doc, v.version)))])),
  });
}

export async function legalTab(body, repaint) {
  const data = await api.get('/api/config/legal');
  noteUnlock(data.unlock);
  mount(body, page('Legal documents',
    'The documents a customer agrees to. Each is published as a numbered version, '
    + 'and every version is kept for good, so what somebody agreed to on a given day '
    + 'can always be shown.',
    ...data.documents.map((doc) => card({
      icon: 'file', title: doc.label,
      count: doc.versions ? `version ${doc.current.version}` : 'not published',
      actions: [
        doc.versions ? button('Read', () => readVersion(doc, doc.current.version)) : null,
        doc.versions > 1 ? button(`All ${doc.versions} versions`,
          () => versionsList(doc), { kind: 'ghost' }) : null,
        button(doc.versions ? 'Publish a new version' : 'Publish',
          () => publishForm(doc, data, repaint), { kind: 'primary' }),
      ].filter(Boolean),
    }, doc.current ? facts([
      ['Title', doc.current.title],
      ['Published', `${day(doc.current.published)}${doc.current.by
        ? ` by ${doc.current.by}` : ''}`],
      ['Length', `${plural(doc.current.characters, 'character')}`],
      doc.current.note ? ['What changed', doc.current.note] : null,
    ]) : sub('Nothing has been published. Customers cannot be asked to agree to it '
      + 'until something is.')))));
}
