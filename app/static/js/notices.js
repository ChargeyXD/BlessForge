/* ============================================================
   notices — what a customer is told at the top of the page:
   maintenance, and whatever the owner has announced
   (app/notices.py).

   One function, used by the console's pages and by the owner's
   preview of them at config, so the preview is the thing itself.
   The text is put on the page as characters, never as markup:
   whatever the owner typed cannot become a link or a script.
   ============================================================ */

import { h } from './core.js';

/* `showing` is `{ maintenance: { on, message }, announcements: [{ text,
   tone }] }`. Returns the banner, or null when there is nothing to say. */
export function noticeBanner(showing) {
  const lines = [];
  if (showing?.maintenance?.on) {
    lines.push(h('p.notice-line.warning', { role: 'status' },
      showing.maintenance.message || 'Maintenance is under way. Your servers keep running.'));
  }
  for (const a of showing?.announcements || []) {
    lines.push(h(`p.notice-line.${a.tone === 'warning' ? 'warning' : 'info'}`,
      { role: 'status' }, a.text));
  }
  return lines.length ? h('div.notice-bar', ...lines) : null;
}
