/* ============================================================
   person — "are you a person": Cloudflare's Turnstile widget.

   Used only where this install has it set up, and only at the
   addresses whose pages are allowed to load it (app/surfaces.py):
   the console (signing in, asking for an account) and the home page
   (reporting abuse). The script is loaded the first time a form
   asks for it. A token works once: a form resets its widget after
   sending one.
   ============================================================ */

import { h } from './core.js';

let widgetScript = null;

function loadWidget() {
  widgetScript ||= new Promise((resolve, reject) => {
    const tag = document.createElement('script');
    tag.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    tag.async = true;
    tag.onload = () => resolve(window.turnstile);
    tag.onerror = () => { widgetScript = null; reject(new Error('not loaded')); };
    document.head.append(tag);
  });
  return widgetScript;
}

/* Whether Cloudflare's script has been loaded on this page. */
export const widgetLoaded = () => widgetScript !== null;

/* The widget for one form: `node` to put in it, `token()` to send, and
   `reset()` after sending. */
export function personCheck(siteKey) {
  const box = h('div.person-check');
  let id = null;
  let token = '';
  const theme = document.documentElement.getAttribute('data-theme');
  loadWidget().then((widget) => {
    if (!widget) throw new Error('not loaded');
    id = widget.render(box, {
      sitekey: siteKey,
      theme: theme === 'dark' || theme === 'light' ? theme : 'auto',
      size: 'flexible',
      callback: (value) => { token = value; },
      'expired-callback': () => { token = ''; },
      'error-callback': () => { token = ''; },
    });
  }).catch(() => {
    box.textContent = 'The "are you a person" check could not be loaded. Check your '
      + 'connection, or anything that blocks challenges.cloudflare.com, and reload.';
  });
  return {
    node: box,
    token: () => token,
    reset() {
      token = '';
      if (id !== null) { try { window.turnstile?.reset(id); } catch { /* gone */ } }
    },
  };
}
