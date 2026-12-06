/* ============================================================
   plans — a plan and its price in words, and the plan a
   visitor chose on the home page.

   The home page (home.js) and the console's order page
   (console/order.js) say the same things the same way, so
   both take them from here.

   The CHOSEN PLAN crosses from the home address to the
   console's as `?plan=<code>&currency=<eur>` on the link
   (console.js takes it off the address bar at once). It is
   kept in this browser at the console's address for a day, so
   it survives signing in, asking for an account and opening
   the emailed link in another tab, and the order page starts
   from it once. It is only a starting point: the order page
   shows what the server offers, and "Pay" is worked out again
   from scratch (app/orders.py).
   ============================================================ */

export const TERM = { month: 'Every month', quarter: 'Every 3 months', year: 'Every year' };
export const PER = { month: 'a month', quarter: 'every 3 months', year: 'a year' };

export const gb = (mb) => `${(Number(mb || 0) / 1024).toFixed(1).replace(/\.0$/, '')} GB`;

export const cores = (pct) => {
  const n = Number(pct || 0) / 100;
  return `${String(n).replace(/\.0+$/, '')} CPU ${n === 1 ? 'core' : 'cores'}`;
};

export const sizes = (plan) => [`${gb(plan.ram_mb)} memory`, cores(plan.cpu_pct),
  `${plan.disk_gb} GB disk`, `${plan.backup_slots} backups kept`].join(' · ');

export function countryName(code) {
  try {
    return new Intl.DisplayNames(undefined, { type: 'region' }).of(code) || code;
  } catch {
    return code;
  }
}

/* --- the plan chosen on the home page --------------------------- */

const KEY = 'bf-chosen-plan';
const KEEP_MS = 24 * 3600 * 1000;
export const PLAN_CODE = /^[a-z0-9][a-z0-9-]{1,30}$/;

export function rememberPlan(plan, currency) {
  if (!PLAN_CODE.test(plan || '')) return;
  try {
    localStorage.setItem(KEY, JSON.stringify({
      plan, currency: /^[a-z]{3}$/.test(currency || '') ? currency : '', at: Date.now(),
    }));
  } catch { /* a browser that keeps nothing: the order page starts as usual */ }
}

/* `{plan, currency}`, or null when none was chosen in the last day. */
export function chosenPlan() {
  try {
    const kept = JSON.parse(localStorage.getItem(KEY) || 'null');
    if (kept && PLAN_CODE.test(kept.plan) && Date.now() - Number(kept.at) < KEEP_MS) {
      return { plan: kept.plan, currency: kept.currency || '' };
    }
  } catch { /* unreadable: as if none */ }
  return null;
}

export function forgetPlan() {
  try {
    localStorage.removeItem(KEY);
  } catch { /* nothing kept */ }
}
