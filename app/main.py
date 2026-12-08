"""HTTP API + static frontend for BlessForge."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any

from fastapi import (Body, FastAPI, File, HTTPException, Query, Request,
                     UploadFile, WebSocket, WebSocketDisconnect)
from fastapi.responses import (FileResponse, JSONResponse, RedirectResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DBAPIError

from app import (
    access,
    accounts,
    addresses,
    allowances,
    agent_api,
    ai,
    auth,
    backups,
    billing,
    billingcheck,
    cache,
    catalogue,
    clientscan,
    dashboard,
    config,
    configs,
    db,
    engine,
    curseforge,
    deps,
    diagnostics,
    files,
    fleetgroups,
    installer,
    kinship,
    legal,
    mail,
    policy,
    loaders,
    modrinth,
    mods as modmgr,
    nodes,
    notices,
    optimizer,
    orders,
    players,
    plugins,
    properties,
    overrides,
    paynotices,
    planchange,
    refunds,
    roulette,
    selfserve,
    settings as bizsettings,
    specs,
    staffalerts,
    stripeapi,
    stripelink,
    support,
    surfaces,
    throttle,
    turnstile,
    unlock,
    uploads,
    vault,
    wall,
    watcher,
    whitelist,
)
from app.db import importer
from app.jobs import close_redis as jobs_close
from app.jobs import heartbeat_forever as jobs_heartbeat
from app.jobs import queue_health as jobs_queue_health
from app.jobs import registry

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Bring the database up, then own the update sweep for the process.

    Order matters: migrations first, then the one-time import of an older
    install's JSON state, then the first-run admin (which must not be made
    if the import is about to bring the real accounts across), then the
    in-memory views of racks and mod decisions.
    """
    await db.init()
    # The process that faces the internet (BLESSFORGE_SERVE=public) answers
    # requests and nothing else. Importing an old install, registering this
    # machine's agent, writing its config and running the scheduled sweeps
    # belong to the one that serves the panel -- once, not once per process.
    house = surfaces.PANEL in surfaces.served()
    if house:
        try:
            await importer.run()
        except Exception as e:      # noqa: BLE001 -- logged; the app still starts
            logging.getLogger(__name__).error("the JSON import failed: %s", e)
    if house:
        await auth.bootstrap()
    if house and await auth.setup_pending():
        # No account exists and none is shipped. Whoever can read this log
        # is who may make the first one.
        logging.getLogger("blessforge.setup").warning(
            "\n\n  BlessForge has no accounts yet.\n"
            "  Open the panel address and enter this setup code to make the "
            "owner's account:\n\n      %s\n", await access.setup_code())
    if config.ENGINE == "agent":
        if house:
            try:
                # The one-box install's own agent: registered on the first start.
                await nodes.ensure_local()
            except Exception as e:      # noqa: BLE001 -- logged; the panel still starts
                logging.getLogger(__name__).error("could not register the bundled agent: %s", e)
        await engine.load_nodes()
    await fleetgroups.load()
    await whitelist.load()
    # With Redis the worker owns the scheduled sweep; without it, the panel's
    # process does, as it always has.
    background = [asyncio.create_task(jobs_heartbeat())]
    # Mail goes out from whichever process gets to it first; a mail is
    # claimed before it is sent, so two never send the same one.
    background.append(asyncio.create_task(mail.run_forever()))
    # What the owner set at the config address in place of the environment
    # (the mail server, the sign-up switch, a few keys): read now, and kept
    # fresh, in every process.
    await overrides.refresh()
    background.append(asyncio.create_task(overrides.run_forever()))
    # Payment notices are applied by whichever process gets to one first,
    # like mail: the one that faces the internet stores them, and either
    # being up is enough for a payment to open its server.
    background.append(asyncio.create_task(paynotices.run_forever()))
    # Orders that were not paid in time give their room back, and a refund
    # that is due is made, from whichever process looks first.
    background.append(asyncio.create_task(orders.run_forever()))
    # Subscriptions are kept in step with Stripe, and a late payer's dates
    # are acted on (app/billing.py), the same way.
    background.append(asyncio.create_task(billing.run_forever()))
    if house:
        # Alerts by mail and Discord, and the machines watched for them
        # (app/staffalerts.py): the process that can reach the agents.
        background.append(asyncio.create_task(staffalerts.run_forever()))
        # Support grants whose time is up are said to have ended, in the
        # customer's log (app/support.py). They opened nothing past it anyway.
        background.append(asyncio.create_task(support.run_forever()))
        # Backups kept off the machine, nightly, and the monthly restore drill
        # (app/offsite.py): the process that can reach the agents.
        from app import offsite
        background.append(asyncio.create_task(offsite.run_forever()))
    if not config.REDIS_URL and house:
        background.append(asyncio.create_task(watcher.run_forever()))
        from app import history, schedules
        background.append(asyncio.create_task(schedules.run_forever()))
        background.append(asyncio.create_task(history.run_forever()))
    try:
        yield
    finally:
        for task in background:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await jobs_close()
        await db.dispose()
        curseforge.shutdown_pool()
        from app.engine.agent import close_clients
        from app.console_hub import hub as console_hub
        await console_hub.close()
        await close_clients()


# The interactive API pages (/docs, /redoc) and the schema are a convenience
# on a home box. An install with public addresses does not publish a map of
# its own routes, at any door.
_API_DOCS = {} if not surfaces.split() else {
    "docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title="BlessForge", version="2.2.0", lifespan=_lifespan, **_API_DOCS)
# The node's routes joined one by one, not as an included router: a newer
# FastAPI keeps an included router as a single entry, which would hide its
# routes from the pruning at the end of this file.
app.router.routes.extend(agent_api.router.routes)

STATIC_DIR = Path(__file__).parent / "static"


def _err(e: Exception) -> HTTPException:
    # An answer somebody already chose passes through as it is. Without this
    # a route that raised a deliberate 409 inside its own try block had it
    # caught by the handler below and re-raised as a 500 with "409: ..." for
    # a message.
    if isinstance(e, HTTPException):
        return e
    if isinstance(e, uploads.UploadError):
        return HTTPException(status_code=400, detail=str(e))
    if isinstance(e, engine.EngineError):
        return HTTPException(status_code=e.status or 502, detail=str(e))
    if isinstance(e, curseforge.CurseForgeError):
        return HTTPException(status_code=502, detail=str(e))
    if isinstance(e, modrinth.ModrinthError):
        return HTTPException(status_code=502, detail=str(e))
    if isinstance(e, (ValueError, KeyError)):
        return HTTPException(status_code=400, detail=str(e))
    return HTTPException(status_code=500, detail=str(e))


_LIST_MOST = 5000       # entries in one list of a request


def _text_fields(body: dict, *names: str, lists: tuple[str, ...] = ()) -> None:
    """These fields of a request are text when they are there (`lists`: a
    list of text). Anything else -- a number where a path goes, a list where
    a name goes -- is the request's mistake, and is refused here (400) before
    a route calls a string's method on it and answers 500."""
    for name in names:
        value = body.get(name)
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=400, detail=f"{name} has to be text.")
    for name in lists:
        value = body.get(name)
        # A list, and not a long text read letter by letter as one: each
        # entry is a file or a name that is worked on, and said back.
        if value is not None and not (isinstance(value, list) and len(value) <= _LIST_MOST
                                      and all(isinstance(x, str) for x in value)):
            raise HTTPException(status_code=400, detail=f"{name} has to be a list of text.")


# Activity lists every job the browser has seen, and "Dependency scan for
# 12908773" tells nobody which of a dozen servers is being scanned. Resolving
# the name costs one call to the node, so it is cached briefly rather than
# made on every job start.
_NAME_CACHE: dict[str, tuple[float, str]] = {}
_NAME_TTL = 60.0


async def _instance_name(server_id: str | None) -> str | None:
    if not server_id:
        return None
    cached = _NAME_CACHE.get(server_id)
    if cached and time.time() - cached[0] < _NAME_TTL:
        return cached[1]
    try:
        server = await asyncio.wait_for(engine.get_server(server_id), timeout=5.0)
        name = server.get("server_name") or server_id[:8]
    except Exception:
        # A job that cannot name its instance is still a job worth starting.
        return None
    _NAME_CACHE[server_id] = (time.time(), name)
    return name


async def _job_for(kind: str, title: str, server_id: str):
    """Create a job already labelled with the instance it acts on."""
    name = await _instance_name(server_id)
    return registry.create(
        kind, f"{title} — {name}" if name else title,
        server_id=server_id, server_name=name,
    )


# --- health & config ---------------------------------------------------


@app.get("/healthz")
@app.get("/api/healthz")
async def healthz() -> dict:
    """Instant liveness probe for Docker and CasaOS container healthchecks."""
    return {"status": "ok", "app": "BlessForge"}


# Health is three network round trips and a disk probe, and the front end
# asks for it on every load and then once a minute. Run sequentially and
# awaited before the first paint -- which is how this was written -- that is
# most of a second of blank page on a LAN and several seconds on a slow link,
# for a banner most people never see because everything is fine.
#
# So: the three checks run concurrently, and the result is held briefly.
# The TTL is short enough that fixing a compose file and hitting reload still
# shows the change, and long enough that a burst of callers costs one probe.
_HEALTH_TTL = 8.0
_health_cache: tuple[float, dict] | None = None
_health_lock = asyncio.Lock()


async def _check_engine(state: dict) -> dict:
    if engine.kind() == "agent" and not engine.drivers():
        return {"ok": False, "driver": "agent", "nodes": 0, "servers": 0,
                "error": "no node is registered yet -- register one (POST "
                         "/api/admin/nodes, as an admin) and start its agent"}
    try:
        started = time.perf_counter()
        servers = await asyncio.wait_for(engine.list_servers(), timeout=5.0)
        # Worth showing: the round trip is the difference between "the node
        # is on this box" and "the node is across a link", which changes
        # what every other number here means.
        return {"ok": True, "driver": engine.kind(),
                "nodes": len(engine.drivers()), "servers": len(servers),
                "latency_ms": round((time.perf_counter() - started) * 1000)}
    except Exception as e:      # noqa: BLE001 -- reported, not raised
        return {"ok": False, "driver": state.get("engine"), "error": str(e)}


async def _check_curseforge(state: dict) -> dict:
    if not state["curseforge"]:
        return {"ok": False, "error": "CURSEFORGE_API_KEY not set"}
    try:
        await asyncio.wait_for(curseforge.search(query="", page_size=1), timeout=5.0)
        return {"ok": True}
    except Exception as e:      # noqa: BLE001 -- reported, not raised
        error = str(e)
        # A mangled key looks exactly like a wrong key, so say which it is.
        warning = state.get("curseforge_key_warning")
        if warning and "403" in error:
            error = warning
        return {"ok": False, "error": error}


async def _check_modrinth(state: dict) -> dict:
    if not state["modrinth"]:
        return {"ok": False, "error": "disabled"}
    try:
        await asyncio.wait_for(modrinth.search(query="", page_size=1), timeout=5.0)
        return {"ok": True}
    except Exception as e:      # noqa: BLE001 -- reported, not raised
        return {"ok": False, "error": str(e)}


@app.get("/api/health")
async def health(fresh: bool = False) -> dict:
    global _health_cache
    now = time.time()
    if not fresh and _health_cache and now - _health_cache[0] < _HEALTH_TTL:
        return _health_cache[1]

    async with _health_lock:
        # Someone may have filled it while this call waited for the lock.
        if not fresh and _health_cache and time.time() - _health_cache[0] < _HEALTH_TTL:
            return _health_cache[1]

        state = config.configured()
        # ...and a CurseForge key set at the config address counts as one.
        state["curseforge"] = bool(curseforge.api_key())
        engine_check, cf_check, mr_check, db_check, queue_check = await asyncio.gather(
            _check_engine(state), _check_curseforge(state), _check_modrinth(state),
            db.ping(), jobs_queue_health(),
        )
        checks: dict[str, Any] = {
            "engine": engine_check,
            "database": db_check,
            "queue": queue_check,
            "curseforge": cf_check,
            "modrinth": mr_check,
            # A /data the app cannot write is invisible until the first install
            # dies half-way through: the cache silently fails, imports have
            # nowhere to land, and nothing ever says why. It happens whenever
            # the mount is pointed at a root-owned folder -- most often the
            # wrong folder picked in the CasaOS install dialog.
            "storage": _storage_check(),
        }
        result = {
            "ready": bool(checks["engine"] and checks["engine"].get("ok")),
            "config": state,
            "checks": checks,
            "cached_for": _HEALTH_TTL,
        }
        _health_cache = (time.time(), result)
        return result


def _storage_check() -> dict:
    """Can this app write the two places it has to write?

    Both, not just the cache. They fail independently: the entrypoint chowns
    each directory by name, so one left off the list leaves exactly that one
    unwritable -- and every write into them is wrapped in a try/except, which
    means the symptom is not an error anybody sees, it is a feature that
    quietly never persists. `state` holds the client-only decision list, the
    chosen AI endpoint and the update-sweep record.
    """
    targets = (
        ("cache", config.CACHE_DIR,
         "downloads will not be cached, so every install re-fetches "
         "everything"),
        ("state", config.STATE_DIR,
         "your client-only decisions, the chosen AI endpoint and the "
         "update-sweep record will not survive a restart"),
    )
    for label, directory, consequence in targets:
        probe = directory / ".write-probe"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            probe.write_text("ok")
            probe.unlink()
        except Exception as e:      # noqa: BLE001 -- reported, not raised
            # A mount pointed at some other panel's data directory is the one
            # mistake worth naming out loud, because BlessForge would
            # otherwise look merely broken.
            looks_foreign = any(
                (config.DATA_DIR / name).exists()
                for name in ("servers", "data/servers")
            )
            if looks_foreign:
                hint = (
                    f"{config.DATA_DIR} looks like another server panel's data "
                    "directory. BlessForge needs a folder of its own -- point "
                    "the mount at /DATA/AppData/blessforge/data."
                )
            else:
                hint = (
                    f"{directory} is not writable by the app (uid 1000), so "
                    f"{consequence}. Recreate the container so the entrypoint "
                    "can take ownership of it."
                )
            return {"ok": False,
                    "error": f"{hint} ({e.__class__.__name__})",
                    "path": str(directory), "which": label}

    free = None
    try:
        free = round(shutil.disk_usage(str(config.DATA_DIR)).free / 1024 ** 3, 1)
    except OSError:
        pass
    return {"ok": True, "path": str(config.DATA_DIR), "free_gb": free}


# --- browsing ----------------------------------------------------------


@app.get("/api/browse/modpacks")
async def browse_modpacks(
    q: str = "",
    game_version: str | None = None,
    loader: str | None = None,
    category_id: int | None = None,
    sort: int = 2,
    index: int = 0,
    page_size: int = 30,
) -> dict:
    try:
        return await curseforge.search(
            query=q, class_id=curseforge.CLASS_MODPACKS, game_version=game_version,
            mod_loader=loader, category_id=category_id, sort_field=sort,
            index=index, page_size=page_size,
        )
    except Exception as e:
        raise _err(e)


@app.get("/api/browse/mods")
async def browse_mods(
    q: str = "",
    source: str = "curseforge",
    game_version: str | None = None,
    loader: str | None = None,
    category_id: int | None = None,
    sort: int = 2,
    index: int = 0,
    page_size: int = 30,
) -> dict:
    try:
        if source == "modrinth":
            return await modrinth.search(
                query=q, project_type="mod", game_version=game_version,
                loader=loader, index=index, page_size=page_size,
            )
        return await curseforge.search(
            query=q, class_id=curseforge.CLASS_MODS, game_version=game_version,
            mod_loader=loader, category_id=category_id, sort_field=sort,
            index=index, page_size=page_size,
        )
    except Exception as e:
        raise _err(e)


@app.get("/api/browse/modpacks/modrinth")
async def browse_modrinth_packs(
    q: str = "", game_version: str | None = None, loader: str | None = None,
    index: int = 0, page_size: int = 30,
) -> dict:
    try:
        return await modrinth.search(
            query=q, project_type="modpack", game_version=game_version,
            loader=loader, index=index, page_size=page_size,
        )
    except Exception as e:
        raise _err(e)


@app.get("/api/modpacks/{mod_id}/files")
async def modpack_files(
    mod_id: int, game_version: str | None = None, index: int = 0, page_size: int = 50
) -> dict:
    try:
        files = await curseforge.list_files(
            mod_id, game_version=game_version, index=index, page_size=page_size
        )
        return {"items": files}
    except Exception as e:
        raise _err(e)


@app.get("/api/modpacks/{mod_id}")
async def modpack_detail(mod_id: int) -> dict:
    try:
        return await curseforge.get_mod(mod_id)
    except Exception as e:
        raise _err(e)


@app.get("/api/modpacks/{mod_id}/files/{file_id}/plan")
async def modpack_plan(mod_id: int, file_id: int) -> dict:
    try:
        return await installer.resolve_pack_plan(mod_id, file_id)
    except Exception as e:
        raise _err(e)


@app.get("/api/mods/{source}/{project_id}/versions")
async def mod_versions(
    source: str, project_id: str,
    game_version: str | None = None, loader: str | None = None,
) -> dict:
    try:
        items = await modmgr.list_mod_versions(
            source, project_id, game_version=game_version, loader=loader
        )
        return {"items": items}
    except Exception as e:
        raise _err(e)


@app.get("/api/meta/categories")
async def categories(kind: str = "modpacks") -> dict:
    try:
        class_id = (curseforge.CLASS_MODPACKS if kind == "modpacks"
                    else curseforge.CLASS_MODS)
        return {"items": await curseforge.get_categories(class_id)}
    except Exception as e:
        raise _err(e)


@app.get("/api/meta/minecraft-versions")
async def minecraft_versions() -> dict:
    try:
        return {"items": await curseforge.get_minecraft_versions()}
    except Exception as e:
        raise _err(e)


# --- instances ---------------------------------------------------------


# The fleet's per-server calls are held to this; a manifest that cannot be
# read in time is the last one read (it changes only when something is
# installed).
_FLEET_TIMEOUT = 3.0
_FLEET_MANIFESTS: dict[str, dict] = {}


@app.get("/api/instances")
async def instances(request: Request) -> dict:
    try:
        servers = await engine.list_servers()
    except Exception as e:
        raise _err(e)

    # Filter to what this account may actually reach. The per-server routes
    # already answer 404 for anything out of scope, so the data was never
    # exposed -- but the LIST was, and "there is a server here you cannot
    # touch" is itself something a scoped user has no business knowing. It
    # also stops the rail offering rows that lead to a dead screen.
    user = getattr(request.state, "user", None)
    if user:
        servers = [s for s in servers
                   if auth.in_scope(user, s.get("server_id"), _rack_of)]

    async def enrich(s: dict) -> dict:
        sid = s.get("server_id")
        info = {
            "server_id": sid,
            "name": s.get("server_name"),
            "port": s.get("server_port"),
            # The address players join by, where somebody stated one for this
            # server (app/addresses.py); the panel-wide one is sent once, with
            # the list, and the browser falls back to its own host name.
            "join_address": addresses.of(s),
            "path": s.get("path"),
            "type": s.get("type"),
            "executable": s.get("executable"),
            "auto_start": s.get("auto_start"),
            "created": s.get("created"),
        }
        # The manifest and the stats are two independent round trips to the
        # node, and this runs once per server on a poll. Sequentially that is
        # two RTTs per server per refresh; concurrently it is one. The stats
        # come from one shared GET /v1/stats per node (app/engine/agent.py).
        # Each is held to a few seconds: a node that does not answer shows
        # its last known state, marked, instead of holding the whole page.
        manifest_r, stats_r = await asyncio.gather(
            asyncio.wait_for(engine.read_manifest(sid), _FLEET_TIMEOUT),
            asyncio.wait_for(engine.get_stats(sid), _FLEET_TIMEOUT),
            return_exceptions=True,
        )
        if isinstance(manifest_r, BaseException) and sid in _FLEET_MANIFESTS:
            manifest_r = _FLEET_MANIFESTS[sid]
        elif not isinstance(manifest_r, BaseException):
            _FLEET_MANIFESTS[sid] = manifest_r
        try:
            if isinstance(manifest_r, BaseException):
                raise manifest_r
            manifest = manifest_r
            info["pack"] = manifest.get("pack")
            info["minecraft"] = manifest.get("minecraft")
            info["loader"] = manifest.get("loader")
            info["managed"] = bool(manifest.get("pack"))
            # `complete` is written only when an install reaches the end, so
            # its absence on a manifest BlessForge wrote means the install
            # stopped half-way and left the instance behind. Defaults to True
            # so instances created before this existed are not all accused.
            info["incomplete"] = bool(manifest) and not manifest.get("complete", True)
            info["problems"] = len(manifest.get("problems") or [])
            # Off the manifest, not off a directory listing: the fleet is
            # re-read every twenty seconds and a list_dir per server per poll
            # is a node request per server for a number that only changes
            # when someone installs something.
            info["mod_count"] = len(manifest.get("mods") or []) or None
        except Exception:
            info["managed"] = False
        # Infer loader/version from the executable path when unmanaged.
        if not info.get("loader"):
            exe = (s.get("executable") or "").lower()
            for fam, token in (("neoforge", "neoforge"), ("forge", "forge"),
                               ("fabric", "fabric")):
                if token in exe:
                    info["loader"] = fam
                    break
        try:
            if isinstance(stats_r, BaseException):
                raise stats_r
            stats = stats_r
            info["running"] = bool(stats.get("running"))
            info["players"] = stats.get("online")
            info["max_players"] = stats.get("max")
            info["cpu"] = stats.get("cpu")
            info["cpu_cores"] = stats.get("cpu_cores")
            info["cpu_allowance"] = stats.get("cpu_allowance")
            # The gauges want a share. Where the JVM has said how full its
            # heap is, that is the share (app/heap.py: the resident set is
            # pinned at the top by AlwaysPreTouch and says nothing); otherwise
            # the resident set against the server's own memory limit.
            from app import heap as heaps
            memory = heaps.reading(s, stats)
            info["memory"] = memory
            info["mem"] = (memory["heap_percent"] if memory["heap_percent"] is not None
                           else stats.get("mem_percent"))
            info["mem_kind"] = "heap" if memory["heap_percent"] is not None else "process"
            # The figure beside the gauge is the same thing the gauge shows.
            info["mem_bytes"] = (memory["heap_used"] if info["mem_kind"] == "heap"
                                 else stats.get("mem"))
            info["mem_limit"] = stats.get("mem_limit")
            info["world_size"] = stats.get("world_size")
            # The node tracks this itself; no need to go looking for crash
            # reports on every card of a fleet list to find out.
            info["crashed"] = bool(stats.get("crashed"))
            info["reachable"] = True
            info["node_down"] = bool(stats.get("node_down"))
        except Exception:
            # A server whose folder has gone, or whose node is not
            # answering, is a state worth naming rather than an error to
            # swallow.
            info["running"] = None
            info["reachable"] = False
        info["state"] = _instance_state(info)
        return info

    return {"items": await asyncio.gather(*(enrich(s) for s in servers)),
            "join_host": await addresses.panel_default()}


def _instance_state(info: dict) -> str:
    """One word for what is going on with a server.

    Computed here rather than in the browser so that every surface -- the
    fleet list, the palette, an activity chip -- agrees about what a server
    is doing, and so the rules live next to the facts they are drawn from.

    `orphan` is the one that matters: a record whose files are gone, or
    whose node will not answer, fails every request about it. It looks like
    a broken app unless it is named.
    """
    if not info.get("reachable"):
        return "orphan"
    if info.get("running"):
        return "running"
    if info.get("incomplete"):
        return "incomplete"
    if info.get("crashed"):
        return "crashed"
    return "stopped"


@app.get("/api/instances/{server_id}")
async def instance_detail(server_id: str) -> dict:
    try:
        server = await engine.get_server(server_id)
        manifest = await engine.read_manifest(server_id)
        try:
            stats = await engine.get_stats(server_id)
        except Exception:
            stats = {}
        info = {
            "reachable": True,          # the node answered, or we would not be here
            "running": bool(stats.get("running")),
            "crashed": bool(stats.get("crashed")),
            "incomplete": bool(manifest) and not manifest.get("complete", True),
        }
        from app import heap as heaps
        stats = {**stats, "memory": heaps.reading(server, stats)}
        return {
            "server": server,
            "manifest": manifest,
            "stats": stats,
            "join_address": addresses.of(server),
            "join_host": await addresses.panel_default(),
            # Same field, same rule as the fleet list: one word for what is
            # going on, decided in one place.
            "state": _instance_state(info),
            "java": _java_facts(server, manifest),
            "uptime_s": engine.uptime_seconds(stats),
        }
    except Exception as e:
        raise _err(e)


def _java_facts(server: dict, manifest: dict) -> dict:
    """Which Java runs this server, and whether it is the right one.

    Computed here rather than in the browser for the same reason `state` is:
    one rule, in one place. The record's runtime is the answer; a record
    without one (an imported server) falls back to its launch command.
    """
    facts = engine.java_of(server)
    mc = manifest.get("minecraft")
    if not mc:
        m = re.search(r"(\d+\.\d+(?:\.\d+)?)", server.get("executable") or "")
        mc = m.group(1) if m else ""
    facts["minecraft"] = mc or None
    facts["required"] = engine.required_java_major(mc) if mc else None
    # None, not False, when the command names no version: "we cannot tell"
    # and "it is wrong" are different answers and must not share a colour.
    facts["ok"] = (
        facts["major"] == facts["required"]
        if facts["major"] and facts["required"] else None
    )
    return facts


@app.get("/api/instances/{server_id}/history")
async def instance_history(server_id: str, hours: int = 24) -> dict:
    """Players, CPU and memory over the last `hours` (up to 30 days), with
    uptime and peaks for the window."""
    from app import history
    return await history.for_server(server_id, hours)


@app.get("/api/fleet/events")
async def fleet_events(request: Request) -> Response:
    """Server-sent events: a server starting, stopping, crashing, moving
    port, and the live numbers, as the nodes report them (app/fleetbus.py).
    Only servers this account may see."""
    from app import fleetbus
    user = getattr(request.state, "user", None)

    def allowed(server_id: str) -> bool:
        return auth.in_scope(user, server_id, _rack_of) if user else False

    async def body():
        async for chunk in fleetbus.stream(allowed):
            if await request.is_disconnected():
                break
            yield chunk

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/api/status")
async def public_status() -> dict:
    """The public status page's data. 404 while the page is switched off."""
    from app import statuspage
    view = await statuspage.public_view()
    if view is None:
        raise HTTPException(404, "Not found.")
    return view


# --- the home page (app/storefront.py): public, nobody signs in -----------------


@app.get("/api/home")
async def home_page_data() -> Response:
    """What is for sale and whether it can be ordered now, the legal
    documents, who sells, and what the owner has announced."""
    from app import storefront
    return JSONResponse(await storefront.page(), headers={"Cache-Control": "no-cache"})


@app.get("/api/home/report")
async def home_report_form() -> Response:
    """What the report form needs: what can be reported, and the "are you a
    person" check's key when it is set up."""
    from app import abuse
    return JSONResponse({**abuse.form(), "turnstile": turnstile.site_key()},
                        headers={"Cache-Control": "no-cache"})


@app.post("/api/home/report")
async def home_report(request: Request, body: dict = Body(...)) -> Response:
    """Anybody reports a sold server (app/abuse.py)."""
    from app import abuse
    _bounded(body, "category", "target", "body", "name", "email", "good_faith")
    challenge = await _person(request, body)
    if challenge is not None:
        return challenge
    try:
        return JSONResponse(await abuse.report(body, ip=_client_ip(request)))
    except abuse.AbuseError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)


@app.get("/api/home/legal/{document}")
async def home_legal(document: str) -> Response:
    """The current version of a legal document, to read."""
    from app import storefront
    shown = await storefront.document(document)
    if shown is None:
        raise HTTPException(404, "Not found.")
    return JSONResponse(shown, headers={"Cache-Control": "no-cache"})


@app.get("/api/admin/status-page")
async def status_page_settings() -> dict:
    from app import statuspage
    out = await statuspage.settings()
    # The house's servers only, whatever was once stored (app/wall.py).
    sold = await wall.sold_ids() if out.get("servers") else set()
    return {**out, "servers": [i for i in out.get("servers") or [] if i not in sold]}


@app.post("/api/admin/status-page")
async def status_page_save(request: Request, body: dict = Body(...)) -> dict:
    from app import statuspage
    try:
        saved = await statuspage.save(body)
    except statuspage.StatusPageError as e:
        raise HTTPException(400, str(e))
    await auth.audit(actor=request.state.user["username"], action="admin.status_page",
                     detail=("on" if saved["enabled"] else "off")
                            + f", {len(saved['servers'])} server(s)",
                     ip=_client_ip(request))
    return saved


@app.get("/api/fleet/history")
async def fleet_history(request: Request, hours: int = 24) -> dict:
    """Players and running servers across every server this account may see."""
    from sqlalchemy import select
    from app import history
    from app.db.models import Server
    async with db.session() as s:
        # The house's servers: a sold one is not in the panel's sums
        # (app/wall.py).
        ids = list((await s.execute(select(Server.uuid).where(
            Server.kind != wall.SOLD))).scalars().all())
    user = getattr(request.state, "user", None)
    ids = [sid for sid in ids if user and auth.in_scope(user, sid, _rack_of)]
    return await history.fleet(ids, hours)


@app.get("/api/instances/{server_id}/stats")
async def instance_stats(server_id: str) -> dict:
    """Just the live numbers, for surfaces that tick while you watch them.

    The Situation screen refreshes this every few seconds; going through
    /api/instances/{id} for it would re-read the manifest off the node's disk
    each time to redraw a CPU bar.
    """
    try:
        stats = await engine.get_stats(server_id)
        # With how full the heap really is, beside what the process holds
        # (app/heap.py). The record is a database read, not a trip to the node.
        from app import heap as heaps
        try:
            memory = heaps.reading(await engine.get_server(server_id), stats)
        except Exception:       # noqa: BLE001 -- the numbers still go out
            memory = None
        return {**stats, "memory": memory, "uptime_s": engine.uptime_seconds(stats)}
    except Exception as e:
        raise _err(e)


