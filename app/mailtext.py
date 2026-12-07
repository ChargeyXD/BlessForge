"""The words of the mails BlessForge sends, and what an owner may put in
their place.

Each mail has a built-in text. The owner may write another at the config
address (kept as a setting, app/settings.py), within two rules that keep a
changed text from breaking the thing the mail is for:

  * only the placeholders a mail knows may appear in it, written `{name}`;
  * a mail that carries a link must still have the link in it.

Filling a text in is plain replacement of those names, nothing else: there
is no formatting language here for a text to reach into the program with.
"""
from __future__ import annotations

import re
from typing import Any

_LATE = ("brand", "order", "plan", "suspend", "delete", "signin")

# name -> (what must appear in the body, what may appear anywhere)
FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "signup": (("link",), ("brand", "link")),
    "invite": (("link",), ("brand", "link")),
    "exists": (("signin",), ("brand", "signin")),
    "reset": (("link",), ("brand", "link")),
    "changed": ((), ("brand",)),
    "order": (("order",), ("brand", "order", "plan", "signin")),
    "order_failed": (("order",), ("brand", "order", "plan")),
    # A payment from a billing address in a country that is not sold to
    # (app/taxes.py): it says which country, since that is the whole reason.
    "order_country": (("order", "country"), ("brand", "order", "plan", "country")),
    # A late payer (app/billing.py). A mail that names a date has to keep
    # it: the date is the whole point of the mail.
    "payment_failed": (("suspend", "delete", "signin"), _LATE),
    "payment_action": (("suspend", "delete", "signin"), _LATE),
    "suspended": (("delete", "signin"), _LATE),
    "last_warning": (("delete",), _LATE),
    "more_time": (("delete",), _LATE),
    "sub_ended": (("delete",), _LATE),
    "paid_again": ((), ("brand", "order", "plan", "signin")),
    "server_deleted": ((), ("brand", "order", "plan", "signin")),
    # A customer cancels (app/billing.py): until when it runs, and after
    # that how long the files are kept.
    "cancelled": (("ends", "signin"), ("brand", "order", "plan", "ends", "signin")),
    "resumed": ((), ("brand", "order", "plan", "signin")),
    "sub_lapsed": (("delete", "signin"), ("brand", "order", "plan", "delete", "signin")),
    "sub_over": ((), ("brand", "order", "plan", "signin")),
    "files_warning": (("delete",), ("brand", "order", "plan", "delete", "signin")),
    "files_deleted": ((), ("brand", "order", "plan", "signin")),
    # A change of plan or price (app/planchange.py): what it becomes, from
    # when, and what each renewal costs.
    "plan_changed": ((), ("brand", "order", "plan", "was", "price", "signin")),
    "plan_change_set": (("to", "when"),
                        ("brand", "order", "plan", "to", "when", "price", "signin")),
    "plan_change_off": (("to",),
                        ("brand", "order", "plan", "to", "when", "why", "price", "signin")),
    "price_change": (("when", "price"), ("brand", "order", "plan", "when", "price", "signin")),
    # Money going back (app/refunds.py). A withdrawal's confirmation is the
    # legal proof of receipt: it must repeat the statement and its time.
    "refunded": (("amount",), ("brand", "order", "plan", "amount", "signin")),
    "refunded_ended": (("amount", "delete"),
                       ("brand", "order", "plan", "amount", "delete", "signin")),
    "withdrawal": (("name", "contract", "email", "received"),
                   ("brand", "order", "plan", "name", "contract", "email", "received",
                    "amount", "delete", "signin")),
    # Support (app/support.py): staff answered a ticket. The message itself
    # is not in the mail: it is read where it is answered.
    "ticket_reply": (("ticket", "signin"), ("brand", "ticket", "topic", "signin")),
    # Reports of abuse (app/abuse.py). Whoever reported it gets a receipt and
    # the decision, and nothing they typed: the address they gave could be
    # anybody's. The customer gets the statement of reasons as staff wrote
    # it, with its ground; the owner's emergency access says why and until
    # when.
    "report_received": (("report",), ("brand", "report", "received")),
    "report_decided": (("report", "decision"), ("brand", "report", "decision")),
    "server_held": (("server", "why"), ("brand", "server", "why", "ground", "signin")),
    "server_warned": (("server", "why"), ("brand", "server", "why", "ground", "signin")),
    "server_released": (("server",), ("brand", "server", "why", "signin")),
    "emergency_access": (("server", "why", "until"),
                         ("brand", "server", "why", "until", "signin")),
    "disputed": ((), ("brand", "order", "plan", "signin")),
    "dispute_won": ((), ("brand", "order", "plan", "signin")),
    "dispute_lost": (("delete",), ("brand", "order", "plan", "delete", "signin")),
}
LABELS = {
    "signup": "The link to finish making an account",
    "invite": "The same link, when the owner invited the address",
    "exists": "Somebody asked for an account with an address that has one",
    "reset": "The link to set a new password",
    "changed": "The notice that a password was changed",
    "order": "The confirmation that an order was paid",
    "order_failed": "A paid order that could not be set up and was refunded",
    "order_country": "A paid order refunded: its billing address is in a country not sold to",
    "payment_failed": "A renewal payment failed: when the server stops, and how to pay",
    "payment_action": "The bank wants the customer to confirm a renewal payment",
    "suspended": "The server was suspended for a missed payment",
    "last_warning": "The last warning before a suspended server is deleted",
    "more_time": "You gave a late customer more time: the new dates",
    "sub_ended": "A subscription ended at Stripe: when its server goes",
    "paid_again": "A late payment arrived and everything is back",
    "server_deleted": "A server was deleted because it was not paid for",
    "cancelled": "A customer cancelled: until when it runs, and that they can resume",
    "resumed": "A customer took their cancelling back",
    "sub_lapsed": "A cancelled subscription ended: its server is kept until a date",
    "sub_over": "A cancelled subscription ended, with no server in its room",
    "files_warning": "The last warning before a kept server is deleted",
    "files_deleted": "A kept server was deleted at the end of its time",
    "plan_changed": "A customer moved up to a bigger plan, and it is paid for",
    "plan_change_set": "A customer chose a smaller plan, from their next renewal",
    "plan_change_off": "A plan change waiting for the renewal was called off",
    "price_change": "You moved a subscription to another price, from its next renewal",
    "refunded": "A refund was made and the subscription goes on",
    "refunded_ended": "A refund was made and the subscription ended with it",
    "withdrawal": "The confirmation that a withdrawal (14-day rule) was received",
    "ticket_reply": "Support answered a customer's ticket",
    "report_received": "The receipt for a report of abuse made on the home page",
    "report_decided": "What was decided about a report, to whoever made it",
    "server_held": "A server was stopped after a report: the statement of reasons",
    "server_warned": "A customer was warned after a report: the statement of reasons",
    "server_released": "The stop on a server was lifted",
    "emergency_access": "The owner opened a customer's server with emergency access",
    "disputed": "A payment was disputed with the bank: the server is stopped",
    "dispute_won": "A disputed payment was decided in your favour: the server is back",
    "dispute_lost": "A disputed payment was decided against you: when the server goes",
}
WORDS = {"brand": "the name mail is sent under", "link": "the one-time link",
         "signin": "the console's address", "order": "the order's number",
         "plan": "the plan's name",
         "suspend": "when the server is suspended",
         "delete": "when the server and its files are deleted",
         "ends": "when a cancelled subscription ends",
         "was": "the plan it was on before", "to": "the plan it was to move to",
         "when": "the renewal a change takes effect at",
         "why": "why a change was called off",
         "price": "what each renewal costs from then on",
         "amount": "the money that goes back",
         "name": "the name in a withdrawal statement",
         "contract": "the contract a withdrawal is from",
         "email": "where a withdrawal's confirmation goes",
         "received": "the date and time a withdrawal statement arrived",
         "country": "the country of the billing address a payment came with",
         "ticket": "the ticket's number", "topic": "the ticket's subject",
         "report": "the report's number", "decision": "what was decided, in a sentence",
         "server": "the server's name", "ground": "what it breaks: the law or the policy",
         "until": "when emergency access ends at the latest"}

