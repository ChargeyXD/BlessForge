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

# name -> (what must appear in the body, what may appear anywhere)
FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "signup": (("link",), ("brand", "link")),
    "invite": (("link",), ("brand", "link")),
    "exists": (("signin",), ("brand", "signin")),
    "reset": (("link",), ("brand", "link")),
    "changed": ((), ("brand",)),
    "order": (("order",), ("brand", "order", "plan", "signin")),
    "order_failed": (("order",), ("brand", "order", "plan")),
}
LABELS = {
    "signup": "The link to finish making an account",
    "invite": "The same link, when the owner invited the address",
    "exists": "Somebody asked for an account with an address that has one",
    "reset": "The link to set a new password",
    "changed": "The notice that a password was changed",
    "order": "The confirmation that an order was paid",
    "order_failed": "A paid order that could not be set up and was refunded",
}
WORDS = {"brand": "the name mail is sent under", "link": "the one-time link",
         "signin": "the console's address", "order": "the order's number",
         "plan": "the plan's name"}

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
