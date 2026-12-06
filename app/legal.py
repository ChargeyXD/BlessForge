"""The legal documents, every version of each, kept for good.

Terms, a privacy policy, what a server may be used for, refunds: the owner
publishes them at the config address. Publishing never edits. It writes a
new VERSION of a document, numbered one past the last, and every version
that was ever published stays exactly as it was -- because what a customer
agreed to on the day they bought is a document AND a version (`consents`),
and it has to be possible to show them precisely that text years later.

So there is no editing and no deleting here, and no draft either: a
mistake is put right by publishing the next version.

A document is plain text. The pages that show one put it on screen as
characters, never as markup.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy import text as sql
from sqlalchemy.exc import IntegrityError

from app import db
from app.db.models import LegalVersion, User

DOCUMENTS: dict[str, str] = {
    "terms": "Terms of service",
    "privacy": "Privacy policy",
    "acceptable-use": "Acceptable use policy",
    "refunds": "Refund policy",
}
MAX_BODY = 200_000
MAX_TITLE = 120
MAX_NOTE = 200
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f  ]")


class LegalError(Exception):
    """Something the owner is allowed to be told."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _known(document: Any) -> str:
    if document not in DOCUMENTS:
        raise LegalError("There is no such document.", 404)
    return document


def _meta(row: LegalVersion, by: str | None = None) -> dict[str, Any]:
    return {"document": row.document, "version": int(row.version), "title": row.title,
            "note": row.note or "", "published": db.epoch(row.published_at),
            "by": by or "", "characters": len(row.body or "")}


async def overview() -> list[dict[str, Any]]:
    """Each document: what it is, its current version (no text) and how
    many versions there have been."""
    async with db.session() as s:
        rows = (await s.execute(
            select(LegalVersion, User.username)
            .outerjoin(User, User.id == LegalVersion.published_by)
            .order_by(LegalVersion.document, LegalVersion.version))).all()
    latest: dict[str, tuple[LegalVersion, str | None]] = {}
    count: dict[str, int] = {}
    for row, who in rows:
        latest[row.document] = (row, who)
        count[row.document] = count.get(row.document, 0) + 1
    return [{"document": key, "label": label, "versions": count.get(key, 0),
             "current": _meta(*latest[key]) if key in latest else None}
            for key, label in DOCUMENTS.items()]


async def versions(document: str) -> list[dict[str, Any]]:
    """Every version of one document, newest first, without the text."""
    document = _known(document)
    async with db.session() as s:
        rows = (await s.execute(
            select(LegalVersion, User.username)
            .outerjoin(User, User.id == LegalVersion.published_by)
            .where(LegalVersion.document == document)
            .order_by(LegalVersion.version.desc()))).all()
    return [_meta(row, who) for row, who in rows]


async def read(document: str, version: Any = None) -> dict[str, Any] | None:
    """One version with its text: the current one, or the one asked for.
    None if there is none."""
    document = _known(document)
    query = select(LegalVersion).where(LegalVersion.document == document)
    if version is None:
        query = query.order_by(LegalVersion.version.desc()).limit(1)
    else:
        if isinstance(version, bool) or not isinstance(version, int):
            return None
        query = query.where(LegalVersion.version == version)
    async with db.session() as s:
        row = (await s.execute(query)).scalar_one_or_none()
    return {**_meta(row), "body": row.body} if row is not None else None


async def current_versions() -> dict[str, int]:
    """{document: its current version number}, for what a customer is asked
    to agree to. A document that was never published is not in it."""
    async with db.session() as s:
        rows = (await s.execute(
            select(LegalVersion.document, func.max(LegalVersion.version))
            .group_by(LegalVersion.document))).all()
    return {doc: int(v) for doc, v in rows if doc in DOCUMENTS}


async def current() -> list[dict[str, Any]]:
    """Each published document as it stands now, without its text: what a
    customer is shown before agreeing to it. One that was never published
    is left out."""
    async with db.session() as s:
        rows = (await s.execute(
            select(LegalVersion.document, LegalVersion.version, LegalVersion.title)
            .order_by(LegalVersion.version))).all()
    latest = {doc: (int(version), title) for doc, version, title in rows}
    return [{"document": doc, "name": name, "version": latest[doc][0],
             "title": latest[doc][1]} for doc, name in DOCUMENTS.items() if doc in latest]


async def publish(document: str, *, title: Any, body: Any, note: Any = "",
                  by: int | None = None) -> dict[str, Any]:
    """Publish the next version of a document. Returns it, without the text."""
    document = _known(document)
    if not isinstance(title, str) or not isinstance(body, str) \
            or not isinstance(note or "", str):
        raise LegalError("A document has a title, a text and, if you like, a note on "
                         "what changed.")
    title = " ".join(title.split())
    note = " ".join((note or "").split())
    text = body.replace("\r\n", "\n").replace("\r", "\n").strip() + "\n"
    if not title or len(title) > MAX_TITLE:
        raise LegalError(f"The title is one line of at most {MAX_TITLE} characters.")
    if len(note) > MAX_NOTE:
        raise LegalError(f"The note is at most {MAX_NOTE} characters.")
    if not text.strip():
        raise LegalError("The document has no text.")
    if len(text) > MAX_BODY:
        raise LegalError(f"The document is longer than {MAX_BODY} characters.")
    if _CONTROL.search(text) or _CONTROL.search(title):
        raise LegalError("The document has a control character in it. Paste it as "
                         "plain text.")
    for _ in range(3):
        try:
            async with db.session() as s:
                # One publisher of a document at a time, so "the next number"
                # is read and taken in one piece. There may be no row yet to
                # lock, so it is the database's write lock on SQLite (a write
                # that changes nothing takes it) and a lock by name on
                # Postgres. The unique (document, version) below stays as the
                # last line of defence, not the way two publishers are told
                # apart.
                if db.dialect() == "sqlite":
                    await s.execute(sql("UPDATE legal_versions SET id = id WHERE id = 0"))
                else:
                    await s.execute(
                        sql("SELECT pg_advisory_xact_lock(hashtext(:name))"),
                        {"name": f"blessforge.legal.{document}"})
                last = (await s.execute(
                    select(LegalVersion).where(LegalVersion.document == document)
                    .order_by(LegalVersion.version.desc()).limit(1))).scalar_one_or_none()
                if last is not None and last.body == text and last.title == title:
                    raise LegalError("That is word for word the version already "
                                     "published. Nothing was published.", 409)
                row = LegalVersion(document=document,
                                   version=(int(last.version) if last else 0) + 1,
                                   title=title, body=text, note=note, published_by=by)
                s.add(row)
                await s.flush()
                return _meta(row)
        except IntegrityError:
            continue        # somebody published the same number just now: take the next
    raise LegalError("That could not be published just now. Try again.", 409)