_FINISH = ("Open this link to choose your password and finish:\n\n{link}\n\n"
           "It works once, for two days.\n\n"
           "If this was not you, ignore this email: no account exists, and "
           "none will unless this link is opened.\n")
BUILTIN: dict[str, dict[str, str]] = {
    "signup": {
        "subject": "Finish making your {brand} account",
        "body": "Somebody asked for an account at {brand} with this address.\n\n" + _FINISH},
    "invite": {
        "subject": "Finish making your {brand} account",
        "body": "You have been invited to make an account at {brand}.\n\n" + _FINISH},
    "exists": {
        "subject": "You already have a {brand} account",
        "body": ("Somebody asked for a new {brand} account with this address, and it "
                 "already has one. Nothing was changed.\n\n"
                 "Sign in here:\n\n{signin}/\n\n"
                 "If you have forgotten the password, the sign-in page has a link "
                 "to set a new one.\n\n"
                 "If this was not you, there is nothing to do.\n")},
    "reset": {
        "subject": "Set a new {brand} password",
        "body": ("Somebody asked to set a new password for your {brand} account.\n\n"
                 "Open this link to choose one:\n\n{link}\n\n"
                 "It works once, for one hour.\n\n"
                 "If this was not you, ignore this email: your password has not "
                 "changed, and will not unless this link is opened.\n")},
    "changed": {
        "subject": "Your {brand} password was changed",
        "body": ("The password of your {brand} account was just changed, and every "
                 "device that was signed in has been signed out.\n\n"
                 "If this was you, there is nothing to do.\n\n"
                 "If it was not, somebody can read this mailbox: change its "
                 "password first, then set a new one for your account from the "
                 "sign-in page.\n")},
    "order": {
        "subject": "Your {brand} order {order}",
        "body": ("Thank you. Your order {order} for {plan} is paid, and the room for "
                 "your server is ready.\n\n"
                 "Choose what to install on it here:\n\n{signin}/\n\n"
                 "The invoice comes in a separate email from our payment processor, "
                 "Stripe.\n")},
    "order_failed": {
        "subject": "Your {brand} order {order} was refunded",
        "body": ("We are sorry. Your payment for order {order} ({plan}) arrived, but "
                 "we could not set up the room for your server.\n\n"
                 "The payment has been refunded in full and nothing more will be "
                 "charged. A refund usually takes a few working days to show on a "
                 "statement.\n\n"
                 "This was on our side, not yours, and we have been told about it.\n")},
    "order_country": {
        "subject": "Your {brand} order {order} was refunded",
        "body": ("Your payment for order {order} ({plan}) arrived, but the billing "
                 "address you gave is in a country we do not sell to yet ({country}). We "
                 "have not set up a server, and the payment has been refunded in full; "
                 "nothing more will be charged. A refund usually takes a few working days "
                 "to show on a statement.\n\n"
                 "If {country} is not where you live, you are welcome to order again with "
                 "your own billing address.\n")},
    "payment_failed": {
        "subject": "Your {brand} payment did not go through",
        "body": ("The payment for your server ({plan}, order {order}) did not go "
                 "through.\n\n"
                 "Nothing has changed yet, and the payment will be tried again. You can "
                 "also pay now, or use another card, here:\n\n{signin}/\n\n"
                 "If it is still unpaid on {suspend}, the server will be suspended: it "
                 "stops, and cannot be started until the payment arrives.\n\n"
                 "If it is still unpaid on {delete}, the server and all its files will "
                 "be deleted.\n")},
    "payment_action": {
        "subject": "Your bank wants you to confirm your {brand} payment",
        "body": ("Your bank wants you to confirm the payment for your server ({plan}, "
                 "order {order}) before it lets it through.\n\n"
                 "Sign in and choose \"Pay now\" to confirm it:\n\n{signin}/\n\n"
                 "If it is still unpaid on {suspend}, the server will be suspended: it "
                 "stops, and cannot be started until the payment arrives.\n\n"
                 "If it is still unpaid on {delete}, the server and all its files will "
                 "be deleted.\n")},
    "suspended": {
        "subject": "Your {brand} server has been suspended",
        "body": ("Your server ({plan}, order {order}) has been suspended, because its "
                 "payment is still missing. It has been stopped and cannot be started.\n\n"
                 "Nothing has been deleted. Pay, and it can be started again at "
                 "once:\n\n{signin}/\n\n"
                 "If it is still unpaid on {delete}, the server and all its files will "
                 "be deleted. You can still sign in and download your files until "
                 "then.\n")},
    "last_warning": {
        "subject": "Last warning: your {brand} server will be deleted",
        "body": ("Your server ({plan}, order {order}) is suspended because its payment "
                 "is missing, and this is the last reminder.\n\n"
                 "On {delete} the server and all its files, worlds and backups will be "
                 "deleted. That cannot be undone.\n\n"
                 "To keep it, pay before then. To leave, download what you want to "
                 "keep before then:\n\n{signin}/\n")},
    "more_time": {
        "subject": "More time for your {brand} server",
        "body": ("We have given your server ({plan}, order {order}) more time.\n\n"
                 "It is suspended on {suspend} if it is still unpaid then, and on "
                 "{delete} the server and all its files will be deleted.\n\n"
                 "{signin}/\n")},
    "sub_ended": {
        "subject": "Your {brand} subscription has ended",
        "body": ("The subscription for your server ({plan}, order {order}) has ended, "
                 "and nothing more will be charged for it.\n\n"
                 "The server is suspended from {suspend}. On {delete} the server and "
                 "all its files will be deleted. Until then you can sign in and "
                 "download what you want to keep:\n\n{signin}/\n\n"
                 "If you did not expect this, please get in touch.\n")},
    "paid_again": {
        "subject": "Thank you: your {brand} payment arrived",
        "body": ("The payment for your server ({plan}, order {order}) has arrived. "
                 "Everything is as it was.\n\n"
                 "If the server was suspended, you can start it again now:\n\n"
                 "{signin}/\n")},
    "server_deleted": {
        "subject": "Your {brand} server has been deleted",
        "body": ("Your server ({plan}, order {order}) was not paid for, and its time "
                 "ran out. The server and its files have been deleted, its "
                 "subscription has ended, and nothing more will be charged.\n\n"
                 "You are welcome back any time:\n\n{signin}/\n")},
    "cancelled": {
        "subject": "Your {brand} subscription ends on {ends}",
        "body": ("As you asked, the subscription for your server ({plan}, order {order}) "
                 "ends on {ends}, and nothing more will be charged for it. Until then "
                 "the server runs as it does now.\n\n"
                 "After that the server is stopped and its files are kept for a while, "
                 "so that you can take your world with you or order again and have the "
                 "same server back.\n\n"
                 "Changed your mind? Until {ends} you can resume it from Billing:\n\n"
                 "{signin}/\n")},
    "resumed": {
        "subject": "Your {brand} subscription goes on",
        "body": ("The subscription for your server ({plan}, order {order}) is no longer "
                 "set to end. It renews as before, and nothing else changes.\n\n"
                 "{signin}/\n")},
    "sub_lapsed": {
        "subject": "Your {brand} subscription has ended",
        "body": ("The subscription for your server ({plan}, order {order}) has ended, "
                 "and nothing more will be charged for it.\n\n"
                 "The server has been stopped. Its files are kept until {delete}: you "
                 "can sign in and download what you want to keep, or order again before "
                 "then and have the same server back.\n\n"
                 "On {delete} the server and all its files will be deleted.\n\n"
                 "{signin}/\n")},
    "sub_over": {
        "subject": "Your {brand} subscription has ended",
        "body": ("The subscription for {plan} (order {order}) has ended, and nothing "
                 "more will be charged for it.\n\n"
                 "You are welcome back any time:\n\n{signin}/\n")},
    "files_warning": {
        "subject": "Last reminder: your {brand} server's files will be deleted",
        "body": ("The subscription for your server ({plan}, order {order}) has ended, "
                 "and this is the last reminder.\n\n"
                 "On {delete} the server and all its files, worlds and backups will be "
                 "deleted. That cannot be undone.\n\n"
                 "To keep it, order again before then and the same server comes back. "
                 "To leave, download what you want to keep before then:\n\n"
                 "{signin}/\n")},
    "files_deleted": {
        "subject": "Your {brand} server has been deleted",
        "body": ("The time we kept your server ({plan}, order {order}) after its "
                 "subscription ended is over, and the server and its files have been "
                 "deleted.\n\n"
                 "You are welcome back any time:\n\n{signin}/\n")},
    "plan_changed": {
        "subject": "Your {brand} server is now on {plan}",
        "body": ("Thank you: the payment went through, and your server (order {order}) is "
                 "now on {plan} instead of {was}.\n\n"
                 "The server uses its new memory from its next start. If it is running, "
                 "restart it when it suits you.\n\n"
                 "From its next renewal it costs {price}.\n\n{signin}/\n")},
    "plan_change_set": {
        "subject": "Your {brand} server moves to {to} on {when}",
        "body": ("As you asked, your server ({plan}, order {order}) moves to {to} at its "
                 "next renewal, on {when}, and from then on each renewal costs {price}. "
                 "Until then nothing changes.\n\n"
                 "If the server is running at that moment, it is restarted once to move "
                 "it. A few days before, we check that its files still fit the smaller "
                 "disk; if they do not, the move is called off and we tell you.\n\n"
                 "Changed your mind? Until then you can keep your plan from Billing:\n\n"
                 "{signin}/\n")},
    "plan_change_off": {
        "subject": "Your {brand} server stays on {plan}",
        "body": ("The move of your server ({plan}, order {order}) to {to} on {when} has "
                 "been called off: {why}.\n\n"
                 "The server stays on {plan}, and each renewal costs {price} as "
                 "before.\n\n{signin}/\n")},
    "price_change": {
        "subject": "The price of your {brand} server changes on {when}",
        "body": ("From its renewal on {when}, your server ({plan}, order {order}) costs "
                 "{price}. Nothing else changes.\n\n"
                 "If you would rather not go on at that price, you can cancel from Billing "
                 "before then: the server runs to the end of the time already paid for, "
                 "and nothing more is charged.\n\n{signin}/\n")},
    "refunded": {
        "subject": "Your {brand} refund of {amount}",
        "body": ("We have refunded {amount} for your server ({plan}, order {order}). It "
                 "goes back to the card or account you paid with; your bank usually shows "
                 "it within 5 to 10 working days.\n\n"
                 "Your subscription goes on as before.\n\n{signin}/\n")},
    "refunded_ended": {
        "subject": "Your {brand} refund of {amount}",
        "body": ("We have refunded {amount} for your server ({plan}, order {order}). It "
                 "goes back to the card or account you paid with; your bank usually shows "
                 "it within 5 to 10 working days.\n\n"
                 "The subscription has ended, and nothing more will be charged for it. The "
                 "server has been stopped. Its files are kept until {delete}: you can sign "
                 "in and download what you want to keep, or order again before then and "
                 "have the same server back.\n\n{signin}/\n")},
    "withdrawal": {
        "subject": "We received your withdrawal from order {contract}",
        "body": ("This confirms that we received your statement of withdrawal on "
                 "{received}. It said:\n\n"
                 "  Name: {name}\n"
                 "  Contract: order {contract} ({plan})\n"
                 "  Confirmation to: {email}\n"
                 "  \"I withdraw from this contract.\"\n\n"
                 "The contract has ended, and nothing more will be charged for it. "
                 "{amount} goes back to the card or account you paid with; your bank "
                 "usually shows it within 5 to 10 working days.\n\n"
                 "The server has been stopped. Its files are kept until {delete}, so that "
                 "you can sign in and download what you want to keep.\n\n{signin}/\n")},
    "ticket_reply": {
        "subject": "Support answered your {brand} ticket {ticket}",
        "body": ("We have answered your ticket {ticket} ({topic}).\n\n"
                 "Read the answer, and reply if you need to, in Support:\n\n"
                 "{signin}/#/support/{ticket}\n")},
    "report_received": {
        "subject": "We received your report {report}",
        "body": ("We received your report {report} on {received}. We will look into it, and "
                 "tell you at this address what we decided.\n\n"
                 "If you did not send a report to {brand}, you can ignore this email.\n")},
    "report_decided": {
        "subject": "Our decision on your report {report}",
        "body": ("We have looked into your report {report}.\n\n{decision}\n\n"
                 "This was decided by a person, not by automated means. If you disagree, "
                 "you can send a new report with what we may have missed, or take the matter "
                 "to the courts.\n")},
    "server_held": {
        "subject": "Your {brand} server {server} has been stopped",
        "body": ("We have stopped your server {server}, and it cannot be started until we "
                 "lift this. Its files are kept: nothing has been deleted.\n\n"
                 "Why: {why}\n\n"
                 "This goes against {ground}. We decided it after a report we received, and "
                 "it was decided by a person, not by automated means.\n\n"
                 "If you think this is a mistake, or you have put it right, open a ticket "
                 "in Support and tell us:\n\n{signin}/#/support/new\n\n"
                 "You can also take the matter to the courts.\n")},
    "server_warned": {
        "subject": "A warning about your {brand} server {server}",
        "body": ("We received a report about your server {server}, and found that it goes "
                 "against {ground}:\n\n{why}\n\n"
                 "Nothing has been stopped. Please put it right: if it carries on, we may "
                 "have to stop the server. This was decided by a person, not by automated "
                 "means.\n\n"
                 "If you think this is a mistake, open a ticket in Support and tell us:\n\n"
                 "{signin}/#/support/new\n")},
    "server_released": {
        "subject": "Your {brand} server {server} can be started again",
        "body": ("We have lifted the stop on your server {server}: you can start it "
                 "again.\n\n{why}\n\n{signin}/\n")},
    "emergency_access": {
        "subject": "We opened your {brand} server {server}",
        "body": ("The owner of {brand} has opened your server {server} without a ticket, "
                 "because something could not wait:\n\n{why}\n\n"
                 "This lasts until {until} at the latest. Everything done in your server is "
                 "written down, and you can read it in Support:\n\n"
                 "{signin}/#/support/log\n\n"
                 "If you have questions about it, open a ticket.\n")},
    "disputed": {
        "subject": "Your {brand} server is stopped: a payment was disputed",
        "body": ("Your bank has told us that a payment for your server ({plan}, order "
                 "{order}) is disputed. While the bank looks into it the server is stopped "
                 "and cannot be started, nothing more is charged for it, and the account "
                 "cannot place new orders. Its files are kept.\n\n"
                 "If this is a mistake, please tell your bank, and get in touch with us.\n\n"
                 "{signin}/\n")},
    "dispute_won": {
        "subject": "Your {brand} server can be started again",
        "body": ("The dispute about a payment for your server ({plan}, order {order}) has "
                 "been settled in our favour by the bank. The server can be started again, "
                 "and its subscription goes on as before.\n\n{signin}/\n")},
    "dispute_lost": {
        "subject": "Your {brand} subscription has ended",
        "body": ("The bank has settled the dispute about a payment for your server "
                 "({plan}, order {order}) in your favour, so its subscription has ended and "
                 "nothing more will be charged for it.\n\n"
                 "The server stays stopped. On {delete} the server and all its files will be "
                 "deleted. Until then you can sign in and download what you want to "
                 "keep:\n\n{signin}/\n")},
}

