"""Tax and countries: what BlessForge itself does about tax.

Stripe Tax works the tax out, on Stripe's own payment page, from the
billing address the customer types there; a business types its tax number
there too, and Stripe checks it. No rate, no registration and no rule about
who pays what is decided in this program: those are Stripe's sums and the
accountant's answers. What is BlessForge's:

**Knowing that Stripe Tax can do it, before anything is sold with tax on.**
Per mode, Stripe is asked how its tax is set up (`/v1/tax/settings`) and
which registrations are active (`/v1/tax/registrations`), at Connect, when
Stripe says the settings changed (`tax.settings.updated`), and once a day.
The answer is kept as the mode's "tax" reference. With tax collection on, a
mode takes no order until Stripe Tax is complete there, its head office is
in the country the business is registered in (`tax.country`) and at least
one registration is active (`problems`); what is only worth knowing, such as
a country sold to that no registration covers, is said beside it (`notes`).

**Live selling waits until the business is registered.** Live mode takes no
order while `tax.country` is empty, whether or not tax is collected.

**Who a customer is for tax, copied from Stripe.** The billing country, the
name, and a business's tax number with what Stripe's check said of it
(pending, verified, unverified, unavailable), read again whenever Stripe
says the customer or one of their tax numbers changed. Only that: the
street address stays at Stripe, and an invoice PDF asks Stripe for it. A
number Stripe finds not valid is told to the owner once, because Stripe
Tax still treats a correctly written number as a business's (no tax).

**The billing country a payment came with** is checked against the
countries sold to (app/orders.py `_paid`): Stripe's page cannot be told
which countries to accept, so a payment from outside them is refunded in
full before any server is made (`refused`).

**Why an invoice's tax is what it is** is kept with our copy of it
(app/billing.py `_copy`, `note_of`): reverse_charge, not_collecting and the
like, in Stripe's own words, so that a business's invoice with no tax on it
says why.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import select

from app import auth, catalogue, db, paynotices, stripeapi, stripelink, surfaces
from app.db.models import Customer, User, now as _utcnow
from app.stripeapi import StripeError

log = logging.getLogger("blessforge.taxes")

# The European Union's member states, by the codes Stripe uses (Greece is
# GR here, though its VAT numbers start with EL).
EU = frozenset("AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK "
               "SI ES SE".split())

# How often Stripe Tax's setup is read again without being asked to.
READ_EVERY = 24 * 3600

# What Stripe's check of a tax number can say, best first.
VAT_STATES = ("verified", "pending", "unavailable", "unverified")

# Taxability reasons that say nothing beyond "the rate applies".
_PLAIN = frozenset({"standard_rated", "reduced_rated", "proportionally_rated",
                    "portion_standard_rated", "portion_reduced_rated"})


def _country(value: Any) -> str:
    text = value.strip().upper() if isinstance(value, str) else ""
    return text if len(text) == 2 and text.isascii() and text.isalpha() else ""


def _id_of(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) else ""


# --- Stripe Tax's setup, per mode -------------------------------------------------------


def _registration(item: dict[str, Any]) -> dict[str, str] | None:
    country = _country(item.get("country"))
    if not country:
        return None
    options = item.get("country_options") if isinstance(
        item.get("country_options"), dict) else {}
    mine = options.get(country.lower()) if isinstance(
        options.get(country.lower()), dict) else {}
    standard = mine.get("standard") if isinstance(mine.get("standard"), dict) else {}
    return {"country": country, "type": str(mine.get("type") or "")[:32],
            "scheme": str(standard.get("place_of_supply_scheme") or "")[:32]}


async def read(mode: str, *, now: float | None = None) -> dict[str, Any]:
    """Ask Stripe how its tax is set up in `mode`, keep the answer and
    return it. A key that may not read it, or an account without Stripe
    Tax, is kept as such (`error`); Stripe unreachable raises StripeError
    and changes nothing."""
    detail: dict[str, Any] = {"checked_at": time.time() if now is None else now,
                              "error": ""}
    try:
        got = await stripeapi.get(mode, "/v1/tax/settings")
        regs = [r async for r in stripeapi.each(
            mode, "/v1/tax/registrations", {"status": "active"}, most=500)]
    except StripeError as e:
        if e.kind not in ("forbidden", "invalid"):
            raise
        detail.update(error=e.kind, said=str(e)[:200])
    else:
        head = got.get("head_office") if isinstance(got.get("head_office"), dict) else {}
        address = head.get("address") if isinstance(head.get("address"), dict) else {}
        status_details = got.get("status_details") if isinstance(
            got.get("status_details"), dict) else {}
        pending = status_details.get("pending") if isinstance(
            status_details.get("pending"), dict) else {}
        missing = pending.get("missing_fields") if isinstance(
            pending.get("missing_fields"), list) else []
        defaults = got.get("defaults") if isinstance(got.get("defaults"), dict) else {}
        detail.update(
            status=str(got.get("status") or "")[:16],
            head_office=_country(address.get("country")),
            missing=[str(m)[:40] for m in missing if isinstance(m, str)][:10],
            tax_code=str(defaults.get("tax_code") or "")[:40],
            registrations=[r for r in (_registration(i) for i in regs if isinstance(i, dict))
                           if r is not None][:200])
    await stripelink.remember(mode, "tax", "tax_settings", detail=detail)
    return detail


async def known(mode: str) -> dict[str, Any] | None:
    """Stripe Tax's setup in `mode` as last read; None if never read."""
    got = await stripelink.ref(mode, "tax")
    return None if got is None else got["detail"]


