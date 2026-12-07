"""Mutual TLS between the panel and its node agents.

A node registered over https is reached with TLS both ways: the agent shows
a certificate the panel checks, and the panel shows one the agent checks.
Neither trusts the public certificate authorities for this. The panel keeps
a small authority of its own, used for nothing else:

  * **the authority** (`nodes_ca` in Meta): an EC P-256 key, made once and
    kept in the database encrypted with the app secret, like the browser
    signing key (app/nodes.py). Only its certificate leaves the panel.
  * **each agent's certificate**: for the node's address only (its name or
    IP in subjectAltName), usable only to serve (extended key usage
    serverAuth). Made at registration and on renewal, and written into the
    agent's config file with its key, as the node token already is.
  * **the panel's own certificate** (`nodes_client`): usable only as a
    client (clientAuth). Renewed by the panel itself before it runs out;
    agents trust the authority, not this one certificate, so a renewal
    needs nothing on the nodes.

An agent's certificate cannot be used to call another agent: it is not a
client certificate, and the agent's TLS refuses it. A node token is still
required on every call on top of this.

The panel checks an agent against this authority and the node's address;
a certificate from anywhere else, or for another node, ends the call.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import os
import ssl
import tempfile
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from app import db
from app.db.models import Meta

log = logging.getLogger(__name__)

CA_META = "nodes_ca"
CLIENT_META = "nodes_client"
CA_DAYS = 3650
AGENT_DAYS = 825            # what browsers accept for one certificate, as a habit
CLIENT_DAYS = 825
CLIENT_RENEW_DAYS = 60      # the panel renews its own this long before the end
ALERT_DAYS = 30             # an agent's certificate this close to its end is said


class TLSError(Exception):
    pass


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _key_pem(key) -> str:
    return key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def _cert_pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def fingerprint(cert_pem: str) -> str:
    """SHA-256 of the certificate, hex: how a person tells two apart."""
    cert = x509.load_pem_x509_certificate(cert_pem.encode())
    return cert.fingerprint(hashes.SHA256()).hex()


def not_after(cert_pem: str) -> dt.datetime:
    return x509.load_pem_x509_certificate(cert_pem.encode()).not_valid_after_utc


def _name(common: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "BlessForge"),
                      x509.NameAttribute(NameOID.COMMON_NAME, common)])


async def _stored(key: str, make) -> dict:
    """A Meta row, made once by whichever process gets there first."""
    from app import nodes
    async with db.session() as s:
        row = await s.get(Meta, key)
        if row is not None:
            return dict(row.value)
    value = make()
    stored = {**value, "key": nodes.encrypt(value["key"])}
    try:
        async with db.session() as s:
            s.add(Meta(key=key, value=stored))
    except Exception:       # noqa: BLE001 -- another process made it first
        async with db.session() as s:
            row = await s.get(Meta, key)
            return dict(row.value)
    return stored


def _make_ca() -> dict:
    key = ec.generate_private_key(ec.SECP256R1())
    name = _name(f"BlessForge nodes {os.urandom(4).hex()}")
    now = _now()
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                           critical=False)
            .sign(key, hashes.SHA256()))
    return {"key": _key_pem(key), "cert": _cert_pem(cert), "created": time.time()}


async def _authority():
    from app import nodes
    stored = await _stored(CA_META, _make_ca)
    key = serialization.load_pem_private_key(nodes.decrypt(stored["key"]).encode(),
                                             password=None)
    return key, x509.load_pem_x509_certificate(stored["cert"].encode())


async def ca_pem() -> str:
    _key, cert = await _authority()
    return _cert_pem(cert)


def _issue(ca_key, ca_cert, *, common: str, days: int, usage, san=None):
    key = ec.generate_private_key(ec.SECP256R1())
    now = _now()
    end = min(now + dt.timedelta(days=days), ca_cert.not_valid_after_utc)
    build = (x509.CertificateBuilder()
             .subject_name(_name(common)).issuer_name(ca_cert.subject)
             .public_key(key.public_key())
             .serial_number(x509.random_serial_number())
             .not_valid_before(now - dt.timedelta(minutes=5))
             .not_valid_after(end)
             .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
             .add_extension(x509.KeyUsage(
                 digital_signature=True, content_commitment=False, key_encipherment=False,
                 data_encipherment=False, key_agreement=True, key_cert_sign=False,
                 crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
             .add_extension(x509.ExtendedKeyUsage([usage]), critical=True)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                 ca_key.public_key()), critical=False))
    if san:
        build = build.add_extension(x509.SubjectAlternativeName(san), critical=False)
    cert = build.sign(ca_key, hashes.SHA256())
    return _key_pem(key), _cert_pem(cert)


def _address(fqdn: str):
    host = (fqdn or "").strip().strip("[]").lower()
    if not host:
        raise TLSError("a node needs an address for its certificate")
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


async def issue_agent(node_id: str, fqdn: str) -> dict:
    """A certificate and key for one agent, at its address, and the
    authority it checks the panel against. Shown once, in its config."""
    ca_key, ca_cert = await _authority()
    key_pem, cert_pem = _issue(ca_key, ca_cert, common=f"agent {node_id}",
                               days=AGENT_DAYS, usage=ExtendedKeyUsageOID.SERVER_AUTH,
                               san=[_address(fqdn)])
    return {"cert": cert_pem, "key": key_pem, "ca": _cert_pem(ca_cert),
            "fingerprint": fingerprint(cert_pem), "not_after": not_after(cert_pem)}


def agent_lines(issued: dict) -> list[str]:
    """The three settings of agent.toml that carry it."""
    def block(name: str, pem: str) -> str:
        return f'{name} = """\n{pem.strip()}\n"""'
    return [block("tls_cert_pem", issued["cert"]), block("tls_key_pem", issued["key"]),
            block("tls_client_ca_pem", issued["ca"])]


# --- the panel's side --------------------------------------------------------------

def _make_client(ca_key, ca_cert) -> dict:
    key_pem, cert_pem = _issue(ca_key, ca_cert, common="panel", days=CLIENT_DAYS,
                               usage=ExtendedKeyUsageOID.CLIENT_AUTH)
    return {"key": key_pem, "cert": cert_pem, "created": time.time()}


async def _client_pair() -> tuple[str, str]:
    """The panel's certificate and key, renewed when its end is near."""
    from app import nodes
    ca_key, ca_cert = await _authority()
    stored = await _stored(CLIENT_META, lambda: _make_client(ca_key, ca_cert))
    cert_pem = stored["cert"]
    if not_after(cert_pem) - _now() < dt.timedelta(days=CLIENT_RENEW_DAYS):
        fresh = _make_client(ca_key, ca_cert)
        async with db.session() as s:
            row = await s.get(Meta, CLIENT_META)
            row.value = {**fresh, "key": nodes.encrypt(fresh["key"])}
        log.info("renewed the panel's certificate for its nodes")
        return fresh["cert"], fresh["key"]
    return cert_pem, nodes.decrypt(stored["key"])


_context: tuple[str, float, ssl.SSLContext] | None = None


async def client_context() -> ssl.SSLContext:
    """How the panel calls an agent: only this authority's certificates,
    for the address called, and the panel's own certificate shown.
    Built once per process and again after a renewal (checked hourly)."""
    global _context
    if _context is not None and time.time() - _context[1] < 3600:
        return _context[2]
    cert_pem, key_pem = await _client_pair()
    if _context is not None and _context[0] == cert_pem:
        _context = (cert_pem, time.time(), _context[2])
        return _context[2]
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cadata=await ca_pem())
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    # Python reads a key and certificate from files only: a private file for
    # the moment it takes, then gone.
    fd, path = tempfile.mkstemp(prefix="bf-panel-", suffix=".pem")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(cert_pem + key_pem)
        ctx.load_cert_chain(path)
    finally:
        os.unlink(path)
    _context = (cert_pem, time.time(), ctx)
    return ctx


def forget() -> None:
    """Tests: build the context again on next use."""
    global _context
    _context = None


def days_left(when: dt.datetime | None) -> int | None:
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return int((when - _now()).total_seconds() // 86400)