MAX_SUBJECT = 150
MAX_BODY = 4000
_NAME = re.compile(r"\{([^{}\n]*)\}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f  ]")


def tidy(name: str, value: Any) -> dict[str, str]:
    """A text for mail `name` as it is kept, or ValueError saying what is
    wrong with it."""
    needs, may = FIELDS[name]
    if not isinstance(value, dict) or set(value) != {"subject", "body"} \
            or not all(isinstance(v, str) for v in value.values()):
        raise ValueError("a mail's text is a subject and a body.")
    subject = " ".join(value["subject"].split())
    body = value["body"].replace("\r\n", "\n").replace("\r", "\n").strip("\n") + "\n"
    if not subject or len(subject) > MAX_SUBJECT:
        raise ValueError(f"the subject is one line of at most {MAX_SUBJECT} characters.")
    if not body.strip() or len(body) > MAX_BODY:
        raise ValueError(f"the body has at most {MAX_BODY} characters, and something in it.")
    if _CONTROL.search(value["subject"].strip()) or _CONTROL.search(body):
        raise ValueError("the text has a control character in it.")
    used = set(_NAME.findall(subject)) | set(_NAME.findall(body))
    unknown = sorted(used - set(may))
    if unknown:
        raise ValueError("this mail does not know {" + "}, {".join(unknown) + "}. It "
                         "knows: " + ", ".join("{" + m + "}" for m in may) + ".")
    missing = [n for n in needs if "{" + n + "}" not in body]
    if missing:
        raise ValueError("the body has to contain {" + "} and {".join(missing) + "}: "
                         "without it the mail does not do what it is for.")
    return {"subject": subject, "body": body}


def render(template: dict[str, str], **values: str) -> tuple[str, str]:
    """(subject, body) with each known `{name}` filled in. A name that was
    not given is left as it stands."""
    def fill(text: str) -> str:
        return _NAME.sub(lambda m: str(values[m.group(1)]) if m.group(1) in values
                         else m.group(0), text)
    return " ".join(fill(template["subject"]).split()), fill(template["body"])