def covers(registrations: list[dict[str, str]], country: str) -> bool:
    """Whether one of these registrations has Stripe Tax work tax out for a
    customer in `country`: one in that country, or, inside the EU, the
    one-stop shop (either kind) or the small-seller scheme of an EU one."""
    for reg in registrations:
        if reg.get("country") == country:
            return True
        if country in EU and reg.get("country") in EU and (
                reg.get("type") in ("oss_union", "oss_non_union")
                or reg.get("scheme") == "small_seller"):
            return True
    return False


def _names(codes: list[str]) -> str:
    return ", ".join(codes[:12]) + (f" and {len(codes) - 12} more" if len(codes) > 12 else "")


async def problems(mode: str, conf: dict[str, Any], *, linked: bool = True) -> list[str]:
    """What, about tax, stands between `mode` and an order, in the owner's
    words. `conf` is app/orders.py's: tax, tax_country, countries.
    `linked`: Stripe is connected in this mode (if not, that is said
    elsewhere, and Stripe Tax is not looked at)."""
    out: list[str] = []
    home = conf.get("tax_country") or ""
    if mode == "live" and not home:
        out.append("The country the business is registered in for tax is not set "
                   "(Selling, Tax). Nothing is sold live until it is.")
    if not conf.get("tax") or not linked:
        return out
    where = f"in {mode} mode"
    state = await known(mode)
    if state is None:
        out.append(f"Stripe Tax has not been read {where} yet: press \"Ask Stripe again\" "
                   "(Payments).")
        return out
    if state.get("error") == "forbidden":
        out.append(f"The {mode} key may not read Stripe Tax's settings, so whether tax can "
                   "be worked out is not known. Allow it to read Tax settings and "
                   "registrations, or switch tax collection off.")
        return out
    if state.get("error"):
        out.append(f"Stripe would not show its tax settings {where} ({state.get('said') or 'refused'}). "
                   "Stripe Tax may not be available to this account.")
        return out
    if state.get("status") != "active":
        missing = ", ".join(m.replace("_", " ") for m in state.get("missing") or [])
        out.append(f"Stripe Tax is not set up {where}"
                   + (f": Stripe still needs the {missing}." if missing else ".")
                   + " Finish it in Stripe (Tax, Settings).")
    elif home and state.get("head_office") and state["head_office"] != home:
        out.append(f"Stripe Tax's head office {where} is in {state['head_office']}, but the "
                   f"business is set as registered in {home} (Selling, Tax). One of the "
                   "two is wrong.")
    if not state.get("registrations"):
        out.append(f"Stripe Tax has no active registration {where}, so it would charge no "
                   "tax anywhere. Add the registrations your accountant confirms in Stripe "
                   "(Tax, Registrations).")
    return out


