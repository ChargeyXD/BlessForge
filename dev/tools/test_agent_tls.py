#!/usr/bin/env python3
"""Mutual TLS between the panel and a node agent (app/nodetls.py).

A real agent process (`python -m agent`, the way systemd runs it) is started
from the config the panel writes for a node registered over https, and
called over real TLS:

  * the panel reaches it with its own certificate, and the agent says it
    is checking callers;
  * a caller with no certificate, with the agent's own certificate (a
    server's, not a client's), or with a client certificate from another
    authority gets no connection at all, nor does plain HTTP;
  * the panel refuses an agent whose certificate is not the panel
    authority's (a public one would not do) or is for another address;
  * the console websocket goes through the same TLS;
  * a new certificate for the node works with no gap, and the panel renews
    its own before it ends without anything changing on the node;
  * a certificate near its end is said in the staff alerts;
  * a browser is never sent to such a node for a file transfer.

Offline: a temp database (dev/tools/_dbtest.py) and a local agent on the
process runtime (no Docker, no servers started).
"""
import asyncio
import datetime as dt
import os
import pathlib
import socket
import ssl
import subprocess
import sys
import tempfile
import time

import _dbtest  # noqa: F401 -- before anything from app

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.update({"ENGINE": "agent", "BLESSFORGE_SECRET": "agent-tls-test-secret"})

import httpx  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.x509.oid import ExtendedKeyUsageOID  # noqa: E402

from agent import config as agent_config  # noqa: E402
from app import engine, nodes, nodetls, staffalerts  # noqa: E402

results = []
TMP = _dbtest.TMP
LOG = open(TMP / "agent.log", "ab")


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_agent(cfg_path: pathlib.Path) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "agent"], cwd=ROOT,
                            env={**os.environ, "BLESSFORGE_AGENT_CONFIG": str(cfg_path)},
                            stdout=LOG, stderr=subprocess.STDOUT)


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()