async def _overcommit(server_id: str) -> dict | None:
    """Whether starting this server takes its node's committed memory past
    its RAM -- a warning to confirm, never a refusal (a node can refuse
    behind refuse_overcommit in its agent.toml)."""
    node = await engine.node_system(server_id)
    if not node or not node.get("ram_bytes"):
        return None
    server = await engine.get_server(server_id)
    mine = int(server.get("memory_mb") or 0)
    total = int(node["ram_bytes"] // 1048576)
    committed = int((node.get("committed_bytes") or 0) // 1048576)
    if committed + mine <= total:
        return None
    return {"committed_mb": committed, "server_mb": mine, "total_mb": total}


async def _pool_start(server_id: str) -> tuple[bool, dict | None]:
    """(whether the server's machine has a RAM split, and what starting it
    would break -- None if nothing). Asks the machine which servers are up."""
    from app import pools
    node_id = await engine.node_of(server_id)
    if not await pools.configured(node_id):
        return False, None
    live = await engine.node_live(node_id)
    if live is None or server_id in live["running"]:
        # A machine that is not answering refuses the start itself; a server
        # already up takes nothing new by restarting.
        return True, None
    return True, await pools.start_check(node_id, server_id, live["running"],
                                         kernel=live["kernel"])


def _pool_answer(over: dict, detail: str | None = None) -> JSONResponse:
    from app import pools
    body: dict = {"detail": detail or pools.start_message(over), "pool": over}
    if over.get("may_confirm"):
        # The shape the page already knows how to ask "start anyway?" about.
        body["overcommit"] = {"committed_mb": over["running_mb"],
                              "server_mb": over["server_mb"], "total_mb": over["pool_mb"]}
    return JSONResponse(body, status_code=409)


@app.get("/api/nodes/ports")
async def nodes_ports() -> dict:
    """Host ports other apps hold on the machine a new server would go to,
    as runs ("25500-25600, another-app"), for the new-server form."""
    return {"taken_by_apps": await properties.taken_by_apps()}


@app.get("/api/nodes/memory")
async def nodes_memory() -> dict:
    """Committed memory per node -- the running servers' limits -- against
    its RAM, for the fleet view. On a machine with a RAM split: the house's
    own running servers against the house pool, and nothing about what is
    sold (app/pools.py)."""
    from app import pools
    return {"nodes": await pools.meters(await engine.nodes_memory())}


@app.post("/api/instances/{server_id}/action/{action}")
async def instance_action(server_id: str, action: str, request: Request,
                          confirm: bool = False) -> dict:
    allowed = {"start_server", "stop_server", "restart_server", "kill_server",
               "switch_server"}
    # At the support address a server is reached only under its customer's
    # grant (app/support.py), and the same holds as at the console.
    at_console = _door(request) in (surfaces.CONSOLE, surfaces.SUPPORT)
    if at_console:
        # "Switch" stops whichever server holds this one's port so that this
        # one can start: the house's way of sharing an address among its own
        # servers, and never a thing one customer does to another server
        # (nor support, let into one server, to whichever holds the port).
        # Nor is "start anyway" a customer's to say.
        allowed.discard("switch_server")
        confirm = False
    if action not in allowed:
        raise HTTPException(400, f"action must be one of {sorted(allowed)}")

    # A start for a server that is already running is either a no-op or an
    # error, depending on who answers -- and a `running` flag can lag a stop
    # by a poll. A restart is right in both cases: it stops whatever is
    # there, if anything, and starts it -- so that is what a start becomes.
    upgraded = False
    if action == "start_server":
        try:
            if (await engine.get_stats(server_id)).get("running"):
                action, upgraded = "restart_server", True
        except Exception:
            pass          # if stats are unreadable, let the start try anyway

    starting = action in ("start_server", "restart_server", "switch_server")
    if starting and await allowances.suspended(server_id):
        # Not being paid for (app/billing.py). engine.power refuses too;
        # asked here first, nothing is prepared for a start that will not be.
        return _suspended(why=await allowances.held_why(server_id))
    pooled, past_pool = False, None
    if starting:
        # Its machine's RAM split, if it has one (app/pools.py): a start that
        # takes the server's pool past its size is refused, or -- for the
        # house's own, where the kernel holds the pools apart -- asked about.
        # If the question cannot be asked the start goes on unconfirmed: the
        # machine checks its pools at every start whatever the panel thinks.
        try:
            pooled, past_pool = await _pool_start(server_id)
        except Exception:
            pooled, past_pool = False, None
        if past_pool and not (confirm and past_pool["may_confirm"]):
            return _pool_answer(past_pool)

    if action == "start_server" and not confirm and not pooled:
        # No split: the old question, against the machine's whole RAM.
        try:
            over = await _overcommit(server_id)
        except Exception:
            over = None
        if over:
            gb = lambda mb: f"{mb / 1024:.1f}"  # noqa: E731
            return JSONResponse({
                "detail": f"Starting this server commits {gb(over['committed_mb'] + over['server_mb'])} "
                          f"GB of this machine's {gb(over['total_mb'])} GB: the servers "
                          "running now already hold "
                          f"{gb(over['committed_mb'])} GB. It can start anyway; if they "
                          "all use what they are allowed, the kernel kills one.",
                "overcommit": over}, status_code=409)

    prepared: dict = {}
    if action in ("start_server", "restart_server", "switch_server"):
        # Re-assert the runtime the Minecraft version needs, so a server
        # whose record lost it (an import, a hand edit) still starts on the
        # right Java, and make sure the EULA is accepted in a form every
        # server reads.
        prepared = await _prepare_for_start(server_id)
    try:
        # "Start anyway" reaches the machine only as the answer to the
        # question above -- never because a request happened to carry it.
        await engine.power(server_id, action, confirm=bool(
            confirm and past_pool and past_pool["may_confirm"]))
        from app import fleetbus
        fleetbus.publish({"type": "power", "server": server_id, "action": action},
                         sold=await wall.is_sold(server_id))
        if at_console:
            # What was prepared names the machine's Java and its folders.
            return {"ok": True, "action": action}
        return {"ok": True, "action": action, "prepared": prepared,
                "upgraded": upgraded,
                "why": ("This server was already marked as running, so it "
                        "was restarted rather than started -- a plain start "
                        "would have been ignored.") if upgraded else None}
    except engine.EngineError as e:
        if isinstance(e.body, dict) and (e.body.get("error") == "suspended"
                                         or e.body.get("suspended") is True):
            return _suspended(why=await allowances.held_why(server_id))
        # The machine's own word on its pools: the same answer the check
        # above gives, for a start that got past it (a race, an older panel).
        if isinstance(e.body, dict) and isinstance(e.body.get("pool"), dict) \
                and "may_confirm" in e.body["pool"]:
            return _pool_answer(e.body["pool"], str(e))
        # The machine will not start a sold server until it has proven the
        # closed network from inside (agent/soldnet.py). The reason is the
        # owner's to read -- on the record here -- and never the customer's:
        # at the console this answer is reduced to "on our side".
        if isinstance(e.body, dict) and isinstance(e.body.get("closed_network"), dict):
            why = str(e.body["closed_network"].get("why") or "")[:300]
            await auth.audit(actor=request.state.user["username"], action="server.start",
                             server_id=server_id, ip=_client_ip(request), ok=False,
                             detail=f"refused by its machine: sold servers cannot start "
                                    f"there yet: {why}")
            return JSONResponse({"detail": str(e),
                                 "closed_network": {"closed": False, "why": why}},
                                status_code=409)
        # Another server holds the port: say which, so the page can offer
        # "Switch to this server" rather than only an error.
        if isinstance(e.body, dict) and (e.body.get("conflict") or e.body.get("next_free")):
            return JSONResponse({"detail": str(e), **{k: e.body[k] for k in
                                 ("conflict", "taken", "next_free") if k in e.body}},
                                status_code=409)
        raise _err(e)
    except Exception as e:
        raise _err(e)


def _suspended(room: bool = False, why: str | None = None) -> JSONResponse:
    """The answer to starting, or building in, what is not being paid for.
    `error` is what the console's pages read to offer "Pay now" (or, for a
    server kept after its subscription ended, "Order again")."""
    return JSONResponse({"detail": why or (allowances.SUSPENDED_ROOM if room
                                           else allowances.SUSPENDED),
                         "error": "suspended"}, status_code=409)


async def _prepare_for_start(server_id: str) -> dict:
    out: dict = {}
    try:
        manifest = await engine.read_manifest(server_id)
        server = await engine.get_server(server_id)
        mc = manifest.get("minecraft")
        if not mc:
            m = re.search(r"(\d+\.\d+(?:\.\d+)?)", server.get("executable") or "")
            mc = m.group(1) if m else ""
        if mc:
            result = await engine.set_runtime(server_id, mc)
            if result.get("changed"):
                out["java"] = result.get("java_path")
    except Exception as e:
        out["java_error"] = str(e)

    # Simple Voice Chat on its own UDP port, checked at every start: a jar
    # dropped in by hand, or two configs edited to the same port, are sorted
    # out here rather than discovered as a voice chat nobody can reach.
    try:
        from app import voicechat
        # Not for a sold server: it opens the one port it was given, so
        # there is no second port to find for its voice chat (agent/servers.py).
        voice = None if await wall.is_sold(server_id) \
            else await voicechat.ensure(server_id)
        if voice and voice.get("moved_from"):
            out["voice"] = f"voice chat moved to UDP {voice['port']}"
    except Exception:       # noqa: BLE001 -- never a reason not to start
        pass

    try:
        eula = await engine.read_file(server_id, "eula.txt")
        if eula.split("\n", 1)[0].lower() not in (
            "eula=true", "eula = true", "eula= true", "eula =true"
        ) and re.search(r"eula\s*=\s*true", eula, re.I):
            await engine.write_file(server_id, "eula.txt", engine.EULA_ACCEPTED)
            out["eula"] = "normalised"
    except Exception:
        pass
    return out


@app.delete("/api/instances/{server_id}")
async def instance_delete(server_id: str, files: bool = True) -> dict:
    try:
        await engine.delete_server(server_id, delete_files=files)
        # Nothing is left pointing at a server that is gone: not a rack,
        # not an account's own list of what it may touch.
        from app import ownership
        await ownership.release(server_id)
        await fleetgroups.forget(server_id)
        return {"ok": True}
    except Exception as e:
        raise _err(e)


# --- mods --------------------------------------------------------------


@app.get("/api/instances/{server_id}/mods")
async def instance_mods(server_id: str, directory: str = "mods") -> dict:
    try:
        return await modmgr.list_mods(server_id, directory)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/mods/toggle")
async def toggle_mod(server_id: str, body: dict = Body(...)) -> dict:
    try:
        return await modmgr.set_enabled(
            server_id, body["file"], bool(body.get("enabled", True)),
            body.get("directory", "mods"),
        )
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/mods/bulk-toggle")
async def bulk_toggle(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    _text_fields(body, "directory", lists=("files",))
    files = body.get("files") or []
    enabled = bool(body.get("enabled", False))
    # Disabling a dozen jars at once is the change people most want back, and
    # a snapshot is a list of names -- so take one before, not after. A single
    # toggle is its own undo (toggle it again) and is not worth a snapshot.
    snap = None
    if len(files) > 1 and _keeps_undo(request):
        snap = await backups.snapshot(
            server_id,
            f"before {'enabling' if enabled else 'disabling'} {len(files)} mods")
    results, errors = [], []
    for f in files:
        try:
            results.append(await modmgr.set_enabled(
                server_id, f, enabled, body.get("directory", "mods")))
        except Exception as e:
            errors.append({"file": f, "error": str(e)})
    return {"changed": results, "errors": errors,
            "snapshot": (snap or {}).get("id")}


@app.post("/api/instances/{server_id}/mods/delete")
async def delete_mods(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "directory", lists=("files",))
    try:
        return await modmgr.delete_mods(
            server_id, body.get("files") or [], body.get("directory", "mods")
        )
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/mods/blocked")
async def bring_blocked(server_id: str, request: Request,
                        file: UploadFile = File(...)) -> dict:
    """A jar for a mod whose author blocks third-party downloads, matched to
    the file the pack waits for by its content, not its name."""
    try:
        data = await file.read(modmgr.MAX_BLOCKED_JAR + 1)
        result = await modmgr.accept_blocked(server_id, file.filename or "upload.jar", data)
    except modmgr.NotBlockedFile as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise _err(e)
    finally:
        await file.close()
    await auth.audit(actor=request.state.user["username"], action="mods.bring_blocked",
                     server_id=server_id, detail=result["matched"], ip=_client_ip(request))
    if result.pop("resume_boot", False):
        # Everything the pack waited for is here: the install's first boot
        # (and its repairs) runs now, as it would have at the end.
        name = await _instance_name(server_id) or server_id
        job = registry.create("boot_repair", f"First boot of {name}", server_id=server_id)
        await registry.submit(job, "boot_repair", server_id=server_id)
        result["job_id"] = job.id
    return result


@app.post("/api/instances/{server_id}/mods/add")
async def add_mod(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    """Install a mod. By default its required dependencies come too.

    At the console always as a job: a jar is downloaded whole before it is
    written to the machine, and that belongs on the worker, not in the
    public process."""
    _text_fields(body, "source", "directory", "replace_file", "name")
    if "project_id" not in body:
        raise HTTPException(400, "project_id is missing.")
    if _door(request) == surfaces.CONSOLE and not body.get("with_dependencies", True):
        job = registry.create("add_mod", f"Install {body.get('name') or 'mod'}",
                              server_id=server_id)
        await registry.submit(job, "add_mod", server_id=server_id, **dict(
            source=body.get("source", "curseforge"), project_id=body["project_id"],
            file_id=body.get("file_id"), directory=body.get("directory", "mods"),
            replace_file=body.get("replace_file"), include_dependencies=False,
            skip_projects=[]))
        return {"job_id": job.id}
    if body.get("with_dependencies", True):
        job = registry.create("add_mod", f"Install {body.get('name') or 'mod'}",
                              server_id=server_id)
        await registry.submit(
            job, "add_mod", server_id=server_id,
            **dict(
                source=body.get("source", "curseforge"),
                project_id=body["project_id"],
                # None: the newest build that fits this server (app/mods.py).
                file_id=body.get("file_id"),
                directory=body.get("directory", "mods"),
                replace_file=body.get("replace_file"),
                include_dependencies=True,
                skip_projects=body.get("skip_dependencies") or [],
            ),
        )
        return {"job_id": job.id}
    try:
        file_id = body.get("file_id")
        if file_id is None:
            plan = await deps.resolve_for_instance(
                server_id, source=body.get("source", "curseforge"),
                project_id=body["project_id"])
            if not plan.get("root"):
                raise HTTPException(409, "this mod publishes no build for this server")
            file_id = plan["root"]["file_id"]
        return await modmgr.add_mod(
            server_id,
            source=body.get("source", "curseforge"),
            project_id=body["project_id"],
            file_id=file_id,
            directory=body.get("directory", "mods"),
            replace_file=body.get("replace_file"),
        )
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/mods/resolve")
async def resolve_dependencies(server_id: str, body: dict = Body(...)) -> dict:
    """Preview what installing a mod would pull in, before committing."""
    try:
        return await deps.resolve_for_instance(
            server_id,
            source=body.get("source", "curseforge"),
            project_id=body["project_id"],
            file_id=body.get("file_id"),
        )
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/mods/icons")
async def refresh_icons(server_id: str) -> dict:
    try:
        return await modmgr.enrich_icons(server_id)
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/mods/updates")
async def mod_updates(server_id: str) -> dict:
    try:
        return await modmgr.check_updates(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/mods/identify")
async def identify_mods(server_id: str, directory: str = "mods") -> dict:
    job = registry.create("identify", f"Identify mods in {server_id[:8]}",
                          server_id=server_id)
    await registry.submit(job, "identify_mods", server_id=server_id,
                          directory=directory)
    return {"job_id": job.id}


# --- configs -----------------------------------------------------------


@app.get("/api/instances/{server_id}/configs")
async def list_configs(server_id: str, root: str | None = None) -> dict:
    try:
        return await configs.list_configs(server_id, root)
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/configs/read")
async def read_config(server_id: str, path: str = Query(...)) -> dict:
    try:
        return await configs.read_config(server_id, path)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/configs/write")
async def write_config(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "path", "content")
    if body.get("path") is None or body.get("content") is None:
        raise HTTPException(status_code=400, detail="A path and its content are needed.")
    try:
        path = body["path"]
        # An edited config is the one thing here that exists nowhere else --
        # no catalogue will hand it back. Keep the previous bytes first.
        snap = None
        try:
            before = await configs.read_config(server_id, path)
            snap = await backups.snapshot(
                server_id, f"before editing {path}",
                files={path: (before.get("content") or "").encode()})
        except Exception:
            pass
        result = await configs.write_config(server_id, path, body["content"])
        return {**result, "snapshot": (snap or {}).get("id")}
    except Exception as e:
        raise _err(e)


# --- diagnostics -------------------------------------------------------


def _dedupe_findings(findings: list[dict]) -> list[dict]:
    """Collapse findings that say the same thing twice.

    Three passes look at the same instance from different angles and they
    overlap: the quick check reads eula.txt while the log parser sees the
    server refusing to start over the EULA, and both are right. Reported
    twice it reads as two problems, and a list that inflates its own count is
    one people stop believing.
    """
    out: list[dict] = []
    seen: dict[tuple, dict] = {}
    for f in findings:
        key = (f.get("category"), (f.get("title") or "").strip().lower())
        first = seen.get(key)
        if first is None:
            seen[key] = f
            out.append(f)
            continue
        # Keep the more severe of the two, and remember that both saw it --
        # two independent passes agreeing is worth more than one.
        if (diagnostics.SEVERITY_ORDER.get(f.get("severity"), 9)
                < diagnostics.SEVERITY_ORDER.get(first.get("severity"), 9)):
            first.update({k: v for k, v in f.items() if v})
        first["corroborated"] = True
        if f.get("evidence") and not first.get("evidence"):
            first["evidence"] = f["evidence"]
    return out


_MISSING_LIB_WHY = re.compile(
    r"requires .*(?:not installed|missing)|is not installed|which is missing", re.I)


@app.get("/api/instances/{server_id}/diagnose")
async def diagnose(server_id: str) -> dict:
    """Everything three passes can say about why an instance misbehaves.

    The passes run concurrently and are reported individually. That last part
    is the point: when the log could not be read, the old shape simply
    returned fewer findings and the screen said "nothing looks wrong" -- which
    is a different claim from "we could not look", and the wrong one. Every
    pass now reports whether it ran, so the UI can distinguish a clean bill of
    health from an incomplete examination.
    """
    quick, logs = await asyncio.gather(
        diagnostics.quick_check(server_id),
        diagnostics.analyse_logs(server_id),
        return_exceptions=True,
    )

    result: dict[str, Any] = {"findings": []}
    passes: list[dict] = []

    if isinstance(quick, dict):
        result.update(quick)
        passes.append({"name": "checks", "ok": True,
                       "what": "EULA, Java, memory, mods on the wrong version"})
    else:
        passes.append({"name": "checks", "ok": False, "error": str(quick),
                       "what": "EULA, Java, memory, mods on the wrong version"})

    if isinstance(logs, dict):
        result["findings"] = (result.get("findings") or []) + logs["findings"]
        result["log_tail"] = logs.get("log_tail")
        result["crash_tail"] = logs.get("crash_tail")
        result["log_path"] = logs.get("log_path")
        result["crash_path"] = logs.get("crash_path")
        result["has_logs"] = logs.get("has_logs")
        passes.append({"name": "logs", "ok": True,
                       "what": "latest.log and the newest crash report",
                       "note": None if logs.get("has_logs")
                       else "this instance has produced no log at all"})
    else:
        result["has_logs"] = None
        passes.append({"name": "logs", "ok": False, "error": str(logs),
                       "what": "latest.log and the newest crash report"})

    # "The server crashed" is not a useful answer on its own. Whenever a crash
    # report exists, the whole of it is read and the jars it implicates are
    # named, with the line that implicates each.
    if isinstance(logs, dict) and logs.get("crash_path"):
        try:
            review = await diagnostics.crash_review(server_id)
            result["crash"] = review
            passes.append({"name": "crash", "ok": True,
                           "what": "which jars the crash report blames"})
            if review.get("culprits"):
                top = review["culprits"][:4]
                # A mod that failed only because a library it needs is missing
                # is not the culprit -- disabling it would throw away a working
                # mod. The "Missing dependency" finding offers the real fix.
                confident = [c["file"] for c in top if c["confidence"] != "low"
                             and not _MISSING_LIB_WHY.search(c.get("why") or "")]
                result["findings"].insert(0, {
                    "severity": "critical",
                    "category": "mods",
                    "title": f"Crash traced to {len(review['culprits'])} mod(s)",
                    "detail": "; ".join(f"{c['file']} — {c['why']}" for c in top),
                    # Only offer the button when there is something safe to
                    # act on. A "disable 0 mods" button is worse than none.
                    "fix": {"action": "disable_mods", "files": confident}
                    if confident else None,
                    "evidence": chr(10).join(c["evidence"] for c in top)[:1500],
                    "confidence": top[0].get("confidence"),
                })
        except Exception as e:      # noqa: BLE001 -- reported, not raised
            passes.append({"name": "crash", "ok": False, "error": str(e),
                           "what": "which jars the crash report blames"})

    result["findings"] = _dedupe_findings(result["findings"])
    result["findings"].sort(
        key=lambda f: diagnostics.SEVERITY_ORDER.get(f.get("severity"), 9))

    result["passes"] = passes
    failed = [p for p in passes if not p["ok"]]
    result["complete"] = not failed
    result["note"] = (
        "Some checks could not run, so this is not a clean bill of health — "
        + "; ".join(f"{p['what']} ({p.get('error')})" for p in failed)
    ) if failed else None
    result["counts"] = {
        sev: sum(1 for f in result["findings"] if f.get("severity") == sev)
        for sev in ("critical", "warn", "info")
    }
    return result


@app.post("/api/instances/{server_id}/deep-scan")
async def deep_scan(server_id: str) -> dict:
    job = await _job_for("deep_scan", "Dependency scan", server_id)
    await registry.submit(job, "deep_scan", server_id=server_id)
    return {"job_id": job.id}


# --- undo, boot test, export, scheduled updates ------------------------


@app.get("/api/instances/{server_id}/backups")
async def list_backups(server_id: str) -> dict:
    """Snapshots taken before this server's destructive changes."""
    return {"items": backups.list_snapshots(server_id),
            "limit": config.MAX_BACKUPS}


@app.post("/api/instances/{server_id}/backups")
async def take_backup(server_id: str, reason: str = Body("manual", embed=True)) -> dict:
    try:
        return await backups.snapshot(server_id, reason)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/backups/{snap_id}/restore")
async def restore_backup(server_id: str, snap_id: str) -> dict:
    try:
        return await backups.restore(server_id, snap_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/smoke-test")
async def smoke_test(server_id: str, timeout: int = Body(300, embed=True)) -> dict:
    """Boot once, watch, stop, and report -- for a server with no log yet."""
    job = await _job_for("smoke_test", "Boot test", server_id)
    # Up to 40 minutes: a 450-mod pack's first boot on a modest node also
    # generates the world, and 15 minutes cut real boots short.
    await registry.submit(job, "smoke_test", server_id=server_id,
                          timeout=max(60, min(int(timeout), 2400)))
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/repair")
async def boot_repair(server_id: str) -> dict:
    """Boot, and fix what that boot proves broken, until it is up.

    The same loop an install ends with (app/repair.py): a missing library is
    enabled or installed, a client-side mod the crash names is disabled, the
    wrong Java is swapped -- and nothing is changed on a guess.
    """
    job = await _job_for("boot_repair", "Boot and repair", server_id)
    await registry.submit(job, "boot_repair", server_id=server_id)
    return {"job_id": job.id}


@app.get("/api/instances/{server_id}/perf")
async def perf_reading(server_id: str) -> dict:
    """What is holding this server back: JVM faults, optimisation mods,
    Paper/Spigot settings and spark's numbers (app/perf.py)."""
    from app import perf
    try:
        return await perf.analyse(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/perf/apply")
async def perf_apply(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    from app import perf
    jvm_fixes = [f for f in body.get("jvm_fixes") or [] if isinstance(f, dict)][:40]
    yaml_ids = [str(i) for i in body.get("yaml_ids") or []][:40]
    try:
        result = await perf.apply(server_id, jvm_fixes=jvm_fixes, yaml_ids=yaml_ids)
    except Exception as e:
        raise _err(e)
    await auth.audit(actor=request.state.user["username"], action="perf.apply",
                     server_id=server_id, detail="; ".join(result["applied"])[:400],
                     ip=_client_ip(request))
    return result


@app.post("/api/instances/{server_id}/perf/install")
async def perf_install(server_id: str, body: dict = Body(...)) -> dict:
    tool = str(body.get("tool") or "")
    if tool not in ("chunky", "spark"):
        raise HTTPException(400, "tool must be chunky or spark")
    job = await _job_for("perf_install", f"Install {tool}", server_id)
    await registry.submit(job, "perf_install", server_id=server_id, tool=tool)
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/pregen")
async def pregen(server_id: str, body: dict = Body(...)) -> dict:
    """Pre-generate the world with Chunky. Cancelling pauses it."""
    try:
        radius = int(body.get("radius") or 2000)
    except (TypeError, ValueError):
        raise HTTPException(400, "radius must be a number of blocks")
    world = str(body.get("world") or "minecraft:overworld")
    if not re.fullmatch(r"[a-z0-9_.\-]+:[a-z0-9_./\-]+", world):
        raise HTTPException(400, "world must be a dimension id like minecraft:overworld")
    job = await _job_for("pregen", "Pre-generate the world", server_id)
    await registry.submit(job, "pregen", server_id=server_id, radius=radius, world=world)
    return {"job_id": job.id}


@app.get("/api/instances/{server_id}/spark")
async def spark_status(server_id: str) -> dict:
    """Whether spark is on this server, and the reports recorded with it."""
    from app import spark
    try:
        return await spark.status(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/spark/install")
async def spark_install(server_id: str) -> dict:
    job = await _job_for("spark_install", "Install spark", server_id)
    await registry.submit(job, "spark_install", server_id=server_id)
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/spark/health")
async def spark_health(server_id: str) -> dict:
    job = await _job_for("spark_health", "Health snapshot", server_id)
    await registry.submit(job, "spark_health", server_id=server_id)
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/spark/profile")
async def spark_profile(server_id: str, body: dict = Body(default={})) -> dict:
    """Record a profile. Kept on the server unless `upload` asks for spark's
    public viewer -- an upload is readable by anyone with the link."""
    job = await _job_for("spark_profile", "Record a profile", server_id)
    await registry.submit(job, "spark_profile", server_id=server_id,
                          seconds=int(body.get("seconds") or 60),
                          upload=bool(body.get("upload", False)))
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/fix/dependency")
async def fix_dependency(server_id: str, body: dict = Body(...)) -> dict:
    """Bring back a missing library: re-enable it, or install a compatible build."""
    mod_id = str(body.get("mod_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", mod_id):
        raise HTTPException(400, "a mod id is required")
    job = await _job_for("fix_dependency", f"Fix the missing {mod_id}", server_id)
    await registry.submit(job, "fix_dependency", server_id=server_id, mod_id=mod_id,
                          required_by=(str(body.get("required_by") or "")[:64] or None))
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/export")
async def export_instance(
    server_id: str,
    include_disabled: bool = Body(False, embed=True),
    bundle_others: bool = Body(True, embed=True),
    include_configs: bool = Body(True, embed=True),
) -> dict:
    """Write this server out as a CurseForge modpack archive."""
    job = await _job_for("export", "Export pack", server_id)
    await registry.submit(job, "export_instance", server_id=server_id,
                          include_disabled=bool(include_disabled),
                          bundle_others=bool(bundle_others),
                          include_configs=bool(include_configs))
    return {"job_id": job.id}


@app.get("/api/exports/{filename}")
async def download_export(filename: str):
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "", filename)
    path = config.DATA_DIR / "exports" / safe
    if not path.is_file():
        raise HTTPException(status_code=404, detail="no such export")
    return FileResponse(path, media_type="application/zip", filename=safe)


@app.get("/api/instances/{server_id}/roll")
async def instance_roll(server_id: str) -> dict:
    """The roulette hand this server was built from, if it was.

    The archive the roll wrote is kept on disk, so a rolled server can hand
    back the exact pack it was installed from rather than one rebuilt from
    what is currently in its mods folder. Whether that archive is still
    *there* is a question about the filesystem, which is why this exists as a
    route instead of being read out of the manifest the client already has.
    """
    try:
        manifest = await engine.read_manifest(server_id)
    except Exception:
        manifest = {}
    roll = manifest.get("roll") or {}
    roll_id = roll.get("roll_id") or ""
    ready = bool(roll_id) and roulette.export_path(roll_id).is_file()
    return {
        "rolled": bool(roll),
        "roll": roll,
        "export_ready": ready,
        "download": f"/api/instances/{server_id}/roll-export" if ready else "",
    }


@app.get("/api/instances/{server_id}/roll-export")
async def download_roll_export(server_id: str):
    """The CurseForge pack this rolled server was installed from."""
    try:
        manifest = await engine.read_manifest(server_id)
    except Exception:
        manifest = {}
    roll_id = ((manifest.get("roll") or {}).get("roll_id")) or ""
    if not roll_id:
        raise HTTPException(
            status_code=404,
            detail="this server was not built by the roulette, so there is no "
                   "rolled pack to hand back — export it instead")
    path = roulette.export_path(roll_id)
    if not path.is_file():
        raise HTTPException(
            status_code=404,
            detail="the rolled pack is no longer on disk — export the server "
                   "instead, which rebuilds one from what is installed")
    name = (manifest.get("pack") or {}).get("name") or roll_id
    return FileResponse(
        path, media_type="application/zip",
        filename=f"{re.sub(r'[^A-Za-z0-9._ -]+', '', name) or roll_id}.zip")


@app.get("/api/updates")
async def update_summary() -> dict:
    """The last scheduled sweep for newer mod builds."""
    state = watcher.load()
    return {
        **state,
        "every_hours": config.UPDATE_CHECK_HOURS,
        "total": sum(s.get("updates", 0) for s in (state.get("servers") or {}).values()),
    }


@app.post("/api/updates/check")
async def update_check_now() -> dict:
    """Run the sweep now instead of waiting for the schedule."""
    job = registry.create("updates", "Checking every server for mod updates")
    await registry.submit(job, "check_updates")
    return {"job_id": job.id}


@app.get("/api/diagnose/dependency/{mod_id}")
async def dependency_sources(
    mod_id: str, game_version: str | None = None, loader: str | None = None
) -> dict:
    try:
        return await diagnostics.suggest_dependency_sources(
            mod_id, game_version=game_version, loader=loader
        )
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/fix/accept-eula")
async def fix_eula(server_id: str) -> dict:
    try:
        await engine.write_file(server_id, "eula.txt", engine.EULA_ACCEPTED)
        return {"ok": True}
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/fix/set-ram")
async def fix_ram(server_id: str, body: dict = Body(...)) -> dict:
    gb = int(body.get("max_gb", 8))
    min_gb = int(body.get("min_gb", max(1, gb // 2)))
    args = (
        "# Managed by BlessForge\n"
        f"-Xms{min_gb}G\n-Xmx{gb}G\n"
    )
    try:
        await engine.write_file(server_id, "user_jvm_args.txt", args)
        return {"ok": True, "min_gb": min_gb, "max_gb": gb}
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/fix/java")
async def fix_java(server_id: str, body: dict = Body(default={})) -> dict:
    """Pin the instance to a Java version its loader supports."""
    mc = body.get("minecraft")
    if not mc:
        manifest = await engine.read_manifest(server_id)
        mc = manifest.get("minecraft")
    if not mc:
        # Fall back to the version embedded in the loader path.
        server = await engine.get_server(server_id)
        m = re.search(r"(\d+\.\d+(?:\.\d+)?)", server.get("executable") or "")
        mc = m.group(1) if m else ""
    if not mc:
        raise HTTPException(400, "could not determine the Minecraft version")
    try:
        return await engine.set_runtime(server_id, mc)
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/logs")
async def instance_logs(server_id: str, lines: int = 300) -> dict:
    try:
        result = await diagnostics.analyse_logs(
            server_id, tail_lines=max(1, min(int(lines), 5000)))
        return {
            "log_path": result["log_path"],
            "tail": result["log_tail"],
            "crash_path": result["crash_path"],
            "crash_tail": result["crash_tail"],
        }
    except Exception as e:
        raise _err(e)


# --- terminal ----------------------------------------------------------
#
# The node keeps a live console buffer per server, and the server also
# writes logs/latest.log. Neither on its own is enough: the buffer is empty
# for a server the node has not started since it came up, and the file lags
# behind by a flush. So "auto" reads the buffer and falls back to the file,
# which is what someone opening a terminal actually wants to see.

# A driver may answer a missing log file with a line of prose rather than an
# empty list, which would otherwise be rendered as the server's own output.
_NO_LOG_FILE = "Unable to find file to tail"


_CONSOLE_UNREAD = "The console could not be read just now. Trying again."
_COMMAND_UNSENT = "That command could not be sent. Is the server running?"


async def _console_snapshot(server_id: str, source: str = "auto",
                            with_stats: bool = True) -> dict:
    lines: list[str] = []
    used = source
    if source in ("auto", "buffer"):
        try:
            lines = await engine.console_lines(server_id)
            used = "buffer"
        except engine.EngineError:
            lines = []
    if not lines and source in ("auto", "file"):
        try:
            file_lines = await engine.console_lines(server_id, from_file=True)
        except engine.EngineError:
            file_lines = []
        if len(file_lines) == 1 and _NO_LOG_FILE in file_lines[0]:
            file_lines = []
        if file_lines or source == "file":
            lines, used = file_lines, "file"

    running = None
    if with_stats:
        try:
            stats = await engine.get_stats(server_id)
            running = bool(stats.get("running"))
        except Exception:
            running = False
    return {"lines": lines, "source": used, "running": running,
            "count": len(lines)}


@app.get("/api/instances/{server_id}/console/socket")
async def console_socket(server_id: str, request: Request) -> dict:
    """Where the browser follows the console live: this panel's own
    websocket (`path`, on the page's origin), which relays the node's.

    The browser used to be sent to the node itself. In the one-box install
    that address (http://agent:8443) only resolves inside Docker, and from
    an https page a ws:// address throws outright -- so the console never
    went live behind a tunnel. Only an agent engine has a socket; on the
    in-memory engine the console falls back to /console/stream.
    """
    from app.engine.agent import AgentEngine
    drv = await engine._driver(server_id)
    if not isinstance(drv, AgentEngine):
        return {"available": False}
    user = request.state.user
    return {"available": True, "url": None,
            "path": f"/api/instances/{server_id}/console/ws",
            "may_type": auth.may(user, "console.command", server_id)}


async def _socket_user(socket: WebSocket, server_id: str) -> dict | None:
    """The http guard's checks, for a websocket (which never passes through
    it): the right door, our own page, signed in, password not pending,
    console.read, the server in scope. Closes the socket and returns None
    when any of them fails.

    A websocket carries the session cookie whoever opened it, and a browser
    does not apply the same-origin rule to one, so a socket opened by another
    address's page is refused here by its Origin (surfaces.cross_site)."""
    path = socket.url.path
    door = _door(socket)
    auth.audit_door.set(door or "")
    if door is None or policy.required("GET", path, door)[0] == policy.DENY:
        await socket.close(code=4404, reason="not found")
        return None
    if surfaces.cross_site(socket):
        await socket.close(code=4403, reason="cross-site")
        return None
    token = _session_token(socket, door)
    user = await auth.session_user(token, door) if token else None
    if not user or not surfaces.account_allowed(user, door):
        await socket.close(code=4401, reason="sign in to continue")
        return None
    if door in surfaces.TWO_FACTOR_DOORS and not user.get("two_factor"):
        # As in the http guard: two-factor first, at the business addresses.
        await socket.close(code=4403, reason="two-factor sign-in first")
        return None
    if door == surfaces.SUPPORT:
        acting = await support.acting_for(user, server_id)
        if acting is not None:
            user = {**user, "acting_under": acting}
    if not await wall.allows(door, user, server_id):
        # The wall, as in the http guard: not this door's server at all.
        await auth.audit(actor=user["username"], action="denied.wall",
                         detail=f"WS {_unnamed_path(door, path, server_id)}", ok=False)
        await socket.close(code=4404, reason="not found")
        return None
    permission, scoped = policy.required("GET", path, door)
    if user.get("must_change") or permission == policy.DENY or (
            permission not in (policy.ANY,)
            and not auth.may(user, permission, server_id if scoped else None)):
        await auth.audit(actor=user["username"], action="denied.permission",
                         detail=f"WS {path} needs {permission}", ok=False)
        await socket.close(code=4403, reason="forbidden")
        return None
    if scoped and not auth.in_scope(user, server_id, _rack_of):
        await auth.audit(actor=user["username"], action="denied.scope",
                         server_id=server_id, detail=f"WS {path}", ok=False)
        await socket.close(code=4404, reason="not found")
        return None
    return user


@app.websocket("/api/instances/{server_id}/console/ws")
async def console_ws(socket: WebSocket, server_id: str) -> None:
    """The console, live, relayed from the node (app/console_hub.py: one
    upstream socket per server, shared by every viewer). Commands typed here
    are checked against console.command for this user and sent as a normal
    command, so an error goes back to whoever typed it."""
    from app.console_hub import hub
    user = await _socket_user(socket, server_id)
    if user is None:
        return
    may_type = auth.may(user, "console.command", server_id)
    acting = user.get("acting_under")
    await socket.accept()
    if acting:
        await support.note(acting, user, "GET", "/console", {})
    q = hub.join(server_id)

    async def outbound():
        while True:
            frame = await q.get()
            if frame.get("type") == "backlog":
                frame = {**frame, "may_type": may_type}
            await socket.send_json(frame)

    sender = asyncio.create_task(outbound())

    async def lapse():
        """Under a grant, the socket closes when the grant ends."""
        while True:
            await asyncio.sleep(support.RECHECK)
            if not await support.still(user, server_id, "console.read"):
                try:
                    await socket.send_json({"type": "error", "message": support.ENDED})
                    await socket.close(code=4403, reason="access ended")
                except Exception:       # noqa: BLE001 -- already gone
                    pass
                return

    watcher = asyncio.create_task(lapse()) if acting else None
    try:
        while True:
            msg = await socket.receive_json()
            if msg.get("type") != "command":
                continue
            if acting and not await support.still(user, server_id, "console.command"):
                await socket.send_json({"type": "error", "message": support.ENDED})
                continue
            if not may_type:
                await socket.send_json({"type": "error",
                                        "message": "You cannot type commands here "
                                                   "(console.command)."})
                continue
            try:
                await engine.send_command(server_id, str(msg.get("command") or ""))
                await auth.audit(actor=user["username"], action="console.command",
                                 server_id=server_id, detail="console websocket")
                if acting:
                    await support.note(acting, user, "POST", "/command",
                                       {"command": msg.get("command")})
            except Exception as e:      # noqa: BLE001 -- told to the one who typed it
                # At the console without the machine's own words, which name
                # the node and its address.
                await socket.send_json({"type": "error", "message":
                                        _COMMAND_UNSENT if _door(socket) == surfaces.CONSOLE
                                        else str(e)[:300]})
    except (WebSocketDisconnect, RuntimeError, json.JSONDecodeError):
        pass
    finally:
        sender.cancel()
        if watcher is not None:
            watcher.cancel()
        hub.leave(server_id, q)


@app.post("/api/instances/{server_id}/files/transfer")
async def files_transfer(server_id: str, request: Request,
                         body: dict = Body(...)) -> dict:
    """A signed link to move one file straight between the browser and the node.

    Saves streaming a world folder through this API twice. The token names
    the one path it covers and expires in five minutes.
    """
    from app.engine.agent import AgentEngine
    mode = body.get("mode")
    if mode not in ("download", "upload"):
        raise HTTPException(400, "mode must be download or upload")
    user = request.state.user
    if mode == "upload" and not auth.may(user, "files.write", server_id):
        raise HTTPException(403, "You do not have permission to do that (files.write).")
    path = files.guard_path(body.get("path"), allow_root=False)
    drv = await engine._driver(server_id)
    # A node reached with mutual TLS answers nobody without the panel's
    # certificate, so a browser cannot be sent to it.
    if not isinstance(drv, AgentEngine) or drv.tls is not None:
        return {"available": False}
    perm = "files.read" if mode == "download" else "files.write"
    token, expires = await nodes.sign_browser_token(
        user=user, server_uuid=server_id, node_id=drv.node_id, perms=[perm],
        path=path)
    from urllib.parse import urlencode
    query = urlencode({"token": token, "server": server_id, "path": path})
    return {"available": True, "method": "GET" if mode == "download" else "POST",
            "url": f"{drv.url}/v1/{mode}?{query}", "expires": expires}


@app.get("/api/instances/{server_id}/console")
async def console(server_id: str, source: str = "auto") -> dict:
    """A snapshot of the server console."""
    if source not in ("auto", "buffer", "file"):
        raise HTTPException(400, "source must be auto, buffer or file")
    try:
        return await _console_snapshot(server_id, source)
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/console/stream")
async def console_stream(server_id: str, request: Request,
                         source: str = "auto") -> StreamingResponse:
    """Follow the console live, polled: the fallback for a browser whose
    websocket did not open, and for a driver with no socket of its own.

    On a node's numbered console (the agent) each poll asks only for the
    lines after the last one sent, and `reset` is sent only when that line
    has left the node's ring. Before, the panel asked for all 2000 lines
    five times a second and diffed them here; once the ring was full every
    new line slid the window, no prefix matched, and each poll sent reset
    plus all 2000 lines -- about 200 KB per poll per viewer. A log file, and
    the in-memory engine, are still diffed.

    Whether the server is running is watched on its own clock beside the
    lines, so output never waits behind it. A frame says `running` only when
    that has just changed: the watch looks every few seconds, and repeating
    its last answer on every frame of lines told a browser "stopped" for
    those seconds after a start -- over the top of the page that had just
    started it. Output from a server last seen stopped makes the watch look
    again at once.
    """
    if source not in ("auto", "buffer", "file"):
        raise HTTPException(400, "source must be auto, buffer or file")
    at_console = _door(request) == surfaces.CONSOLE
    # Under a customer's grant (app/support.py) a stream lasts as long as
    # the grant does, not as long as the tab stays open.
    granted = request.state.user if request.state.user.get("acting_under") else None

    async def stream():
        status = {"running": None, "changed": False}
        asked_at = time.time()
        look_now = asyncio.Event()

        async def watch_running():
            while True:
                look_now.clear()
                try:
                    running = bool((await engine.get_stats(server_id)).get("running"))
                except Exception:
                    running = False
                if running != status["running"]:
                    status.update(running=running, changed=True)
                try:
                    await asyncio.wait_for(look_now.wait(), config.CONSOLE_STATS_EVERY)
                except asyncio.TimeoutError:
                    pass

        def said() -> dict:
            """`running`, for a frame, when it is news."""
            if not status["changed"]:
                return {}
            status["changed"] = False
            return {"running": status["running"]}

        watcher = asyncio.create_task(watch_running())
        cursor: int | None = None       # the newest numbered line sent
        seen: list[str] = []            # what a diffed source last showed
        idle = 0
        # Adaptive: fast while output flows, easing off when it stops.
        delay = config.CONSOLE_POLL_FAST
        try:
            while True:
                if granted is not None and time.time() - asked_at >= support.RECHECK:
                    asked_at = time.time()
                    if not await support.still(granted, server_id, "console.read"):
                        yield "data: " + json.dumps({"event": "error", "message":
                                                     support.ENDED}) + "\n\n"
                        return
                fresh: list[str] = []
                used = source
                reset = False
                try:
                    numbered = None
                    if source in ("auto", "buffer"):
                        try:
                            numbered = await engine.console_since(server_id, cursor)
                        except engine.EngineError:
                            numbered = None
                    if numbered is not None and (numbered["lines"] or cursor is not None
                                                 or source == "buffer"):
                        reset = cursor is None or numbered["reset"]
                        fresh, cursor, used = numbered["lines"], numbered["seq"], "buffer"
                    else:
                        snap = await _console_snapshot(server_id, source, with_stats=False)
                        lines, used = snap["lines"], snap["source"]
                        if lines[: len(seen)] == seen:
                            fresh = lines[len(seen):]
                        else:
                            fresh, reset = lines, True
                        seen = lines
                except Exception as e:
                    message = _CONSOLE_UNREAD if at_console else str(e)
                    yield f"data: {json.dumps({'event': 'error', 'message': message})}\n\n"
                    await asyncio.sleep(5)
                    continue

                if reset:
                    yield f"data: {json.dumps({'event': 'reset'})}\n\n"
                if fresh and not reset and status["running"] is False:
                    look_now.set()
                if fresh or status["changed"]:
                    idle = 0
                    if fresh:
                        delay = config.CONSOLE_POLL_FAST
                    yield "data: " + json.dumps({
                        "event": "lines", "lines": fresh, **said(), "source": used,
                    }) + "\n\n"
                else:
                    idle += 1
                    delay = min(config.CONSOLE_POLL_IDLE, delay * 1.6)
                    # A heartbeat about every 15s of quiet, so the pane can
                    # tell "nothing is happening" from "the stream died".
                    if idle * delay >= 15:
                        idle = 0
                        yield "data: " + json.dumps({
                            "event": "idle", **said(), "source": used,
                        }) + "\n\n"
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        finally:
            watcher.cancel()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/instances/{server_id}/command")
async def send_command(server_id: str, body: dict = Body(...)) -> dict:
    """Send one line to the server console."""
    command = body.get("command", "")
    if not isinstance(command, str):
        raise HTTPException(status_code=400, detail="A command is one line of text.")
    try:
        return await engine.send_command(server_id, command)
    except Exception as e:
        raise _err(e)


# --- imported archives -------------------------------------------------


@app.post("/api/uploads/modpack")
async def upload_modpack(file: UploadFile = File(...)) -> dict:
    """Accept a modpack archive exported from the CurseForge app.

    Streamed straight to disk and analysed offline, so the response can
    describe the pack -- loader, Minecraft version, mod count -- before the
    user commits to an install. No CurseForge calls happen here.
    """
    async def chunks():
        while True:
            chunk = await file.read(4 * 1024 * 1024)
            if not chunk:
                return
            yield chunk

    try:
        record = await uploads.store(file.filename or "modpack.zip", chunks())
    except Exception as e:
        raise _err(e)
    finally:
        await file.close()
    return record


@app.get("/api/uploads")
async def list_uploads() -> dict:
    """Previously imported archives, so a re-install needs no second upload."""
    return {"items": uploads.list_uploads(), "limit": config.MAX_UPLOADS}


@app.delete("/api/uploads/{upload_id}")
async def delete_upload(upload_id: str) -> dict:
    try:
        return {"deleted": uploads.delete(upload_id)}
    except Exception as e:
        raise _err(e)


# --- installs ----------------------------------------------------------


def _pack_ref(body: dict) -> dict:
    """Read a pack reference: CurseForge ids, or an imported archive id.

    Every install entry point takes both, and neither is meaningful without
    the other half, so the shape is validated in one place.
    """
    upload_id = (body.get("upload_id") or "").strip()
    if upload_id:
        try:
            # Checked here rather than inside the job: an archive that was
            # pruned or never existed is a bad request, and answering it with
            # a job that fails ten seconds later just hides that.
            uploads.get(upload_id)
        except Exception as e:
            raise _err(e)
        return {"upload_id": upload_id}
    try:
        return {"mod_id": int(body["mod_id"]), "file_id": int(body["file_id"])}
    except (KeyError, TypeError, ValueError):
        raise HTTPException(
            400, "either upload_id, or both mod_id and file_id, are required"
        )


@app.post("/api/install/preflight")
async def install_preflight(body: dict = Body(...)) -> dict:
    """Analyse a pack and list the mods that look client-only, for review."""
    ref = _pack_ref(body)
    job = registry.create("preflight", "Analysing pack")
    await registry.submit(
        job, "preflight", **ref,
        prefer_server_pack=bool(body.get("prefer_server_pack", True)),
    )
    return {"job_id": job.id}


# --- mod roulette ------------------------------------------------------


@app.get("/api/roulette/meta")
async def roulette_meta() -> dict:
    """The controls the roulette screen is built from, and the host it rolls for."""
    return {
        "categories": [
            {k: c[k] for k in ("key", "title", "glyph", "color")}
            for c in roulette.CATEGORIES
        ],
        "intensity": roulette.INTENSITY_LABELS,
        "defaults": roulette.DEFAULT_CONSTRAINTS,
        "loaders": roulette.LOADERS,
        "sources": ["curseforge", "modrinth", "both"],
        "host": specs.effective_host(),
        # What the vetting pass will enforce, so the screen can say what it
        # is about to do rather than only reporting it afterwards.
        "families": [
            {k: f[k] for k in ("key", "title", "why", "limit", "kind")}
            for f in kinship.CONFLICT_FAMILIES
        ],
    }


@app.post("/api/roulette/pool")
async def roulette_pool(body: dict = Body(default={})) -> dict:
    """Build (or reuse) the candidate pool for a set of constraints.

    Returned as a job because the first build on a fresh Minecraft version is
    dozens of catalogue requests; every later call is a disk read and
    finishes immediately.
    """
    c = roulette.merge_constraints(body)
    job = registry.create("roulette_pool", f"Pool for {c['loader']} {c['minecraft']}")

    async def run(j) -> dict:
        pool = await roulette.build_pool(
            c["minecraft"], c["loader"], c["source"], job=j,
            refresh=bool(body.get("refresh")),
        )
        allowed = roulette.eligible(pool["mods"], c)
        j.log_line(f"{len(allowed)} of {len(pool['mods'])} mods pass these constraints")
        return _pool_view(pool, allowed, c)

    registry.start(job, run)
    return {"job_id": job.id}


def _pool_view(pool: dict, allowed: list[dict], c: dict) -> dict:
    by_cat: dict[str, int] = {}
    for m in allowed:
        by_cat[m["category"]] = by_cat.get(m["category"], 0) + 1
    return {
        "minecraft": pool["minecraft"],
        "loader": pool["loader"],
        "source": pool["source"],
        "total": len(pool["mods"]),
        "eligible": len(allowed),
        "by_category": by_cat,
        "built_at": pool["built_at"],
        "note": (
            "Too narrow to deal a full hand. Un-ban a category or drop the "
            "quality floor."
            if len(allowed) < max(8, c["count"] // 4)
            else f"{len(allowed)} of {len(pool['mods'])} pass your constraints "
                 f"on {pool['minecraft']} / {pool['loader']}."
        ),
    }


@app.post("/api/roulette/roll")
async def roulette_roll(body: dict = Body(default={})) -> dict:
    """Pull the rope. A fresh draw every time -- there is no seed.

    Returned as a job rather than a plain response because dealing a hand of
    120 mods means pinning 120 real builds, one catalogue request each. That
    is fifteen seconds of honest work, and a spinner with nothing behind it
    for fifteen seconds reads as a hang.
    """
    c = roulette.merge_constraints(body.get("constraints") or body)
    roll_id = roulette.mint_roll_id()
    holds = [str(h) for h in (body.get("holds") or [])]
    job = registry.create("roulette_roll", "Dealing a hand")

    async def run(j) -> dict:
        j.set_step("Reading the pool", 4)
        pool = await roulette.build_pool(c["minecraft"], c["loader"], c["source"], job=j)
        allowed = roulette.eligible(pool["mods"], c)
        if len(allowed) < 5:
            raise RuntimeError(
                f"Only {len(allowed)} mods pass these constraints - not enough to "
                "deal a hand. Un-ban a category or drop the quality floor."
            )
        # Deal in rounds rather than over-dealing once: every mod is verified
        # against what its publisher actually declares, and on a version the
        # catalogues have half-updated to a third of a hand can fail that. A
        # single over-deal silently hands back a short pack; rounds top it up.
        filled = await roulette.fill_hand(pool["mods"], c, holds, job=j)
        hand, dropped = filled["hand"], filled["dropped"]
        for p in dropped[:12]:
            j.log_line(f"Dropped {p['name']}: {p['reason']}", "warn")
        if len(dropped) > 12:
            j.log_line(f"...and {len(dropped) - 12} more", "warn")
        j.log_line(filled["note"])

        j.set_step("Reading the odds", 94)
        return {
            "roll_id": roll_id,
            "constraints": c,
            "hand": hand,
            "dropped": dropped,
            "short": filled["short"],
            "adopted": filled["adopted"],
            "rounds": filled["rounds"],
            "fill_note": filled["note"],
            "inspection": filled["inspection"],
            "compatibility": roulette.compatibility_report(hand, c),
            "summary": roulette.summarise(hand, c, specs.effective_host()),
            "pool": _pool_view(pool, allowed, c),
        }

    registry.start(job, run)
    return {"job_id": job.id}


@app.post("/api/roulette/reroll")
async def roulette_reroll(body: dict = Body(...)) -> dict:
    """Replace one slot in a hand, leaving the rest of the roll alone."""
    c = roulette.merge_constraints(body.get("constraints") or {})
    hand = body.get("hand") or []
    target = body.get("mod")
    if not hand or not target:
        raise HTTPException(400, "hand and mod are both required")
    try:
        pool = await roulette.build_pool(c["minecraft"], c["loader"], c["source"])
        fresh, refused = await roulette.reroll_verified(
            hand, target, pool["mods"], c)
        # One slot changing can orphan an add-on or put two of a family in the
        # same hand, so the swap is vetted exactly like a full deal. Without
        # this, rerolling was the one way back into the bug.
        fresh, problems, inspection = await roulette.vet_hand(fresh, c, pool["mods"])
        return {
            "hand": fresh,
            "dropped": refused + problems,
            "inspection": inspection,
            "compatibility": roulette.compatibility_report(fresh, c),
            "summary": roulette.summarise(fresh, c, specs.effective_host()),
        }
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/roulette/install")
async def roulette_install(request: Request, body: dict = Body(...)) -> dict:
    """Accept a hand: build the pack, install it, keep the export."""
    hand = body.get("hand") or []
    if not hand:
        raise HTTPException(400, "no hand supplied — pull the lever first")
    c = roulette.merge_constraints(body.get("constraints") or {})
    roll_id = roulette.safe_roll_id(body.get("roll_id"))
    name = (body.get("server_name") or f"Roulette {roll_id}").strip()
    made_by = await _creation(request, body)
    job = registry.create("roulette", f"Rolling {name}", server_name=name)

    await registry.submit(
        job, "install_roll", roll_id=roll_id, constraints=c, hand=hand,
        server_name=name, port=int(body.get("port", 25565)),
        motd=body.get("motd"), optimize=bool(body.get("optimize", True)),
        **made_by,
    )
    return {"job_id": job.id}


@app.get("/api/roulette/export/{roll_id}")
async def roulette_export(roll_id: str) -> FileResponse:
    """Download the CurseForge pack a roll produced."""
    path = roulette.export_path(roll_id)
    if not path.exists():
        raise HTTPException(404, "that export is no longer on disk")
    return FileResponse(
        path, media_type="application/zip", filename=f"{roll_id}.zip"
    )


@app.post("/api/roulette/preview-export")
async def roulette_preview_export(body: dict = Body(...)) -> dict:
    """What the export would contain, without installing anything."""
    hand = body.get("hand") or []
    if not hand:
        raise HTTPException(400, "no hand supplied")
    c = roulette.merge_constraints(body.get("constraints") or {})
    c["roll_id"] = roulette.safe_roll_id(body.get("roll_id"))
    cf = [m for m in hand if m.get("source") == "curseforge"]
    loader_id = await curseforge.loader_build_id(c["minecraft"], c["loader"])
    return {
        "files": len(cf),
        "bundled": len(hand) - len(cf),
        "manifest_only": len(hand) == len(cf),
        "adopted": sum(1 for m in hand if m.get("adopted_for")),
        # The CurseForge app refuses a manifest whose loader id carries no
        # build number, so whether one exists for this version is the single
        # most useful thing to say before anybody downloads the zip.
        "loader_id": loader_id,
        "portable": bool(loader_id),
        "note": (
            "Every rolled mod is on CurseForge, so the export is a small "
            "manifest the CurseForge app can open directly."
            if len(hand) == len(cf) else
            f"{len(hand) - len(cf)} rolled mods are Modrinth-only, so their "
            "jars travel inside the zip under overrides/mods/."
        ),
    }


# --- optimizer ---------------------------------------------------------


@app.get("/api/host/specs")
async def host_specs() -> dict:
    """The machine a new server would run on: the default node's own numbers."""
    return await specs.host_for()


@app.get("/api/cache")
async def cache_status() -> dict:
    """What the download cache is holding, and the ceiling it is kept under."""
    used = cache.usage_bytes()
    limit = config.MAX_CACHE_GB * 1024**3
    return {
        "used_bytes": used,
        "used_gb": round(used / 1024**3, 2),
        "limit_gb": config.MAX_CACHE_GB,
        "over": bool(limit and used > limit),
    }


@app.post("/api/cache/prune")
async def cache_prune() -> dict:
    """Trim the cache now rather than waiting for the next install."""
    try:
        return cache.prune()
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/properties")
async def get_properties(server_id: str) -> dict:
    """Every server.properties key, typed and described."""
    try:
        return await properties.load(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/properties")
async def set_properties(server_id: str, body: dict = Body(...)) -> dict:
    try:
        return await properties.save(server_id, body.get("updates") or {})
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/port")
async def get_port(server_id: str) -> dict:
    try:
        return await properties.port_status(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/port")
async def set_port(server_id: str, body: dict = Body(...)) -> dict:
    """Change the port in the server record and server.properties together,
    or ({"auto": true|false}) turn Port: automatic on or off."""
    try:
        if "auto" in body and body.get("port") is None:
            return await properties.set_auto(server_id, bool(body["auto"]))
        return await properties.set_port(
            server_id,
            body.get("port"),
            update_query=bool(body.get("update_query", True)),
            force=bool(body.get("force", False)),
        )
    except Exception as e:
        raise _err(e)


# --- world backups -----------------------------------------------------------


@app.get("/api/instances/{server_id}/ports")
async def instance_ports(server_id: str) -> dict:
    """Every port this server opens -- the game port and each add-on's --
    with what is taken on its node and by what (app/ports.py)."""
    from app import ports
    try:
        return await ports.status(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/ports")
async def instance_set_port(server_id: str, request: Request,
                            body: dict = Body(...)) -> dict:
    """Move one add-on's port: {"key": "geyser", "port": 19133}, or
    {"key": ..., "auto": true} for the next free one. Written into the
    add-on's own config; takes effect at the next start."""
    from app import ports
    key = str(body.get("key") or "")
    try:
        out = await ports.set_port(server_id, key, body.get("port"),
                                   auto=bool(body.get("auto")),
                                   force=bool(body.get("force")))
    except ports.PortError as e:
        raise HTTPException(e.status, str(e))
    except Exception as e:
        raise _err(e)
    await auth.audit(actor=request.state.user["username"], action="config.port",
                     server_id=server_id, detail=f"{key} -> {out.get('port')}",
                     ip=_client_ip(request))
    return out


@app.post("/api/instances/{server_id}/address")
async def instance_set_address(server_id: str, request: Request,
                               body: dict = Body(...)) -> dict:
    """The address players join this server by: a host or IP, optionally with
    a port. Blank goes back to the panel's own (app/addresses.py)."""
    try:
        address = await addresses.set_for_server(server_id, body.get("address"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)
    await auth.audit(actor=request.state.user["username"], action="config.address",
                     server_id=server_id, detail=address or "(the panel's)",
                     ip=_client_ip(request))
    server = await engine.get_server(server_id)
    return {"join_address": address, "resolved": await addresses.resolve(server),
            "join_host": await addresses.panel_default()}


@app.get("/api/admin/join-host")
async def admin_join_host() -> dict:
    return {"host": await addresses.panel_default()}


@app.post("/api/admin/join-host")
async def admin_set_join_host(request: Request, body: dict = Body(...)) -> dict:
    """The host name or IP players reach this machine's game ports on. Each
    server's port is added to it; a server with an address of its own keeps
    that one."""
    try:
        host = await addresses.set_panel_default(body.get("host"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    await auth.audit(actor=request.state.user["username"], action="admin.join_host",
                     detail=host or "(none)", ip=_client_ip(request))
    return {"host": host}


@app.post("/api/instances/{server_id}/memory")
async def instance_set_memory(server_id: str, body: dict = Body(...)) -> dict:
    """Fix one of a server's two memory numbers and let the other follow:
    {"memory_gb": 8} makes the server hold exactly 8 GB with the heap derived
    inside it; {"heap_gb": 8} gives an 8 GB heap and sizes the server around
    it (app/heap.py). Takes effect at the next start."""
    from app import heap as heaps
    try:
        if body.get("memory_gb") not in (None, ""):
            out = await heaps.set_memory(server_id, int(float(body["memory_gb"]) * 1024))
        elif body.get("heap_gb") not in (None, ""):
            out = await heaps.set_heap(server_id, int(float(body["heap_gb"]) * 1024),
                                       by_user=True)
        else:
            raise HTTPException(400, "memory_gb or heap_gb is required")
    except HTTPException:
        raise
    except (TypeError, ValueError) as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)
    return {**out, "restart_required": True}


@app.get("/api/instances/{server_id}/worlds")
async def instance_worlds(server_id: str) -> dict:
    """The parts of this server's world that can be reset on their own."""
    from app import worlds
    try:
        return await worlds.describe(server_id)
    except worlds.WorldError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/worlds/reset")
async def instance_world_reset(server_id: str, body: dict = Body(...)) -> dict:
    """Delete the named parts of the world so the next start generates them
    again. A job: it may have to stop the server and back the world up first."""
    from app import worlds
    parts = body.get("parts")
    if not isinstance(parts, list) or not parts:
        raise HTTPException(400, "parts is a list: ['all'], or the keys /worlds lists")
    try:
        if body.get("seed") is not None:
            worlds.clean_seed(body.get("seed"))
    except worlds.WorldError as e:
        raise HTTPException(400, str(e))
    job = await _job_for("world_reset", "Reset the world", server_id)
    await registry.submit(job, "world_reset", server_id=server_id,
                          parts=[str(p) for p in parts][:50],
                          seed=body.get("seed"), new_seed=bool(body.get("new_seed")),
                          backup=bool(body.get("backup", True)),
                          start_after=body.get("start_after"))
    return {"job_id": job.id}


@app.get("/api/instances/{server_id}/mods/installed")
async def instance_mods_installed(server_id: str) -> dict:
    """What is already in this server, in the shape a catalogue can be marked
    with: project ids per source, and names reduced to what two spellings of
    one mod have in common (a jar dropped in by hand has no project id, and a
    mod installed from one catalogue is the same mod in the other)."""
    out: dict = {"curseforge": [], "modrinth": [], "names": [], "count": 0}
    seen: set = set()
    for directory in ("mods", "plugins"):
        try:
            listing = await modmgr.list_mods(server_id, directory)
        except Exception:       # noqa: BLE001 -- no such folder
            continue
        for mod in listing.get("mods") or []:
            out["count"] += 1
            source, pid = mod.get("source"), mod.get("project_id")
            if source in ("curseforge", "modrinth") and pid:
                out[source].append(str(pid))
            for label in (mod.get("name"), modmgr._base_name(mod.get("file") or "")):
                key = re.sub(r"[^a-z0-9]", "", str(label or "").lower()
                             .rsplit(".jar", 1)[0])
                if len(key) >= 3 and key not in seen:
                    seen.add(key)
                    out["names"].append(key)
    return out


@app.get("/api/instances/{server_id}/worldbackups")
async def list_world_backups(server_id: str) -> dict:
    """Snapshots of the whole server folder (newest first), what the store
    costs on disk, and this server's backup settings."""
    from app import worldbackups
    try:
        return await worldbackups.listing(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/worldbackups")
async def take_world_backup(server_id: str, request: Request,
                            body: dict = Body(default={})) -> dict:
    """Back the world up now (a running server saves first). A job."""
    from app import worldbackups
    try:
        if worldbackups.settings_of(await engine.get_server(server_id)).get("slots") == 0:
            raise HTTPException(409, worldbackups.NO_SLOTS)
    except HTTPException:
        raise
    except Exception as e:
        raise _err(e)
    job = await _job_for("world_backup", "Back up the world", server_id)
    await registry.submit(job, "world_backup", server_id=server_id,
                          reason=str((body or {}).get("reason") or "")[:200])
    await auth.audit(actor=request.state.user["username"], action="backup.world",
                     server_id=server_id, detail=str((body or {}).get("reason") or "manual"),
                     ip=_client_ip(request))
    return {"job_id": job.id}


@app.get("/api/instances/{server_id}/voicechat")
async def voicechat_status(server_id: str) -> dict:
    """Simple Voice Chat on this server: installed or not, its UDP port, and
    the settings the Voice section offers."""
    from app import voicechat
    try:
        return await voicechat.status(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/voicechat")
async def voicechat_save(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    """Change Voice Chat's settings and/or its UDP port. `port: "auto"` picks
    a free one. Takes effect at the next start."""
    from app import voicechat
    port = body.get("port")
    values = body.get("values") if isinstance(body.get("values"), dict) else {}
    try:
        if port == "auto":
            # Forget the one it has, then take the lowest free one.
            await voicechat._store_port(server_id, None)
            out = await voicechat.configure(
                server_id, values, port=await voicechat.allocate(server_id))
        else:
            out = await voicechat.configure(
                server_id, values, port=int(port) if port not in (None, "") else None)
    except voicechat.VoiceChatError as e:
        raise HTTPException(e.status, str(e))
    except (TypeError, ValueError):
        raise HTTPException(400, "The voice port is a number.")
    except Exception as e:
        raise _err(e)
    await auth.audit(actor=request.state.user["username"], action="config.voicechat",
                     server_id=server_id,
                     detail=f"UDP {out.get('port')}; " + ", ".join(out.get("changed") or []),
                     ip=_client_ip(request))
    return out


@app.get("/api/instances/{server_id}/jar")
async def jar_status(server_id: str) -> dict:
    """The build this Paper/Purpur/Folia server runs and the newest one for
    its Minecraft version."""
    from app import jarupdates
    try:
        return await jarupdates.check(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/jar/update")
async def jar_update(server_id: str, request: Request, body: dict = Body(default={})) -> dict:
    """Back up, stop, swap the jar for the newest build, start again. A job."""
    from app import jarupdates
    try:
        info = await jarupdates.check(server_id)
    except Exception as e:
        raise _err(e)
    if not info["supported"]:
        raise HTTPException(400, info.get("reason") or "This server's jar is not updated here.")
    force = bool((body or {}).get("force"))
    if not info["update_available"] and not force:
        raise HTTPException(409, f"Already on the newest build ({info['current']}).")
    job = await _job_for("jar_update", f"Update {info['family']} to build {info['latest']}",
                         server_id)
    await registry.submit(job, "jar_update", server_id=server_id, force=force)
    await auth.audit(actor=request.state.user["username"], action="server.jar_update",
                     server_id=server_id,
                     detail=f"{info['family']} {info['current'] or '?'} -> {info['latest']}",
                     ip=_client_ip(request))
    return {"job_id": job.id, **info}


@app.get("/api/instances/{server_id}/worldbackups/settings")
async def world_backup_settings(server_id: str) -> dict:
    from app import worldbackups
    try:
        return await worldbackups.settings(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/worldbackups/settings")
async def save_world_backup_settings(server_id: str, body: dict = Body(...)) -> dict:
    """{keep, exclude, compress, before_risky} -- any of them."""
    from app import worldbackups
    try:
        return await worldbackups.save_settings(server_id, body)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/worldbackups/{snapshot_id}/restore")
async def restore_world_backup(server_id: str, snapshot_id: str, request: Request,
                               body: dict = Body(default={})) -> dict:
    """Make the server folder exactly this backup. The server is stopped
    (and started again after, unless start_after is false); the world as it
    is now is backed up first. A job."""
    job = await _job_for("world_restore", f"Restore {snapshot_id}", server_id)
    await registry.submit(job, "world_restore", server_id=server_id, snapshot_id=snapshot_id,
                          start_after=(body or {}).get("start_after", True) is not False)
    await auth.audit(actor=request.state.user["username"], action="backup.restore",
                     server_id=server_id, detail=snapshot_id, ip=_client_ip(request))
    return {"job_id": job.id}


@app.delete("/api/instances/{server_id}/worldbackups/{snapshot_id}")
async def delete_world_backup(server_id: str, snapshot_id: str, request: Request) -> dict:
    from app import worldbackups
    try:
        await worldbackups.delete(server_id, snapshot_id)
    except Exception as e:
        raise _err(e)
    await auth.audit(actor=request.state.user["username"], action="backup.delete",
                     server_id=server_id, detail=snapshot_id, ip=_client_ip(request))
    return {"deleted": snapshot_id}


@app.get("/api/instances/{server_id}/worldbackups/{snapshot_id}/download")
async def download_world_backup(server_id: str, snapshot_id: str):
    """The backup as a zip, streamed from the node as it is built."""
    from app import worldbackups
    safe = re.sub(r"[^A-Za-z0-9._-]+", "", snapshot_id) or "backup"
    return StreamingResponse(worldbackups.stream(server_id, snapshot_id),
                             media_type="application/zip",
                             headers={"Content-Disposition":
                                      f'attachment; filename="{safe}.zip"'})


# --- scheduled tasks ---------------------------------------------------------


def _sched_err(e: Exception) -> HTTPException:
    from app import schedules
    if isinstance(e, schedules.ScheduleError):
        return HTTPException(400, str(e))
    if isinstance(e, LookupError):
        return HTTPException(404, str(e))
    return _err(e)


@app.get("/api/schedules/preview")
async def schedule_preview(cron: str, tz: str = "") -> dict:
    """The next five times a schedule would fire, for the form to show."""
    from app import schedules
    try:
        return {"cron": cron, "next": schedules.upcoming(cron, tz or None)}
    except Exception as e:
        raise _sched_err(e)


@app.get("/api/instances/{server_id}/schedules")
async def list_schedules(server_id: str) -> dict:
    from app import schedules
    return {"tasks": await schedules.list_for(server_id), "tz": config.SCHEDULE_TZ,
            "actions": list(schedules.ACTIONS)}


@app.post("/api/instances/{server_id}/schedules")
async def create_schedule(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    """{action, cron | parent+delay, name, command | message, tz, one_time,
    enabled}. A step with a parent runs `delay` seconds after it."""
    from app import schedules
    payload = {k: v for k, v in body.items() if k not in ("action", "cron", "enabled")}
    try:
        row = await schedules.create(server_id, action=str(body.get("action") or ""),
                                     cron=str(body.get("cron") or ""), payload=payload,
                                     enabled=body.get("enabled", True) is not False)
    except Exception as e:
        raise _sched_err(e)
    await auth.audit(actor=request.state.user["username"], action="schedule.create",
                     server_id=server_id, detail=f"{row['name']} ({row['action']}, "
                     f"{row['cron'] or 'after ' + str(row.get('parent'))})",
                     ip=_client_ip(request))
    return row


@app.post("/api/instances/{server_id}/schedules/preset")
async def preset_schedule(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    """One click: {preset: daily_restart, time: "05:00", warn: [5, 1], tz} |
    {preset: announce, cron, message} | {preset: backup_every, hours, keep}."""
    from app import schedules
    try:
        made = await schedules.preset(server_id, str(body.get("preset") or ""), body)
    except Exception as e:
        raise _sched_err(e)
    await auth.audit(actor=request.state.user["username"], action="schedule.create",
                     server_id=server_id, detail=f"preset {body.get('preset')}: "
                     f"{len(made)} step(s)", ip=_client_ip(request))
    return {"tasks": made}


@app.patch("/api/instances/{server_id}/schedules/{schedule_id}")
async def update_schedule(server_id: str, schedule_id: int, request: Request,
                          body: dict = Body(...)) -> dict:
    """{cron, action, enabled, payload: {...}} -- any of them."""
    from app import schedules
    try:
        row = await schedules.update_task(server_id, schedule_id, body)
    except Exception as e:
        raise _sched_err(e)
    await auth.audit(actor=request.state.user["username"], action="schedule.update",
                     server_id=server_id, detail=row["name"], ip=_client_ip(request))
    return row


@app.delete("/api/instances/{server_id}/schedules/{schedule_id}")
async def delete_schedule(server_id: str, schedule_id: int, request: Request) -> dict:
    """Delete a task and the steps chained after it."""
    from app import schedules
    try:
        gone = await schedules.remove(server_id, schedule_id)
    except Exception as e:
        raise _sched_err(e)
    await auth.audit(actor=request.state.user["username"], action="schedule.delete",
                     server_id=server_id, detail=f"{len(gone)} task(s)",
                     ip=_client_ip(request))
    return {"deleted": gone}


@app.post("/api/instances/{server_id}/schedules/{schedule_id}/run")
async def run_schedule_now(server_id: str, schedule_id: int, request: Request) -> dict:
    """Run a task now; its chained steps follow on their delays."""
    from app import schedules
    from app.db.models import Schedule
    async with db.session() as s:
        row = await s.get(Schedule, schedule_id)
    if row is None or row.server_id != server_id:
        raise HTTPException(404, "no such task")
    return await schedules.run_task(row, actor=request.state.user["username"])


_LIFECYCLE_KEYS = ("stop_command", "stop_timeout", "ignored_exits", "crash_restart",
                   "memory_guard")
# What a node does for a server that is almost out of memory
# (agent/memory.py): save and restart it, only say so, or nothing.
_MEMORY_GUARDS = ("restart", "warn", "off")


def _lifecycle_view(server: dict) -> dict:
    from app import heap as heaps
    lim = server.get("limits") or {}
    restart = lim.get("crash_restart")
    # A sold server comes back after a crash and is restarted before it
    # runs out, unless it says otherwise; one of the house's follows its
    # auto-start and is only warned. The node decides the same way.
    sold = heaps.sold(server)
    guard_default = "restart" if sold else "warn"
    guard = lim.get("memory_guard")
    return {"stop_command": lim.get("stop_command") or "stop",
            "stop_timeout": int(lim.get("stop_timeout") or config.AGENT_STOP_TIMEOUT),
            "ignored_exits": lim.get("ignored_exits", [0]),
            "crash_restart": (bool(server.get("auto_start")) or sold) if restart is None
            else bool(restart),
            "crash_restart_follows_autostart": restart is None,
            "memory_guard": guard if guard in _MEMORY_GUARDS else guard_default,
            "memory_guard_default": guard_default}


@app.get("/api/instances/{server_id}/lifecycle")
async def get_lifecycle(server_id: str) -> dict:
    """How this server stops, and what counts as a crash."""
    try:
        return _lifecycle_view(await engine.get_server(server_id))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/lifecycle")
async def set_lifecycle(server_id: str, body: dict = Body(...)) -> dict:
    """Stop command, seconds to save before a kill, exit codes that are a
    clean stop, restart-after-crash (null: follow auto-start) and what is
    done when it is almost out of memory (null: what its kind of server
    gets). Take effect at the next stop, exit or reading; nothing needs
    restarting."""
    fields: dict = {}
    if "stop_command" in body:
        cmd = str(body["stop_command"] or "stop").strip().lstrip("/")
        if len(cmd.splitlines()) != 1 or not 1 <= len(cmd) <= 64:
            raise HTTPException(400, "the stop command is one line, up to 64 characters")
        fields["stop_command"] = cmd
    if "stop_timeout" in body:
        try:
            seconds = int(body["stop_timeout"])
        except (TypeError, ValueError):
            raise HTTPException(400, "stop_timeout is a number of seconds")
        if not 10 <= seconds <= 1800:
            raise HTTPException(400, "stop_timeout is between 10 and 1800 seconds")
        fields["stop_timeout"] = seconds
    if "ignored_exits" in body:
        raw = body["ignored_exits"]
        items = raw if isinstance(raw, list) else str(raw or "").split(",")
        try:
            codes = sorted({int(str(c).strip()) for c in items if str(c).strip()})
        except ValueError:
            raise HTTPException(400, "exit codes are whole numbers, e.g. 0, 1")
        if any(not -255 <= c <= 255 for c in codes) or len(codes) > 16:
            raise HTTPException(400, "up to 16 exit codes between -255 and 255")
        fields["ignored_exits"] = codes
    if "crash_restart" in body:
        value = body["crash_restart"]
        if value is not None and not isinstance(value, bool):
            raise HTTPException(400, "crash_restart is true, false or null (follow auto-start)")
        fields["crash_restart"] = value
    if "memory_guard" in body:
        value = body["memory_guard"]
        if value is not None and value not in _MEMORY_GUARDS:
            raise HTTPException(400, "memory_guard is restart, warn, off or null "
                                     "(what this kind of server gets)")
        fields["memory_guard"] = value
    unknown = set(body) - set(_LIFECYCLE_KEYS)
    if unknown:
        raise HTTPException(400, f"unknown settings: {', '.join(sorted(unknown))}")
    try:
        await engine.update_server(server_id, {"limits": fields})
        return _lifecycle_view(await engine.get_server(server_id))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/autostart")
async def set_autostart(server_id: str, body: dict = Body(...)) -> dict:
    """Start this server by itself: when its node comes up (after a reboot or
    an agent update, through the boot queue) and again after a crash. Only
    one server on a port may; a second is refused, naming the first."""
    if not isinstance(body.get("enabled"), bool):
        raise HTTPException(400, "enabled must be true or false")
    try:
        await engine.update_server(server_id, {"auto_start": body["enabled"]})
        return {"auto_start": bool((await engine.get_server(server_id)).get("auto_start"))}
    except engine.EngineError as e:
        if e.status == 409 and isinstance(e.body, dict) and e.body.get("conflict"):
            return JSONResponse({"detail": str(e), "conflict": e.body["conflict"]},
                                status_code=409)
        raise _err(e)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/cpu")
async def set_cpu(server_id: str, body: dict = Body(...)) -> dict:
    """CPU weight under contention (`cpu_shares`, 1024 = an equal share) and
    optional pinning to cores (`cpuset`, e.g. "0-3"; blank for none). Both
    take effect at the next start."""
    import re as _re
    fields: dict = {}
    if "cpuset" in body:
        cpuset = str(body.get("cpuset") or "").replace(" ", "")
        if cpuset and not _re.fullmatch(r"\d{1,3}(-\d{1,3})?(,\d{1,3}(-\d{1,3})?)*", cpuset):
            raise HTTPException(400, "cores look like 0-3 or 0,2,4-5")
        fields["cpuset"] = cpuset
    if body.get("cpu_shares") is not None:
        try:
            fields["cpu_shares"] = max(2, min(262144, int(body["cpu_shares"])))
        except (TypeError, ValueError):
            raise HTTPException(400, "cpu_shares must be a number")
    try:
        server = await engine.get_server(server_id)
        limits = {**(server.get("limits") or {}), **fields}
        await engine.update_server(server_id, {"limits": limits})
        return {"cpuset": limits.get("cpuset") or "",
                "cpu_shares": int(limits.get("cpu_shares") or 1024),
                "restart_required": True}
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/optimize")
async def optimize_plan(server_id: str) -> dict:
    try:
        return await optimizer.build_plan(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/optimize")
async def optimize_apply(server_id: str, body: dict = Body(...)) -> dict:
    try:
        return await optimizer.apply(server_id, body)
    except Exception as e:
        raise _err(e)


# --- AI assistant ------------------------------------------------------


@app.get("/api/ai/status")
async def ai_status() -> dict:
    return await ai.status()


# --- the fleet: racks, and who ran when ---------------------------------

async def _known_ids() -> set[str] | None:
    """Every server id the engine currently reports, or None if it cannot say.

    None rather than an empty set on failure, and the difference matters:
    an empty set means "there are no servers", which would strip every
    assignment out of the answer and make the racks look wiped. None means
    "do not filter", so an unreachable node leaves the layout alone.
    """
    try:
        return {s.get("server_id") for s in await engine.list_servers()}
    except Exception:
        return None


@app.get("/api/fleet/groups")
async def fleet_groups() -> dict:
    return fleetgroups.document(await _known_ids())


@app.post("/api/fleet/groups")
async def fleet_group_save(body: dict = Body(...)) -> dict:
    try:
        return await fleetgroups.save_group(
            body.get("id"), body.get("name") or "", body.get("motif"),
            await _known_ids())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/fleet/groups/{group_id}")
async def fleet_group_delete(group_id: str) -> dict:
    return await fleetgroups.delete_group(group_id, await _known_ids())


@app.post("/api/fleet/groups/plan")
async def fleet_group_plan(body: dict = Body(...)) -> dict:
    groups = body.get("groups")
    if not isinstance(groups, list):
        raise HTTPException(status_code=400, detail="groups must be a list")
    return await fleetgroups.plan(groups, await _known_ids())


@app.post("/api/fleet/assign")
async def fleet_assign(body: dict = Body(...)) -> dict:
    ids = body.get("server_ids")
    if not isinstance(ids, list):
        raise HTTPException(status_code=400, detail="server_ids must be a list")
    try:
        return await fleetgroups.assign([str(i) for i in ids],
                                  body.get("group_id") or None,
                                  await _known_ids())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/fleet/seen")
async def fleet_seen(request: Request, body: dict = Body(...)) -> dict:
    """Record what the fleet poll just observed.

    The browser reports what it SAW; the timestamp is taken here, from the
    server's clock, so a client with a wrong clock cannot poison the
    ordering the rail sorts on.
    """
    items = body.get("items")
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items must be a list")
    # About the servers this account can see, and back with only those: the
    # record holds names, and it used to go out whole to anybody signed in.
    user = request.state.user
    known = await _known_ids()

    def mine(sid: str) -> bool:
        return (known is None or sid in known) and auth.in_scope(user, sid, _rack_of)

    items = [i for i in items if isinstance(i, dict)
             and mine(str(i.get("server_id") or "").strip())]
    seen = await fleetgroups.observe(items, bool(body.get("full")))
    return {**seen, "servers": {k: v for k, v in seen["servers"].items() if mine(k)}}


# --- the AI, as a quiet assistant to the tuner --------------------------

@app.get("/api/ai/tuning")
async def ai_tuning() -> dict:
    return ai.tuning_settings()


@app.post("/api/ai/tuning")
async def ai_tuning_set(body: dict = Body(...)) -> dict:
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled must be true or false")
    return ai.set_tuning_enabled(enabled)


@app.post("/api/instances/{sid}/optimize/advice")
async def optimize_advice(sid: str, body: dict = Body(default={})) -> dict:
    """The tuning plan, improved by the model when that is switched on.

    Always answers. If the AI is off, unconfigured, slow or talking
    nonsense, this is the deterministic optimiser's plan and says so in
    its `source` -- see optimizer.advise.
    """
    try:
        return await optimizer.advise(sid, refresh=bool(body.get("refresh")))
    except Exception as e:
        raise _err(e)


# --- one mod or plugin, in full -----------------------------------------

@app.get("/api/mods/{source}/{project_id}/detail")
async def mod_detail(source: str, project_id: str) -> dict:
    """Everything the project's own page shows, for the detail popup."""
    try:
        if source == "modrinth":
            return await modrinth.project_detail(project_id)
        if source == "curseforge":
            return await curseforge.project_detail(int(project_id))
    except ValueError:
        raise HTTPException(status_code=400, detail="bad project id")
    except Exception as e:
        raise _err(e)
    raise HTTPException(status_code=404, detail=f"unknown source {source!r}")


@app.post("/api/ai/warm")
async def ai_warm() -> dict:
    """Preload the model so the first real question is not stuck behind it."""
    return await ai.warm()


@app.post("/api/instances/{server_id}/ai/analyse")
async def ai_analyse(server_id: str, body: dict = Body(default={})) -> dict:
    """Ask the local model to explain a failure and propose a plan.

    It only ever proposes: every action comes back for the user to approve,
    and destructive ones are flagged so the UI can ask twice.
    """
    job = await _job_for("ai", "AI analysis", server_id)

    async def run(j) -> dict:
        j.set_step("Gathering evidence", 8)
        quick = await diagnostics.quick_check(server_id)
        j.set_step("Reading logs", 16)
        logs = await diagnostics.analyse_logs(server_id)
        j.set_step("Listing mods", 24)
        listing = await modmgr.list_mods(server_id)
        instance = {
            "minecraft": quick.get("minecraft") or listing.get("minecraft"),
            "loader": quick.get("loader") or listing.get("loader"),
            "pack": quick.get("pack") or listing.get("pack"),
            "mod_count": listing.get("count"),
        }
        findings = (quick.get("findings") or []) + logs["findings"]
        j.log_line(
            f"Evidence: {len(findings)} findings, {listing.get('count', 0)} mods, "
            f"{'crash report + ' if logs.get('crash_tail') else ''}"
            f"{'log' if logs.get('log_tail') else 'no log'}"
        )

        # On a CPU-only host the model spends a while reading the prompt
        # before producing anything. Naming that phase matters: otherwise the
        # first stretch looks identical to a hang.
        j.set_step("Model is reading the evidence", 35)
        started = time.time()
        first_token = {"seen": False}

        def on_token(piece: str) -> None:
            if not first_token["seen"]:
                first_token["seen"] = True
                j.log_line(
                    f"Model started writing after {time.time() - started:.0f}s"
                )
                j.set_step("Writing analysis", 55)
            j.stream_chunk(piece)
            elapsed = time.time() - started
            # Creep the bar toward 90% so it always looks alive.
            j.percent = min(90.0, 55 + elapsed * 0.8)

        result = await ai.analyse(
            instance=instance,
            findings=findings,
            log_tail=logs.get("log_tail", ""),
            crash_tail=logs.get("crash_tail", ""),
            mods=listing.get("mods", []),
            question=body.get("question", ""),
            on_token=on_token,
        )
        j.stream_chunk("", flush=True)
        j.log_line(f"Model finished in {time.time() - started:.0f}s")
        j.set_step("Done", 100)
        return result

    registry.start(job, run)
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/ai/apply")
async def ai_apply(server_id: str, body: dict = Body(...)) -> dict:
    """Execute AI-proposed actions the user has explicitly approved.

    The action list is re-validated here rather than trusted from the client,
    so a stale or tampered proposal cannot do anything the normal endpoints
    would not allow.
    """
    actions = body.get("actions") or []
    if not isinstance(actions, list) or not actions:
        raise HTTPException(400, "no actions supplied")
    if not body.get("confirmed"):
        raise HTTPException(400, "actions must be explicitly confirmed")

    listing = await modmgr.list_mods(server_id)
    known = {m["file"] for m in listing.get("mods", [])}
    plan = ai.validate_plan({"actions": actions}, known)
    applied, failed = await _apply_actions(server_id, plan["actions"])
    return {"applied": applied, "failed": failed,
            "rejected": plan.get("rejected", [])}


@app.get("/api/instances/{server_id}/crash-review")
async def crash_review(server_id: str) -> dict:
    """Which mods does the crash log blame? Deterministic, no model needed."""
    try:
        return await diagnostics.crash_review(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/ai/crash-review")
async def ai_crash_review(server_id: str) -> dict:
    """Read the whole crash log and name the mods that caused the crash.

    The regex pass runs first and is handed to the model as evidence, so the
    two halves of the answer can never contradict each other -- and if the
    model is unreachable, the deterministic culprits are still returned.
    """
    job = await _job_for("ai_crash", "Crash review", server_id)

    async def run(j) -> dict:
        j.set_step("Reading the crash report", 8)
        context = await diagnostics.read_crash_context(server_id)
        j.set_step("Listing mods", 18)
        listing = await modmgr.list_mods(server_id)
        mods = listing.get("mods", [])

        combined = "\n".join(
            t for t in (context["crash_text"], context["log_text"]) if t
        )
        found = diagnostics.attribute_crash(combined, [m["file"] for m in mods]) \
            if combined else []
        quick = await diagnostics.quick_check(server_id)
        findings = (quick.get("findings") or []) + (
            diagnostics.scan_text(combined) if combined else []
        )

        if not context["has_logs"]:
            j.set_step("No logs to read", 100)
            return {
                "available": True, "ok": True, "kind": "crash_review",
                "no_logs": True, "culprits": [], "actions": [],
                "summary": "This instance has produced no log and no crash "
                           "report at all. That is itself the finding: the "
                           "server was rejected before the JVM started, which "
                           "means the EULA gate, the Java version, or memory.",
                "confidence": "medium", "findings": findings,
            }

        j.log_line(
            f"Crash report {context['crash_path'] or '(none)'}, "
            f"log {context['log_path'] or '(none)'}, "
            f"{len(combined):,} characters, {len(mods)} jars installed"
        )
        if found:
            j.log_line(
                "The log itself points at: "
                + ", ".join(f"{c['file']} ({c['confidence']})" for c in found[:5])
            )

        j.set_step("Model is reading the crash report", 35)
        started = time.time()
        first = {"seen": False}

        def on_token(piece: str) -> None:
            if not first["seen"]:
                first["seen"] = True
                j.set_step("Writing the review", 55)
                j.log_line(f"Model started writing after "
                           f"{time.time() - started:.0f}s")
            j.stream_chunk(piece)
            j.percent = min(90.0, 55 + (time.time() - started) * 0.8)

        result = await ai.review_crash(
            instance={
                "minecraft": quick.get("minecraft") or listing.get("minecraft"),
                "loader": quick.get("loader") or listing.get("loader"),
                "pack": quick.get("pack") or listing.get("pack"),
            },
            mods=mods,
            crash_text=context["crash_text"],
            log_text=context["log_text"],
            findings=findings,
            crash_path=context["crash_path"],
            log_path=context["log_path"],
            attributed=found,
            on_token=on_token,
        )
        j.stream_chunk("", flush=True)

        # Merge the two views. The log's own attributions are facts, so they
        # lead; the model's are added where it saw something the patterns
        # did not, and marked as such.
        merged = {c["file"]: {**c, "from": "log"} for c in found}
        for c in result.get("culprits", []):
            if c["file"] in merged:
                merged[c["file"]]["model_why"] = c["why"]
            else:
                merged[c["file"]] = {**c, "from": "model", "score": 30,
                                     "reasons": [c["why"]]}
        result["culprits"] = sorted(
            merged.values(), key=lambda c: -c.get("score", 0)
        )
        result["findings"] = findings
        result["crash_path"] = context["crash_path"]
        result["log_path"] = context["log_path"]
        j.set_step("Done", 100)
        return result

    registry.start(job, run)
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/ai/autofix")
async def ai_autofix(server_id: str, body: dict = Body(default={})) -> dict:
    """Review the instance and apply the reversible fixes without asking again.

    "Fix it" is the request; this is the whole of the consent. It is still
    bounded: only actions that can be undone from the Mods tab are applied,
    and deleting a jar never is unless `allow_destructive` is set explicitly.
    Everything held back comes home in `held` for the user to approve.
    """
    allow_destructive = bool(body.get("allow_destructive"))
    job = await _job_for("ai_fix", "AI auto-fix", server_id)

    async def run(j) -> dict:
        j.set_step("Gathering evidence", 6)
        quick = await diagnostics.quick_check(server_id)
        logs = await diagnostics.analyse_logs(server_id)
        listing = await modmgr.list_mods(server_id)
        mods = listing.get("mods", [])
        context = await diagnostics.read_crash_context(server_id)
        combined = "\n".join(
            t for t in (context["crash_text"], context["log_text"]) if t
        )
        findings = (quick.get("findings") or []) + logs["findings"]

        j.set_step("Model is reviewing the instance", 25)
        started = time.time()

        def on_token(piece: str) -> None:
            j.stream_chunk(piece)
            j.percent = min(70.0, 25 + (time.time() - started) * 0.8)

        if context["crash_text"]:
            plan = await ai.review_crash(
                instance={"minecraft": quick.get("minecraft"),
                          "loader": quick.get("loader"),
                          "pack": quick.get("pack")},
                mods=mods, crash_text=context["crash_text"],
                log_text=context["log_text"], findings=findings,
                crash_path=context["crash_path"], log_path=context["log_path"],
                attributed=diagnostics.attribute_crash(
                    combined, [m["file"] for m in mods]) if combined else [],
                on_token=on_token,
            )
        else:
            plan = await ai.analyse(
                instance={"minecraft": quick.get("minecraft"),
                          "loader": quick.get("loader"),
                          "pack": quick.get("pack"),
                          "mod_count": listing.get("count")},
                findings=findings, log_tail=logs.get("log_tail", ""),
                crash_tail=logs.get("crash_tail", ""), mods=mods,
                question=body.get("question", ""), on_token=on_token,
            )
        j.stream_chunk("", flush=True)

        if not plan.get("ok"):
            return {**plan, "applied": [], "held": [], "failed": []}

        auto, held = ai.split_auto_actions(
            plan, allow_destructive=allow_destructive
        )
        if not auto:
            j.log_line("Nothing here can be fixed automatically.")
            j.set_step("Done", 100)
            return {**plan, "applied": [], "held": held, "failed": []}

        j.set_step(f"Applying {len(auto)} fix(es)", 78)
        applied, failed = await _apply_actions(server_id, auto, job=j)
        j.set_step("Done", 100)
        return {**plan, "applied": applied, "held": held, "failed": failed,
                "auto_applied": True}

    registry.start(job, run)
    return {"job_id": job.id}


async def _apply_actions(server_id: str, actions: list[dict], job=None
                         ) -> tuple[list[dict], list[dict]]:
    """Execute a validated action list. Shared by /ai/apply and /ai/autofix."""
    # The assistant's plan is the change a user is least able to predict and
    # least able to reverse from memory, so it always gets a snapshot -- even
    # a one-mod plan, unlike a hand-driven toggle.
    if actions:
        snap = await backups.snapshot(
            server_id,
            "before the assistant applied "
            + ", ".join(a["action"] for a in actions[:4])
            + (f" and {len(actions) - 4} more" if len(actions) > 4 else ""))
        if job and snap.get("saved"):
            job.log_line(f"Snapshot {snap['id']} taken -- this is reversible "
                         "from the server's Backups list")
    applied, failed = [], []
    for action in actions:
        name, args = action["action"], action["args"]
        try:
            if name == "accept_eula":
                await engine.write_file(server_id, "eula.txt", engine.EULA_ACCEPTED)
                detail = "eula.txt rewritten as eula=true"
            elif name == "set_java":
                result = await engine.set_runtime(server_id, args["minecraft"])
                detail = f"Java {result.get('java_major', '?')} selected"
            elif name == "set_ram":
                await optimizer.apply(server_id, {"heap_gb": args["max_gb"],
                                                  "flags": []})
                detail = f"heap set to {args['max_gb']:g} GB"
            elif name == "disable_mods":
                for f in args["files"]:
                    await modmgr.set_enabled(server_id, f, False)
                detail = "disabled " + ", ".join(args["files"])
            elif name == "delete_mods":
                await modmgr.delete_mods(server_id, args["files"])
                detail = "deleted " + ", ".join(args["files"])
            elif name == "edit_property":
                await optimizer.apply(
                    server_id, {"properties": {args["key"]: args["value"]}})
                detail = f"{args['key']} = {args['value']}"
            else:
                # install_mod / switch_mod_version / inspect_config need a
                # choice of project and version, so they are handed back to
                # the UI rather than guessed at here.
                failed.append({"action": name,
                               "error": "needs to be completed in the UI"})
                continue
            applied.append({"action": name, "args": args, "detail": detail})
            if job:
                job.log_line(f"Applied {name}: {detail}")
        except Exception as e:
            failed.append({"action": name, "error": str(e)})
            if job:
                job.log_line(f"{name} failed: {e}", "error")
    return applied, failed


@app.get("/api/ai/endpoints")
async def ai_endpoints() -> dict:
    """Which Ollama endpoints exist and which one is in use."""
    return {"items": ai.endpoints(), "active": ai.current_endpoint()}


@app.post("/api/ai/endpoint")
async def ai_set_endpoint(body: dict = Body(...)) -> dict:
    """Switch endpoints. The choice is remembered across restarts."""
    try:
        url = ai.set_endpoint(body.get("url") or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"active": url, "items": ai.endpoints(), "status": await ai.status()}


# --- the client-only allow / block list --------------------------------
#
# Two directions, one list. "This mod is fine on a server whatever the check
# says" and "this mod is client-only whatever it claims" are both decisions
# only the operator can make, and both have to survive a version bump.


@app.get("/api/whitelist")
async def whitelist_list(server_id: str | None = None,
                         verdict: str | None = None) -> dict:
    """Every decision the operator has recorded about the review."""
    return {
        "items": whitelist.items(server_id=server_id, verdict=verdict),
        "counts": {
            "allow": len(whitelist.items(verdict=whitelist.ALLOW)),
            "block": len(whitelist.items(verdict=whitelist.BLOCK)),
        },
        "verdicts": [whitelist.ALLOW, whitelist.BLOCK],
    }


@app.post("/api/whitelist")
async def whitelist_add(body: dict = Body(...)) -> dict:
    file_name = (body.get("file") or body.get("file_name") or "").strip()
    if not (file_name or body.get("mod_id") or body.get("project_id")):
        raise HTTPException(
            400, "a file name, mod id or project id is required")
    try:
        return await whitelist.add(
            file_name,
            name=body.get("name") or "",
            reason=body.get("reason") or "",
            verdict=(body.get("verdict") or whitelist.ALLOW),
            scope=body.get("scope") or whitelist.GLOBAL,
            mod_id=body.get("mod_id"),
            project_id=body.get("project_id"),
            source=body.get("source"),
            evidence=body.get("evidence") or [],
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/whitelist/{key}")
async def whitelist_remove(key: str, scope: str | None = None) -> dict:
    return {"removed": await whitelist.remove(key, scope=scope)}


@app.post("/api/whitelist/clear")
async def whitelist_clear(body: dict = Body(default={})) -> dict:
    return {"removed": await whitelist.clear(scope=body.get("scope"))}


@app.get("/api/whitelist/export")
async def whitelist_export() -> dict:
    """The whole list, for backing up or moving between installs."""
    return whitelist.export()


@app.post("/api/whitelist/import")
async def whitelist_import(body: dict = Body(...)) -> dict:
    try:
        return await whitelist.import_entries(body.get("payload") or body,
                                        replace=bool(body.get("replace")))
    except Exception as e:
        raise _err(e)


@app.post("/api/whitelist/check")
async def whitelist_check(body: dict = Body(...)) -> dict:
    """What the list currently says about one jar. Drives the row's badge."""
    entry = whitelist.decide(
        body.get("file") or "", mod_id=body.get("mod_id"),
        project_id=body.get("project_id"), server_id=body.get("server_id"))
    return {"entry": entry, "verdict": (entry or {}).get("verdict")}


@app.get("/api/ai/models")
async def ai_models() -> dict:
    """What the configured Ollama endpoint has, and what we are using."""
    return await ai.status()


@app.post("/api/ai/pull")
async def ai_pull(body: dict = Body(default={})) -> dict:
    """Ask the Ollama host to fetch a model. Explicit, never automatic."""
    model = (body.get("model") or ai.AI_MODEL).strip()
    job = registry.create("ai_pull", f"Pull {model}")

    async def run(j) -> dict:
        def progress(chunk: dict) -> None:
            total, done = chunk.get("total"), chunk.get("completed")
            if total and done:
                j.set_step(f"{chunk.get('status', 'downloading')} "
                           f"({done / total * 100:.0f}%)", done / total * 100)
            elif chunk.get("status"):
                j.set_step(chunk["status"])

        result = await ai.pull_model(model, on_progress=progress)
        if not result.get("ok"):
            raise RuntimeError(result.get("error", "pull failed"))
        j.log_line(f"{model} is now available on {ai.current_endpoint()}")
        return result

    registry.start(job, run)
    return {"job_id": job.id}


@app.get("/api/instances/{server_id}/mods/dependencies")
async def mod_dependencies(server_id: str) -> dict:
    """Which mods pulled in which -- the Mods tab's dependency view."""
    try:
        return await modmgr.dependency_map(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/fix/versions")
async def fix_versions(server_id: str, body: dict = Body(...)) -> dict:
    """Find compatible replacements for mods on the wrong game version."""
    _text_fields(body, lists=("files",))
    try:
        return await diagnostics.suggest_compatible_versions(
            server_id, body.get("files") or []
        )
    except Exception as e:
        raise _err(e)


async def _reachable(request: Request, server_id: str, permission: str) -> None:
    """A server named in a request's body gets what the guard gives one
    named in a path: the wall (app/wall.py), the account's scope, and the
    permission on that server. Refused the way the guard refuses."""
    user = request.state.user
    if not await wall.allows(_door(request), user, server_id) \
            or not auth.in_scope(user, server_id, _rack_of):
        await auth.audit(actor=user["username"], action="denied.scope",
                         detail=f"{request.method} {request.url.path} named a "
                                "server out of reach",
                         ip=_client_ip(request), ok=False)
        raise HTTPException(404, "Not found.")
    if not auth.may(user, permission, server_id):
        raise HTTPException(
            403, f"You do not have permission to do that ({permission}).")


async def _creation(request: Request, body: dict) -> dict:
    """What every route that makes a server passes down with it: who asked
    (so the server is theirs from the moment it exists, app/ownership.py),
    the rack they named, the total memory if they fixed one, and the address
    players join by.

    `memory_gb` is validated here rather than in the job: a number that is
    not a number is a 400 for the person who typed it, not a failed install
    they find out about a minute later.
    """
    user = getattr(request.state, "user", None) or {}
    out: dict = {"created_by": user.get("username")}
    if body.get("rack_id"):
        out["rack_id"] = str(body["rack_id"])[:64]
    if body.get("memory_gb") not in (None, ""):
        try:
            gb = float(body["memory_gb"])
        except (TypeError, ValueError):
            raise HTTPException(400, "memory_gb is a number of gigabytes")
        if not 1 <= gb <= 1024:
            raise HTTPException(400, "memory_gb is between 1 and 1024")
        out["memory_gb"] = gb
    if body.get("join_address"):
        from app import addresses
        try:
            out["join_address"] = addresses.clean(body["join_address"])
        except ValueError as e:
            raise HTTPException(400, str(e))
    # An account with a limit on what it may own hears about it now. The job
    # checks again with the real size (a pack that sizes itself is not known
    # here), so this is the early answer, not the only one.
    from app import ownership
    try:
        asked = out.get("memory_gb") or body.get("mem_max") or 0
        await ownership.check_quota(out["created_by"],
                                    memory_mb=int(float(asked) * 1024))
    except ownership.QuotaExceeded as e:
        raise HTTPException(409, str(e))
    except (TypeError, ValueError):
        pass
    return out


@app.post("/api/install/modpack")
async def install_modpack(request: Request, body: dict = Body(...)) -> dict:
    ref = _pack_ref(body)
    default_name = (
        "Imported modpack" if "upload_id" in ref else f"Modpack {ref.get('mod_id')}"
    )
    name = body.get("server_name") or default_name
    target = body.get("server_id")
    if target is not None:
        # Over a server that already exists: the same questions the guard
        # asks of a server named in a path, since this one is named in the
        # body and the guard never saw it.
        target = str(target)
        await _reachable(request, target, "mods.manage")
    made_by = await _creation(request, body)
    job = registry.create(
        "install", f"Install {name}",
        server_id=target, server_name=await _instance_name(target) or name,
    )
    await registry.submit(
        job, "install_modpack",
        **dict(
            **ref,
            server_name=name,
            port=int(body.get("port", 25565)),
            mem_min=body.get("mem_min"),
            mem_max=body.get("mem_max"),
            prefer_server_pack=bool(body.get("prefer_server_pack", True)),
            skip_client_only=bool(body.get("skip_client_only", True)),
            motd=body.get("motd"),
            existing_server_id=target,
            exclude_files=body.get("exclude_files"),
            disable_files=body.get("disable_files"),
            client_reasons=body.get("client_reasons"),
            optimize=bool(body.get("optimize", True)),
            boot_check=bool(body.get("boot_check", True)),
            **made_by,
        ),
    )
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/switch-pack-version")
async def switch_pack_version(server_id: str, body: dict = Body(...)) -> dict:
    ref = _pack_ref(body)
    await backups.snapshot(server_id, "before switching pack version")
    job = await _job_for("switch", "Switch pack version", server_id)
    await registry.submit(
        job, "switch_pack_version",
        **dict(
            server_id=server_id,
            **ref,
            prefer_server_pack=bool(body.get("prefer_server_pack", True)),
            skip_client_only=bool(body.get("skip_client_only", True)),
            keep_world=bool(body.get("keep_world", True)),
            exclude_files=body.get("exclude_files"),
            disable_files=body.get("disable_files"),
            client_reasons=body.get("client_reasons"),
        ),
    )
    return {"job_id": job.id}


# --- creating an instance from nothing ---------------------------------


@app.get("/api/loaders")
async def loader_catalogue() -> dict:
    """What can be created, and which Minecraft versions each one has.

    Straight from each loader's own project: a version is offered exactly
    when its project publishes a build for it.
    """
    try:
        return {"items": await loaders.catalogue()}
    except Exception as e:
        raise _err(e)


@app.get("/api/loaders/{family}/versions")
async def loader_versions(family: str) -> dict:
    try:
        return {"family": loaders.family_of(family),
                "items": await loaders.versions_for(family),
                "mod_directory": loaders.mod_directory(family),
                "takes_plugins": loaders.takes_plugins(family)}
    except Exception as e:
        raise _err(e)


@app.post("/api/provision/server")
async def provision_server(request: Request, body: dict = Body(...)) -> dict:
    """Create an empty instance: a loader, a version, an empty mod folder."""
    name = (body.get("name") or body.get("server_name") or "").strip()
    if not name:
        raise HTTPException(400, "a server name is required")
    loader = (body.get("loader") or "").strip()
    mc = (body.get("minecraft") or "").strip()
    if not loader or not mc:
        raise HTTPException(400, "loader and minecraft are both required")

    made_by = await _creation(request, body)
    job = registry.create("provision", f"Create {name}", server_name=name)
    await registry.submit(job, "create_server", **dict(
        name=name, loader=loader, mc_version=mc,
        port=int(body.get("port", 25565)),
        mem_min=body.get("mem_min"), mem_max=body.get("mem_max"),
        motd=body.get("motd"), optimize=bool(body.get("optimize", True)),
        difficulty=body.get("difficulty"), gamemode=body.get("gamemode"),
        max_players=body.get("max_players"),
        online_mode=bool(body.get("online_mode", True)),
        seed_mods=body.get("seed_mods") or [],
        **made_by,
    ))
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/loader/reinstall")
async def loader_reinstall(server_id: str) -> dict:
    """Retry the loader on an instance that was left without one.

    The only recovery an interrupted create used to have was "delete it and
    start again", which throws away the port, the name and anything already
    uploaded.
    """
    job = await _job_for("loader", "Reinstall loader", server_id)
    await registry.submit(job, "reinstall_loader", server_id=server_id)
    return {"job_id": job.id}


# --- the file manager --------------------------------------------------


@app.get("/api/instances/{server_id}/files")
async def files_browse(server_id: str, path: str = ".") -> dict:
    try:
        return await files.browse(server_id, path)
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/files/read")
async def files_read(server_id: str, path: str = Query(...)) -> dict:
    try:
        return await files.read_text(server_id, path)
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


def _keeps_undo(request: Request) -> bool:
    """Whether this process keeps undo copies (app/backups.py) for a change.
    Not at the console: the public process's disk is memory, and a customer's
    undo is their world backups."""
    return _door(request) != surfaces.CONSOLE


@app.post("/api/instances/{server_id}/files/write")
async def files_write(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    _text_fields(body, "path", "content")
    path = body.get("path") or ""
    try:
        # The bytes that were there are the one thing no catalogue can hand
        # back, so they are kept before they are replaced.
        snap = None
        try:
            if _keeps_undo(request):
                before = await files.read_text(server_id, path)
                snap = await backups.snapshot(
                    server_id, f"before editing {path}",
                    files={path: (before.get("content") or "").encode()})
        except Exception:
            pass
        result = await files.write_text(
            server_id, path, body.get("content") or "",
            allow_world=bool(body.get("allow_world")))
        return {**result, "snapshot": (snap or {}).get("id")}
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/files/create")
async def files_create(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "parent", "name")
    try:
        return await files.create(server_id, body.get("parent") or ".",
                                  body.get("name") or "",
                                  bool(body.get("directory")))
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/files/rename")
async def files_rename(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "path", "new_name")
    try:
        return await files.rename(server_id, body.get("path") or "",
                                  body.get("new_name") or "")
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/files/delete")
async def files_delete(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    _text_fields(body, "path", lists=("paths",))
    paths = body.get("paths") or ([body["path"]] if body.get("path") else [])
    try:
        # A delete is the one file operation with no undo, so the server's
        # mod state is snapshotted first whenever more than one thing is
        # going.
        if len(paths) > 1 and _keeps_undo(request):
            try:
                await backups.snapshot(server_id,
                                       f"before deleting {len(paths)} files")
            except Exception:
                pass
        return await files.delete(server_id, paths,
                                  allow_world=bool(body.get("allow_world")))
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/files/upload")
async def files_upload(server_id: str, folder: str = Query("."),
                       file: UploadFile = File(...)) -> dict:
    """Spooled to disk, then streamed to the node.

    Reading the upload into memory would cost its full size at once, and this
    container is capped at 1 GB -- a 400 MB world zip would not fail, it
    would get the process killed with nothing in the log.
    """
    async def chunks():
        while True:
            chunk = await file.read(4 * 1024 * 1024)
            if not chunk:
                return
            yield chunk

    try:
        return await files.upload_stream(
            server_id, folder, file.filename or "upload.bin", chunks())
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)
    finally:
        await file.close()


@app.post("/api/instances/{server_id}/files/upload-stream")
async def files_upload_stream(server_id: str, request: Request, folder: str = Query("."),
                              name: str = Query(...)) -> dict:
    """An upload as the request's own body (not a form), written to the node
    as it arrives: nothing is held here but the chunk in hand. The console's
    upload: its process has no disk to spool a form's file to."""
    user = request.state.user
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > files.MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"that file is larger than the "
                                 f"{files.MAX_UPLOAD_BYTES // 1024 ** 2} MB upload limit")
    async with selfserve.Uploading(user["username"]) as room:
        if not room:
            raise HTTPException(429, "Wait for your other uploads to finish first.")
        try:
            return await files.upload_direct(server_id, folder, name, request.stream())
        except files.FileError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise _err(e)


@app.post("/api/instances/{server_id}/files/move")
async def files_move(server_id: str, body: dict = Body(...)) -> dict:
    """{paths, dest}: into another folder of the server."""
    _text_fields(body, "dest", lists=("paths",))
    try:
        return await files.move(server_id, body.get("paths") or [], body.get("dest") or ".",
                                allow_world=bool(body.get("allow_world")))
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/files/compress")
async def files_compress(server_id: str, body: dict = Body(...)) -> dict:
    """{paths, name, folder}: one .zip of them, made on the machine."""
    _text_fields(body, "name", "folder", lists=("paths",))
    try:
        return await files.compress(server_id, body.get("paths") or [],
                                    body.get("name") or "archive.zip",
                                    body.get("folder") or ".")
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/files/download")
async def files_download(server_id: str, path: str = Query(...)):
    """Streamed straight through, so a 4 GB region file costs no memory."""
    try:
        stream, name = files.download(server_id, path)
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)
    safe = re.sub(r'[^A-Za-z0-9._ -]+', "_", name) or "download"
    return StreamingResponse(
        stream, media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )


@app.post("/api/instances/{server_id}/files/extract")
async def files_extract(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "path")
    try:
        return await files.extract(server_id, body.get("path") or "")
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/files/search")
async def files_search(server_id: str, q: str = Query(...),
                       root: str = ".") -> dict:
    try:
        return await files.search(server_id, q, root)
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.get("/api/instances/{server_id}/files/usage")
async def files_usage(server_id: str) -> dict:
    try:
        return await files.usage(server_id)
    except files.FileError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


# --- players -----------------------------------------------------------


@app.get("/api/instances/{server_id}/players")
async def players_list(server_id: str) -> dict:
    try:
        return await players.snapshot(server_id)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/players/action")
async def players_action(server_id: str, body: dict = Body(...)) -> dict:
    """One action on one player, routed by whether the server is running."""
    _text_fields(body, "action", "name", "reason", "ip")
    level = body.get("level", 4)
    if isinstance(level, str) and level.isascii() and level.isdigit() and len(level) < 4:
        level = int(level)
    if isinstance(level, bool) or not isinstance(level, int):
        raise HTTPException(status_code=400, detail="level has to be a number.")
    action = (body.get("action") or "").strip()
    name = body.get("name") or ""
    reason = body.get("reason") or ""
    try:
        if action == "op":
            return await players.set_op(server_id, name, True,
                                        level=level)
        if action == "deop":
            return await players.set_op(server_id, name, False)
        if action == "whitelist":
            return await players.set_whitelist(server_id, name, True)
        if action == "unwhitelist":
            return await players.set_whitelist(server_id, name, False)
        if action == "ban":
            return await players.set_ban(server_id, name, True, reason=reason)
        if action == "pardon":
            return await players.set_ban(server_id, name, False)
        if action == "kick":
            return await players.kick(server_id, name, reason)
        if action == "ban-ip":
            return await players.set_ip_ban(server_id, body.get("ip") or "",
                                            True, reason=reason)
        if action == "pardon-ip":
            return await players.set_ip_ban(server_id, body.get("ip") or "",
                                            False)
        raise HTTPException(400, f"'{action}' is not a player action")
    except players.PlayerError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/players/bulk")
async def players_bulk(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "action", "reason", lists=("names",))
    try:
        return await players.bulk(server_id, body.get("action") or "",
                                  body.get("names") or [],
                                  reason=body.get("reason") or "")
    except players.PlayerError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/players/whitelist-mode")
async def players_whitelist_mode(server_id: str, body: dict = Body(...)) -> dict:
    try:
        if body.get("reload"):
            return await players.reload_whitelist(server_id)
        return await players.toggle_whitelist(server_id,
                                              bool(body.get("enabled")))
    except players.PlayerError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/players/note")
async def players_note(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "name", "note")
    try:
        return await players.set_note(server_id, body.get("name") or "",
                                      body.get("note") or "")
    except players.PlayerError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.get("/api/players/lookup")
async def players_lookup(name: str = Query(...), online_mode: bool = True) -> dict:
    """Resolve a username to a UUID before it is written anywhere."""
    try:
        return await players.resolve_profile(name, online_mode=online_mode)
    except players.PlayerError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


# --- plugins (Paper family, from Modrinth) -----------------------------


@app.get("/api/browse/plugins")
async def browse_plugins(q: str = "", family: str = "paper",
                         game_version: str | None = None,
                         category: str | None = None,
                         index: int = 0, page_size: int = 30,
                         sort: str = "relevance") -> dict:
    try:
        return await plugins.search(
            query=q, family=family, game_version=game_version,
            category=category, index=index, page_size=page_size, sort=sort)
    except plugins.PluginError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


@app.get("/api/plugins/meta")
async def plugins_meta() -> dict:
    return {"categories": plugins.CATEGORIES,
            "families": sorted(plugins.COMPATIBLE_LOADERS),
            "sorts": ["relevance", "downloads", "follows", "newest", "updated"]}


@app.get("/api/plugins/{project_id}/versions")
async def plugin_versions(project_id: str, family: str = "paper",
                          game_version: str | None = None) -> dict:
    try:
        return await plugins.versions(project_id, family=family,
                                      game_version=game_version)
    except Exception as e:
        raise _err(e)


@app.get("/api/plugins/starter")
async def plugins_starter(family: str = "paper",
                          game_version: str | None = None) -> dict:
    try:
        return await plugins.starter_pack(family=family,
                                          game_version=game_version)
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/plugins/resolve")
async def plugins_resolve(server_id: str, body: dict = Body(...)) -> dict:
    """Preview what installing a plugin would pull in, before committing."""
    _text_fields(body, "project_id", "family", "game_version")
    try:
        listing = await modmgr.list_mods(server_id, "plugins")
        installed = {m["file"].lower() for m in listing.get("mods", [])}
    except Exception:
        installed = set()
    manifest = await engine.read_manifest(server_id)
    try:
        return await plugins.resolve(
            str(body["project_id"]),
            family=body.get("family") or manifest.get("loader") or "paper",
            game_version=body.get("game_version") or manifest.get("minecraft"),
            installed=installed,
        )
    except plugins.PluginError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(400, "project_id is required")
    except Exception as e:
        raise _err(e)


@app.post("/api/instances/{server_id}/plugins/add")
async def plugins_add(server_id: str, body: dict = Body(...)) -> dict:
    if not body.get("project_id"):
        raise HTTPException(400, "project_id is required")
    manifest = await engine.read_manifest(server_id)
    job = await _job_for("plugin", f"Install {body.get('name') or 'plugin'}",
                         server_id)
    await registry.submit(job, "install_plugin", server_id=server_id, **dict(
        project_id=str(body["project_id"]),
        file_id=body.get("file_id"),
        family=body.get("family") or manifest.get("loader") or "paper",
        game_version=body.get("game_version") or manifest.get("minecraft"),
        with_dependencies=bool(body.get("with_dependencies", True)),
        skip_projects=body.get("skip_dependencies") or [],
    ))
    return {"job_id": job.id}


@app.get("/api/instances/{server_id}/plugins/audit")
async def plugins_audit(server_id: str) -> dict:
    """Open every jar in plugins/ and say what is wrong with it."""
    try:
        return await plugins.audit(server_id)
    except Exception as e:
        raise _err(e)


# --- the client-only scan on a live instance ---------------------------


@app.post("/api/instances/{server_id}/client-scan")
async def client_scan(server_id: str, directory: str = "mods") -> dict:
    """Re-run the client-only analysis over what is actually installed.

    The pre-install review only ever sees a pack at the moment it lands. This
    is the same detector pointed at the jars on disk now -- which is where it
    matters most, because that set includes hand-added jars, imports, and
    anything installed before these checks existed.
    """
    job = await _job_for("client_scan", "Client-only scan", server_id)
    await registry.submit(job, "client_scan", server_id=server_id,
                          directory=directory)
    return {"job_id": job.id}


@app.post("/api/instances/{server_id}/client-scan/apply")
async def client_scan_apply(server_id: str, body: dict = Body(...)) -> dict:
    _text_fields(body, "directory", lists=("files",))
    try:
        return await clientscan.apply_scan(
            server_id, body.get("files") or [],
            enabled=bool(body.get("enabled", False)),
            directory=body.get("directory", "mods"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise _err(e)


# --- jobs --------------------------------------------------------------


def _job_visible(user: dict, snap: dict, sold: set[str]) -> bool:
    """May this house account see this job at the panel.

    Never one that was started at another address: what a customer runs at
    the console, or the owner at config, is not the panel's. Of the panel's
    own, an admin sees all; anybody else sees what they started and what
    acts on a server they can reach -- a job's log names files and servers,
    and "Activity" used to show every one of them to every account.
    """
    if (snap.get("door") or "") not in auth.PANEL_LOG:
        return False
    if snap.get("server_id") and snap.get("server_id") in sold:
        # Something the house's own machinery ran on a sold server (a
        # schedule, a sweep): its title and log name the server, and the
        # wall (app/wall.py) does not have a way round it through "Activity".
        return False
    if user.get("role") == "admin":
        return True
    if snap.get("account") and snap.get("account") == user.get("username"):
        return True
    sid = snap.get("server_id")
    return bool(sid) and auth.in_scope(user, sid, _rack_of) \
        and auth.may(user, "server.view", sid)


async def _panel_job(request: Request, job_id: str) -> dict:
    snap = await registry.snapshot(job_id)
    sid = (snap or {}).get("server_id")
    sold = {sid} if sid and await wall.is_sold(sid) else set()
    if not snap or not _job_visible(request.state.user, snap, sold):
        raise HTTPException(404, "job not found")
    return snap


@app.get("/api/jobs")
async def list_jobs(request: Request) -> dict:
    user = request.state.user
    sold = await wall.sold_ids()
    return {"items": [j for j in await registry.list() if _job_visible(user, j, sold)]}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, request: Request) -> dict:
    return await _panel_job(request, job_id)


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request) -> dict:
    await _panel_job(request, job_id)
    return {"cancelled": await registry.cancel(job_id)}


def _job_stream(job_id: str) -> StreamingResponse:
    async def stream():
        async for payload in registry.follow(job_id):
            if payload is None:
                yield ": keepalive\n\n"
            else:
                yield f"data: {json.dumps(payload, default=str)}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str, request: Request) -> StreamingResponse:
    """Every frame of a job: a snapshot, then what happens next.

    Works for a job in this process and for one on the worker alike, and
    for one that was running before this process started -- which is what
    lets the browser re-attach after the API restarts mid-install.
    """
    await _panel_job(request, job_id)
    return _job_stream(job_id)


# --- static ------------------------------------------------------------
#
# The front end is plain ES modules, no build step: index.html, two
# stylesheets and a directory of modules, served verbatim. Which means the
# browser's cache is the only thing standing between a redeployed container
# and a user still running last week's JavaScript -- and a `?v=` fingerprint
# cannot help, because a module's own `import './core.js'` carries no query
# string and nothing rewrites it.
#
# So the answer is a header rather than a filename: code and markup are
# revalidated on every load (a few hundred bytes of 304s on a LAN), and the
# things that genuinely never change under a given name -- fonts, images --
# are cached for a year.


class _StaticCache(StaticFiles):
    """StaticFiles that caches assets hard and code not at all."""

    IMMUTABLE = (".woff2", ".woff", ".ttf", ".png", ".jpg", ".jpeg", ".gif",
                 ".svg", ".webp", ".ico")

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope,
                                         status_code)
        name = str(full_path).lower()
        if name.endswith(self.IMMUTABLE):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            # .js, .css, .html and anything else we might add later.
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


# ======================================================================
# ACCOUNTS
# ----------------------------------------------------------------------
# One middleware decides whether a request may proceed, using the table in
# app/policy.py. Doing it here rather than with a dependency on each route
# means there is exactly one place where the answer is computed, and no
# way to add a route that forgets to ask.
#
# It is deliberately ahead of the routes rather than inside them: a 401
# must not depend on a handler having been reached.
# ======================================================================

def _door(conn) -> str | None:
    """The door this request or websocket came in by (app/surfaces.py); None
    for an address that is not ours to answer."""
    return surfaces.of(conn)


def _cookie(conn, door: str | None = None) -> str:
    """The name of the session cookie at this door, on this connection."""
    return surfaces.cookie_name(door or _door(conn) or surfaces.PANEL,
                                surfaces.is_https(conn))


def _session_token(conn, door: str | None = None) -> str | None:
    return conn.cookies.get(_cookie(conn, door))


def _client_ip(request: Request) -> str:
    """The browser's address: X-Forwarded-For only from a proxy we trust,
    and read from the right (surfaces.client_ip)."""
    return surfaces.client_ip(request)


def _is_https(request: Request) -> bool:
    return surfaces.is_https(request)


def _set_session_cookie(response: Response, token: str, request: Request,
                        max_age: int, door: str | None = None) -> None:
    """HttpOnly, host-only, SameSite, Secure when the connection is.

    HttpOnly so a script cannot read it, which is what turns an XSS into a
    stolen session. No Domain, ever: the cookie belongs to the one address
    that set it, so a session at the console is not a session at the config
    panel (and over HTTPS the `__Host-` name makes the browser enforce that
    a sibling address cannot plant one either).

    SameSite stops another *site* sending it on a POST. It does not stop a
    sibling address of our own, which is the same site -- that is what the
    Origin check and the X-BF-CSRF token in the guard are for.

    Secure is set only on HTTPS on purpose: a LAN box on plain HTTP is the
    normal deployment, and a Secure cookie there is simply never sent,
    which would lock everybody out rather than protect them.
    """
    door = door or _door(request) or surfaces.PANEL
    response.set_cookie(
        _cookie(request, door), token, max_age=max_age, httponly=True,
        samesite=surfaces.cookie_samesite(door) if surfaces.split() else "lax",
        secure=_is_https(request), path="/",
    )


def _drop_session_cookie(response: Response, request: Request,
                         door: str | None = None) -> None:
    door = door or _door(request) or surfaces.PANEL
    response.delete_cookie(
        _cookie(request, door), path="/", httponly=True,
        samesite=surfaces.cookie_samesite(door) if surfaces.split() else "lax",
        secure=_is_https(request))


# An answer from the API is data. If a browser is ever talked into showing
# one as a page -- a server's file that happens to be HTML, opened in a tab --
# it is shown inert: no scripts, no origin, nothing fetched.
_API_CSP = "default-src 'none'; frame-ancestors 'none'; sandbox"
# FastAPI's interactive API pages load their script from a CDN, so they
# cannot live under the pages' policy. They exist only on a one-panel
# install (see `app = FastAPI(...)`), and there they go without one.
_DOCS_PATHS = ("/docs", "/redoc", "/docs/oauth2-redirect")


def _with_headers(request: Request, response: Response, door: str | None) -> Response:
    """Every answer leaves with the browser's instructions on it: no inline
    script, no framing, no sniffing (surfaces.security_headers)."""
    path = request.url.path
    for name, value in surfaces.security_headers(door, _is_https(request)).items():
        if name == "Content-Security-Policy":
            if path in _DOCS_PATHS and not surfaces.split():
                continue
            if path.startswith("/api"):
                value = _API_CSP
        response.headers.setdefault(name, value)
    return response


def _refuse(request: Request, door: str | None, status: int, detail: str,
            error: str = "", **extra) -> Response:
    body = {"detail": detail, **extra}
    if error:
        body["error"] = error
    return _with_headers(request, JSONResponse(body, status_code=status), door)


_NOT_FOUND = "Not found."
_UNSAFE = ("POST", "PUT", "PATCH", "DELETE")
# What a session whose password must change may still call.
_HALF_OPEN = ("/api/auth/password", "/api/auth/session", "/api/auth/logout")
# What a session at a business address may call before two-factor is on.
_ENROLLING = _HALF_OPEN + ("/api/auth/2fa", "/api/auth/2fa/setup", "/api/auth/2fa/enable")


def _rack_of(server_id: str) -> str | None:
    """Which rack a server hangs on, for scope-by-rack."""
    try:
        return fleetgroups.document().get("assign", {}).get(server_id)
    except Exception:
        return None


# The public addresses (home, console) answer only once an owner has
# finished setting up (auth.public_open). The database is asked every few
# seconds until the answer is yes, and never again: it does not change back,
# and the process that serves strangers is not the one where it changes.
_open_state = {"open": False, "at": 0.0}


async def _public_open() -> bool:
    if _open_state["open"]:
        return True
    now = time.monotonic()
    if now - _open_state["at"] > 3:
        _open_state["at"] = now
        try:
            _open_state["open"] = await auth.public_open()
        except Exception:       # noqa: BLE001 -- closed is the safe answer
            _open_state["open"] = False
    return _open_state["open"]


_CLOSED_PAGE = (
    "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<meta name=\"robots\" content=\"noindex\"><title>Not open yet</title></head>"
    "<body><h1>Not open yet</h1><p>This site is being set up. "
    "Please come back soon.</p></body></html>")


def _closed(request: Request, door: str, path: str) -> Response:
    headers = {"Retry-After": "300", "Cache-Control": "no-store"}
    if path.startswith("/api"):
        response = JSONResponse({"detail": "This site is not open yet.",
                                 "error": "not_open"}, status_code=503, headers=headers)
    else:
        response = Response(_CLOSED_PAGE, status_code=503, media_type="text/html",
                            headers=headers)
    return _with_headers(request, response, door)


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()
    door = _door(request)
    # Every audit entry written while answering this says where it happened.
    auth.audit_door.set(door or "")

    # Liveness is asked by Docker on the container's own address, which is
    # no door's, so it answers whatever the Host header says.
    if path in ("/healthz", "/api/healthz"):
        return _with_headers(request, await call_next(request), door)

    # A node's agent calls the panel on an internal address too. Its routes
    # check the node token themselves (app/agent_api.py) and never take a
    # cookie. They are refused at a door that is not the panel's: the public
    # site has no business relaying to them.
    if path.startswith("/api") and policy.required(method, path)[0] == policy.NODE:
        if surfaces.PANEL not in surfaces.served() or door not in (None, surfaces.PANEL):
            return _refuse(request, door, 404, _NOT_FOUND)
        return await call_next(request)

    if door is None:
        # Not one of our addresses: an IP typed by hand, a scanner, a name
        # that points here by mistake. Nothing is served to it, not even
        # the shell, so there is nothing to learn from asking.
        return _refuse(request, None, 404, _NOT_FOUND)

    if door in surfaces.PUBLIC_SIDE and not await _public_open():
        # Strangers are not let in before the owner has locked up behind
        # themselves: their own password, and two-factor sign-in.
        return _closed(request, door, path)

    # The shell, its assets and the login screen have to load before
    # anybody can log in. Nothing under /api is exempt except by rule.
    if not path.startswith("/api"):
        return _with_headers(request, await call_next(request), door)

    if method == "OPTIONS":
        return _with_headers(request, await call_next(request), door)

    try:
        response = await _guarded(request, call_next, door, method, path)
    except _VALUE_ERRORS as exc:
        # What the guard itself reads and writes down (whose session, the
        # entry for a refusal, with the path in it) is outside the handlers
        # the routes have: a value the database refuses is answered the same.
        if not db.refused_value(exc):
            raise
        response = _bad_value(request, exc)
    return _with_headers(request, response, door)


# A value the database will not take: a number too large for any row's id,
# text with a NUL byte or half a character in it (app/db `refused_value`).
# Nothing of ours makes one, so it came with the request, and the request is
# refused as any other that makes no sense: 400, not "the server failed".
_VALUE_ERRORS = (OverflowError, UnicodeEncodeError, DBAPIError)


def _bad_value(request: Request, exc: BaseException) -> JSONResponse:
    # One line, without the value (it is whatever somebody sent), and the
    # path with nothing in it that could start a line of its own in the log.
    logging.getLogger("blessforge.guard").warning(
        "%s %s: refused a value the database cannot hold (%s)", request.method,
        re.sub(r"[^\x21-\x7e]", "?", request.url.path[:200]),
        getattr(getattr(exc, "orig", None), "sqlstate", None) or type(exc).__name__)
    return JSONResponse({"detail": "That request holds a value that cannot be used.",
                         "error": "bad_value"}, status_code=400)


@app.exception_handler(OverflowError)
@app.exception_handler(UnicodeEncodeError)
@app.exception_handler(DBAPIError)
async def _refused_value(request: Request, exc: Exception) -> JSONResponse:
    if request.scope.get("type") != "http" or not db.refused_value(exc):
        raise exc
    return _bad_value(request, exc)


async def _guarded(request: Request, call_next, door: str, method: str,
                   path: str) -> Response:
    """The API half of the guard: which rule, whose session, may they."""
    permission, scoped = policy.required(method, path, door)
    unsafe = method in _UNSAFE

    if permission == policy.PUBLIC:
        # Nothing to authorise, but a sign-in posted from another address
        # is "login CSRF": it signs the victim's browser in as the attacker.
        if unsafe and (why := surfaces.cross_site(request)):
            return JSONResponse(
                {"detail": f"That request was refused because {why}.",
                 "error": "cross_site"}, status_code=403)
        return await call_next(request)

    if permission == policy.DENY and (door != surfaces.PANEL
                                      or policy.rule_for(method, path) is not None):
        # Not at this door, signed in or not -- the console has no /api/admin
        # to probe. And the answer is the same one whether the path is a real
        # route at another door or no route anywhere: otherwise comparing the
        # two answers would read the panel's route list out at the console.
        # (The panel itself keeps "sign in first" for a path with no rule:
        # every real route is there, so there is nothing to compare.)
        return JSONResponse({"detail": _NOT_FOUND}, status_code=404)

    token = _session_token(request, door)
    user = await auth.session_user(token, door) if token else None
    if user and not surfaces.account_allowed(user, door):
        # The role that opened this door has been taken away since.
        await auth.revoke(token)
        user = None
    via_cookie = bool(user)
    if not user and door == surfaces.PANEL:
        # A script or bot: an API token (app/access.py), acting as its owner
        # with only what the token was given. Tokens are a panel thing; no
        # other door takes one.
        bearer = request.headers.get("authorization", "")
        if bearer[:7].lower() == "bearer ":
            user = await access.token_user(bearer[7:].strip(), _client_ip(request))
            if user and not surfaces.account_allowed(user, door):
                user = None
    if not user:
        return JSONResponse({"detail": "Sign in to continue.",
                             "error": "unauthenticated"}, status_code=401)

    if via_cookie and unsafe:
        # The cookie rides along whoever started the request, so prove the
        # page that started it is ours: it came from this address, and it
        # knows the session's token (which only a page on this address can
        # read from /api/auth/session). A client that is not a browser has
        # no page to forge from and is not asked.
        if (why := surfaces.cross_site(request)):
            await auth.audit(actor=user["username"], action="denied.cross_site",
                             detail=f"{method} {path}: {why}",
                             ip=_client_ip(request), ok=False)
            return JSONResponse(
                {"detail": f"That request was refused because {why}.",
                 "error": "cross_site"}, status_code=403)
        if surfaces.from_browser(request) and not access.csrf_ok(
                token, request.headers.get(surfaces.CSRF_HEADER, "")):
            return JSONResponse(
                {"detail": "This page is out of date. Reload it and try again.",
                 "error": "csrf"}, status_code=403)

    if user.get("via_token") and (permission == policy.ADMIN
                                  or path.startswith("/api/auth/")):
        # A token cannot run accounts, mint tokens or turn 2FA off: those
        # need the person, signed in.
        return JSONResponse({"detail": "API tokens cannot do that; sign in instead.",
                             "error": "forbidden"}, status_code=403)

    # A password that must change is a half-open door: allow exactly the
    # calls needed to close it, and nothing else.
    if user.get("must_change"):
        if via_cookie and auth.password_lapsed(user):
            # It was handed out, never replaced, and its time is up: the
            # session it opened ends with it (app/staff.py).
            await auth.revoke(token)
            return JSONResponse({"detail": "Sign in to continue.",
                                 "error": "unauthenticated"}, status_code=401)
        if path not in _HALF_OPEN:
            return JSONResponse(
                {"detail": "Set a new password before continuing.",
                 "error": "password_change_required"}, status_code=403)

    # The business addresses need two-factor sign-in, of everybody: until
    # it is on, a session there can set it up and nothing else.
    if (door in surfaces.TWO_FACTOR_DOORS and not user.get("two_factor")
            and path not in _ENROLLING):
        return JSONResponse(
            {"detail": "Set up two-factor sign-in before continuing.",
             "error": "two_factor_required"}, status_code=403)

    if permission == policy.DENY:
        return JSONResponse({"detail": "Not found."}, status_code=404)

    # The wall (app/wall.py), before any permission is weighed: a sold server
    # is its customer's at the console and is not there at all anywhere else,
    # whatever the account's role or grants say. The same answer as a server
    # that does not exist, so asking tells nobody that one does.
    walled = policy.server_id_of(path)
    acting = None
    if walled and door == surfaces.SUPPORT:
        # At the support address a server is there only under its
        # customer's grant (app/support.py): found here, from the database,
        # and carried by this request alone. The wall, the permission and
        # the scope below all read it.
        acting = await support.acting_for(user, walled)
        if acting is not None:
            user = {**user, "acting_under": acting}
    if walled and not await wall.allows(door, user, walled):
        await auth.audit(actor=user["username"], action="denied.wall",
                         detail=f"{method} {_unnamed_path(door, path, walled)}",
                         ip=_client_ip(request), ok=False)
        return JSONResponse({"detail": "Not found."}, status_code=404)

    if permission == policy.ADMIN:
        if user.get("role") != "admin":
            await auth.audit(actor=user["username"], action="denied.admin",
                       detail=f"{method} {path}", ip=_client_ip(request),
                       ok=False)
            return JSONResponse({"detail": "Admins only.",
                                 "error": "forbidden"}, status_code=403)
    elif permission != policy.ANY and not auth.may(
            user, permission, policy.server_id_of(path) if scoped else None):
        await auth.audit(actor=user["username"], action="denied.permission",
                   detail=f"{method} {path} needs {permission}",
                   ip=_client_ip(request), ok=False)
        return JSONResponse(
            {"detail": f"You do not have permission to do that ({permission}).",
             "error": "forbidden", "needs": permission}, status_code=403)

    if scoped:
        sid = policy.server_id_of(path)
        if sid and not auth.in_scope(user, sid, _rack_of):
            await auth.audit(actor=user["username"], action="denied.scope",
                       server_id=sid, detail=f"{method} {path}",
                       ip=_client_ip(request), ok=False)
            # 404, not 403: whether a server exists is itself information,
            # and a user with no business touching it has no business
            # learning that it is there.
            return JSONResponse({"detail": "Not found."}, status_code=404)

    if door == surfaces.CONSOLE:
        # A customer's own server, past power and the console itself: what its
        # state leaves open, and what is counted (app/selfserve.py).
        refused = (await selfserve.refusal(method, path, walled) if walled else None) \
            or await selfserve.limited(method, path, user, walled)
        if refused is not None:
            return JSONResponse(refused[1], status_code=refused[0])

    request.state.user = user
    auth.audit_actor.set(user["username"])
    told = await _told(request, method) if acting else {}
    response = await call_next(request)
    if walled and door == surfaces.CONSOLE and response.status_code >= 400:
        response = await _plain_error(response)
    if acting and response.status_code < 400:
        # Written in the customer's own log, in words (app/support.py).
        await support.note(acting, user, method, path[len(f"/api/instances/{walled}"):],
                           told)

    # Record what was done, not what was merely looked at. A log where
    # every poll appears is a log nobody reads.
    if method != "GET" and response.status_code < 400 \
            and permission not in (policy.ANY, policy.PUBLIC):
        token = user.get("via_token")
        await auth.audit(actor=user["username"], action=_action_for(method, path),
                   server_id=policy.server_id_of(path) or "",
                   detail=f"{method} {path}"
                          + (f" (token {token['prefix']}, {token['name']})" if token else ""),
                   ip=_client_ip(request))
    return response


async def _told(request: Request, method: str) -> dict:
    """What a request under a customer's grant asked for, for the words of
    the customer's log: its query, and a JSON body's top level. A body is
    read here only when it is JSON and small; the route gets it unchanged."""
    told: dict = dict(request.query_params)
    kind = request.headers.get("content-type", "")
    if method != "GET" and kind.startswith("application/json"):
        try:
            if int(request.headers.get("content-length") or 0) <= 65536:
                body = json.loads(await request.body() or b"{}")
                if isinstance(body, dict):
                    told.update({k: v for k, v in body.items() if k != "content"})
        except (ValueError, TypeError):
            pass
    return told


def _unnamed_path(door: str | None, path: str, server_id: str) -> str:
    """A path refused at the wall, as the log keeps it. Away from the
    console the server it named is left out: the panel's log is read by
    every admin, and which sold server somebody asked after is not theirs
    to read there. That somebody asked is."""
    if door == surfaces.CONSOLE:
        return path
    return path.replace(f"/{server_id}", "/(a server that is not the panel's)", 1)


_OUR_SIDE = "Something went wrong on our side. Try again in a moment."
_NO_START = ("This server could not be started just now. That is on our side, not "
             "yours: please get in touch.")


async def _plain_error(response: Response) -> Response:
    """An error from a route the console shares with the panel, as a
    customer may hear it.

    Those routes were written for the people who run the house, and their
    errors say so: which machine did not answer and at what address, which
    folder, which other server holds a port, how full a pool is. None of
    that is a customer's. A failure on our side is told as exactly that; a
    refusal keeps its own words with anything that looks like an address or
    a folder taken out, and none of the extra fields the panel's pages use
    (the pool's sums, the server in the way).
    """
    status = response.status_code
    raw = b""
    chunks = getattr(response, "body_iterator", None)
    if chunks is not None:
        async for chunk in chunks:
            if len(raw) < 65536:
                raw += chunk if isinstance(chunk, bytes) else str(chunk).encode()
    else:
        raw = bytes(getattr(response, "body", b"") or b"")
    try:
        body = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if status >= 500:
        out = {"detail": _OUR_SIDE, "error": "unavailable"}
    elif any(k in body for k in ("pool", "overcommit", "conflict", "taken", "next_free",
                                 "closed_network")):
        out = {"detail": _NO_START, "error": "unavailable"}
    else:
        detail = body.get("detail")
        out = {"detail": _ADDRESSY.sub("[...]", detail)[:300]
               if isinstance(detail, str) and detail else "That could not be done."}
        for key in ("error", "needs"):
            if isinstance(body.get(key), str):
                out[key] = body[key][:64]
    return JSONResponse(out, status_code=status)


_ACTION_NAMES = [
    (re.compile(r"^/api/instances/[^/]+/action/(\w+)"), "server.{0}"),
    (re.compile(r"^/api/instances/[^/]+/command"), "console.command"),
    (re.compile(r"^/api/instances/[^/]+/files/(\w+)"), "files.{0}"),
    (re.compile(r"^/api/instances/[^/]+/mods/(\w[\w-]*)"), "mods.{0}"),
    (re.compile(r"^/api/instances/[^/]+/plugins/(\w+)"), "plugins.{0}"),
    (re.compile(r"^/api/instances/[^/]+/players/(\w+)"), "players.{0}"),
    (re.compile(r"^/api/instances/[^/]+/backups/[^/]+/restore"), "backups.restore"),
    (re.compile(r"^/api/instances/[^/]+/backups"), "backups.create"),
    (re.compile(r"^/api/instances/[^/]+/configs/write"), "config.write"),
    # These routes write their own, clearer line (backup.world, schedule.create,
    # server.jar_update...); the guard's is only the request.
    (re.compile(r"^/api/instances/[^/]+/worldbackups/settings"), "backup.settings"),
    (re.compile(r"^/api/instances/[^/]+/worldbackups"), "worldbackups.request"),
    (re.compile(r"^/api/instances/[^/]+/schedules"), "schedules.request"),
    (re.compile(r"^/api/instances/[^/]+/jar/"), "jar.request"),
    (re.compile(r"^/api/instances/[^/]+/properties"), "config.properties"),
    (re.compile(r"^/api/instances/[^/]+/optimize"), "tune.apply"),
    (re.compile(r"^/api/instances/[^/]+/fix/([\w-]+)"), "fix.{0}"),
    (re.compile(r"^/api/install/modpack"), "server.install"),
    (re.compile(r"^/api/provision/server"), "server.create"),
    (re.compile(r"^/api/roulette/install"), "server.install-roulette"),
    (re.compile(r"^/api/fleet/"), "racks.change"),
    (re.compile(r"^/api/admin/users"), "admin.users"),
    (re.compile(r"^/api/whitelist"), "decisions.change"),
]


def _action_for(method: str, path: str) -> str:
    """A short, greppable name for the audit log."""
    if method == "DELETE" and re.fullmatch(r"/api/instances/[^/]+", path):
        return "server.delete"
    for pattern, name in _ACTION_NAMES:
        m = pattern.match(path)
        if m:
            return name.format(*m.groups()) if m.groups() else name
    return f"{method.lower()}.{path.strip('/').replace('/', '.')}"[:60]


# --- signing in ---------------------------------------------------------

@app.post("/api/auth/setup")
async def auth_setup(request: Request, body: dict = Body(...)) -> Response:
    """Make the first account with the setup code from the server log.

    Open to anyone who can reach the panel address, because there is nobody
    to be signed in as yet; what it asks for instead is the code, which only
    somebody with the machine's logs can read. It works once: as soon as an
    account exists it is "not found", like any route that is not there.
    """
    if not await auth.setup_pending():
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    await asyncio.sleep(0.4)        # a guess costs time whatever the answer
    if not await access.setup_code_ok(str(body.get("code") or "")):
        await auth.audit(actor="?", action="auth.setup", detail="wrong setup code",
                         ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=403,
                            detail="That is not the setup code. It is in the "
                                   "server's log, printed when BlessForge started.")
    try:
        user = await auth.first_owner(username=str(body.get("username") or ""),
                                      password=str(body.get("password") or ""),
                                      display=str(body.get("display") or ""))
    except auth.AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    return await _signed_in(request, user, "signed in (first-run setup)")


_NO_MATCH = "That username and password do not match."


@app.post("/api/auth/login")
async def auth_login(request: Request, body: dict = Body(...)) -> Response:
    door = _door(request)
    if door == surfaces.CONSOLE:
        # A customer: an email address, and rules of their own.
        return await _customer_login(request, body)
    if door == surfaces.PANEL:
        await auth.bootstrap()      # the first account is the panel's to make
    username = str(body.get("username") or "")
    try:
        user = await auth.authenticate(username, str(body.get("password") or ""))
        if not surfaces.account_allowed(user, door):
            # The right password at the wrong door: a customer at the panel,
            # a friend at the config address. Said exactly as a wrong
            # password is, so no door tells a stranger which accounts exist
            # behind another.
            await auth.audit(actor=username or "?", action="auth.login",
                             detail=f"right password, but not an account for the "
                                    f"{door} address", ip=_client_ip(request), ok=False)
            raise HTTPException(status_code=401, detail=_NO_MATCH)
    except auth.AuthError as e:
        await auth.audit(actor=username or "?", action="auth.login",
                   detail=str(e), ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=e.status, detail=str(e))

    if user.get("two_factor"):
        # Right password; the session waits for the code (app/access.py).
        challenge, until = access.make_challenge(user)
        await auth.audit(actor=user["username"], action="auth.login",
                         detail="password accepted, waiting for the code",
                         ip=_client_ip(request))
        return JSONResponse({"two_factor": True, "challenge": challenge,
                             "expires": until})

    return await _signed_in(request, user, "signed in")


@app.post("/api/auth/login/2fa")
async def auth_login_code(request: Request, body: dict = Body(...)) -> Response:
    """The second step: the challenge from the password step and a code from
    the authenticator app, or one of the recovery codes."""
    try:
        user, how, left = await access.finish_login(str(body.get("challenge") or ""),
                                                    str(body.get("code") or ""))
    except auth.AuthError as e:
        await auth.audit(actor="?", action="auth.login.2fa", detail=str(e),
                         ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=e.status, detail=str(e))
    if how == "recovery":
        return await _signed_in(request, user,
                                f"signed in with a recovery code ({left} left)",
                                {"recovery_left": left})
    return await _signed_in(request, user, "signed in (two-factor)")


async def _signed_in(request: Request, user: dict, detail: str,
                     extra: dict | None = None) -> Response:
    door = _door(request)
    if not surfaces.account_allowed(user, door):
        # A challenge earned at one door, spent at another.
        await auth.audit(actor=user["username"], action="auth.login",
                         detail=f"not an account for the {door} address",
                         ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=401, detail=_NO_MATCH)
    token, expires = await auth.start_session(
        user, agent=request.headers.get("user-agent", ""),
        ip=_client_ip(request), door=door)
    await auth.audit(actor=user["username"], action="auth.login",
               detail=detail if not surfaces.split() else f"{detail} ({door})",
               ip=_client_ip(request))
    payload = {"user": auth.public_user(user), "expires": expires,
               "csrf": access.csrf_token(token), "door": door, **(extra or {})}
    response = JSONResponse(payload)
    _set_session_cookie(response, token, request, auth.SESSION_TTL, door)
    return response


@app.post("/api/auth/logout")
async def auth_logout(request: Request) -> Response:
    door = _door(request)
    token = _session_token(request, door)
    user = await auth.session_user(token, door) if token else None
    if token:
        await auth.revoke(token)
    if user:
        await auth.audit(actor=user["username"], action="auth.logout",
                   detail="signed out", ip=_client_ip(request))
    response = JSONResponse({"ok": True})
    _drop_session_cookie(response, request, door)
    return response


@app.get("/api/auth/session")
async def auth_session(request: Request) -> Response:
    """Who am I. Public, because the login screen asks it before signing in.

    Also where a page learns its request token (`csrf`): readable only by a
    script on this address, and asked for with every change it makes.
    """
    door = _door(request)
    if door == surfaces.PANEL:
        await auth.bootstrap()
    token = _session_token(request, door)
    user = await auth.session_user(token, door) if token else None
    if user and (not surfaces.account_allowed(user, door) or auth.password_lapsed(user)):
        user = None
    body = {
        "authenticated": bool(user),
        "user": auth.public_user(user) if user else None,
        "csrf": access.csrf_token(token) if user else None,
        "door": door,
        # This address does nothing for an account without two-factor
        # sign-in except let it be set up (the guard, above).
        "two_factor_required": bool(user and door in surfaces.TWO_FACTOR_DOORS
                                    and not user.get("two_factor")),
        "default_password_in_use": (await auth.using_default_password()
                                    if door == surfaces.PANEL else False),
        # No account exists yet: the panel shows the setup screen instead of
        # a sign-in nobody could pass.
        "setup_required": door == surfaces.PANEL and await auth.setup_pending(),
        "roles": auth.ROLES,
        "session_days": auth.SESSION_DAYS,
    }
    # Never from a cache: the answer is a person's, and holds their token.
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@app.post("/api/auth/password")
async def auth_password(request: Request, body: dict = Body(...)) -> Response:
    """Change your own password. Requires the current one."""
    door = _door(request)
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    current = str(body.get("current") or "")
    if not auth.verify_password(user.get("password"), current):
        await auth.audit(actor=user["username"], action="auth.password",
                   detail="wrong current password", ip=_client_ip(request),
                   ok=False)
        raise HTTPException(status_code=403,
                            detail="That is not your current password.")
    try:
        await auth.set_password(user["username"], str(body.get("password") or ""))
    except auth.AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    # Every OTHER session for this account dies, at every door: changing a
    # password is what you do when you think somebody else has it.
    await auth.revoke_all(user["username"])
    await auth.audit(actor=user["username"], action="auth.password",
               detail="changed their own password", ip=_client_ip(request))
    await accounts.password_changed(user)
    token, _ = await auth.start_session(user, agent=request.headers.get("user-agent", ""),
                                 ip=_client_ip(request), door=door)
    response = JSONResponse({"ok": True, "user": auth.public_user(user),
                             "csrf": access.csrf_token(token)})
    _set_session_cookie(response, token, request, auth.SESSION_TTL, door)
    return response


# --- a customer's account (app/accounts.py) -----------------------------------
#
# All of these are open -- there is nobody to be signed in as yet -- and at
# the console address only. The guard has already refused a POST that came
# from another site.


def _account_refusal(e: Exception) -> Response:
    """An accounts error as an answer. A wait says how long, and whether
    proving you are a person would be taken instead."""
    if isinstance(e, accounts.Throttled):
        return JSONResponse(
            {"detail": str(e), "error": "throttled", "retry_after": int(e.wait + 0.999),
             "challenge": bool(e.challenge)},
            status_code=429, headers={"Retry-After": str(int(e.wait + 0.999)),
                                      "Cache-Control": "no-store"})
    if isinstance(e, mail.MailError):
        return JSONResponse({"detail": str(e), "error": "bad_address"}, status_code=400)
    return JSONResponse({"detail": str(e)}, status_code=getattr(e, "status", 400),
                        headers={"Cache-Control": "no-store"})


async def _person(request: Request, body: dict) -> Response | None:
    """With Turnstile set up, the forms that send mail need its answer.
    None when the request may go on."""
    if not turnstile.enabled():
        return None
    if await turnstile.verify(str(body.get("turnstile") or ""), _client_ip(request)):
        return None
    return JSONResponse({"detail": "Confirm you are a person, then try again.",
                         "error": "challenge"}, status_code=403)


async def _customer_login(request: Request, body: dict) -> Response:
    """Signing in at the console: an address and a password."""
    ip = _client_ip(request)
    email = str(body.get("email") or body.get("username") or "")
    sent = str(body.get("turnstile") or "")
    human = bool(sent) and turnstile.enabled() and await turnstile.verify(sent, ip)
    try:
        user = await accounts.sign_in(email, str(body.get("password") or ""),
                                      ip=ip, human=human)
    except auth.AuthError as e:
        # The address is not put in the log: it is somebody's, typed by
        # anybody. A wait is not logged at all -- it is the same event again.
        if not isinstance(e, accounts.Throttled):
            await auth.audit(actor="?", action="auth.login", detail=str(e), ip=ip, ok=False)
        return _account_refusal(e)
    if user.get("two_factor"):
        challenge, until = access.make_challenge(user)
        await auth.audit(actor=user["username"], action="auth.login",
                         detail="password accepted, waiting for the code", ip=ip)
        return JSONResponse({"two_factor": True, "challenge": challenge, "expires": until})
    return await _signed_in(request, user, "signed in")


@app.get("/api/account/options")
async def account_options() -> Response:
    """What the console's sign-in screen offers: whether new accounts are
    open, the Turnstile site key if there is one, and what the console
    shows at the top of every page (maintenance, announcements)."""
    return JSONResponse(await accounts.options_now(),
                        headers={"Cache-Control": "no-store"})


@app.post("/api/account/signup")
async def account_signup(request: Request, body: dict = Body(...)) -> Response:
    """Ask for an account: an address, and a link is sent to it. The answer
    is the same whether or not the address already has one."""
    if not accounts.signup_open():
        return JSONResponse({"detail": "New accounts are not open here.",
                             "error": "signup_closed"}, status_code=503)
    if (refused := await _person(request, body)) is not None:
        return refused
    try:
        await accounts.request_signup(body.get("email"), ip=_client_ip(request))
    except (auth.AuthError, mail.MailError) as e:
        return _account_refusal(e)
    return JSONResponse({"ok": True, "detail": accounts.SIGNUP_SENT},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/account/link")
async def account_link(request: Request, body: dict = Body(...)) -> Response:
    """What an emailed link is for, before it is used."""
    try:
        info = await accounts.link_info(str(body.get("token") or ""),
                                        ip=_client_ip(request))
    except auth.AuthError as e:
        return _account_refusal(e)
    return JSONResponse(info, headers={"Cache-Control": "no-store"})


@app.post("/api/account/finish")
async def account_finish(request: Request, body: dict = Body(...)) -> Response:
    """Use a sign-up link: choose the password, and be signed in."""
    try:
        user = await accounts.finish_signup(
            str(body.get("token") or ""), str(body.get("password") or ""),
            str(body.get("display") or ""), ip=_client_ip(request))
    except auth.AuthError as e:
        return _account_refusal(e)
    return await _signed_in(request, user, "signed in (new account)")


@app.post("/api/account/reset")
async def account_reset(request: Request, body: dict = Body(...)) -> Response:
    """Ask for a link to set a new password. The answer is the same whether
    or not the address has an account."""
    if (refused := await _person(request, body)) is not None:
        return refused
    try:
        await accounts.request_reset(body.get("email"), ip=_client_ip(request))
    except (auth.AuthError, mail.MailError) as e:
        return _account_refusal(e)
    return JSONResponse({"ok": True, "detail": accounts.RESET_SENT},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/account/reset/finish")
async def account_reset_finish(request: Request, body: dict = Body(...)) -> Response:
    """Use a reset link: set the password. Every device is signed out, and
    this one is sent to the sign-in page."""
    try:
        await accounts.finish_reset(str(body.get("token") or ""),
                                    str(body.get("password") or ""),
                                    ip=_client_ip(request))
    except auth.AuthError as e:
        return _account_refusal(e)
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


# --- where Stripe tells us what happened ----------------------------------------
#
# The one address here that is called by a machine that is not ours. It takes
# no cookie and no request token: what proves the caller is the signature on
# the body, checked in app/paynotices.py with the signing secret of the mode
# in the path. It answers as soon as the notice is stored; applying it is the
# worker's job. A caller that is refused is told nothing about why.

_NOT_TAKEN = "That notice was not accepted."


@app.post("/api/hooks/stripe/{mode}")
async def stripe_notice(mode: str, request: Request) -> Response:
    quiet = {"Cache-Control": "no-store"}
    if mode not in paynotices.MODES:
        return JSONResponse({"detail": _NOT_FOUND}, status_code=404, headers=quiet)
    signature = request.headers.get("stripe-signature", "")
    if not signature or len(signature) > 2048:
        # Not from Stripe, whatever it is: refused before its body is read.
        return JSONResponse({"detail": _NOT_TAKEN}, status_code=400, headers=quiet)
    # The size is held to before anything is checked, and while reading: a
    # length the caller declares is only what the caller says.
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > paynotices.MAX_BYTES:
        return JSONResponse({"detail": _NOT_TAKEN}, status_code=413, headers=quiet)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > paynotices.MAX_BYTES:
            return JSONResponse({"detail": _NOT_TAKEN}, status_code=413, headers=quiet)
    try:
        await paynotices.receive(mode, bytes(body), signature)
    except paynotices.Refused as e:
        return JSONResponse({"detail": _NOT_TAKEN}, status_code=e.status, headers=quiet)
    return JSONResponse({"received": True}, headers=quiet)


# --- where your account is signed in -----------------------------------------


@app.get("/api/auth/devices")
async def auth_devices(request: Request) -> Response:
    user = request.state.user
    items = await auth.devices(user["id"], _session_token(request, _door(request)))
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@app.delete("/api/auth/devices/{device_id}")
async def auth_device_end(device_id: str, request: Request) -> dict:
    """Sign one other device out. This one signs out the usual way."""
    user = request.state.user
    token = _session_token(request, _door(request))
    mine = next((d for d in await auth.devices(user["id"], token) if d["current"]), None)
    if mine and mine["id"] == device_id:
        raise HTTPException(status_code=409, detail="That is this device. Use Sign out.")
    if not await auth.end_device(user["id"], device_id):
        raise HTTPException(status_code=404, detail="No such device.")
    await auth.audit(actor=user["username"], action="auth.devices",
                     detail="signed another device out", ip=_client_ip(request))
    return {"ok": True}


@app.post("/api/auth/devices/end-others")
async def auth_devices_end_others(request: Request) -> dict:
    user = request.state.user
    token = _session_token(request, _door(request))
    if not token:
        raise HTTPException(status_code=409, detail="Sign in with a browser to do that.")
    ended = await auth.end_other_devices(user["id"], token)
    await auth.audit(actor=user["username"], action="auth.devices",
                     detail=f"signed {ended} other device(s) out", ip=_client_ip(request))
    return {"ok": True, "ended": ended}


# --- the console: what a customer has, and making a server in it --------------
#
# Everything here is about the caller's own account: the allowance or the
# server named in the path is looked up as THEIRS, and anybody else's is
# "no such thing". Where and how large a server is comes from the
# allowance's row, never from the request.

_SERVER_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,60}")


def _customer(request: Request) -> dict:
    user = request.state.user
    if (user.get("realm") or "house") != "customer":
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return user


def _build_request(body: dict) -> dict:
    """The three things a customer chooses about a new server, checked."""
    from app import templates
    name = " ".join(str(body.get("name") or "").split())
    if not _SERVER_NAME.fullmatch(name):
        raise HTTPException(400, "Give the server a name, up to 60 characters.")
    family = loaders.family_of(str(body.get("loader") or ""))
    try:
        templates.get(family)
    except ValueError:
        raise HTTPException(400, "That is not a kind of server that can be made here.")
    version = str(body.get("minecraft") or "").strip()
    if not re.fullmatch(r"\d+\.\d+(\.\d+)?", version):
        raise HTTPException(400, "That is not a Minecraft version.")
    return {"name": name, "loader": family, "mc_version": version}


async def _build_limit(user: dict) -> None:
    wait = await throttle.attempt(throttle.BUILD_ACCOUNT, user["username"])
    if wait:
        raise HTTPException(429, "That is a lot of new servers in an hour. Try again "
                                 f"{throttle.words(wait)}.")


async def _own_servers(user: dict, live: bool = False) -> list[dict]:
    """A customer's servers, as the console shows them: what they chose, the
    address players join by, and (with `live`) what each is doing. Nothing
    about the machine: not its name, not a folder, not the house's limits."""
    from app.db.models import Server
    from sqlalchemy import select
    async with db.session() as s:
        rows = (await s.execute(select(Server).where(
            Server.kind == wall.SOLD, Server.owner_id == user["id"])
            .order_by(Server.created_at, Server.uuid))).scalars().all()
    host = await addresses.panel_default()
    out = [{"server_id": r.uuid, "name": r.name, "loader": r.template,
            "minecraft": r.mc_version, "port": r.port,
            "address": f"{host}:{r.port}" if host else "",
            "memory_mb": int((r.limits or {}).get("memory_mb") or 0),
            "created": db.epoch(r.created_at),
            "installing": r.status == "installing",
            # Not being paid for: it cannot be started (app/billing.py).
            "suspended": r.suspended_at is not None,
            # Stopped by us after a report, and why, as its owner was told
            # (app/abuse.py): it cannot be started until we lift it.
            "stopped_by_us": r.held_at is not None,
            "stopped_why": r.held_why if r.held_at is not None else "",
            # Its subscription is over: it is kept, stopped, until this date,
            # and an order can bring it back.
            "kept_until": db.epoch(r.kept_until) if r.shelved_at is not None else None,
            # What its plan holds it to besides memory, for the server's page
            # (app/allowances.py `server_limits`); nothing for room sized by hand.
            "plan": _plan_facts(r.limits)}
           for r in rows]
    if live and out:
        states = await asyncio.gather(*(_own_state(x["server_id"]) for x in out))
        for x, state in zip(out, states):
            x.update(state)
    return out


def _plan_facts(limits: dict | None) -> dict:
    """Disk, backups kept and CPU from a sold server's limits, as numbers."""
    from app import worldbackups
    limits = limits if isinstance(limits, dict) else {}
    out = {}
    for key in ("disk_gb", "cpu_pct"):
        value = limits.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            out[key] = value
    out["backup_slots"] = worldbackups.slots_of({"kind": wall.SOLD, "limits": limits})
    return out


async def _own_state(server_id: str) -> dict:
    """One word for what a customer's server is doing, and who is on."""
    try:
        stats = await asyncio.wait_for(engine.get_stats(server_id), _FLEET_TIMEOUT)
    except Exception:       # noqa: BLE001 -- "unknown" is an answer, an error is not
        return {"state": "unknown", "online": 0, "max": None, "started": None, "why": None}
    if stats.get("node_down"):
        return {"state": "unknown", "online": 0, "max": None, "started": None, "why": None}
    if stats.get("running"):
        state = "starting" if stats.get("state") in ("starting", "queued") else "running"
    else:
        state = "crashed" if stats.get("crashed") else "stopped"
    # Why it is down, where that is something its owner can act on: it ran
    # out of the memory it has (agent/memory.py), which reads differently
    # from "it crashed".
    why = "memory" if state == "crashed" and (stats.get("last_exit") or {}).get("oom") \
        else None
    return {"state": state, "online": int(stats.get("online") or 0) if state == "running" else 0,
            "max": stats.get("max") if state == "running" else None,
            "started": stats.get("started") if stats.get("running") else None,
            "why": why}


@app.get("/api/console/overview")
async def console_overview(request: Request) -> Response:
    """What this customer has: their allowances and their servers."""
    user = _customer(request)
    return JSONResponse({"allowances": await allowances.of_customer(user["id"]),
                         "servers": await _own_servers(user, live=True)},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/console/servers/{server_id}")
async def console_server(server_id: str, request: Request) -> Response:
    """One of this customer's servers."""
    user = _customer(request)
    mine = next((x for x in await _own_servers(user) if x["server_id"] == server_id),
                None)
    if mine is None:
        raise HTTPException(404, "Not found.")
    mine.update(await _own_state(server_id))
    mine["may"] = sorted(auth.effective_permissions(user, server_id))
    return JSONResponse({"server": mine}, headers={"Cache-Control": "no-store"})


async def _own_server(request: Request, server_id: str, *, changing: bool = True) -> dict:
    """One of the caller's own sold servers, as the console's routes need
    it, or "not found". `changing`: refused (409) when its state leaves
    nothing to change (app/selfserve.py)."""
    user = _customer(request)
    mine = next((x for x in await _own_servers(user) if x["server_id"] == server_id), None)
    if mine is None:
        raise HTTPException(404, "Not found.")
    if changing:
        refused = await selfserve.refusal("POST", f"/api/instances/{server_id}/x", server_id)
        if refused is not None:
            raise HTTPException(refused[0], refused[1]["detail"])
    return mine


@app.post("/api/console/servers/{server_id}/name")
async def console_rename(server_id: str, request: Request, body: dict = Body(...)) -> dict:
    """A new name for one of the caller's servers. Only its name: where it is,
    its address and its size stay as they are."""
    mine = await _own_server(request, server_id)
    try:
        name = selfserve.clean_name(body.get("name"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    if name != mine["name"]:
        try:
            await engine.update_server(server_id, {"server_name": name})
        except Exception:       # noqa: BLE001 -- the machine is told at the next start
            await selfserve.set_name(server_id, name)
        await auth.audit(actor=request.state.user["username"], action="console.rename",
                         server_id=server_id, detail=name, ip=_client_ip(request))
    return {"name": name}


@app.get("/api/console/servers/{server_id}/activity")
async def console_activity(server_id: str, request: Request,
                           before: float | None = None) -> Response:
    """What happened to one of the caller's servers, newest first."""
    await _own_server(request, server_id, changing=False)
    items = await selfserve.activity(server_id, request.state.user["username"], before=before)
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@app.post("/api/console/servers/{server_id}/worlds/reset")
async def console_world_reset(server_id: str, request: Request,
                              body: dict = Body(...)) -> dict:
    """Make part of the world (or all of it) again from nothing: the same as
    the house panel's World tab, on the caller's own server. Backed up first
    when the plan keeps backups."""
    from app import worlds, worldbackups
    await _own_server(request, server_id)
    parts = body.get("parts")
    if not isinstance(parts, list) or not parts or len(parts) > 10 \
            or not all(isinstance(p, str) and len(p) <= 64 for p in parts):
        raise HTTPException(400, "Choose what to reset.")
    try:
        if body.get("seed") is not None:
            worlds.clean_seed(body.get("seed"))
    except worlds.WorldError as e:
        raise HTTPException(400, str(e))
    wait = await selfserve.count(selfserve.WORLD, server_id)
    if wait:
        raise HTTPException(429, f"That is a lot of resets in a short time. {wait}")
    slots = worldbackups.settings_of(await engine.get_server(server_id)).get("slots")
    job = await _job_for("world_reset", "Reset the world", server_id)
    await registry.submit(job, "world_reset", server_id=server_id, parts=parts,
                          seed=body.get("seed"), new_seed=bool(body.get("new_seed")),
                          backup=bool(body.get("backup", True)) and slots != 0,
                          start_after=body.get("start_after")
                          if isinstance(body.get("start_after"), bool) else None)
    await auth.audit(actor=request.state.user["username"], action="console.world_reset",
                     server_id=server_id, detail=", ".join(parts), ip=_client_ip(request))
    return {"job_id": job.id}


@app.post("/api/console/servers/{server_id}/version")
async def console_version(server_id: str, request: Request, body: dict = Body(...)) -> Response:
    """Run another Minecraft version, or another loader, in the same server:
    its world, settings and files stay. The loader is installed in place,
    after a backup when the plan keeps them. An older Minecraft than the
    world was last saved by has to be asked for by name (`older: true`):
    an older game can damage a newer world."""
    user = _customer(request)
    mine = await _own_server(request, server_id)
    want = _build_request({"name": mine["name"], **{k: body.get(k)
                                                     for k in ("loader", "minecraft")}})
    if want["loader"] == mine["loader"] and want["mc_version"] == mine["minecraft"]:
        raise HTTPException(409, "It already runs that.")
    if selfserve.older(want["mc_version"], mine["minecraft"]) and body.get("older") is not True:
        return JSONResponse({"detail": f"Minecraft {want['mc_version']} is older than "
                                       f"{mine['minecraft']}, which last saved this world. "
                                       "An older game can damage a newer world: back it up "
                                       "first, or start over.", "error": "older"},
                            status_code=409)
    try:
        if (await engine.get_stats(server_id)).get("running"):
            raise HTTPException(409, "Stop the server first.")
    except HTTPException:
        raise
    except Exception as e:
        raise _err(e)
    room = await allowances.of_server(server_id)
    if room is None:
        raise HTTPException(404, "Not found.")
    await _sold_ready(request, user, room["node"])
    wait = await selfserve.count(selfserve.VERSION, user["username"])
    if wait:
        raise HTTPException(429, f"That is a lot of changes in an hour. {wait}")
    job = registry.create("version", f"Change {mine['name']} to {want['loader']} "
                          f"{want['mc_version']}", server_id=server_id,
                          server_name=mine["name"])
    await registry.submit(job, "change_version", server_id=server_id,
                          loader=want["loader"], mc_version=want["mc_version"])
    await auth.audit(actor=user["username"], action="console.version", server_id=server_id,
                     detail=f"{mine['loader']} {mine['minecraft']} -> {want['loader']} "
                            f"{want['mc_version']}", ip=_client_ip(request))
    return JSONResponse({"job_id": job.id})


@app.get("/api/console/loaders")
async def console_loaders(request: Request) -> dict:
    """What kinds of server can be made, and for which Minecraft versions."""
    _customer(request)
    try:
        return {"items": await loaders.catalogue()}
    except Exception as e:
        raise _err(e)


@app.post("/api/console/allowances/{allowance_id}/server")
async def console_make_server(allowance_id: int, request: Request,
                              body: dict = Body(...)) -> Response:
    """Make the server an allowance is for: a name, a loader and a
    Minecraft version. Its size, machine and port are the allowance's."""
    user = _customer(request)
    want = _build_request(body)
    try:
        room = await allowances.get(allowance_id, user["id"])
    except allowances.AllowanceError as e:
        raise HTTPException(e.status, str(e))
    if room["server_id"]:
        raise HTTPException(409, "A server has already been made in this allowance.")
    if room["suspended"]:
        return _suspended(room=True)
    await _sold_ready(request, user, room["node"])
    await _build_limit(user)
    job = registry.create("provision", f"Create {want['name']}", server_name=want["name"])
    await registry.submit(job, "create_server", **dict(
        **want, created_by=user["username"],
        allowance={k: room[k] for k in ("id", "user_id", "node", "memory_mb")}))
    return JSONResponse({"job_id": job.id})


@app.post("/api/console/servers/{server_id}/start-over")
async def console_start_over(server_id: str, request: Request,
                             body: dict = Body(...)) -> Response:
    """Start a server again from nothing: the old one and all its files go,
    and a new one is made in the same allowance. The server's name must be
    typed out, and it must be stopped."""
    user = _customer(request)
    room = await allowances.of_server(server_id)
    mine = next((x for x in await _own_servers(user) if x["server_id"] == server_id), None)
    if room is None or mine is None or room["user_id"] != user["id"]:
        raise HTTPException(404, "Not found.")
    if room["suspended"]:
        # Starting over deletes the server and builds another: neither is
        # for a server whose payment is missing.
        return _suspended()
    if mine["stopped_by_us"]:
        # Nor for one we stopped after a report (app/abuse.py): a new server
        # in its place would be one that is not stopped, and what the report
        # was about would be gone.
        return _suspended(why=await allowances.held_why(server_id))
    if str(body.get("confirm") or "").strip() != mine["name"]:
        raise HTTPException(400, "Type the server's name to confirm.")
    want = _build_request({"name": body.get("name") or mine["name"], **{
        k: body.get(k) for k in ("loader", "minecraft")}})
    try:
        if (await engine.get_stats(server_id)).get("running"):
            raise HTTPException(409, "Stop the server first.")
    except HTTPException:
        raise
    except Exception as e:
        raise _err(e)
    await _sold_ready(request, user, room["node"])
    await _build_limit(user)
    job = registry.create("provision", f"Start {want['name']} over",
                          server_id=server_id, server_name=want["name"])
    await registry.submit(job, "start_over", server_id=server_id, **dict(
        **want, created_by=user["username"],
        allowance={k: room[k] for k in ("id", "user_id", "node", "memory_mb")}))
    return JSONResponse({"job_id": job.id})


_NO_BUILD = ("Your server cannot be made just now. That is on our side, not yours: "
             "please get in touch.")


async def _sold_ready(request: Request, user: dict, node_id: str) -> None:
    """Refuse to build for a customer on a machine whose closed network is
    not proven (agent/soldnet.py). The machine's agent would refuse the
    install and every start anyway; asked here first, the customer hears it
    at once and in plain words, and the reason goes where the owner reads
    it. A machine that cannot be asked is not refused here: the build then
    fails, or does not, on what its agent says."""
    net = await engine.sold_network(node_id)
    if net is None or net.get("closed") or not net.get("enforced"):
        return
    await auth.audit(actor=user["username"], action="console.build",
                     detail=f"refused: {node_id} cannot run sold servers yet: "
                            f"{net.get('why')}", ip=_client_ip(request), ok=False,
                     door=surfaces.CONSOLE)
    raise HTTPException(409, _NO_BUILD)


_ADDRESSY = re.compile(r"(?:[a-z][a-z0-9+.-]*://\S+)|(?:(?<![\w.])/(?:[\w.@+-]+/)+[\w.@+-]*)"
                       r"|(?:\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b)", re.I)


def _customer_job(snap: dict) -> dict:
    """A job as its customer may see it: what it is doing and how it ended.
    Not its log, and not a failure's raw text -- those name machines,
    addresses and folders that are the house's."""
    error = snap.get("error")
    if error:
        error = _ADDRESSY.sub("[...]", str(error))[:300]
    result = snap.get("result") if isinstance(snap.get("result"), dict) else {}
    return {"id": snap.get("id"), "kind": snap.get("kind"), "title": snap.get("title"),
            "server_id": snap.get("server_id"), "server_name": snap.get("server_name"),
            "status": snap.get("status"), "step": snap.get("step"),
            "percent": snap.get("percent"), "error": error,
            "created": snap.get("created"), "finished": snap.get("finished"),
            # What a screen says when the job ends: the server made, the
            # world parts reset, the jars a look-up matched. Counts and
            # names the customer chose; never a path or a machine.
            "result": {k: result[k] for k in ("server_id", "name", "loader", "minecraft",
                                              "labels", "started", "identified", "total")
                       if k in result}}


async def _own_job(request: Request, job_id: str) -> dict:
    user = _customer(request)
    snap = await registry.snapshot(job_id)
    if not snap or snap.get("door") != surfaces.CONSOLE \
            or snap.get("account") != user["username"]:
        raise HTTPException(404, "job not found")
    return snap


@app.get("/api/console/jobs")
async def console_jobs(request: Request) -> dict:
    user = _customer(request)
    return {"items": [_customer_job(j) for j in await registry.list()
                      if j.get("door") == surfaces.CONSOLE
                      and j.get("account") == user["username"]][:50]}


@app.get("/api/console/jobs/{job_id}")
async def console_job(job_id: str, request: Request) -> dict:
    return _customer_job(await _own_job(request, job_id))


# --- ordering (the customer, at the console) -----------------------------------------
# app/orders.py has the rules. Nothing here trusts what the page worked out:
# every route hands the order module what was asked and who asked.

_QUIET = {"Cache-Control": "no-store"}


def _order_refusal(e: orders.OrderError) -> JSONResponse:
    body = {"detail": str(e), **e.body}
    if e.error:
        body["error"] = e.error
    return JSONResponse(body, status_code=e.status, headers=_QUIET)


@app.get("/api/console/shop")
async def console_shop(request: Request) -> Response:
    """What can be ordered right now, where, and what has to be agreed to;
    and this customer's orders that are waiting to be paid."""
    user = _customer(request)
    try:
        return JSONResponse(await orders.offer(user), headers=_QUIET)
    except orders.OrderError as e:
        return _order_refusal(e)


@app.post("/api/console/shop/quote")
async def console_quote(request: Request, body: dict = Body(...)) -> Response:
    """What an order would come to: `plan`, `term`, `currency`, and a
    `coupon` code if there is one. Keeps nothing."""
    user = _customer(request)
    try:
        return JSONResponse(await orders.quote(user, body, ip=_client_ip(request)),
                            headers=_QUIET)
    except orders.OrderError as e:
        return _order_refusal(e)


@app.get("/api/console/orders")
async def console_orders(request: Request) -> Response:
    """This customer's own orders, newest first."""
    user = _customer(request)
    return JSONResponse({"orders": await orders.mine(user)}, headers=_QUIET)


@app.post("/api/console/orders")
async def console_order(request: Request, body: dict = Body(...)) -> Response:
    """"Pay": `plan`, `term`, `currency`, `country`, optionally `coupon` and
    `region`; `expect.first_minor`, the price the page showed; `agree`, each
    document and box with the version that was ticked. Answers with the
    order and the address of Stripe's payment page for it."""
    user = _customer(request)
    try:
        return JSONResponse(await orders.place(user, body, ip=_client_ip(request)),
                            headers=_QUIET)
    except orders.OrderError as e:
        return _order_refusal(e)


@app.get("/api/console/orders/{number}")
async def console_order_one(number: str, request: Request) -> Response:
    user = _customer(request)
    try:
        return JSONResponse({"order": await orders.get(user, number)}, headers=_QUIET)
    except orders.OrderError as e:
        return _order_refusal(e)


@app.post("/api/console/orders/{number}/pay")
async def console_order_pay(number: str, request: Request) -> Response:
    """Back to the payment page of an order that is still waiting."""
    user = _customer(request)
    try:
        return JSONResponse(await orders.pay(user, number), headers=_QUIET)
    except orders.OrderError as e:
        return _order_refusal(e)


@app.post("/api/console/orders/{number}/cancel")
async def console_order_cancel(number: str, request: Request) -> Response:
    """Give an unpaid order up: its payment page is closed and its room
    goes back."""
    user = _customer(request)
    try:
        return JSONResponse({"order": await orders.cancel(user, number)}, headers=_QUIET)
    except orders.OrderError as e:
        return _order_refusal(e)


@app.post("/api/console/orders/{number}/check")
async def console_order_check(number: str, request: Request) -> Response:
    """Has the payment arrived? Looks; makes nothing by being asked."""
    user = _customer(request)
    try:
        return JSONResponse({"order": await orders.check(user, number)}, headers=_QUIET)
    except orders.OrderError as e:
        return _order_refusal(e)


# --- what a subscription is waiting for (app/billing.py) ----------------------------


def _billing_refusal(e: billing.BillingError) -> JSONResponse:
    body = {"detail": str(e), **e.body}
    if e.error:
        body["error"] = e.error
    return JSONResponse(body, status_code=e.status, headers=_QUIET)


@app.get("/api/console/billing")
async def console_billing(request: Request) -> Response:
    """This customer's own subscriptions: until when each is paid, and for
    one that is late, when its server is suspended and deleted and whether
    it can be paid now."""
    user = _customer(request)
    return JSONResponse({"subscriptions": await billing.mine(user)}, headers=_QUIET)


@app.post("/api/console/billing/{number}/pay")
async def console_billing_pay(number: str, request: Request) -> Response:
    """"Pay now": the address of Stripe's page for the invoice that is
    waiting, for the subscription that began with order `number`."""
    user = _customer(request)
    try:
        return JSONResponse(await billing.pay_link(user, number), headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/cancel")
async def console_billing_cancel(number: str, request: Request) -> Response:
    """"Cancel": the subscription that began with order `number` ends when
    its paid time is up. It can be resumed until then."""
    user = _customer(request)
    try:
        return JSONResponse({"subscription": await billing.cancel(
            user, number, ip=_client_ip(request))}, headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/resume")
async def console_billing_resume(number: str, request: Request) -> Response:
    """"Resume": a subscription set to end goes on after all."""
    user = _customer(request)
    try:
        return JSONResponse({"subscription": await billing.resume(
            user, number, ip=_client_ip(request))}, headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/card")
async def console_billing_card(number: str, request: Request) -> Response:
    """"Change" beside the payment method: the address of Stripe's page for
    a new one. Asked from Stripe at each press."""
    user = _customer(request)
    try:
        return JSONResponse(await billing.card_link(user, number), headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.get("/api/console/billing/invoices")
async def console_billing_invoices(request: Request) -> Response:
    """This customer's own invoices, newest first."""
    user = _customer(request)
    return JSONResponse({"invoices": await billing.invoices(user)}, headers=_QUIET)


@app.post("/api/console/billing/invoices/{invoice_id}/pdf")
async def console_billing_invoice_pdf(invoice_id: int, request: Request) -> Response:
    """The address of Stripe's PDF of one of this customer's invoices, asked
    from Stripe now."""
    user = _customer(request)
    try:
        return JSONResponse(await billing.invoice_pdf(user, invoice_id), headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.get("/api/console/billing/{number}/plans")
async def console_billing_plans(number: str, request: Request) -> Response:
    """The plans the subscription that began with order `number` can move
    to, and whether it can move now."""
    user = _customer(request)
    try:
        return JSONResponse(await planchange.options(user, number), headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/quote")
async def console_billing_quote(number: str, request: Request,
                                body: dict = Body(...)) -> Response:
    """What moving to the plan `plan` comes to: for a bigger one, what is
    charged now (asked from Stripe); for a smaller one, from which renewal.
    Good for ten minutes."""
    user = _customer(request)
    try:
        return JSONResponse({"quote": await planchange.quote(
            user, number, body, ip=_client_ip(request))}, headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/change")
async def console_billing_change(number: str, request: Request,
                                 body: dict = Body(...)) -> Response:
    """Yes to a quote (`change`, with `expect`: the figure the page showed).
    `url`: Stripe's page for an upgrade's charge that did not go through
    by itself."""
    user = _customer(request)
    try:
        return JSONResponse(await planchange.confirm(user, number, body,
                                                     ip=_client_ip(request)),
                            headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/change/pay")
async def console_billing_change_pay(number: str, request: Request) -> Response:
    """Back to Stripe's page for an upgrade's charge that has not gone
    through."""
    user = _customer(request)
    try:
        return JSONResponse(await planchange.pay_link(user, number), headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/change/withdraw")
async def console_billing_change_withdraw(number: str, request: Request) -> Response:
    """"Keep my plan" (a smaller plan waiting for the renewal) or "Never
    mind" (a bigger one whose charge has not gone through)."""
    user = _customer(request)
    try:
        return JSONResponse({"subscription": await planchange.withdraw(
            user, number, ip=_client_ip(request))}, headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/refund")
async def console_billing_refund(number: str, request: Request) -> Response:
    """The first order's refund, inside its window: everything paid goes
    back and the subscription ends now (app/refunds.py)."""
    user = _customer(request)
    try:
        return JSONResponse({"subscription": await refunds.first_order(
            user, number, ip=_client_ip(request))}, headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/console/billing/{number}/withdraw")
async def console_billing_withdraw(number: str, request: Request,
                                   body: dict = Body(...)) -> Response:
    """"Confirm withdrawal" (the EU's 14-day rule): the statement (`name`,
    `email`) is kept with its time and confirmed by mail, the contract ends
    now, and the money goes back as the owner's rule says."""
    user = _customer(request)
    try:
        return JSONResponse(await refunds.withdraw(user, number, body,
                                                   ip=_client_ip(request)),
                            headers=_QUIET)
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.get("/api/console/legal/{document}")
async def console_legal(document: str, request: Request,
                        version: int | None = None) -> Response:
    """A published legal document, for reading before it is agreed to: the
    current version, or the one asked for."""
    _customer(request)
    try:
        shown = await legal.read(document, version)
    except legal.LegalError:
        shown = None
    if shown is None:
        raise HTTPException(404, "Not found.")
    return JSONResponse({k: shown[k] for k in ("document", "version", "title", "body",
                                               "published")}
                        | {"name": legal.DOCUMENTS[document]}, headers=_QUIET)


# --- two-factor sign-in and API tokens (your own) ----------------------------


def _auth_err(e: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(e, "status", 400), detail=str(e))


@app.get("/api/auth/2fa")
async def twofa_status(request: Request) -> dict:
    from app import access
    return await access.status(request.state.user["username"])


@app.post("/api/auth/2fa/setup")
async def twofa_setup(request: Request, body: dict = Body(...)) -> dict:
    """A new secret and its QR code. Not in force until a code from it is
    typed back (/enable)."""
    from app import access
    try:
        return await access.begin_setup(request.state.user["username"],
                                         str(body.get("password") or ""))
    except auth.AuthError as e:
        raise _auth_err(e)


@app.post("/api/auth/2fa/enable")
async def twofa_enable(request: Request, body: dict = Body(...)) -> dict:
    """Turn it on. The answer holds the recovery codes -- shown this once."""
    from app import access
    user = request.state.user
    try:
        out = await access.enable(user["username"], str(body.get("code") or ""))
    except auth.AuthError as e:
        raise _auth_err(e)
    await auth.audit(actor=user["username"], action="auth.2fa",
                     detail="turned two-factor sign-in on", ip=_client_ip(request))
    return out


@app.post("/api/auth/2fa/disable")
async def twofa_disable(request: Request, body: dict = Body(...)) -> dict:
    from app import access
    user = request.state.user
    try:
        await access.disable(user["username"], str(body.get("password") or ""),
                             str(body.get("code") or ""))
    except auth.AuthError as e:
        raise _auth_err(e)
    await auth.audit(actor=user["username"], action="auth.2fa",
                     detail="turned two-factor sign-in off", ip=_client_ip(request))
    return {"enabled": False}


@app.post("/api/auth/2fa/recovery")
async def twofa_recovery(request: Request, body: dict = Body(...)) -> dict:
    """A fresh set of recovery codes; the old ones stop working."""
    from app import access
    user = request.state.user
    try:
        codes = await access.regenerate_recovery(
            user["username"], str(body.get("password") or ""), str(body.get("code") or ""))
    except auth.AuthError as e:
        raise _auth_err(e)
    await auth.audit(actor=user["username"], action="auth.2fa",
                     detail="made new recovery codes", ip=_client_ip(request))
    return {"recovery_codes": codes}


@app.get("/api/auth/tokens")
async def tokens_mine(request: Request) -> dict:
    from app import access
    user = request.state.user
    return {"items": await access.list_tokens(user["id"]),
            "grantable": sorted(access.grantable_for(user)),
            "max_days": access.MAX_TOKEN_DAYS}


@app.post("/api/auth/tokens")
async def tokens_create(request: Request, body: dict = Body(...)) -> dict:
    """A new API token. The answer holds the token itself -- shown this once."""
    from app import access
    user = request.state.user
    try:
        made = await access.create_token(
            user, name=body.get("name"), permissions=body.get("permissions"),
            servers=body.get("servers"), expires_days=body.get("expires_days"),
            rack_of=_rack_of)
    except auth.AuthError as e:
        raise _auth_err(e)
    await auth.audit(actor=user["username"], action="auth.tokens.create",
                     detail=f"made token {made['item']['prefix']} ({made['item']['name']}): "
                            + ", ".join(made["item"]["permissions"]),
                     ip=_client_ip(request))
    return made


@app.delete("/api/auth/tokens/{token_id}")
async def tokens_revoke(token_id: int, request: Request) -> dict:
    from app import access
    user = request.state.user
    if not await access.revoke_token(token_id, user["id"]):
        raise HTTPException(404, "No such token.")
    await auth.audit(actor=user["username"], action="auth.tokens.revoke",
                     detail=f"revoked token {token_id}", ip=_client_ip(request))
    return {"ok": True}


# --- administration -----------------------------------------------------

@app.get("/api/admin/permissions")
async def admin_permissions() -> dict:
    return {"permissions": auth.PERMISSIONS, "roles": auth.ROLES,
            "role_permissions": auth.ROLE_PERMISSIONS,
            "global_permissions": sorted(auth.GLOBAL_PERMISSIONS)}


@app.get("/api/admin/nodes")
async def admin_nodes() -> dict:
    return {"items": await nodes.list_nodes(), "engine": engine.kind()}


@app.post("/api/admin/nodes")
async def admin_register_node(request: Request, body: dict = Body(...)) -> dict:
    """Register a node. The answer holds its agent config -- shown once."""
    try:
        made = await nodes.register(
            name=str(body.get("name") or ""), fqdn=str(body.get("fqdn") or ""),
            agent_port=int(body.get("agent_port") or 8443),
            scheme=str(body.get("scheme") or "https"),
            region=body.get("region") or None,
            panel_url=body.get("panel_url") or None,
            runtime=str(body.get("runtime") or "docker"),
            extra=body.get("agent") if isinstance(body.get("agent"), dict) else None)
    except nodes.NodeError as e:
        raise HTTPException(e.status, str(e))
    await engine.load_nodes()
    await auth.audit(actor=request.state.user["username"], action="admin.nodes.create",
                     detail=f"{made['node']['id']} at {made['node']['fqdn']}",
                     after={k: made["node"][k] for k in ("id", "fqdn", "agent_port")},
                     ip=_client_ip(request))
    return made


@app.post("/api/admin/nodes/{node_id}/certificate")
async def admin_node_certificate(node_id: str, request: Request) -> dict:
    """A new certificate for a node reached with mutual TLS: the lines of
    its agent config, shown once (app/nodetls.py)."""
    try:
        made = await nodes.renew_certificate(node_id)
    except nodes.NodeError as e:
        raise HTTPException(e.status, str(e))
    await engine.load_nodes()
    await auth.audit(actor=request.state.user["username"], action="admin.nodes.certificate",
                     detail=f"{node_id}: certificate {made['node']['tls']['fingerprint'][:16]}",
                     ip=_client_ip(request))
    return made


@app.get("/api/admin/nodes/{node_id}/system")
async def admin_node_system(node_id: str) -> dict:
    drv = engine.drivers().get(node_id)
    if drv is None or not hasattr(drv, "_call"):
        raise HTTPException(404, "no such node")
    try:
        system = dict(await drv._call("GET", "/v1/system", timeout=15))
    except Exception as e:
        raise _err(e)
    # The machine, not the business: how much memory is sold and how much of
    # it is running is the owner's to read, at config (app/pools.py).
    system.pop("pools", None)
    return system


async def _house_account(request: Request, username: str, *,
                         change: bool = True) -> dict:
    """The account an admin route is about, or the refusal.

    Two walls. A customer's account is not the panel's to see or touch, so
    it is "no such user" here. And an owner's account can only be changed by
    an owner: otherwise any admin could reset the owner's password, sign in
    as them and walk into the config address, which is the one thing the
    owner flag exists to prevent.
    """
    target = await auth.find_user(username)
    if not target or (target.get("realm") or surfaces.HOUSE) != surfaces.HOUSE:
        raise HTTPException(status_code=404, detail="No such user.")
    if target.get("role") in auth.STAFF_ROLES:
        # Billing and support staff work at the business addresses and are
        # the owner's to keep, at config (app/staff.py). An admin here who
        # could set the billing clerk's password, or turn their two-factor
        # off, would be the billing clerk; so they are not here at all.
        raise HTTPException(status_code=404, detail="No such user.")
    if change and target.get("owner") and not request.state.user.get("owner"):
        await auth.audit(actor=request.state.user["username"], action="denied.owner",
                         detail=f"tried to change the owner account {target['username']}",
                         ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=403,
                            detail="Only an owner can change an owner's account.")
    return target


@app.get("/api/admin/users")
async def admin_users() -> dict:
    # The house's own accounts. Customers are a different kind of account
    # with a different register (the support and config doors); the panel
    # neither lists nor changes them.
    users = [u for u in await auth.list_users(realm=surfaces.HOUSE)
             if u["role"] not in auth.STAFF_ROLES]     # the owner's, at config
    counts = await auth.session_counts()      # one query, not one per user
    # What each account owns, against what it may: the register shows it, and
    # an admin deciding on a quota needs the first number to choose the second.
    from app import ownership
    try:
        owned = await ownership.summary()
    except Exception:           # noqa: BLE001 -- the register still lists accounts
        owned = {}
    for u in users:
        u["sessions"] = counts.get(u["username"], 0)
        u["owns"] = owned.get(u["username"], {"servers": 0, "memory_mb": 0})
    return {"items": users}


@app.post("/api/admin/users")
async def admin_create_user(request: Request, body: dict = Body(...)) -> dict:
    try:
        user = await auth.create_user(
            username=str(body.get("username") or ""),
            password=str(body.get("password") or ""),
            role=str(body.get("role") or "member"),
            display=str(body.get("display") or ""),
            permissions=body.get("permissions"),
            scope=body.get("scope"),
            must_change=bool(body.get("must_change", True)),
        )
    except auth.AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    actor = request.state.user["username"]
    await auth.audit(actor=actor, action="admin.users.create",
               detail=f"created {user['username']} as {user['role']}",
               ip=_client_ip(request))
    return {"user": auth.public_user(user)}


@app.post("/api/admin/users/{username}")
async def admin_update_user(username: str, request: Request,
                            body: dict = Body(...)) -> dict:
    await _house_account(request, username)
    try:
        user = await auth.update_user(
            username,
            role=body.get("role"), display=body.get("display"),
            permissions=body.get("permissions"), scope=body.get("scope"),
            disabled=body.get("disabled"), unlock=body.get("unlock"),
        )
    except auth.AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    await auth.audit(actor=request.state.user["username"], action="admin.users.update",
               detail=f"changed {username}: "
                      + ", ".join(k for k, v in body.items() if v is not None),
               ip=_client_ip(request))
    return {"user": auth.public_user(user)}


@app.post("/api/admin/users/{username}/password")
async def admin_set_password(username: str, request: Request,
                             body: dict = Body(...)) -> dict:
    """An admin resets somebody's password. This is the support system.

    There is no self-service reset by design, so this is the ONLY way back
    in for a user who has forgotten theirs -- which is why it forces a
    change on next login and kills every session they had.
    """
    await _house_account(request, username)
    try:
        await auth.set_password(username, str(body.get("password") or ""),
                          must_change=bool(body.get("must_change", True)))
    except auth.AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    dropped = await auth.revoke_all(username)
    await auth.audit(actor=request.state.user["username"],
               action="admin.users.password",
               detail=f"reset the password for {username}; "
                      f"{dropped} session(s) ended",
               ip=_client_ip(request))
    return {"ok": True, "sessions_ended": dropped}


@app.delete("/api/admin/users/{username}")
async def admin_delete_user(username: str, request: Request) -> dict:
    if username == request.state.user["username"]:
        raise HTTPException(status_code=409,
                            detail="You cannot delete your own account.")
    await _house_account(request, username)
    try:
        await auth.delete_user(username)
    except auth.AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    await auth.audit(actor=request.state.user["username"], action="admin.users.delete",
               detail=f"deleted {username}", ip=_client_ip(request))
    return {"ok": True}


_REAUTH_TRIES = 5
_reauth_misses: dict[str, int] = {}     # session (by hash) -> wrong passwords in a row


@app.post("/api/admin/users/{username}/owner")
async def admin_set_owner(username: str, request: Request,
                          body: dict = Body(...)) -> dict:
    """Make an admin an owner, or stop one being an owner.

    The owner is who the config address opens for: the money, the keys, the
    memory split. Only an owner hands that out, only to a working admin, and
    only after typing their own password again -- a session left open on a
    shared computer should not be enough to give the business away.
    """
    actor = request.state.user
    if not actor.get("owner"):
        await auth.audit(actor=actor["username"], action="denied.owner",
                         detail=f"tried to change who owns the install ({username})",
                         ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=403, detail="Only an owner can do that.")
    token = _session_token(request) or ""
    key = auth._token_key(token)        # never the token itself, even in memory
    if not auth.verify_password(actor.get("password"), str(body.get("password") or "")):
        await auth.audit(actor=actor["username"], action="admin.users.owner",
                         detail="wrong password", ip=_client_ip(request), ok=False)
        # Somebody guessing here already holds the owner's session. A few
        # wrong passwords and that session is gone, which is the one thing
        # that costs a thief and not the owner (who can sign in again).
        _reauth_misses[key] = _reauth_misses.get(key, 0) + 1
        if _reauth_misses[key] >= _REAUTH_TRIES:
            _reauth_misses.pop(key, None)
            await auth.revoke(token)
            raise HTTPException(status_code=401,
                                detail="Too many wrong passwords. Sign in again.")
        raise HTTPException(status_code=403,
                            detail="That is not your current password.")
    _reauth_misses.pop(key, None)
    await _house_account(request, username)
    make = bool(body.get("owner", True))
    try:
        user = await auth.set_owner(username, make)
    except auth.AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    await auth.audit(actor=actor["username"], action="admin.users.owner",
                     detail=(f"made {username} an owner" if make
                             else f"{username} is no longer an owner"),
                     ip=_client_ip(request))
    return {"user": auth.public_user(user)}


# --- the config address: the machine's RAM split (app/pools.py) -------------------

async def _owner_with_code(request: Request, body: dict, what: str,
                           action: str = "config.pools", spend=None) -> dict:
    """The signed-in owner, after a fresh two-factor code from `body`.

    The config address only opens for an owner, and this asks again anyway:
    the rule is this route's, not the door's. The code must be a new one --
    the split decides whose memory is whose, and a session left open on a
    shared computer should not be enough to move it.

    `spend(username, code)` is what uses the code up (access.fresh_code
    unless given); it raises auth.AuthError as that does.
    """
    from app import access
    spend = spend or access.fresh_code
    actor = request.state.user
    if not actor.get("owner"):
        await auth.audit(actor=actor["username"], action="denied.owner",
                         detail=f"tried to {what}", ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=403, detail="Only an owner can do that.")
    token = _session_token(request) or ""
    key = auth._token_key(token)
    try:
        await spend(actor["username"], str(body.get("code") or ""))
    except auth.AuthError as e:
        await auth.audit(actor=actor["username"], action=action,
                         detail=f"{what}: {e}", ip=_client_ip(request), ok=False)
        if e.status == 403:
            # As with the owner's password above: whoever is guessing already
            # holds the session, so a few wrong codes cost them the session.
            _reauth_misses[key] = _reauth_misses.get(key, 0) + 1
            if _reauth_misses[key] >= _REAUTH_TRIES:
                _reauth_misses.pop(key, None)
                await auth.revoke(token)
                raise HTTPException(status_code=401,
                                    detail="Too many wrong codes. Sign in again.")
        raise HTTPException(status_code=e.status, detail=str(e))
    _reauth_misses.pop(key, None)
    return actor


async def _pools_live() -> dict[str, dict]:
    """What each machine's agent says now, asked at once; a machine that
    does not answer is left out."""
    from app import nodes as nodes_
    ids = [n["id"] for n in await nodes_.list_nodes()]
    found = await asyncio.gather(*(engine.node_live(i, timeout=4) for i in ids))
    return {i: live for i, live in zip(ids, found) if live}


@app.get("/api/config/pools")
async def config_pools(request: Request) -> dict:
    """Every machine's memory: installed, kept back, and how the rest is
    shared between the house's servers and the sold ones."""
    if not request.state.user.get("owner"):
        raise HTTPException(status_code=403, detail="Only an owner can see that.")
    from app import pools
    return {"nodes": await pools.overview(await _pools_live()),
            "min_system_mb": pools.MIN_SYSTEM_MB,
            "cpu_weight_range": list(pools.CPU_WEIGHT_RANGE)}


@app.put("/api/config/pools/{node_id}")
async def config_set_pools(node_id: str, request: Request,
                           body: dict = Body(...)) -> dict:
    """Share one machine's memory out: `system_mb`, `headroom_mb`,
    `house_mb` (the rest is what may be sold), optionally
    `commercial_cpu_weight`, and `code` -- a fresh two-factor code.

    The machine's size is never taken from the request: its agent is asked,
    now. Refused if it leaves a pool smaller than what its servers hold, or
    the house pool smaller than what is running in it at this moment.
    """
    from app import pools
    actor = await _owner_with_code(request, body, f"set the RAM split of {node_id}")
    live = await engine.node_live(node_id)
    refusal = None
    if live is None:
        refusal = (503, "That machine is not answering, so its memory cannot be shared "
                        "out right now. Try again when its agent is online.")
    elif not live["supported"]:
        refusal = (409, "That machine's agent is from before RAM pools and would not "
                        "hold the split. Update the agent first.")
    elif live.get("network") is None:
        # A split is what makes a machine sellable, and an agent that does
        # not know the closed network would put a sold server on the same
        # network as everything else.
        refusal = (409, "That machine's agent is from before the closed network for "
                        "sold servers and would not keep them apart. Update the agent "
                        "first.")
    if refusal:
        await auth.audit(actor=actor["username"], action="config.pools",
                         detail=f"{node_id}: refused: {refusal[1]}",
                         ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=refusal[0], detail=refusal[1])
    try:
        change = await pools.set_split(
            node_id, total_mb=live["total_mb"], system_mb=body.get("system_mb"),
            headroom_mb=body.get("headroom_mb"), house_mb=body.get("house_mb"),
            commercial_cpu_weight=body.get("commercial_cpu_weight"),
            hard_limits=live["memory_mode"] != "soft", running=live["running"])
    except pools.PoolError as e:
        await auth.audit(actor=actor["username"], action="config.pools",
                         detail=f"{node_id}: refused: {e}", ip=_client_ip(request),
                         ok=False)
        return JSONResponse({"detail": str(e), **e.body}, status_code=e.status)
    await auth.audit(actor=actor["username"], action="config.pools",
                     detail=f"{node_id}: {pools.describe(change)}",
                     ip=_client_ip(request))
    return {"node": node_id, **change, "agent": await _tell_agent(node_id)}


@app.post("/api/config/pools/{node_id}/network")
async def config_check_network(node_id: str, request: Request) -> dict:
    """Have a machine look at the closed network its sold servers run on,
    now (a few seconds), and say what it found. Changes nothing: it is what
    the owner presses after installing the firewall table on the machine."""
    _owner_only(request)
    net = await engine.sold_network(node_id, check=True)
    if net is None:
        raise HTTPException(status_code=503, detail=(
            "That machine is not answering, or its agent is from before the closed "
            "network for sold servers."))
    return {"node": node_id, "network": net}


@app.delete("/api/config/pools/{node_id}")
async def config_clear_pools(node_id: str, request: Request,
                             body: dict = Body(...)) -> dict:
    """Take a machine's split away: all of it is the house's again, as
    before there were pools. Refused while anything sold lives on it."""
    from app import pools
    actor = await _owner_with_code(request, body, f"remove the RAM split of {node_id}")
    try:
        change = await pools.clear_split(node_id)
    except pools.PoolError as e:
        await auth.audit(actor=actor["username"], action="config.pools",
                         detail=f"{node_id}: refused: {e}", ip=_client_ip(request),
                         ok=False)
        return JSONResponse({"detail": str(e), **e.body}, status_code=e.status)
    await auth.audit(actor=actor["username"], action="config.pools",
                     detail=f"{node_id}: {pools.describe(change)}",
                     ip=_client_ip(request))
    return {"node": node_id, **change, "agent": await _tell_agent(node_id)}


# --- customers and their allowances (the owner, at config) --------------------
#
# Until billing exists this is how a customer comes to have a server: the
# owner invites an address (or the person signs up), and gives the account
# an allowance -- room for one server of a fixed size on one machine.


def _owner_only(request: Request) -> dict:
    actor = request.state.user
    if not actor.get("owner"):
        raise HTTPException(status_code=403, detail="Only an owner can see that.")
    return actor


@app.get("/api/config/customers")
async def config_customers(request: Request) -> dict:
    """Every customer account and every allowance, with whether new
    accounts are open and whether mail can go out."""
    _owner_only(request)
    return {"customers": await allowances.customers(),
            "allowances": await allowances.everything(),
            "signup": {"open": accounts.signup_open(),
                       "switch": accounts.signup_switch(),
                       "problem": accounts.links_problem()},
            "mail": await mail.status(),
            "sizes": {"min_mb": allowances.MIN_MB, "max_mb": allowances.MAX_MB}}


@app.post("/api/config/customers/{user_id}/billing")
async def config_customer_billing(user_id: int, request: Request,
                                  body: dict = Body(...)) -> Response:
    """Mark a customer as a tester (`tester`: their orders use Stripe's
    test mode, so they pay with play money) or as one who may not order
    (`flagged`, with a `note`). Needs `code`, a fresh two-factor code: a
    tester gets real servers without paying."""
    actor = await _owner_with_code(request, body, f"change how customer #{user_id} "
                                   "is billed", action="config.customers")
    try:
        before, after = await orders.set_billing(
            user_id, tester=body.get("tester"), flagged=body.get("flagged"),
            note=body.get("note"))
    except orders.OrderError as e:
        await auth.audit(actor=actor["username"], action="config.customers",
                         detail=f"customer #{user_id}: refused: {e}",
                         ip=_client_ip(request), ok=False)
        return _order_refusal(e)
    said = []
    if before["tester"] != after["tester"]:
        said.append("is a tester now (pays in Stripe's test mode)" if after["tester"]
                    else "is no longer a tester")
    if before["flagged"] != after["flagged"]:
        said.append(f"may not order ({after['flag_note'] or 'no reason given'})"
                    if after["flagged"] else "may order again")
    await auth.audit(actor=actor["username"], action="config.customers",
                     detail=f"{after['email']} (#{user_id}) "
                            + (" and ".join(said) or "unchanged"),
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, "customer": {k: after[k] for k in (
        "id", "tester", "flagged", "flag_note")}})


@app.get("/api/config/orders")
async def config_orders(request: Request, state: str = "", before: int = 0) -> dict:
    """Orders, newest first, with what became of each; and what stands
    between each of Stripe's modes and an order being taken."""
    _owner_only(request)
    return {**await orders.listing(state=state or None, before=before or None),
            "states": list(orders.STATES), "ready": await orders.readiness()}


@app.get("/api/config/subscriptions")
async def config_subscriptions(request: Request, status: str = "", before: int = 0) -> dict:
    """Subscriptions, newest first: whose, until when each is paid, and
    where the clock of a late one stands."""
    _owner_only(request)
    return {**await billing.listing(status=status or None, before=before or None),
            "states": list(billing.STATES), "more_time_max": billing.MORE_TIME_MAX}


@app.post("/api/config/subscriptions/{sub_id}/compare")
async def config_subscription_compare(sub_id: int, request: Request) -> Response:
    """Read one subscription from Stripe now and make the record match."""
    actor = await _owner_unlocked(request, f"compare subscription #{sub_id} with Stripe")
    try:
        after = await billing.compare(sub_id)
    except billing.BillingError as e:
        return _billing_refusal(e)
    await auth.audit(actor=actor["username"], action="config.subscriptions",
                     detail=f"order {after['order']}: compared with Stripe; it is "
                            f"{after['status']}", ip=_client_ip(request))
    return JSONResponse({"ok": True, "subscription": after})


@app.post("/api/config/subscriptions/{sub_id}/more-time")
async def config_subscription_more_time(sub_id: int, request: Request,
                                        body: dict = Body(...)) -> Response:
    """Give a late subscription `days` more: every date it is waiting for
    moves that much later, and its customer is mailed the new ones. Needs
    `code`, a fresh two-factor code: it keeps a server that is not being
    paid for."""
    actor = await _owner_with_code(request, body, f"give subscription #{sub_id} more "
                                   "time", action="config.subscriptions")
    try:
        before, after = await billing.more_time(sub_id, body.get("days"))
    except billing.BillingError as e:
        await auth.audit(actor=actor["username"], action="config.subscriptions",
                         detail=f"subscription #{sub_id}: more time refused: {e}",
                         ip=_client_ip(request), ok=False)
        return _billing_refusal(e)
    await auth.audit(actor=actor["username"], action="config.subscriptions",
                     detail=f"order {after['order']} ({after['email']}): "
                            f"{body.get('days')} more days; deleted on "
                            f"{billing._day(after['unpaid']['delete_at'])} unless paid",
                     ip=_client_ip(request),
                     before={"delete_at": before["unpaid"]["delete_at"]},
                     after={"delete_at": after["unpaid"]["delete_at"]})
    return JSONResponse({"ok": True, "subscription": after})


@app.get("/api/config/subscriptions/{sub_id}/prices")
async def config_subscription_prices(sub_id: int, request: Request) -> Response:
    """The prices of its own plan a subscription can be moved to, and every
    change of its plan so far."""
    _owner_only(request)
    try:
        return JSONResponse(await planchange.prices_for(sub_id))
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/config/subscriptions/{sub_id}/move")
async def config_subscription_move(sub_id: int, request: Request,
                                   body: dict = Body(...)) -> Response:
    """Move one subscription to another price of its plan (`price_id`),
    from its next renewal; its customer is mailed at once. Needs `code`, a
    fresh two-factor code: it changes what somebody is charged."""
    actor = await _owner_with_code(request, body, f"move subscription #{sub_id} to "
                                   "another price", action="config.subscriptions")
    try:
        change = await planchange.move(sub_id, body.get("price_id"),
                                       actor=actor["username"])
    except billing.BillingError as e:
        await auth.audit(actor=actor["username"], action="config.subscriptions",
                         detail=f"subscription #{sub_id}: move to another price refused: "
                                f"{e}", ip=_client_ip(request), ok=False)
        return _billing_refusal(e)
    after = await billing.one(sub_id)
    await auth.audit(actor=actor["username"], action="config.subscriptions",
                     detail=f"order {after['order']} ({after['email']}): moves to "
                            f"{change['price']['minor']} {change['price']['currency']} "
                            f"from its renewal on {billing._day(change['applies_at'])}",
                     ip=_client_ip(request), after={"price_id": body.get("price_id")})
    return JSONResponse({"ok": True, "change": change, "subscription": after})


@app.post("/api/config/subscriptions/{sub_id}/call-off")
async def config_subscription_call_off(sub_id: int, request: Request,
                                       body: dict = Body(...)) -> Response:
    """Call off the change waiting for a subscription; its customer is told.
    Needs `code`, a fresh two-factor code."""
    actor = await _owner_with_code(request, body, f"call off the change of subscription "
                                   f"#{sub_id}", action="config.subscriptions")
    try:
        change = await planchange.call_off_by_owner(sub_id, actor=actor["username"])
    except billing.BillingError as e:
        return _billing_refusal(e)
    after = await billing.one(sub_id)
    await auth.audit(actor=actor["username"], action="config.subscriptions",
                     detail=f"order {after['order']}: plan change {change['number']} "
                            f"called off ({change['state']})", ip=_client_ip(request))
    return JSONResponse({"ok": True, "change": change, "subscription": after})


@app.get("/api/config/subscriptions/{sub_id}/money")
async def config_subscription_money(sub_id: int, request: Request) -> Response:
    """A subscription's paid invoices with what is left of each to refund,
    and every refund, withdrawal and dispute of it."""
    _owner_only(request)
    try:
        return JSONResponse(await refunds.money_of(sub_id))
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/config/subscriptions/{sub_id}/refund")
async def config_subscription_refund(sub_id: int, request: Request,
                                     body: dict = Body(...)) -> Response:
    """Refund `amount_minor` of one paid invoice (`invoice_id`), and end
    the subscription now if `end`. Needs `code`, a fresh two-factor code:
    it moves money. Only the owner refunds (the config address is theirs)."""
    actor = await _owner_with_code(request, body, f"refund subscription #{sub_id}",
                                   action="config.refunds")
    try:
        after = await refunds.by_owner(sub_id, body, actor=actor)
    except billing.BillingError as e:
        await auth.audit(actor=actor["username"], action="config.refunds",
                         detail=f"subscription #{sub_id}: refund refused: {e}",
                         ip=_client_ip(request), ok=False)
        return _billing_refusal(e)
    await auth.audit(actor=actor["username"], action="config.refunds",
                     detail=f"order {after['order']}: refund of {body.get('amount_minor')} "
                            f"(smallest unit) from {str(body.get('invoice_id') or '')[:64]}"
                            + (", and it ends now" if body.get("end") is True else "")
                            + (f": {str(body.get('reason') or '')[:200]}"
                               if body.get("reason") else ""),
                     ip=_client_ip(request),
                     after={"amount_minor": body.get("amount_minor"),
                            "end": body.get("end") is True})
    return JSONResponse({"ok": True, "money": after})


@app.get("/api/config/disputes")
async def config_disputes(request: Request, before: int = 0) -> dict:
    """Chargebacks, inquiries and fraud warnings, newest first."""
    _owner_only(request)
    return await refunds.disputes(before=before or None)


@app.get("/api/config/disputes/{dispute_id}")
async def config_dispute(dispute_id: int, request: Request) -> Response:
    """One of them, with the facts the bank may want: the order as agreed,
    the documents accepted, sign-ins, and what was done with the server."""
    _owner_only(request)
    try:
        return JSONResponse(await refunds.dispute(dispute_id))
    except billing.BillingError as e:
        return _billing_refusal(e)


@app.post("/api/config/disputes/{dispute_id}/refund-and-end")
async def config_dispute_refund(dispute_id: int, request: Request,
                                body: dict = Body(...)) -> Response:
    """After a fraud warning: refund that payment, end its subscription and
    stop the account ordering. Needs `code`, a fresh two-factor code."""
    actor = await _owner_with_code(request, body, f"refund and end after warning "
                                   f"#{dispute_id}", action="config.refunds")
    try:
        after = await refunds.refund_and_end(dispute_id, actor=actor)
    except billing.BillingError as e:
        return _billing_refusal(e)
    await auth.audit(actor=actor["username"], action="config.refunds",
                     detail=f"fraud warning #{dispute_id}"
                            + (f" (order {after['order']['number']})"
                               if after.get("order") else "")
                            + ": refunded and ended; the account may not order",
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, "dispute": after})


@app.post("/api/config/customers/invite")
async def config_invite(request: Request, body: dict = Body(...)) -> Response:
    """Send an address the link that makes an account. Works with public
    sign-up closed; needs mail, and the session unlocked: it sends mail in
    the business's name to an address of the caller's choosing, which a
    session somebody walked away from should not be able to do."""
    actor = await _owner_unlocked(request, "invite a customer")
    try:
        address = await accounts.request_signup(body.get("email"), ip=_client_ip(request),
                                                invited_by=actor)
    except (auth.AuthError, mail.MailError) as e:
        return _account_refusal(e)
    return JSONResponse({"ok": True, "email": address})


@app.post("/api/config/allowances")
async def config_grant(request: Request, body: dict = Body(...)) -> Response:
    """Give a customer room for one server: `customer_id`, `node`, a size
    (`memory_mb`, typed by hand) or a plan (`plan_id`, whose size and limits
    it then has), an optional `note`, and `code` -- a fresh two-factor code.
    Refused when the machine's commercial pool cannot hold it."""
    from app import pools
    actor = await _owner_with_code(request, body, "grant an allowance",
                                   action="config.allowance")
    # Room on a machine whose sold servers would not start is a promise that
    # cannot be kept: said here, to the owner, not later to the customer. A
    # machine that cannot be asked right now is not refused -- its agent
    # still decides at every start.
    net = await engine.sold_network(str(body.get("node") or ""))
    if net is not None and net.get("enforced") and not net.get("closed"):
        detail = ("That machine cannot run sold servers yet: "
                  f"{net.get('why') or 'its network for them is not closed'}. "
                  "Nothing was granted.")
        await auth.audit(actor=actor["username"], action="config.allowance",
                         detail=f"refused: {detail}", ip=_client_ip(request), ok=False)
        return JSONResponse({"detail": detail, "network": net}, status_code=409)
    try:
        made = await allowances.grant(
            customer_id=body.get("customer_id") or 0, node_id=str(body.get("node") or ""),
            memory_mb=body.get("memory_mb"), note=str(body.get("note") or ""),
            granted_by=actor, plan_id=body.get("plan_id"))
    except (allowances.AllowanceError, pools.PoolError, TypeError, ValueError) as e:
        await auth.audit(actor=actor["username"], action="config.allowance",
                         detail=f"refused: {e}", ip=_client_ip(request), ok=False)
        return JSONResponse({"detail": str(e), **getattr(e, "body", {})},
                            status_code=getattr(e, "status", 400))
    await auth.audit(actor=actor["username"], action="config.allowance",
                     detail=f"gave customer #{body.get('customer_id')} room for one "
                            f"{made['memory_mb']} MB server on {made['node']} "
                            f"(allowance {made['id']})", ip=_client_ip(request))
    return JSONResponse({"allowance": made})


@app.delete("/api/config/allowances/{allowance_id}")
async def config_revoke(allowance_id: int, request: Request,
                        body: dict = Body(...)) -> Response:
    """Take an unused allowance back. One with a server in it is refused
    here; ending the server is the route below."""
    actor = await _owner_with_code(request, body, f"take back allowance {allowance_id}",
                                   action="config.allowance")
    try:
        gone = await allowances.revoke(allowance_id)
    except allowances.AllowanceError as e:
        await auth.audit(actor=actor["username"], action="config.allowance",
                         detail=f"{allowance_id}: refused: {e}", ip=_client_ip(request),
                         ok=False)
        return JSONResponse({"detail": str(e), **e.body}, status_code=e.status)
    await auth.audit(actor=actor["username"], action="config.allowance",
                     detail=f"took back allowance {allowance_id} ({gone['memory_mb']} MB "
                            f"on {gone['node']})", ip=_client_ip(request))
    return JSONResponse({"ok": True})


@app.delete("/api/config/allowances/{allowance_id}/server")
async def config_end_server(allowance_id: int, request: Request,
                            body: dict = Body(...)) -> Response:
    """End the server in an allowance: stop it and delete it, files and
    all. The allowance stays (take it back afterwards if that is the
    point). Needs the server's name typed out, and a fresh code."""
    actor = await _owner_with_code(request, body, f"end the server in allowance "
                                   f"{allowance_id}", action="config.allowance")
    room = next((a for a in await allowances.everything() if a["id"] == allowance_id), None)
    if room is None or not room["server_id"]:
        raise HTTPException(status_code=404, detail="No server in that allowance.")
    if str(body.get("confirm") or "").strip() != (room["server_name"] or ""):
        raise HTTPException(status_code=400, detail="Type the server's name to confirm.")
    sid = room["server_id"]
    try:
        try:
            if (await engine.get_stats(sid)).get("running"):
                await engine.power(sid, "kill")
        except Exception:           # noqa: BLE001 -- the delete below stops it too
            pass
        await engine.delete_server(sid, delete_files=True)
        from app import ownership
        await ownership.release(sid)
    except Exception as e:
        await auth.audit(actor=actor["username"], action="config.allowance",
                         server_id=sid, detail=f"ending the server failed: {e}",
                         ip=_client_ip(request), ok=False)
        raise _err(e)
    await auth.audit(actor=actor["username"], action="config.allowance", server_id=sid,
                     detail=f"ended the server in allowance {allowance_id} "
                            f"({room['server_name']}); its files were deleted",
                     ip=_client_ip(request))
    return JSONResponse({"ok": True})


# --- unlocking, settings and keys (the owner, at config) --------------------------
# app/unlock.py has the rule: a fresh code unlocks this one session for ten
# minutes of edits to the catalogue and the settings. What moves money or
# hands out access (keys, the Stripe mode, and everything above) still takes
# a code of its own every time.

@app.exception_handler(unlock.Locked)
async def _locked(request: Request, exc: unlock.Locked) -> JSONResponse:
    return JSONResponse({"detail": str(exc), "error": "locked", "window": unlock.WINDOW},
                        status_code=403)


async def _owner_unlocked(request: Request, what: str) -> dict:
    """The signed-in owner, on a session a fresh code unlocked. Raises
    unlock.Locked (a 403 the screen answers by asking for a code)."""
    actor = request.state.user
    if not actor.get("owner"):
        await auth.audit(actor=actor["username"], action="denied.owner",
                         detail=f"tried to {what}", ip=_client_ip(request), ok=False)
        raise HTTPException(status_code=403, detail="Only an owner can do that.")
    await unlock.require(_session_token(request) or "", what)
    return actor


async def _unlock_state(request: Request) -> dict:
    end = await unlock.until(_session_token(request) or "")
    return {"unlocked": end is not None, "until": end, "window": unlock.WINDOW,
            "two_factor": bool(request.state.user.get("two_factor"))}


@app.get("/api/config/unlock")
async def config_unlock_state(request: Request) -> dict:
    """Whether this session may edit the settings now, and until when."""
    _owner_only(request)
    return await _unlock_state(request)


@app.post("/api/config/unlock")
async def config_unlock(request: Request, body: dict = Body(...)) -> dict:
    """Unlock this session for ten minutes with `code`, a fresh two-factor
    code. Not longer by asking again early: a new code starts a new ten
    minutes."""
    token = _session_token(request) or ""
    got: dict = {}

    async def spend(username: str, code: str) -> None:
        got["until"] = await unlock.open_(token, username, code)

    actor = await _owner_with_code(request, body, "unlock the settings",
                                   action="config.unlock", spend=spend)
    await auth.audit(actor=actor["username"], action="config.unlock",
                     detail=f"unlocked the settings for {unlock.WINDOW // 60} minutes",
                     ip=_client_ip(request))
    return {"unlocked": True, "until": got["until"], "window": unlock.WINDOW,
            "two_factor": True}


@app.delete("/api/config/unlock")
async def config_lock(request: Request) -> dict:
    """Lock this session again now."""
    actor = _owner_only(request)
    if await unlock.lock(_session_token(request) or ""):
        await auth.audit(actor=actor["username"], action="config.unlock",
                         detail="locked the settings again", ip=_client_ip(request))
    return await _unlock_state(request)


@app.get("/api/config/settings")
async def config_settings(request: Request) -> dict:
    """Every setting: what it is, what it holds, who last changed it."""
    _owner_only(request)
    return {"groups": list(bizsettings.GROUPS), "settings": bizsettings.describe(),
            "values": await bizsettings.everything(), "changed": await bizsettings.when(),
            # What some of them amount to right now: whether mail can go out
            # and from where, and whether anybody can ask for an account.
            "mail": await mail.status(),
            "signup": {"open": accounts.signup_open(), "switch": accounts.signup_switch(),
                       "problem": accounts.links_problem()},
            "unlock": await _unlock_state(request)}


@app.put("/api/config/settings")
async def config_set_settings(request: Request, body: dict = Body(...)) -> Response:
    """Change settings: `changes`, {key: value}, all of them or none.

    On an unlocked session; or, if any of them is one that moves money (the
    Stripe mode), with `code`, a fresh two-factor code, whatever the session.
    """
    actor = _owner_only(request)
    changes = body.get("changes")
    try:
        if not isinstance(changes, dict) or not changes:
            raise bizsettings.SettingError("Nothing to change.")
        # Looked at before a code is spent on it: a typing mistake should
        # not cost the owner half a minute's wait for the next code.
        for key, value in changes.items():
            if value is None and str(key) in bizsettings.SPECS:
                continue                    # back to its default
            bizsettings.clean(str(key), value)
    except bizsettings.SettingError as e:
        return JSONResponse({"detail": str(e), "key": e.key}, status_code=e.status)
    names = ", ".join(sorted(map(str, changes)))
    if bizsettings.needs_code(changes):
        await _owner_with_code(request, body, f"change {names}", action="config.settings")
    else:
        await _owner_unlocked(request, f"change {names}")
    try:
        if changes.get("stripe.mode") == "live":
            missing = [n for n in ("stripe.secret.live", "stripe.webhook.live")
                       if not await vault.has(n)]
            if missing:
                raise bizsettings.SettingError(
                    "Stripe cannot go live yet: " + " and ".join(
                        vault.SLOTS[n].label.lower() for n in missing)
                    + (" is" if len(missing) == 1 else " are") + " not in place.",
                    409, "stripe.mode")
        changed = await bizsettings.write(changes, by=actor["id"])
    except bizsettings.SettingError as e:
        await auth.audit(actor=actor["username"], action="config.settings",
                         detail=f"{names}: refused: {e}", ip=_client_ip(request), ok=False)
        return JSONResponse({"detail": str(e), "key": e.key}, status_code=e.status)
    for c in changed:
        words = ("the text was changed" if isinstance(c["new"], dict)
                 else f"{json.dumps(c['old'])} to {json.dumps(c['new'])}")
        await auth.audit(actor=actor["username"], action="config.settings",
                         detail=f"{c['key']}: {words}",
                         before={c["key"]: c["old"]}, after={c["key"]: c["new"]},
                         ip=_client_ip(request))
    if changed:
        await overrides.refresh()       # this process follows at once
    return JSONResponse({"changed": changed, "values": await bizsettings.everything(),
                         "unlock": await _unlock_state(request)})


@app.get("/api/config/keys")
async def config_keys(request: Request) -> dict:
    """Which keys are in place: when, by whom, and a hint. Never a key."""
    _owner_only(request)
    return {"keys": await vault.status()}


@app.put("/api/config/keys/{name}")
async def config_set_key(name: str, request: Request, body: dict = Body(...)) -> Response:
    """Put a key in its slot: `value`, and `code`, a fresh two-factor code.
    It is sealed and cannot be read back; to change it, set it again."""
    actor = _owner_only(request)
    try:
        vault.check(name, body.get("value"))      # before a code is spent on it
    except vault.VaultError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    await _owner_with_code(request, body, f"set the key {name}", action="config.keys")
    try:
        done = await vault.put(name, body.get("value"), by=actor["id"])
    except vault.VaultError as e:
        await auth.audit(actor=actor["username"], action="config.keys",
                         detail=f"{name}: refused: {e}", ip=_client_ip(request), ok=False)
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    # The log says a key was set. It never says what, nor its hint.
    await auth.audit(actor=actor["username"], action="config.keys",
                     detail=f"{'replaced' if done['replaced'] else 'set'} the key {name}",
                     ip=_client_ip(request))
    await overrides.refresh()
    return JSONResponse({"ok": True, "keys": await vault.status()})


@app.delete("/api/config/keys/{name}")
async def config_clear_key(name: str, request: Request, body: dict = Body(...)) -> Response:
    """Take a key away, with `code`, a fresh two-factor code."""
    actor = _owner_only(request)
    if name not in vault.SLOTS:
        raise HTTPException(status_code=404, detail="There is no such key.")
    await _owner_with_code(request, body, f"remove the key {name}", action="config.keys")
    if name in ("stripe.secret.live", "stripe.webhook.live") \
            and await bizsettings.get("stripe.mode") == "live":
        refusal = ("Stripe is live and needs that key. Switch Stripe to test first, or "
                   "set a new key over this one.")
        await auth.audit(actor=actor["username"], action="config.keys",
                         detail=f"{name}: refused: {refusal}", ip=_client_ip(request),
                         ok=False)
        return JSONResponse({"detail": refusal}, status_code=409)
    gone = await vault.clear(name)
    if gone:
        await auth.audit(actor=actor["username"], action="config.keys",
                         detail=f"removed the key {name}", ip=_client_ip(request))
        await overrides.refresh()
    return JSONResponse({"ok": True, "removed": gone, "keys": await vault.status()})


# --- payments: the connection to Stripe (the owner, at config) ----------------------
# app/stripelink.py has what connecting does. Looking is the owner's; asking
# Stripe again needs the session unlocked; connecting stores a signing secret
# and makes something at Stripe, so it asks for a code of its own, like a key.

def _stripe_refusal(e: Exception) -> JSONResponse:
    """What the owner is told when Stripe could not be asked, or said no.
    Stripe's own sentence, with anything shaped like a key taken out."""
    if isinstance(e, stripelink.LinkError):
        return JSONResponse({"detail": str(e), "error": e.error}, status_code=e.status)
    assert isinstance(e, stripeapi.StripeError)
    status = {"no_key": 409, "wrong_mode": 409, "key_refused": 409, "forbidden": 409,
              "invalid": 409, "conflict": 409, "busy": 503}.get(e.kind, 502)
    return JSONResponse({"detail": str(e), "error": e.kind, "unknown": e.unknown},
                        status_code=status)


def _stripe_mode(mode: str) -> str:
    if mode not in stripelink.MODES:
        raise HTTPException(status_code=404, detail="Stripe has a test mode and a live mode.")
    return mode


@app.get("/api/config/payments")
async def config_payments(request: Request) -> dict:
    """What is connected to Stripe in each mode, as last read. No key, no
    signing secret: whether each is in place."""
    _owner_only(request)
    return {**await stripelink.state(), "active": await bizsettings.get("stripe.mode"),
            "notices": await paynotices.status(), "unlock": await _unlock_state(request),
            # What is still in the way of taking an order, in each mode.
            "orders": await orders.readiness(),
            # The last daily check of billing's five rules (app/billingcheck.py).
            "check": await billingcheck.last()}


@app.post("/api/config/payments/{mode}/check")
async def config_payments_check(mode: str, request: Request) -> Response:
    """Ask Stripe again whose key this mode's is. Changes nothing at Stripe."""
    actor = await _owner_unlocked(request, "check the Stripe connection")
    _stripe_mode(mode)
    try:
        got = await stripelink.check(mode)
    except (stripeapi.StripeError, stripelink.LinkError) as e:
        await auth.audit(actor=actor["username"], action="config.payments",
                         detail=f"checking Stripe ({mode}) failed: {e}",
                         ip=_client_ip(request), ok=False)
        return _stripe_refusal(e)
    return JSONResponse({"ok": True, **got, "state": await stripelink.state()})


@app.post("/api/config/payments/{mode}/connect")
async def config_payments_connect(mode: str, request: Request,
                                  body: dict = Body(...)) -> Response:
    """Connect this mode: read the account behind its key, and put the
    address for payment notices in order at Stripe, its signing secret
    straight into the vault. Needs `code`, a fresh two-factor code."""
    actor = _owner_only(request)
    _stripe_mode(mode)
    if not await vault.has(f"stripe.secret.{mode}"):         # before a code is spent on it
        return JSONResponse({"detail": f"Save the Stripe secret key for {mode} mode first.",
                             "error": "no_key"}, status_code=409)
    await _owner_with_code(request, body, f"connect Stripe ({mode})",
                           action="config.payments")
    try:
        done = await stripelink.connect(mode, by=actor["id"])
    except (stripeapi.StripeError, stripelink.LinkError) as e:
        await auth.audit(actor=actor["username"], action="config.payments",
                         detail=f"connecting Stripe ({mode}) failed: {e}",
                         ip=_client_ip(request), ok=False)
        return _stripe_refusal(e)
    account, endpoint = done["account"], done["endpoint"]
    words = (f"notice address {endpoint['did']}" if endpoint["ok"]
             else f"notice address not registered ({endpoint['why']})")
    if endpoint["ok"] and endpoint["did"] in ("registered", "replaced"):
        # Until a moment ago Stripe had nowhere to send this mode's notices
        # (or sent them to an address whose secret is gone): ask for what
        # the last few days held. Not being able to is no reason to fail.
        try:
            done["missed"] = await paynotices.missed(mode)
        except stripeapi.StripeError as e:
            done["missed"] = {"error": e.kind}
    # The log says which account and what was done. Never a key or a secret.
    await auth.audit(actor=actor["username"], action="config.payments",
                     detail=f"connected Stripe ({mode}): account "
                            f"{account['id'] if account else 'not readable'}; {words}",
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, **done, "keys": await vault.status()})


@app.get("/api/config/payments/notices")
async def config_notices(request: Request, mode: str = "", state: str = "",
                         before: int = 0) -> dict:
    """The notices log, newest first: what Stripe told us and what became of
    each. Which thing a notice was about, never what it said."""
    _owner_only(request)
    return {**await paynotices.listing(mode=mode or None, state=state or None,
                                       before=before or None),
            "status": await paynotices.status()}


@app.post("/api/config/payments/notices/{notice_id}/again")
async def config_notice_again(notice_id: int, request: Request) -> Response:
    """Put a notice that was given up on back in the queue."""
    actor = await _owner_unlocked(request, "run a payment notice again")
    try:
        view = await paynotices.again(notice_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="No such notice.") from None
    except paynotices.NotAgain as e:
        return JSONResponse({"detail": str(e), "error": "not_again"}, status_code=409)
    await auth.audit(actor=actor["username"], action="config.payments",
                     detail=f"ran notice {view['event']} ({view['kind']}, {view['mode']}) again",
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, "notice": view})


@app.post("/api/config/payments/{mode}/missed")
async def config_payments_missed(mode: str, request: Request) -> Response:
    """Ask Stripe for notices that did not reach us: the ones it could not
    deliver, and the last few days in full. Changes nothing at Stripe."""
    actor = await _owner_unlocked(request, "ask Stripe for missed notices")
    _stripe_mode(mode)
    try:
        got = await paynotices.missed(mode)
    except stripeapi.StripeError as e:
        return _stripe_refusal(e)
    await auth.audit(actor=actor["username"], action="config.payments",
                     detail=f"asked Stripe ({mode}) for missed notices: "
                            f"{got['new']} new of {got['seen']} read",
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, **got, "status": await paynotices.status()})


@app.post("/api/config/payments/rules")
async def config_payments_rules(request: Request) -> Response:
    """Check billing's five rules now, rather than at the day's check: after
    putting right something it found. Reads Stripe; changes nothing."""
    actor = await _owner_unlocked(request, "check the billing rules")
    result = await billingcheck.run(force=True)
    await auth.audit(actor=actor["username"], action="config.payments",
                     detail="checked the billing rules: " + (
                         "all five hold" if result and result["ok"] else
                         f"{len((result or {}).get('findings') or [])} thing(s) do not add up"),
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, "check": await billingcheck.last()})


@app.get("/api/config/alerts")
async def config_alerts(request: Request) -> dict:
    """Where the staff alerts go: the address, whether Discord is set, and
    whether mail can be sent at all."""
    if not request.state.user.get("owner"):
        raise HTTPException(status_code=403, detail="Only an owner can see that.")
    return {"alerts": await staffalerts.where_to()}


@app.post("/api/config/alerts/test")
async def config_alerts_test(request: Request) -> Response:
    """A test alert to every place alerts go, now."""
    actor = await _owner_unlocked(request, "send a test alert")
    try:
        sent = await staffalerts.test()
    except staffalerts.AlertError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    await auth.audit(actor=actor["username"], action="config.alerts",
                     detail="sent a test alert to "
                     + " and ".join(w for w in ("mail" if sent["email"] else "",
                                                "Discord" if sent["discord"] else "") if w),
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, **sent})


# --- backups kept off the machine (app/offsite.py) ---------------------------------
# Reading needs the owner. Starting them makes and shows the recovery key, so
# it takes a fresh code of its own; running a night or a drill now needs the
# session unlocked. The storage's keys are set under Keys, like any other.

_offsite_tasks: set[asyncio.Task] = set()


def _offsite_refusal(e: Exception) -> JSONResponse:
    return JSONResponse({"detail": str(e)}, status_code=getattr(e, "status", 400))


@app.get("/api/config/backups")
async def config_backups(request: Request) -> dict:
    from app import offsite
    _owner_only(request)
    live = {}
    for nid in engine.drivers():
        try:
            live[nid] = await engine.node_live(nid)
        except Exception:               # noqa: BLE001 -- shown as not answering
            pass
    return {"backups": await offsite.view(live), "unlock": await _unlock_state(request)}


@app.post("/api/config/backups/start")
async def config_backups_start(request: Request, body: dict = Body(...)) -> Response:
    from app import offsite
    actor = await _owner_with_code(request, body, "start backups kept off the machine",
                                   action="config.backups")
    try:
        got = await offsite.start(by=actor.get("id"), username=actor["username"])
    except offsite.OffsiteError as e:
        await auth.audit(actor=actor["username"], action="config.backups", ok=False,
                         detail=f"could not start backups: {e}", ip=_client_ip(request))
        return _offsite_refusal(e)
    return JSONResponse({"ok": True, **got, "backups": await offsite.view()})


async def _offsite_now(request: Request, what: str, work) -> Response:
    from app import offsite
    actor = await _owner_unlocked(request, what)
    view = await offsite.view()
    if view["missing"]:
        return JSONResponse({"detail": "Backups are not set up yet. Missing: "
                             + "; ".join(view["missing"]) + "."}, status_code=409)
    if view["running"]:
        return JSONResponse({"detail": "A backup run or a drill is going already."},
                            status_code=409)
    task = asyncio.create_task(work())
    _offsite_tasks.add(task)
    task.add_done_callback(_offsite_tasks.discard)
    await auth.audit(actor=actor["username"], action="config.backups", detail=what,
                     ip=_client_ip(request))
    return JSONResponse({"ok": True, "started": True}, status_code=202)


@app.post("/api/config/backups/run")
async def config_backups_run(request: Request) -> Response:
    from app import offsite
    return await _offsite_now(request, "ran the backups now",
                              lambda: offsite.night(force=True))


@app.post("/api/config/backups/drill")
async def config_backups_drill(request: Request) -> Response:
    from app import offsite
    return await _offsite_now(request, "ran the restore drill now", offsite.drill)


# --- what is for sale: plans, prices and coupons (the owner, at config) -------------
# app/catalogue.py has the rules. Reading needs the owner; every change needs
# the session unlocked (above), and is in the log with what it was before.

def _catalogue_refusal(e: catalogue.CatalogueError) -> JSONResponse:
    return JSONResponse({"detail": str(e), **e.body}, status_code=e.status)


async def _catalogue_change(request: Request, what: str, action: str, work) -> Any:
    """Run one change to the catalogue for the unlocked owner; a refusal is
    logged and re-raised for the route to answer with."""
    actor = await _owner_unlocked(request, what)
    try:
        return actor, await work()
    except catalogue.CatalogueError as e:
        await auth.audit(actor=actor["username"], action=action,
                         detail=f"{what}: refused: {e}", ip=_client_ip(request), ok=False)
        raise


def _money(amount_minor: int, currency: str) -> str:
    places = catalogue.CURRENCIES.get(currency, (2, 0))[0]
    return f"{amount_minor / 10 ** places:.{places}f} {currency.upper()}"


async def _floor() -> int:
    return int(await bizsettings.get("discount.floor_pct"))


@app.get("/api/config/plans")
async def config_plans(request: Request) -> dict:
    """Every plan with its prices, past and present, and what a plan and a
    price may be."""
    _owner_only(request)
    return {"plans": await catalogue.plans(),
            "currencies": {code: {"decimals": places, "least_minor": least}
                           for code, (places, least) in catalogue.CURRENCIES.items()},
            "terms": dict(catalogue.TERMS), "max_amount_minor": catalogue.MAX_AMOUNT,
            "bounds": {key: list(span) for key, span in catalogue._BOUNDS.items()},
            "floor_pct": await _floor(), "unlock": await _unlock_state(request)}


@app.post("/api/config/plans")
async def config_make_plan(request: Request, body: dict = Body(...)) -> Response:
    """Make a plan: `code`, `name`, `ram_mb`, `disk_gb`, and optionally
    `cpu_pct`, `backup_slots`, `max_databases`, `blurb`, `position`,
    `active`. It has no price until one is set."""
    try:
        actor, plan = await _catalogue_change(
            request, "make a plan", "config.plans", lambda: catalogue.create_plan(body))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    await auth.audit(actor=actor["username"], action="config.plans",
                     detail=f"made the plan {plan['code']} ({plan['name']}, "
                            f"{plan['ram_mb']} MB)",
                     after=_plan_for_log(plan), ip=_client_ip(request))
    return JSONResponse({"plan": plan})


def _plan_for_log(plan: dict) -> dict:
    """A plan's own fields, for the log (not its prices or who holds it)."""
    return {k: plan[k] for k in ("code", "name", "blurb", "ram_mb", "cpu_pct", "disk_gb",
                                 "backup_slots", "max_databases", "position", "active")}


@app.put("/api/config/plans/{plan_id}")
async def config_change_plan(plan_id: int, request: Request,
                             body: dict = Body(...)) -> Response:
    """Change a plan's name, text, size, place or whether it is on offer.
    Room already given by it keeps what the plan said when it was given."""
    try:
        actor, (before, plan) = await _catalogue_change(
            request, f"change plan {plan_id}", "config.plans",
            lambda: catalogue.update_plan(plan_id, body))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    if before:
        await auth.audit(actor=actor["username"], action="config.plans",
                         detail=f"changed the plan {plan['code']}: "
                                + ", ".join(sorted(before)),
                         before=before, after={k: plan[k] for k in before},
                         ip=_client_ip(request))
    return JSONResponse({"plan": plan, "changed": sorted(before)})


@app.delete("/api/config/plans/{plan_id}")
async def config_delete_plan(plan_id: int, request: Request) -> Response:
    """Remove a plan nobody was ever given or sold. Any other is taken off
    offer instead."""
    try:
        actor, plan = await _catalogue_change(
            request, f"remove plan {plan_id}", "config.plans",
            lambda: catalogue.delete_plan(plan_id))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    await auth.audit(actor=actor["username"], action="config.plans",
                     detail=f"removed the plan {plan['code']} ({plan['name']})",
                     before=_plan_for_log(plan), ip=_client_ip(request))
    return JSONResponse({"ok": True})


@app.put("/api/config/plans/{plan_id}/prices")
async def config_set_price(plan_id: int, request: Request,
                           body: dict = Body(...)) -> Response:
    """Say what a plan costs from now on: `currency`, `term`,
    `amount_minor`. The price on offer is retired and kept; this is a new
    one. Whoever pays the old price is not moved by this."""
    try:
        actor, done = await _catalogue_change(
            request, f"set a price of plan {plan_id}", "config.prices",
            lambda: catalogue.set_price(plan_id, currency=body.get("currency"),
                                        term=body.get("term"),
                                        amount_minor=body.get("amount_minor")))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    new, old = done["price"], done["replaced"]
    if new:
        was = f" (was {_money(old['amount_minor'], old['currency'])})" if old else ""
        await auth.audit(actor=actor["username"], action="config.prices",
                         detail=f"{done['plan']['code']}, per {new['term']}: "
                                f"{_money(new['amount_minor'], new['currency'])}{was}",
                         before={"price_id": old["id"], "amount_minor": old["amount_minor"]}
                         if old else None,
                         after={"price_id": new["id"], "amount_minor": new["amount_minor"],
                                "currency": new["currency"], "term": new["term"]},
                         ip=_client_ip(request))
    return JSONResponse({"plan": done["plan"], "price": new, "replaced": old,
                         "changed": bool(new)})


@app.delete("/api/config/prices/{price_id}")
async def config_retire_price(price_id: int, request: Request) -> Response:
    """Stop offering a price, with nothing in its place. It is kept."""
    try:
        actor, done = await _catalogue_change(
            request, f"retire price {price_id}", "config.prices",
            lambda: catalogue.retire_price(price_id))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    old = done["price"]
    await auth.audit(actor=actor["username"], action="config.prices",
                     detail=f"{done['plan']['code']}, per {old['term']}: no longer offered "
                            f"in {old['currency'].upper()} "
                            f"(was {_money(old['amount_minor'], old['currency'])})",
                     before={"price_id": old["id"], "amount_minor": old["amount_minor"]},
                     ip=_client_ip(request))
    return JSONResponse({"plan": done["plan"], "price": old})


@app.get("/api/config/coupons")
async def config_coupons(request: Request) -> dict:
    """Every coupon, and the floor no discount goes below."""
    _owner_only(request)
    floor = await _floor()
    return {"coupons": await catalogue.coupons(floor_pct=floor, now=time.time()),
            "floor_pct": floor, "most_percent": catalogue.most_percent_off(floor),
            "currencies": sorted(catalogue.CURRENCIES),
            "decimals": {code: places for code, (places, _) in catalogue.CURRENCIES.items()},
            "unlock": await _unlock_state(request)}


def _coupon_words(c: dict) -> str:
    worth = (f"{c['value']}% off" if c["kind"] == "percent"
             else f"{_money(c['value'], c['currency'])} off")
    return f"{c['code']} ({worth})"


@app.post("/api/config/coupons")
async def config_make_coupon(request: Request, body: dict = Body(...)) -> Response:
    """Make a coupon: `kind` (percent or amount), `value`, `currency` for
    an amount, and optionally `code` (one is made up if not given),
    `max_redemptions`, `expires`, `note`. Refused past the floor."""
    floor = await _floor()
    try:
        actor, coupon = await _catalogue_change(
            request, "make a coupon", "config.coupons",
            lambda: catalogue.create_coupon(body, floor_pct=floor, now=time.time()))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    await auth.audit(actor=actor["username"], action="config.coupons",
                     detail=f"made the coupon {_coupon_words(coupon)}",
                     after={k: coupon[k] for k in ("code", "kind", "value", "currency",
                                                   "max_redemptions", "expires", "active")},
                     ip=_client_ip(request))
    return JSONResponse({"coupon": coupon})


@app.put("/api/config/coupons/{coupon_id}")
async def config_change_coupon(coupon_id: int, request: Request,
                               body: dict = Body(...)) -> Response:
    """Switch a coupon on or off, limit its uses, date it, annotate it.
    Its code and what it is worth do not change."""
    floor = await _floor()
    try:
        actor, (before, coupon) = await _catalogue_change(
            request, f"change coupon {coupon_id}", "config.coupons",
            lambda: catalogue.update_coupon(coupon_id, body, floor_pct=floor,
                                            now=time.time()))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    if before:
        await auth.audit(actor=actor["username"], action="config.coupons",
                         detail=f"changed the coupon {coupon['code']}: "
                                + ", ".join(sorted(before)),
                         before=before, after={k: coupon[k] for k in before},
                         ip=_client_ip(request))
    return JSONResponse({"coupon": coupon, "changed": sorted(before)})


@app.delete("/api/config/coupons/{coupon_id}")
async def config_delete_coupon(coupon_id: int, request: Request) -> Response:
    """Remove a coupon nobody has used. A used one is switched off instead."""
    floor = await _floor()
    try:
        actor, coupon = await _catalogue_change(
            request, f"remove coupon {coupon_id}", "config.coupons",
            lambda: catalogue.delete_coupon(coupon_id, floor_pct=floor, now=time.time()))
    except catalogue.CatalogueError as e:
        return _catalogue_refusal(e)
    await auth.audit(actor=actor["username"], action="config.coupons",
                     detail=f"removed the coupon {_coupon_words(coupon)}",
                     ip=_client_ip(request))
    return JSONResponse({"ok": True})


# --- announcements, legal documents and the mail test (the owner, at config) -------
# Reading needs the owner; a change needs the session unlocked.

@app.get("/api/config/notices")
async def config_notices(request: Request) -> dict:
    """Every announcement, the maintenance switch, and what the console
    and the storefront are showing right now."""
    _owner_only(request)
    notices.forget()
    return {"announcements": await notices.everything(),
            "maintenance": {"on": await bizsettings.get("maintenance.on"),
                            "message": await bizsettings.get("maintenance.message")},
            "showing": {door: await notices.current(door) for door in ("console", "home")},
            "scopes": list(notices.SCOPES), "tones": list(notices.TONES),
            "max_text": notices.MAX_TEXT, "unlock": await _unlock_state(request)}


async def _notice_change(request: Request, what: str, work) -> Any:
    actor = await _owner_unlocked(request, what)
    try:
        return actor, await work()
    except notices.NoticeError as e:
        await auth.audit(actor=actor["username"], action="config.notices",
                         detail=f"{what}: refused: {e}", ip=_client_ip(request), ok=False)
        raise


@app.post("/api/config/notices")
async def config_make_notice(request: Request, body: dict = Body(...)) -> Response:
    """Write an announcement: `text`, `scope` (console, home or all), and
    optionally `tone`, `starts`, `ends`."""
    try:
        actor, made = await _notice_change(request, "write an announcement",
                                           lambda: notices.create(body))
    except notices.NoticeError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    await auth.audit(actor=actor["username"], action="config.notices",
                     detail=f"wrote an announcement for {made['scope']}: {made['text']}",
                     after={k: made[k] for k in ("scope", "text", "tone", "starts", "ends")},
                     ip=_client_ip(request))
    return JSONResponse({"announcement": made})


@app.put("/api/config/notices/{notice_id}")
async def config_change_notice(notice_id: int, request: Request,
                               body: dict = Body(...)) -> Response:
    """Change an announcement's text, where it shows, or when."""
    try:
        actor, (before, now_) = await _notice_change(
            request, f"change announcement {notice_id}",
            lambda: notices.update(notice_id, body))
    except notices.NoticeError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    if before:
        await auth.audit(actor=actor["username"], action="config.notices",
                         detail=f"changed announcement {notice_id}: "
                                + ", ".join(sorted(before)),
                         before=before, after={k: now_[k] for k in before},
                         ip=_client_ip(request))
    return JSONResponse({"announcement": now_, "changed": sorted(before)})


@app.delete("/api/config/notices/{notice_id}")
async def config_delete_notice(notice_id: int, request: Request) -> Response:
    """Remove an announcement."""
    try:
        actor, gone = await _notice_change(request, f"remove announcement {notice_id}",
                                           lambda: notices.delete(notice_id))
    except notices.NoticeError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    await auth.audit(actor=actor["username"], action="config.notices",
                     detail=f"removed an announcement for {gone['scope']}: {gone['text']}",
                     ip=_client_ip(request))
    return JSONResponse({"ok": True})


@app.get("/api/config/legal")
async def config_legal(request: Request) -> dict:
    """Each legal document: its current version and how many there were."""
    _owner_only(request)
    return {"documents": await legal.overview(), "max_body": legal.MAX_BODY,
            "unlock": await _unlock_state(request)}


@app.get("/api/config/legal/{document}")
async def config_legal_document(document: str, request: Request,
                                version: int | None = None) -> Response:
    """One document: every version without its text, and the text of one
    (`?version=`, else the current one)."""
    _owner_only(request)
    try:
        return JSONResponse({"document": document, "label": legal.DOCUMENTS.get(document),
                             "versions": await legal.versions(document),
                             "shown": await legal.read(document, version)})
    except legal.LegalError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)


@app.post("/api/config/legal/{document}")
async def config_publish_legal(document: str, request: Request,
                               body: dict = Body(...)) -> Response:
    """Publish the next version of a document: `title`, `body`, and a
    `note` on what changed. Earlier versions are kept as they were; there
    is no editing one and no taking one back."""
    actor = await _owner_unlocked(request, f"publish the {document} document")
    try:
        made = await legal.publish(document, title=body.get("title"), body=body.get("body"),
                                   note=body.get("note") or "", by=actor["id"])
    except legal.LegalError as e:
        await auth.audit(actor=actor["username"], action="config.legal",
                         detail=f"{document}: refused: {e}", ip=_client_ip(request),
                         ok=False)
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    await auth.audit(actor=actor["username"], action="config.legal",
                     detail=f"published version {made['version']} of {document} "
                            f"({made['characters']} characters)"
                            + (f": {made['note']}" if made["note"] else ""),
                     after={"document": document, "version": made["version"],
                            "title": made["title"]}, ip=_client_ip(request))
    return JSONResponse({"published": made})


@app.post("/api/config/mail/test")
async def config_mail_test(request: Request, body: dict = Body(...)) -> Response:
    """Send one test mail to `to`, now, and say whether the mail server
    took it. One mailbox gets a few of these an hour."""
    actor = await _owner_unlocked(request, "send a test mail")
    try:
        address = mail.normalise(body.get("to"))
    except mail.MailError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    wait = await throttle.attempt(throttle.MAIL_ADDRESS, address)
    if wait:
        return JSONResponse({"detail": "That address was sent mail a moment ago. Try "
                                       f"again {throttle.words(wait)}."}, status_code=429)
    why = await mail.send_test(address, brand=accounts.brand())
    await auth.audit(actor=actor["username"], action="config.mail",
                     detail=f"test mail to {mail.masked(address)}: "
                            + (f"not sent: {why}" if why else "taken by the mail server"),
                     ip=_client_ip(request), ok=not why)
    return JSONResponse({"ok": not why, "problem": why, "mail": await mail.status()})


# --- the config address: staff (app/staff.py), and the business's own log -----------

def _staff_refusal(e: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(e, "status", 400), detail=str(e))


async def _staff_change(request: Request, body: dict, what: str) -> dict:
    """The owner, after a fresh code: every change to who works here needs
    one of its own, whatever the session's unlock says."""
    return await _owner_with_code(request, body, what, action="config.staff")


@app.get("/api/config/staff")
async def config_staff(request: Request) -> dict:
    """Everybody who can open a business address: the owners, and the
    billing and support staff, with whether each has two-factor on."""
    if not request.state.user.get("owner"):
        raise HTTPException(status_code=403, detail="Only an owner can see that.")
    from app import staff
    return {"staff": await staff.everyone(),
            "roles": auth.STAFF_ROLES,
            "password_hours": staff.PASSWORD_HOURS,
            # Where each of them signs in, to pass on with the password.
            "addresses": {door: surfaces.origin(door)
                          for door in (surfaces.DASH, surfaces.SUPPORT)}}


@app.post("/api/config/staff")
async def config_staff_create(request: Request, body: dict = Body(...)) -> Response:
    """A new member of staff. The answer holds their first password, made
    up here and shown this once: they replace it when they first sign in,
    and then set up two-factor before anything else."""
    from app import staff
    try:
        name = auth.normalise_username(str(body.get("username") or ""))
        staff._role(body.get("role"))
    except (auth.AuthError, staff.StaffError) as e:
        raise _staff_refusal(e)
    actor = await _staff_change(request, body, f"add {name} to the staff")
    try:
        made, password = await staff.create(username=name, role=body.get("role"),
                                            display=body.get("display") or "")
    except staff.StaffError as e:
        await auth.audit(actor=actor["username"], action="config.staff",
                         detail=f"add {name}: {e}", ip=_client_ip(request), ok=False)
        raise _staff_refusal(e)
    await auth.audit(actor=actor["username"], action="config.staff",
                     detail=f"added {made['username']} to the staff as {made['role']}",
                     after={"username": made["username"], "role": made["role"]},
                     ip=_client_ip(request))
    return JSONResponse({"member": made, "password": password,
                         "password_hours": staff.PASSWORD_HOURS},
                        headers={"Cache-Control": "no-store"})


@app.put("/api/config/staff/{username}")
async def config_staff_change(username: str, request: Request,
                              body: dict = Body(...)) -> dict:
    """Change a member of staff: which role, the name shown, switched off
    or on, or a lock from wrong passwords cleared."""
    from app import staff
    try:
        target = await staff._staff(username)
    except staff.StaffError as e:
        raise _staff_refusal(e)
    actor = await _staff_change(request, body, f"change {target['username']}")
    try:
        before, after, changed = await staff.change(
            target["username"], role=body.get("role"), display=body.get("display"),
            disabled=body.get("disabled"), unlock=body.get("unlock"))
    except staff.StaffError as e:
        await auth.audit(actor=actor["username"], action="config.staff",
                         detail=f"change {target['username']}: {e}",
                         ip=_client_ip(request), ok=False)
        raise _staff_refusal(e)
    kept = ("role", "display", "disabled")
    await auth.audit(actor=actor["username"], action="config.staff",
                     detail=f"changed {after['username']}: " + ", ".join(changed),
                     before={k: before[k] for k in kept}, after={k: after[k] for k in kept},
                     ip=_client_ip(request))
    return {"member": after, "changed": changed}


@app.post("/api/config/staff/{username}/password")
async def config_staff_password(username: str, request: Request,
                                body: dict = Body(...)) -> Response:
    """A new made-up password for somebody who has lost theirs, shown this
    once. Every session they had ends."""
    from app import staff
    try:
        target = await staff._staff(username)
    except staff.StaffError as e:
        raise _staff_refusal(e)
    actor = await _staff_change(request, body,
                                f"replace the password of {target['username']}")
    try:
        password, ended = await staff.replace_password(target["username"])
    except staff.StaffError as e:
        raise _staff_refusal(e)
    await auth.audit(actor=actor["username"], action="config.staff",
                     detail=f"replaced the password of {target['username']}; "
                            f"{ended} session(s) ended", ip=_client_ip(request))
    return JSONResponse({"password": password, "password_hours": staff.PASSWORD_HOURS,
                         "sessions_ended": ended, "member": await staff.one(target["username"])},
                        headers={"Cache-Control": "no-store"})


@app.delete("/api/config/staff/{username}/2fa")
async def config_staff_two_factor(username: str, request: Request,
                                  body: dict = Body(...)) -> dict:
    """Turn a member of staff's two-factor off (a lost phone, no recovery
    codes). Their sessions end, and the address they next sign in at shows
    them the setup before anything else."""
    from app import staff
    try:
        target = await staff._staff(username)
    except staff.StaffError as e:
        raise _staff_refusal(e)
    actor = await _staff_change(request, body,
                                f"reset two-factor for {target['username']}")
    try:
        was, ended = await staff.reset_two_factor(target["username"])
    except staff.StaffError as e:
        raise _staff_refusal(e)
    await auth.audit(actor=actor["username"], action="config.staff",
                     detail=f"reset two-factor for {target['username']} (it was "
                            f"{'on' if was else 'off'}); {ended} session(s) ended",
                     ip=_client_ip(request))
    return {"was_enabled": was, "sessions_ended": ended,
            "member": await staff.one(target["username"])}


@app.delete("/api/config/staff/{username}/sessions")
async def config_staff_sessions(username: str, request: Request,
                                body: dict = Body(...)) -> dict:
    """Sign a member of staff out everywhere."""
    from app import staff
    try:
        target = await staff._staff(username)
    except staff.StaffError as e:
        raise _staff_refusal(e)
    actor = await _staff_change(request, body, f"sign {target['username']} out")
    ended = await staff.end_sessions(target["username"])
    await auth.audit(actor=actor["username"], action="config.staff",
                     detail=f"ended {ended} session(s) of {target['username']}",
                     ip=_client_ip(request))
    return {"sessions_ended": ended}


@app.delete("/api/config/staff/{username}")
async def config_staff_remove(username: str, request: Request,
                              body: dict = Body(...)) -> dict:
    """Take a member of staff's account away."""
    from app import staff
    try:
        target = await staff._staff(username)
    except staff.StaffError as e:
        raise _staff_refusal(e)
    actor = await _staff_change(request, body, f"remove {target['username']} from the staff")
    try:
        was = await staff.remove(target["username"])
    except staff.StaffError as e:
        raise _staff_refusal(e)
    await auth.audit(actor=actor["username"], action="config.staff",
                     detail=f"removed {was['username']} ({was['role']}) from the staff",
                     before={"username": was["username"], "role": was["role"]},
                     ip=_client_ip(request))
    return {"removed": was["username"]}


@app.get("/api/config/log")
async def config_log(request: Request, limit: int = 200, actor: str = "", action: str = "",
                     door: str = "", since: float = 0.0, q: str = "",
                     bare: bool = False) -> dict:
    """What was done at the addresses the business is run from, and at the
    customers': who changed a price, who was given room, who signed in.
    The panel's own log stays at the panel. `bare` also shows the guard's
    note of each bare request beside the entry that says what it did."""
    if not request.state.user.get("owner"):
        raise HTTPException(status_code=403, detail="Only an owner can see that.")
    doors = (door,) if door in auth.BUSINESS_LOG else auth.BUSINESS_LOG
    without = () if bare else auth.BARE_CONFIG_REQUESTS
    return {"items": await auth.audit_entries(limit=min(max(1, limit), 500), actor=actor,
                                              action=action, since=since, query=q,
                                              doors=doors, with_door=True, without=without),
            "actions": await auth.audit_actions(doors=auth.BUSINESS_LOG, without=without),
            "doors": list(auth.BUSINESS_LOG)}


async def _tell_agent(node_id: str) -> dict:
    """Push a machine's split to its agent. If it cannot be told now it
    asks again by itself the next time it starts; say which happened."""
    from app import pools
    async with db.session() as s:
        from app.db.models import Node
        node = await s.get(Node, node_id)
        split = pools.for_agent(node) if node is not None else {"configured": False}
    answer = await engine.push_pools(node_id, split)
    if answer is None:
        return {"told": False, "detail": "The machine did not answer; it picks the "
                                         "split up the next time its agent starts."}
    return {"told": True, "kernel": bool(answer.get("kernel")),
            "kernel_why": answer.get("kernel_why")}


@app.delete("/api/admin/users/{username}/2fa")
async def admin_reset_2fa(username: str, request: Request) -> dict:
    """Turn somebody's two-factor sign-in off (a lost phone and no recovery
    codes). Their sessions end; they sign in with the password and can set
    it up again."""
    await _house_account(request, username)
    from app import access
    try:
        was = await access.admin_reset(username)
    except auth.AuthError as e:
        raise _auth_err(e)
    dropped = await auth.revoke_all(username)
    await auth.audit(actor=request.state.user["username"], action="admin.users.2fa",
                     detail=f"reset two-factor for {username} (it was "
                            f"{'on' if was else 'off'}); {dropped} session(s) ended",
                     ip=_client_ip(request))
    return {"ok": True, "was_enabled": was, "sessions_ended": dropped}


@app.get("/api/admin/users/{username}/servers")
async def admin_user_grants(username: str, request: Request) -> dict:
    await _house_account(request, username, change=False)
    try:
        return {"items": await access.grants_of(username), "grantable": access.GRANTABLE}
    except auth.AuthError as e:
        raise _auth_err(e)


@app.post("/api/admin/users/{username}/servers/{server_id}")
async def admin_set_grant(username: str, server_id: str, request: Request,
                          body: dict = Body(...)) -> dict:
    """What `username` may do on this one server, on top of their role. An
    empty list takes it away."""
    await _house_account(request, username)
    from app import access
    try:
        grant = await access.set_grant(username, server_id, body.get("permissions"))
    except auth.AuthError as e:
        raise _auth_err(e)
    await auth.audit(actor=request.state.user["username"], action="admin.users.grant",
                     server_id=server_id,
                     detail=(f"gave {username} " + ", ".join(grant["permissions"]))
                     if grant else f"took {username}'s rights on the server away",
                     ip=_client_ip(request))
    return {"grant": grant}


@app.delete("/api/admin/users/{username}/servers/{server_id}")
async def admin_remove_grant(username: str, server_id: str, request: Request) -> dict:
    await _house_account(request, username)
    from app import access
    try:
        await access.set_grant(username, server_id, [])
    except auth.AuthError as e:
        raise _auth_err(e)
    await auth.audit(actor=request.state.user["username"], action="admin.users.grant",
                     server_id=server_id,
                     detail=f"took {username}'s rights on the server away",
                     ip=_client_ip(request))
    return {"grant": None}


@app.get("/api/instances/{server_id}/access")
async def instance_access(server_id: str) -> dict:
    """Who can reach this server, how, and with which permissions (admins)."""
    from app import access
    return {"items": await access.server_access(server_id, _rack_of),
            "grantable": access.GRANTABLE}


@app.get("/api/admin/tokens")
async def admin_tokens() -> dict:
    from app import access
    return {"items": await access.list_tokens()}


@app.delete("/api/admin/tokens/{token_id}")
async def admin_revoke_token(token_id: int, request: Request) -> dict:
    from app import access
    if not await access.revoke_token(token_id):
        raise HTTPException(404, "No such token.")
    await auth.audit(actor=request.state.user["username"], action="admin.tokens.revoke",
                     detail=f"revoked token {token_id}", ip=_client_ip(request))
    return {"ok": True}


@app.get("/api/admin/users/{username}/sessions")
async def admin_user_sessions(username: str, request: Request) -> dict:
    await _house_account(request, username, change=False)
    return {"items": await auth.sessions_for(username)}


@app.delete("/api/admin/users/{username}/sessions")
async def admin_end_sessions(username: str, request: Request) -> dict:
    await _house_account(request, username)
    dropped = await auth.revoke_all(username)
    await auth.audit(actor=request.state.user["username"],
               action="admin.users.sessions",
               detail=f"ended {dropped} session(s) for {username}",
               ip=_client_ip(request))
    return {"ok": True, "ended": dropped}


@app.get("/api/admin/audit")
async def admin_audit(limit: int = 200, actor: str = "", action: str = "",
                      server_id: str = "", since: float = 0.0,
                      q: str = "") -> dict:
    # The panel's own log: what customers do at the console and what the
    # owner does at the business doors is kept from it (auth.PANEL_LOG).
    return {"items": await auth.audit_entries(limit=limit, actor=actor, action=action,
                                        server_id=server_id, since=since,
                                        query=q, doors=auth.PANEL_LOG)}


@app.get("/api/admin/audit/actions")
async def admin_audit_actions() -> dict:
    return {"actions": await auth.audit_actions(doors=auth.PANEL_LOG),
            "actors": sorted({u["username"]
                              for u in await auth.list_users(realm=surfaces.HOUSE)
                              if u["role"] not in auth.STAFF_ROLES})}


# The backdrop, resolved server-side rather than probed from the browser.
#
# The shipped default is a hand-drawn SVG scene per theme (see
# dev/tools/make_backdrop.py). If someone drops a real photograph in as
# `bg-sakura-light.<ext>` / `bg-sakura-dark.<ext>` it should just take over,
# with no code change and no edit to the stylesheet.
#
# Done here, as a redirect, rather than with a fetch() probe in app.js:
# the server already knows what is on disk, so there is no request that has
# to 404 first, nothing to cache in localStorage, and no flash of the wrong
# picture while the probe is in flight. The stylesheet points at this path
# forever and the answer changes underneath it.
#
# Registered BEFORE the /assets mount, because a Mount swallows everything
# beneath its prefix and whichever is declared first wins.
_BACKDROP_FALLBACK = {"light": "sakura-light.svg", "dark": "sakura-dark.svg"}
_BACKDROP_EXT = (".avif", ".webp", ".jpg", ".jpeg", ".png", ".svg")


@app.get("/assets/backdrop/{theme}")
async def backdrop(theme: str) -> Response:
    """Redirect to whichever backdrop image is actually present."""
    if theme not in _BACKDROP_FALLBACK:
        raise HTTPException(status_code=404, detail="unknown theme")
    img = STATIC_DIR / "img"
    for ext in _BACKDROP_EXT:
        override = img / f"bg-sakura-{theme}{ext}"
        if override.is_file():
            return RedirectResponse(f"/assets/{override.name}", status_code=307)
    return RedirectResponse(f"/assets/{_BACKDROP_FALLBACK[theme]}",
                            status_code=307)


if STATIC_DIR.exists():
    app.mount("/static", _StaticCache(directory=str(STATIC_DIR)), name="static")
    # Images are addressed as `/assets/NAME` throughout the front end, which
    # keeps every art reference short and lets the folder be reorganised
    # without touching a hundred call sites.
    if (STATIC_DIR / "img").is_dir():
        app.mount("/assets", _StaticCache(directory=str(STATIC_DIR / "img")),
                  name="assets")


def _page(name: str, missing: int = 500) -> Response:
    try:
        html = (STATIC_DIR / name).read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(missing, "frontend is missing from this image"
                            if missing == 500 else "Not found.")
    return Response(content=html, media_type="text/html",
                    headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/")
async def index(request: Request) -> Response:
    """Serve the shell of whichever door this is.

    The panel's is the interface every install has had. The other doors get
    one small page each until their own interface is built: enough to sign
    in and see that the session belongs to that address alone.
    """
    door = _door(request)
    if door == surfaces.PANEL:
        return _page("index.html")
    if door == surfaces.HOME:
        return _page("home.html")
    return _page("door.html")


@app.get("/status")
async def status_page(request: Request) -> Response:
    """The public status page (its data is /api/status)."""
    if _door(request) not in policy.doors_of("GET", "/api/status"):
        raise HTTPException(404, "Not found.")
    return _page("status.html", missing=404)


@app.get("/favicon.ico")
async def favicon():
    path = STATIC_DIR / "icon.png"
    if not path.is_file():
        raise HTTPException(404, "no icon")
    return FileResponse(path, media_type="image/png")


# --- the dashboard address (app/dashboard.py) ---------------------------------------
# Read only: every route here is a GET, and none of them changes anything,
# here or at Stripe. Who sees which section is dashboard.SECTIONS; a section
# that is not yours answers 403, the same at every route.


def _dash(request: Request, section: str | None = None) -> dict:
    user = request.state.user
    if section is not None and not dashboard.may(user, section):
        raise HTTPException(status_code=403, detail="That is not shown to your role.")
    return user


def _dash_refusal(e: dashboard.DashError) -> JSONResponse:
    return JSONResponse({"detail": str(e)}, status_code=e.status)


@app.get("/api/dash")
async def dash_front(request: Request) -> dict:
    """Which sections this account has; for the owner, where alerts go."""
    return await dashboard.front(_dash(request))


@app.get("/api/dash/servers")
async def dash_servers(request: Request) -> dict:
    _dash(request, "servers")
    return await dashboard.servers()


@app.get("/api/dash/machines")
async def dash_machines(request: Request) -> dict:
    _dash(request, "machines")
    return await dashboard.machines()


@app.get("/api/dash/revenue")
async def dash_revenue(request: Request, mode: str = "", month: str = "") -> Response:
    _dash(request, "revenue")
    try:
        chosen = dashboard.mode_of(mode, await bizsettings.get("stripe.mode"))
        return JSONResponse(await dashboard.revenue(chosen, month or None))
    except dashboard.DashError as e:
        return _dash_refusal(e)


@app.get("/api/dash/revenue/compare")
async def dash_revenue_compare(request: Request, mode: str = "", month: str = ""
                               ) -> Response:
    """A month of revenue beside Stripe's own lists. Reads Stripe."""
    user = _dash(request, "revenue")
    try:
        chosen = dashboard.mode_of(mode, await bizsettings.get("stripe.mode"))
        return JSONResponse(await dashboard.compare(chosen, month or None,
                                                    who=user.get("id")))
    except dashboard.DashError as e:
        return _dash_refusal(e)


@app.get("/api/dash/orders")
async def dash_orders(request: Request) -> dict:
    user = _dash(request, "orders")
    return await dashboard.failed_orders(money=dashboard.may(user, "revenue"))


@app.get("/api/dash/alerts")
async def dash_alerts(request: Request) -> dict:
    return await dashboard.alerts(_dash(request))


# --- support: tickets, and a customer's server under their grant -----------------------
#
# app/support.py. At the console each route finds the caller's own; at the
# support address each says which roles may do what. A server is never
# reached through these: under a grant it is reached through its own routes,
# which the guard opened for this one request (`acting_under`).


async def _supported(call) -> Response:
    try:
        return JSONResponse(await call, headers={"Cache-Control": "no-store"})
    except support.SupportError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)


def _bounded(body: dict, *names: str) -> None:
    """A field that is not a plain value is refused before anything reads
    it (a list where words go, a dict where a level goes)."""
    for name in names:
        if isinstance(body.get(name), (dict, list)):
            raise HTTPException(400, f"{name} is not that kind of value.")


@app.get("/api/console/tickets")
async def console_tickets(request: Request) -> Response:
    user = request.state.user

    async def everything() -> dict:
        servers = await _own_servers(user)
        return {"tickets": await support.my_tickets(user),
                "categories": support.CATEGORIES, "most_open": support.MAX_OPEN,
                "servers": [{"id": x["server_id"], "name": x["name"]} for x in servers]}
    return await _supported(everything())


@app.post("/api/console/tickets")
async def console_ticket_open(request: Request, body: dict = Body(...)) -> Response:
    _bounded(body, "category", "subject", "body", "server_id")
    return await _supported(support.open_ticket(
        request.state.user, category=body.get("category"), subject=body.get("subject"),
        body=body.get("body"), server_id=body.get("server_id") or None))


@app.get("/api/console/tickets/{number}")
async def console_ticket(number: str, request: Request) -> Response:
    return await _supported(support.my_ticket(request.state.user, number))


@app.post("/api/console/tickets/{number}/reply")
async def console_ticket_reply(number: str, request: Request,
                               body: dict = Body(...)) -> Response:
    _bounded(body, "body")
    return await _supported(support.customer_reply(request.state.user, number,
                                                   body.get("body")))


@app.post("/api/console/tickets/{number}/close")
async def console_ticket_close(number: str, request: Request) -> Response:
    return await _supported(support.customer_close(request.state.user, number))


@app.post("/api/console/tickets/{number}/access")
async def console_ticket_access(number: str, request: Request,
                                body: dict = Body(...)) -> Response:
    """The access switch: {"level": "console" | "files" | "full"} on, or
    {"level": null} off."""
    _bounded(body, "level")
    return await _supported(support.switch(request.state.user, number,
                                           body.get("level") or None))


@app.get("/api/console/support-log")
async def console_support_log(request: Request, server: str = "") -> Response:
    async def lines() -> dict:
        return {"lines": await support.my_log(request.state.user, server or None)}
    return await _supported(lines())


@app.get("/api/support")
async def support_front(request: Request) -> Response:
    """Who is here, what they may do, and the lists' sizes."""
    user = request.state.user

    async def front() -> dict:
        support._staff(user)
        counts = (await support.queue(user, "waiting"))["counts"]
        return {"me": {"name": user.get("display") or user["username"],
                       "role": user.get("role"), "owner": bool(user.get("owner"))},
                "may_work": support.may_work(user), "counts": counts,
                "staff": await support.staff_list(), "categories": support.CATEGORIES,
                "priorities": list(support.PRIORITIES),
                "levels": support.LEVEL_WORDS, "hours": support.GRANT_HOURS,
                "reports": await _report_counts(user)}
    return await _supported(front())


async def _report_counts(user: dict) -> dict | None:
    """For the owner and admins, how many reports wait; None for the rest."""
    from app import abuse
    if not abuse.may_handle(user):
        return None
    return (await abuse.reports(user, "new"))["counts"]


@app.get("/api/support/tickets")
async def support_tickets(request: Request, view: str = "waiting") -> Response:
    return await _supported(support.queue(request.state.user, view))


@app.get("/api/support/tickets/{number}")
async def support_ticket(number: str, request: Request) -> Response:
    return await _supported(support.staff_ticket(request.state.user, number))


@app.post("/api/support/tickets/{number}/reply")
async def support_ticket_reply(number: str, request: Request,
                               body: dict = Body(...)) -> Response:
    _bounded(body, "body", "internal")
    return await _supported(support.staff_reply(request.state.user, number, body.get("body"),
                                                internal=bool(body.get("internal"))))


@app.post("/api/support/tickets/{number}/set")
async def support_ticket_set(number: str, request: Request,
                             body: dict = Body(...)) -> Response:
    _bounded(body, "priority", "assignee", "status")
    return await _supported(support.staff_set(
        request.state.user, number, priority=body.get("priority"),
        assignee=body.get("assignee"), status=body.get("status")))


@app.post("/api/support/tickets/{number}/ask")
async def support_ticket_ask(number: str, request: Request,
                             body: dict = Body(...)) -> Response:
    _bounded(body, "level")
    return await _supported(support.ask_access(request.state.user, number,
                                               body.get("level")))


async def _handled(call) -> Response:
    from app import abuse
    try:
        return JSONResponse(await call, headers={"Cache-Control": "no-store"})
    except abuse.AbuseError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)


@app.get("/api/support/reports")
async def support_reports(request: Request, state: str = "new") -> Response:
    from app import abuse
    return await _handled(abuse.reports(request.state.user, state))


@app.get("/api/support/reports/{number}")
async def support_report(number: str, request: Request) -> Response:
    from app import abuse
    return await _handled(abuse.one(request.state.user, number))


@app.post("/api/support/reports/{number}/link")
async def support_report_link(number: str, request: Request,
                              body: dict = Body(...)) -> Response:
    from app import abuse
    _bounded(body, "server_id")
    return await _handled(abuse.link(request.state.user, number, body.get("server_id")))


@app.post("/api/support/reports/{number}/decide")
async def support_report_decide(number: str, request: Request,
                                body: dict = Body(...)) -> Response:
    from app import abuse
    _bounded(body, "decision", "ground", "statement")
    return await _handled(abuse.decide(
        request.state.user, number, decision=body.get("decision"),
        ground=body.get("ground"), statement=body.get("statement")))


@app.post("/api/support/reports/{number}/release")
async def support_report_release(number: str, request: Request,
                                 body: dict = Body(...)) -> Response:
    from app import abuse
    _bounded(body, "statement")
    return await _handled(abuse.release(request.state.user, number, body.get("statement")))


@app.get("/api/support/servers")
async def support_find_servers(request: Request, find: str = "") -> Response:
    """Sold servers by the port players join on, or part of the name: for
    reports and the owner's emergency access."""
    from app import abuse

    async def found() -> dict:
        return {"servers": await abuse.find(request.state.user, find)}
    return await _handled(found())


@app.post("/api/support/emergency")
async def support_emergency(request: Request, body: dict = Body(...)) -> Response:
    """The owner's emergency access to one sold server: a fresh code and a
    reason every time; the customer is mailed the reason."""
    from app import abuse
    _bounded(body, "server_id", "reason", "code")
    user = request.state.user
    if not user.get("owner"):
        return JSONResponse({"detail": "Only the owner has emergency access."},
                            status_code=403)
    try:
        # The reason and the server are checked before the code is spent.
        abuse._text(body.get("reason"), abuse.REASON_MAX, "the reason",
                    least=abuse.REASON_MIN)
        async with db.session() as s:
            await abuse._sold(s, body.get("server_id"))
    except abuse.AbuseError as e:
        return JSONResponse({"detail": str(e)}, status_code=e.status)
    await _owner_with_code(request, body, "use emergency access", action="support.emergency")
    return await _handled(abuse.emergency(user, body.get("server_id"), body.get("reason")))


@app.post("/api/support/emergency/end")
async def support_emergency_end(request: Request, body: dict = Body(...)) -> Response:
    from app import abuse
    _bounded(body, "server_id")

    async def ended() -> dict:
        return {"ended": await abuse.end_emergency(request.state.user, body.get("server_id"))}
    return await _handled(ended())


@app.get("/api/instances/{server_id}/support")
async def support_server(server_id: str, request: Request) -> Response:
    """The server a customer's grant let this request into, as the support
    address shows it above the console. The guard found the grant."""
    acting = request.state.user.get("acting_under")
    if not acting or acting.get("server") != server_id:
        return JSONResponse({"detail": "Not found."}, status_code=404)
    return await _supported(support.server_card(acting))


# --- one image, two processes ---------------------------------------------------
#
# The public process (BLESSFORGE_SERVE=public) answers the home page and the
# customer console; the private one answers the panel and the business
# doors. They are the same code, and the guard already refuses a route at a
# door it does not belong to. This goes one step further for the process
# that faces the internet: the routes of doors it does not serve are taken
# out of its table altogether, so a mistake in the guard, a spoofed Host
# header or a proxy that forwards the wrong name still finds nothing there
# to call.

def _prune_routes() -> int:
    served = surfaces.served()
    if not surfaces.split() or served >= frozenset(surfaces.ALL):
        return 0
    kept, dropped = [], 0
    for route in app.router.routes:
        path = getattr(route, "path", None)
        if path is None:
            # Something holding routes of its own (an included router): what
            # it serves cannot be read here, so a split process drops it.
            dropped += 1
            continue
        if path.startswith("/api") and path != "/api/healthz":
            concrete = re.sub(r"\{[^}]*\}", "x", path)
            methods = (getattr(route, "methods", None) or {"GET"}) - {"HEAD", "OPTIONS"}
            if not any(policy.doors_of(m, concrete) & served for m in methods):
                dropped += 1
                continue
        kept.append(route)
    app.router.routes[:] = kept
    return dropped


_PRUNED = _prune_routes()