async def notes(mode: str, conf: dict[str, Any]) -> list[str]:
    """What is worth the owner's knowing about tax in `mode`, without
    being in the way of an order."""
    out: list[str] = []
    if not conf.get("tax"):
        if mode == "live":
            out.append("Tax collection is off, so no tax is charged on anything. That is "
                       "right only if your accountant says none is due.")
        return out
    state = await known(mode) or {}
    regs = state.get("registrations") or []
    if state.get("status") == "active" and regs:
        bare = [c for c in conf.get("countries") or [] if not covers(regs, c)]
        if bare:
            out.append(f"No active registration in {mode} mode covers {_names(bare)}: "
                       "customers there are charged no tax. Right only if none is due "
                       "there yet.")
    return out


async def sweep(now: float | None = None) -> None:
    """Read Stripe Tax's setup again where it is a day old. Never raises."""
    stamp = time.time() if now is None else now
    for mode in stripelink.MODES:
        try:
            if await stripelink.ref(mode, "account") is None:
                continue
            state = await known(mode)
            if state is not None and stamp - float(state.get("checked_at") or 0) < READ_EVERY:
                continue
            await read(mode, now=stamp)
        except Exception as e:          # noqa: BLE001
            log.info("Stripe Tax could not be read (%s): %s", mode,
                     getattr(e, "kind", type(e).__name__))


@paynotices.on("tax.settings.updated")
async def _settings_notice(notice: paynotices.Notice) -> str:
    """Stripe Tax's settings were changed (in the dashboard, or by Stripe):
    read them again, with the registrations."""
    state = await read(notice.mode)
    if state.get("error"):
        return f"tax settings could not be read: {state['error']}"
    return (f"tax settings read again: {state.get('status') or 'unknown'}, "
            f"{len(state.get('registrations') or [])} registration(s) active")


# --- who a customer is, for tax -----------------------------------------------------------


def _verdict(tax_id: dict[str, Any]) -> str:
    check = tax_id.get("verification") if isinstance(tax_id.get("verification"), dict) else {}
    status = check.get("status")
    return status if status in VAT_STATES else ""