async def wait_tls(port: int, seconds: float = 40) -> bool:
    """Until something answers TLS on the port (any answer, even a refusal)."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            return True
        except OSError:
            await asyncio.sleep(0.3)
    return False


def context(*, ca: str | None, cert: str | None = None, key: str | None = None,
            hostname: bool = True) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cadata=ca) if ca \
        else ssl.create_default_context()
    ctx.check_hostname = hostname
    if cert:
        fd, path = tempfile.mkstemp(suffix=".pem")
        with os.fdopen(fd, "w") as fh:
            fh.write(cert + key)
        ctx.load_cert_chain(path)
        os.unlink(path)
    return ctx


async def refused(url: str, ctx) -> tuple[bool, str]:
    try:
        async with httpx.AsyncClient(verify=ctx, timeout=10) as c:
            r = await c.get(url + "/v1/system", headers={"Authorization": "Bearer x.y"})
        return False, f"answered {r.status_code}"
    except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError,
            ssl.SSLError) as e:
        return True, type(e).__name__


def usages(pem: str):
    cert = x509.load_pem_x509_certificate(pem.encode())
    return list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)


async def main():
    await _dbtest.fresh()
    port = free_port()
    url = f"https://127.0.0.1:{port}"
    extra = {"listen_host": "127.0.0.1", "listen_port": port,
             "servers_root": str(TMP / "node/servers"), "state_dir": str(TMP / "node/state"),
             "allow_unsafe_process_runtime": True}

    # --- registration ------------------------------------------------------------
    made = await nodes.register(name="Far node", fqdn="127.0.0.1", agent_port=port,
                                scheme="https", runtime="process", extra=extra)
    text = made["config"]
    check("a node registered over https gets its certificate, key and the panel's "
          "authority in its config",
          all(k in text for k in ("tls_cert_pem", "tls_key_pem", "tls_client_ca_pem"))
          and made["node"]["tls"]["mutual"] and 800 <= made["node"]["tls"]["days_left"] <= 825,
          made["node"]["tls"])
    plain = await nodes.register(name="Inside", fqdn="agent", agent_port=8443, scheme="http",
                                 runtime="process", extra={"allow_unsafe_process_runtime": True})
    check("a node over plain HTTP (inside one machine) gets none",
          "tls_" not in plain["config"] and not plain["node"]["tls"]["mutual"])

    cfg_path = TMP / "agent.toml"
    cfg_path.write_text(text, encoding="utf-8")
    cfg = agent_config.load(cfg_path)
    check("the agent's own loader accepts the config", bool(cfg.tls_client_ca_pem))
    cert = x509.load_pem_x509_certificate(cfg.tls_cert_pem.encode())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    check("the agent's certificate is for its address only, and only to serve",
          [str(a) for a in san.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]
          and not san.get_values_for_type(x509.DNSName)
          and usages(cfg.tls_cert_pem) == [ExtendedKeyUsageOID.SERVER_AUTH])
    panel_cert, panel_key = await nodetls._client_pair()
    check("the panel's own certificate is only for calling",
          usages(panel_cert) == [ExtendedKeyUsageOID.CLIENT_AUTH])
    ca = x509.load_pem_x509_certificate(cfg.tls_client_ca_pem.encode())
    bc = ca.extensions.get_extension_for_class(x509.BasicConstraints).value
    check("the authority signs certificates and no other authority",
          bc.ca and bc.path_length == 0)

    bad = cfg_path.read_text().replace("tls_cert_pem", "tls_cert_pem_gone", 1)
    odd = TMP / "odd.toml"
    odd.write_text(bad.replace("tls_key_pem", "tls_key_pem_gone", 1))
    try:
        agent_config.load(odd)
        ok = False
    except ValueError:
        ok = True
    check("the loader refuses settings it does not know", ok)
    lone = "\n".join(line for line in text.splitlines())
    lone = lone.split("tls_cert_pem")[0] + 'tls_client_ca_pem = """\n' \
        + cfg.tls_client_ca_pem.strip() + '\n"""\n'
    odd.write_text(lone)
    try:
        agent_config.load(odd)
        ok = False
    except ValueError as e:
        ok = "own certificate" in str(e)
    check("an authority to check the panel with, but no certificate of its own, is refused",
          ok)

    # --- a real agent, over real TLS --------------------------------------------------
    proc = start_agent(cfg_path)
    try:
        check("the agent comes up on TLS", await wait_tls(port))
        await engine.load_nodes()
        drv = engine.drivers()["far-node"]
        check("the panel holds the node with its mutual-TLS context", drv.tls is not None)
        system = None
        for _ in range(40):
            try:
                system = await drv._call("GET", "/v1/system", timeout=10)
                break
            except Exception:   # noqa: BLE001 -- still starting
                await asyncio.sleep(0.5)
        check("the panel reaches the agent with its certificate",
              isinstance(system, dict) and system.get("node") == "far-node",
              (system or {}).get("tls"))
        check("...and the agent says it checks callers and when its certificate ends",
              (system or {}).get("tls", {}).get("mutual") is True
              and abs((system or {}).get("tls", {}).get("not_after", 0)
                      - cert.not_valid_after_utc.timestamp()) < 2)
        tls_files = sorted(p.name for p in (TMP / "node/state/tls").iterdir())
        modes = {oct((TMP / "node/state/tls" / n).stat().st_mode & 0o777) for n in tls_files}
        check("the agent keeps its key and certificates in a folder only it reads",
              tls_files == ["agent.crt", "agent.key", "panel-ca.crt"] and modes == {"0o600"}
              and oct((TMP / "node/state/tls").stat().st_mode & 0o777) == "0o700",
              (tls_files, modes))

        ca_pem = await nodetls.ca_pem()
        no, why = await refused(url, context(ca=ca_pem))
        check("a caller with no certificate gets no connection", no, why)
        no, why = await refused(url, context(ca=ca_pem, cert=cfg.tls_cert_pem,
                                             key=cfg.tls_key_pem))
        check("a caller showing an agent's certificate gets none (it is not a client's)",
              no, why)
        from cryptography.hazmat.primitives import serialization
        made_ca = nodetls._make_ca()
        okey = serialization.load_pem_private_key(made_ca["key"].encode(), password=None)
        ocert = x509.load_pem_x509_certificate(made_ca["cert"].encode())
        stranger = nodetls._make_client(okey, ocert)
        no, why = await refused(url, context(ca=ca_pem, cert=stranger["cert"],
                                             key=stranger["key"]))
        check("a client certificate from another authority gets none", no, why)
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"http://127.0.0.1:{port}/v1/system")
            no, why = False, f"answered {r.status_code}"
        except httpx.HTTPError as e:
            no, why = True, type(e).__name__
        check("plain HTTP to the agent gets nothing", no, why)
        no, why = await refused(url, context(ca=None, cert=panel_cert, key=panel_key))
        check("checked against the public authorities, the agent is not trusted", no, why)
        panel_ctx = await nodetls.client_context()
        no, why = await refused(f"https://localhost:{port}", panel_ctx)
        check("called by another name, the panel refuses the agent's certificate", no, why)
        check("the panel trusts its own authority for nodes and nothing else",
              len(panel_ctx.get_ca_certs()) == 1 and panel_ctx.check_hostname
              and panel_ctx.verify_mode == ssl.CERT_REQUIRED, len(panel_ctx.get_ca_certs()))
        try:
            async with httpx.AsyncClient(verify=await nodetls.client_context(),
                                         timeout=10) as c:
                r = await c.get(url + "/v1/system", headers={"Authorization": "Bearer x.y"})
            status = r.status_code
        except httpx.HTTPError as e:
            status = type(e).__name__
        check("with the panel's certificate but not the node's token, still refused",
              status == 401, status)

        from app import console_hub
        from websockets.exceptions import InvalidStatus
        engine.remember("no-such-server", "far-node")
        try:
            async with await console_hub._agent_socket("no-such-server"):
                pass
            got = "opened"
        except InvalidStatus as e:
            got = e.response.status_code
        except Exception as e:      # noqa: BLE001
            got = type(e).__name__
        check("the console websocket goes through the same TLS (the agent answers, "
              "about a server it does not have)", isinstance(got, int) and got in (403, 404),
              got)

        # --- renewals -----------------------------------------------------------------
        old_print = made["node"]["tls"]["fingerprint"]
        renewed = await nodes.renew_certificate("far-node")
        check("a new certificate is three lines for agent.toml, with a new fingerprint",
              renewed["lines"].count('"""') == 6
              and renewed["node"]["tls"]["fingerprint"] != old_print)
        await engine.load_nodes()
        drv = engine.drivers()["far-node"]
        try:
            ok = (await drv._call("GET", "/v1/system", timeout=10)).get("node") == "far-node"
        except Exception as e:      # noqa: BLE001
            ok = str(e)
        check("until it is put in place, the old one keeps working", ok is True, ok)
        stop(proc)
        lines = renewed["lines"]
        head = text.split("tls_cert_pem")[0]
        cfg_path.write_text(head + lines, encoding="utf-8")
        proc = start_agent(cfg_path)
        await wait_tls(port)
        ok = False
        for _ in range(40):
            try:
                ok = (await drv._call("GET", "/v1/system", timeout=10))["tls"]["mutual"]
                break
            except Exception:   # noqa: BLE001
                await asyncio.sleep(0.5)
        new_cert = x509.load_pem_x509_certificate(
            agent_config.load(cfg_path).tls_cert_pem.encode())
        check("...and once it is, the panel reaches the agent on the new one",
              ok is True and new_cert.fingerprint(
                  nodetls.hashes.SHA256()).hex() == renewed["node"]["tls"]["fingerprint"])

        before = (await nodetls._client_pair())[0]
        nodetls.CLIENT_RENEW_DAYS = 10_000
        nodetls.forget()
        try:
            ctx = await nodetls.client_context()
        finally:
            nodetls.CLIENT_RENEW_DAYS = 60
        after = (await nodetls._client_pair())[0]
        check("the panel renews its own certificate near its end", before != after)
        try:
            row = [n for n in await nodes.all_rows() if n.id == "far-node"][0]
            async with httpx.AsyncClient(verify=ctx, timeout=10) as c:
                r = await c.get(url + "/v1/system",
                                headers={"Authorization": nodes.token_header(row)})
            status = r.status_code
        except httpx.HTTPError as e:
            status = type(e).__name__
        check("...and the node takes the new one with nothing changed there", status == 200,
              status)

        # --- the rest -------------------------------------------------------------------
        from types import SimpleNamespace
        from app import main as app_main
        asked = SimpleNamespace(state=SimpleNamespace(user={"id": 1, "username": "admin",
                                                            "role": "admin"}))
        sent = await app_main.files_transfer("no-such-server", asked,
                                             {"mode": "download", "path": "server.properties"})
        check("a browser is never sent to such a node for a file transfer",
              sent == {"available": False}, sent)
        try:
            await nodes.renew_certificate("inside")
            ok = False
        except nodes.NodeError as e:
            ok = e.status == 409
        check("a node over plain HTTP is not given a certificate by renewal", ok)
    finally:
        stop(proc)

    # The staff alert: a certificate near its end, said once, and when renewed.
    from app import db
    from app.db.models import Node
    async with db.session() as s:
        (await s.get(Node, "far-node")).last_seen_at = dt.datetime.now(dt.timezone.utc)
    now = time.time()
    near = {"far-node": {"disk_total_mb": 100_000, "disk_free_mb": 90_000,
                         "tls_not_after": now + 10 * 86400}}
    said = await staffalerts.watch(now=now, live=near)
    again = await staffalerts.watch(now=now + 60, live=near)
    near["far-node"]["tls_not_after"] = now + 800 * 86400
    well = await staffalerts.watch(now=now + 120, live=near)
    check("an agent certificate near its end is said once, and again when renewed",
          len(said) == 1 and "10 days" in said[0] and again == []
          and len(well) == 1 and "new agent certificate" in well[0], (said, again, well))

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return all(results)


if __name__ == "__main__":
    ok = asyncio.run(main())
    LOG.close()
    sys.exit(0 if ok else 1)