def _pick(ids: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The tax number that stands for this customer: the best checked of
    those Stripe has, the oldest of equals."""
    usable = [t for t in ids if isinstance(t, dict) and isinstance(t.get("value"), str)
              and t["value"].strip()]
    if not usable:
        return None
    rank = {state: n for n, state in enumerate(VAT_STATES)}
    return min(usable, key=lambda t: (rank.get(_verdict(t), len(VAT_STATES)),
                                      t.get("created") if isinstance(t.get("created"), int)
                                      else 0))


async def copy_customer(mode: str, theirs_id: str, cust_id: int,
                        them: dict[str, Any] | None = None) -> str:
    """Make our record of who customer `cust_id` is for tax match what
    Stripe has now: country, name, tax number and its check. `them` is
    the customer as just read, if it was."""
    path = f"/v1/customers/{stripeapi.ident(theirs_id)}"
    if them is None:
        them = await stripeapi.get(mode, path)
    if them.get("deleted"):
        return "deleted at Stripe: kept as it was"
    ids = [t async for t in stripeapi.each(mode, f"{path}/tax_ids", most=20)]
    address = them.get("address") if isinstance(them.get("address"), dict) else {}
    country = _country(address.get("country"))
    name = " ".join(them["name"].split())[:200] if isinstance(them.get("name"), str) else ""
    chosen = _pick(ids)
    alert, said = "", []
    async with db.session() as s:
        row = await catalogue._held(s, Customer, int(cust_id), lock=True)
        if row is None:
            return "no such customer here"
        user = await s.get(User, row.user_id)
        email = user.email if user is not None else ""
        if country and country != row.country:
            said.append(f"country {row.country or '-'} -> {country}")
            row.country = country
        if name and name != row.legal_name:
            row.legal_name = name
            said.append("name")
        if chosen is None:
            if row.vat_id:
                said.append("tax number removed")
            row.vat_id = row.vat_type = row.vat_state = None
            row.vat_verified_at = None
        else:
            value = chosen["value"].strip()[:32]
            verdict = _verdict(chosen) or None
            if value != row.vat_id:
                row.vat_verified_at = None
                said.append("tax number " + ("changed" if row.vat_id else "added"))
            elif verdict != row.vat_state:
                said.append(f"tax number {verdict or 'not checked'}")
            if verdict == "unverified" and (value, verdict) != (row.vat_id, row.vat_state):
                alert = value
            row.vat_id, row.vat_state = value, verdict
            row.vat_type = str(chosen.get("type") or "")[:16] or None
            if verdict == "verified" and row.vat_verified_at is None:
                row.vat_verified_at = _utcnow()
    if alert:
        await auth.audit(
            actor="stripe", action="tax.alert", ok=False,
            detail=f"customer {email or cust_id}: Stripe found their tax number {alert} not "
                   "valid. Stripe Tax still charges no tax to a correctly written number, "
                   "so their invoices may carry none (reverse charge). Look at it with your "
                   "accountant; the customer can be asked for a valid one.",
            door=surfaces.CONSOLE)
    return f"customer {cust_id}: " + (", ".join(said) if said else "as it was")


@paynotices.on("customer.tax_id.created", "customer.tax_id.updated",
               "customer.tax_id.deleted")
async def _tax_id_notice(notice: paynotices.Notice) -> str:
    """A business tax number of one of our customers was added, checked or
    taken away at Stripe."""
    theirs = _id_of(notice.object.get("customer"))
    local = await stripelink.local_of(notice.mode, "customer", theirs)
    if local is None or not local.isdigit():
        raise paynotices.NotOurs("a customer not made here")
    return await copy_customer(notice.mode, theirs, int(local))


def business(cust: Customer | None) -> bool:
    """Whether this account buys as a business: it gave a tax number."""
    return bool(cust is not None and cust.vat_id)


def view(cust: Customer | None) -> dict[str, Any]:
    """Who a customer is for tax, for the owner's screens and their own."""
    if cust is None:
        return {"country": "", "vat_id": None, "vat_state": None, "business": False}
    return {"country": cust.country or "", "vat_id": cust.vat_id,
            "vat_type": cust.vat_type, "vat_state": cust.vat_state,
            "vat_verified": db.epoch(cust.vat_verified_at), "business": business(cust)}


# --- the billing country a payment came with ------------------------------------------------


# Said on an order (`note`) refunded because of where it was paid from; the
# customer's own view knows it by this.
REFUSED = "billing address in a country not sold to"


def billing_country(page: dict[str, Any]) -> str:
    """The country of the billing address a Checkout page was paid with."""
    details = page.get("customer_details") if isinstance(
        page.get("customer_details"), dict) else {}
    address = details.get("address") if isinstance(details.get("address"), dict) else {}
    return _country(address.get("country"))


def refused(billing: str, declared: str, countries: list[str]) -> bool:
    """Whether a payment from `billing` may not be kept: it is neither the
    country the customer said at the order (which was sold to then) nor
    one sold to now. No country to go by refuses nothing."""
    return bool(billing) and billing != declared and billing not in countries


# --- an invoice's tax ------------------------------------------------------------------------


def note_of(invoice: dict[str, Any]) -> str:
    """Why an invoice's tax is what it is, when that is not just the rate:
    Stripe's own reasons, with commas between them. Empty for the plain
    rate, or when the invoice has no tax lines at all."""
    reasons: list[str] = []
    for line in invoice.get("total_taxes") or []:
        reason = line.get("taxability_reason") if isinstance(line, dict) else None
        if isinstance(reason, str) and reason and reason not in _PLAIN \
                and reason not in reasons:
            reasons.append(reason)
    return ",".join(reasons)[:40]
