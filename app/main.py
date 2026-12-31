import asyncio
import faulthandler
import inspect
import logging
import re
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response

from .config import ROOT, settings
from . import static_assets
from . import cron, stats, worker_lease, usage_recovery
from . import accounts, changelog, db, chat_store, chat_runs, chat_events, chat_recaps, chat_titles, host_events, retention, sources as sources_module
from .api import http_errors, router as api_router
from .web import router as web_router
from .web import call as call_routes
from .web.terminal import ws_router as terminal_ws_router
from .agent_http import router as agent_http_router
from .sources import bootstrap, refresh_due_catalogs, start_pools, warm_catalogs
from .sources.chatgpt import refresh_due as chatgpt_refresh_due
from .sources.grok import refresh_due
from .sources.grok_version import refresh_due as grok_version_refresh_due
from .sources.kimi import refresh_due as kimi_refresh_due
from .sources.antigravity import refresh_due as antigravity_refresh_due, refresh_stale_quotas as antigravity_refresh_stale_quotas
from .sources.antigravity_version import refresh_due as antigravity_version_refresh_due
from .sources.claude import refresh_due as claude_refresh_due
from .sources.cursor import refresh_due as cursor_refresh_due
from .sources.nanogpt import refresh_due as nanogpt_refresh_due
from .sources.refuseless import refresh_due as refuseless_refresh_due
from .sources.lyber import refresh_due as lyber_refresh_due
from .sources.openrouter import refresh_due as openrouter_refresh_due
from .pricing import auto_price_due
from .plan_usage.cycles import build_due_job as plan_cycles_due
from .plan_usage.fetch import fetch_due as provider_usage_due
from .providers import logins
from .sources.usage_walk import WALK_PAUSE, walk_next
from .security import AccessLogRedactor, MaxBodyMiddleware, SecurityHeadersMiddleware

logger = logging.getLogger(__name__)
logging.getLogger("uvicorn.access").addFilter(AccessLogRedactor())
_REFRESH_INTERVAL = 60
_REFRESH_MAX_BACKOFF = 300


_STALL_BEAT = 5


def _stderr_is_a_file() -> bool:
    """faulthandler writes to stderr's descriptor: a stderr without one (a
    captured or missing stream) gets no stack dumps and no stall guard."""
    try:
        return sys.stderr.fileno() >= 0
    except (AttributeError, OSError, ValueError):
        return False


async def _stall_guard(limit: int):
    """Ends a server whose event loop stopped running: each beat re-arms a
    timer that, left alone for `limit` seconds, prints every thread's stack
    and exits 1. faulthandler's timer thread needs neither the loop nor the
    GIL, so it also fires while C code holds both."""
    try:
        while True:
            faulthandler.dump_traceback_later(limit, exit=True)
            await asyncio.sleep(_STALL_BEAT)
    finally:
        faulthandler.cancel_dump_traceback_later()


async def _maintenance_loop(app: FastAPI):
    """Independent watchdog for run-state recovery: never shares a cadence,
    backoff, or failure domain with the external refresh jobs."""
    while True:
        await asyncio.sleep(_REFRESH_INTERVAL)
        try:
            await asyncio.to_thread(chat_store.prune_events)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Chat event prune failed")
        try:
            await worker_lease.require()
            await asyncio.to_thread(chat_runs.reap_orphans)
            await chat_runs.resume_queued()
            await asyncio.to_thread(chat_runs.sweep_wakes)
            app.state.maintenance_beat = asyncio.get_running_loop().time()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Chat run reaper failed")
        try:
            from . import command_jobs

            # Every process: live jobs are held by the process that runs them.
            await asyncio.to_thread(command_jobs.cancel_orphans)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Failed to cancel command jobs of deleted threads")
        try:
            from . import ssh_pool

            await ssh_pool.reap_idle()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("SSH idle reap failed")


async def _retention_loop():
    """Retention in a task of its own: a long sweep (a backlog after downtime
    or a newly set limit) must not hold up the maintenance loop's run reaper
    and wakes. retention.tick keeps the 10-minute cadence."""
    while True:
        await asyncio.sleep(_REFRESH_INTERVAL)
        try:
            await retention.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Chat retention sweep failed")


# Seconds a booting process waits for the chat worker lock: covers a restart
# whose old process is still shutting down.
WORKER_LOCK_WAIT = 30


class WorkerLock:
    """One chat worker per database, across every folder and machine: a
    MariaDB named lock held by a connection of its own for the process's
    lifetime. A serving worker must never reacquire a lost lock: another
    worker could already have recovered its runs in the meantime."""

    _NAME = worker_lease.LOCK_NAME

    def __init__(self, url: str):
        self._url = url
        self._conn = None

    def acquire(self, wait: int = 0) -> bool:
        from .mysql_compat import connect as mysql_connect

        self.close()
        conn = mysql_connect(self._url)
        try:
            row = conn.native(f"SELECT GET_LOCK({self._NAME}, %s), CONNECTION_ID()", (wait,)).fetchone()
            got = row[0] == 1
            self.session_id = row[1]
            conn.commit()
        except BaseException:
            conn.close()
            raise
        if not got:
            conn.close()
            return False
        self._conn = conn
        return True

    def held(self) -> bool:
        try:
            mine = self._conn is not None and self._conn.native(
                f"SELECT IS_USED_LOCK({self._NAME}) = CONNECTION_ID()").fetchone()[0] == 1
            if mine:
                self._conn.commit()
                return True
        except Exception:
            logger.warning("Chat worker lock connection failed", exc_info=True)
        if worker_lease.owner is not None:
            return False
        try:
            return self.acquire()
        except Exception:
            logger.exception("Could not take the chat worker lock again")
            return False

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


async def _guard_worker(lock):
    """Fail-stop on lease loss, just as for a frozen loop. Only a fresh
    lifespan may recover runs, reestablish connectors and resume scheduling."""
    while True:
        await asyncio.sleep(5)
        if not await asyncio.to_thread(lock.held):
            logger.critical("Lost the chat worker lock; stopping this worker")
            raise SystemExit(1)


# The upgrade cleanup guard needs sustained readiness, not just uptime.
HEALTHY_AFTER = 600


async def _healthy_marker():
    since = None
    while True:
        healthy, *_ = await _health_state()
        now = asyncio.get_running_loop().time()
        if not healthy:
            since = None
        elif since is None:
            since = now
        elif now - since >= HEALTHY_AFTER:
            try:
                await asyncio.to_thread(changelog.record_healthy)
                return
            except Exception:
                logger.exception("Could not record this release as healthy")
        await asyncio.sleep(_REFRESH_INTERVAL)


async def _resume_reprices():
    """After boot, not before: an interrupted walk can outlast the 120 s the
    updater gives a start to answer."""
    try:
        await asyncio.to_thread(db.resume_reprices)
    except Exception:
        logger.exception("Could not resume interrupted reprice walks")


async def _update_check_loop():
    while True:
        try:
            await asyncio.to_thread(changelog.check_upstream)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Update check failed")
        await asyncio.sleep(changelog.CHECK_INTERVAL)


async def _run_refresh_job(name: str, job) -> str | None:
    try:
        await asyncio.wait_for(job(), timeout=120)
        return None
    except asyncio.TimeoutError:
        logger.error("Background refresh timed out for %s", name)
        return f"{name}: timeout"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Background refresh failed for %s", name)
        return f"{name}: {type(exc).__name__}"


async def _usage_walk_loop(app: FastAPI):
    """The stalest paid accounts first, more per hop in a bigger pool
    (usage_walk._hop_size), with a pause between hops."""
    while True:
        try:
            await walk_next()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Usage walk failed")
            app.state.walk_healthy = False
            app.state.walk_errors = ["usage walk: failed"]
        else:
            app.state.walk_healthy = True
            app.state.walk_errors = []
        app.state.walk_beat = asyncio.get_running_loop().time()
        await asyncio.sleep(WALK_PAUSE)


async def _refresh_loop(app: FastAPI):
    provider_jobs = (
        ("grok client version", grok_version_refresh_due),
        ("grok credentials", refresh_due),
        ("chatgpt credentials", chatgpt_refresh_due),
        ("kimi credentials", kimi_refresh_due),
        ("antigravity client version", antigravity_version_refresh_due),
        ("antigravity credentials", antigravity_refresh_due),
        ("antigravity stale quota", antigravity_refresh_stale_quotas),
        ("claude credentials", claude_refresh_due),
        ("cursor credentials", cursor_refresh_due),
        ("openrouter catalog", openrouter_refresh_due),
        ("nanogpt catalog", nanogpt_refresh_due),
        ("refuseless catalog", refuseless_refresh_due),
        ("lyber prices", lyber_refresh_due),
        ("provider catalogs", refresh_due_catalogs),
        ("provider usage figures", provider_usage_due),
    )
    local_jobs = (
        ("usage reconciliation", usage_recovery.reconcile),
        ("model pricing", auto_price_due),
        ("plan cycles", plan_cycles_due),
        ("sign-in sweep", logins.sweep),
    )
    # Each job backs off on its own: one failing catalog job used to
    # double the shared delay and hold OAuth refresh back for up to 5 minutes.
    delays = {name: _REFRESH_INTERVAL for name, _ in (*provider_jobs, *local_jobs)}
    skip = dict.fromkeys(delays, 0)
    errors: dict[str, str] = {}
    while True:
        await asyncio.sleep(_REFRESH_INTERVAL)
        for name in skip:
            skip[name] -= 1
        try:
            due = [(name, job) for name, job in provider_jobs if skip[name] <= 0]
            results = await asyncio.gather(*(_run_refresh_job(name, job) for name, job in due))
            outcomes = [(name, err) for (name, _), err in zip(due, results)]
            for name, job in local_jobs:
                if skip[name] <= 0:
                    outcomes.append((name, await _run_refresh_job(name, job)))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background refresh cycle failed")
            outcomes = []
        for name, err in outcomes:
            delays[name] = min(_REFRESH_MAX_BACKOFF, delays[name] * 2) if err else _REFRESH_INTERVAL
            skip[name] = delays[name] // _REFRESH_INTERVAL
            if err:
                errors[name] = err
            else:
                errors.pop(name, None)
        app.state.refresh_last_cycle = db.now()
        app.state.refresh_beat = asyncio.get_running_loop().time()
        app.state.refresh_errors = list(errors.values())
        app.state.refresh_healthy = not errors


def _refresh_done(app: FastAPI, task: asyncio.Task) -> None:
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    app.state.refresh_healthy = False
    app.state.refresh_errors = [f"refresh task stopped: {type(exc).__name__ if exc else 'unknown'}"]
    if exc:
        logger.error("Background refresh task stopped", exc_info=(type(exc), exc, exc.__traceback__))


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = None
    maint_task = None
    walk_task = None
    worker_lock = None
    # asyncio's default executor is min(32, cpu+4) threads (8 on a 4-core
    # host): every off-loop DB call, checkpoint, and socket replay shares it.
    # Size it to the database pool instead so a saturated pool queues in
    # worker threads instead of serializing the whole process.

    # kill -USR1 <pid> prints every thread's stack to the log, frozen loop or not.
    dumps = _stderr_is_a_file()
    if not dumps:
        logger.warning("stderr is not a file: no stack dump on SIGUSR1 and no stall guard")
    usr1 = dumps and hasattr(signal, "SIGUSR1")
    if usr1:
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(
        ThreadPoolExecutor(
            max_workers=max(8, settings.database_pool_size),
            thread_name_prefix="fuse-io",
        )
    )
    # Hash /static once before the first page asks for asset versions. With
    # immutable URLs the tree is the one this process ships (a deploy
    # restarts it), so nothing needs re-checking per render.
    await asyncio.to_thread(static_assets.warm, compress=settings.static_immutable)
    await asyncio.to_thread(static_assets.build_id)
    if settings.static_immutable:
        static_assets.freeze()
    try:
        url = (getattr(settings, "database_url", "") or "").strip()
        if not url.startswith("mysql://"):
            raise RuntimeError("Fuse requires a configured MariaDB database")
        worker_lock = WorkerLock(url)
        if not await asyncio.to_thread(worker_lock.acquire, WORKER_LOCK_WAIT):
            raise RuntimeError("Dashboard runs require one Fuse worker per database.")
        app.state.worker_lock = worker_lock
        worker_lease.owner = worker_lock.session_id
        db.connect()
        with db.tx() as conn:
            packet_limit = conn.packet_limit()
        if packet_limit < 64 * 1024 * 1024:
            logger.warning("MariaDB max_allowed_packet is %d bytes; large turns may be refused. "
                           "Configure at least 64 MiB for chat transcripts.", packet_limit)
        changelog.record_deploy()
        accounts.validate_credential_encryption()
        if accounts.ensure_setup_token():
            logger.warning("No account exists yet. Register the first admin using the token in %s.",
                           accounts.SETUP_TOKEN_FILE)
        from .sources.token_store import claim_refresh_ownership

        claim_refresh_ownership()
        from . import command_jobs

        await asyncio.to_thread(usage_recovery.recover)
        # First: ending a run stopped before the restart ends its commands too.
        command_jobs.recover()
        chat_store.recover_runs()
        from . import terminal

        terminal.recover()
        from . import skill_install, skills

        recovered_skills = skill_install.sweep_partial_swaps(
            row_hash=lambda uid, slug: (skills.get_row(uid, slug) or {}).get("content_hash")
        )
        if recovered_skills:
            logger.warning("Recovered skill directories from partial swaps: %s", recovered_skills)
        chat_runs._stopping = False
        chat_events.start()
        host_events.start()
        chat_store.start_publisher()
        await bootstrap()
        start_pools()
        warm_catalogs()
        from . import agent_hub

        # Before resuming runs: their first tool call lands before any
        # connector has reconnected, and should wait for it, not fail.
        agent_hub.mark_started()
        from . import code_mode

        # Before any turn: its prompt says whether there is a run_code.
        await code_mode.probe()
        await chat_runs.resume_queued()
        await asyncio.to_thread(chat_runs.sweep_wakes)
        from . import schedules as schedules_mod

        for name in _CRITICAL_LOOPS:
            setattr(app.state, name + "_beat", loop.time())
        schedules_mod.recover()
        schedules_mod.reconcile()
        sched_task = asyncio.create_task(schedules_mod.loop(app), name="fuse-schedules")
        app.state.schedules_task = sched_task
        from . import task_watches

        task_watches.recover()
        app.state.watches_task = asyncio.create_task(task_watches.loop(app), name="fuse-watches")
        app.state.refresh_healthy = True
        app.state.refresh_errors = []
        app.state.refresh_last_cycle = None
        app.state.walk_healthy = True
        app.state.walk_errors = []
        task = asyncio.create_task(_refresh_loop(app), name="fuse-refresh")
        task.add_done_callback(lambda done: _refresh_done(app, done))
        app.state.refresh_task = task
        walk_task = asyncio.create_task(_usage_walk_loop(app), name="fuse-usage-walk")
        walk_task.add_done_callback(lambda done: _refresh_done(app, done))
        app.state.usage_walk_task = walk_task
        maint_task = asyncio.create_task(_maintenance_loop(app), name="fuse-maintenance")
        app.state.maintenance_task = maint_task
        guard = asyncio.create_task(_guard_worker(worker_lock), name="fuse-worker-lease")
        retention_task = asyncio.create_task(_retention_loop(), name="fuse-retention")
        recap_task = asyncio.create_task(chat_recaps.loop(), name="fuse-recaps")
        title_task = asyncio.create_task(chat_titles.loop(), name="fuse-titles")
        update_task = asyncio.create_task(_update_check_loop(), name="fuse-update-check")
        healthy_task = asyncio.create_task(_healthy_marker(), name="fuse-healthy-marker")
        reprice_task = asyncio.create_task(_resume_reprices(), name="fuse-reprice-resume")
        from . import zai_start

        zai_task = asyncio.create_task(zai_start.loop(), name="fuse-zai-start")
        if dumps and settings.loop_stall_exit_s > 0:
            stall_task = asyncio.create_task(_stall_guard(max(settings.loop_stall_exit_s, 2 * _STALL_BEAT)),
                                             name="fuse-stall-guard")
        yield
    finally:
        if "guard" in locals():
            guard.cancel()
            await asyncio.gather(guard, return_exceptions=True)
        # First: a slow shutdown is not a frozen loop.
        if "stall_task" in locals():
            stall_task.cancel()
            await asyncio.gather(stall_task, return_exceptions=True)
        if usr1:
            faulthandler.unregister(signal.SIGUSR1)
        await chat_events.stop()
        await host_events.stop()
        await call_routes.stop()
        if "title_task" in locals():
            title_task.cancel()
            await asyncio.gather(title_task, return_exceptions=True)
        await chat_titles.drain()
        if "update_task" in locals():
            update_task.cancel()
            await asyncio.gather(update_task, return_exceptions=True)
        if "healthy_task" in locals():
            healthy_task.cancel()
            await asyncio.gather(healthy_task, return_exceptions=True)
        if "reprice_task" in locals():
            reprice_task.cancel()
            await asyncio.gather(reprice_task, return_exceptions=True)
        if "zai_task" in locals():
            zai_task.cancel()
            await asyncio.gather(zai_task, return_exceptions=True)
        if "recap_task" in locals():
            recap_task.cancel()
            await asyncio.gather(recap_task, return_exceptions=True)
        if "retention_task" in locals():
            retention_task.cancel()
            await asyncio.gather(retention_task, return_exceptions=True)
        await chat_recaps.drain()
        await chat_runs.stop()
        try:
            from . import command_jobs

            # Before the hub drains: that would fail them.
            await command_jobs.detach()
        except Exception:
            logger.exception("Failed while leaving commands on their connectors")
        try:
            from . import code_mode

            await asyncio.wait_for(code_mode.close_kernels(), 5)
        except Exception:
            logger.exception("Failed while closing run_code kernels")
        # After the runs drain: flush any publications still queued so their
        # waiters resolve and terminal events are not lost mid-shutdown.
        await chat_store.stop_publisher()
        # And the last tool calls' counts (app/tool_stats.py).
        from . import tool_stats

        await asyncio.to_thread(tool_stats.flush)
        from .search import health as search_health

        await asyncio.to_thread(search_health.flush)
        try:
            from . import ssh_pool, vault, agent_hub, terminal
            await terminal.drain()
            await agent_hub.drain()
            await ssh_pool.drain()
            vault.lock_all()
        except Exception:
            logger.exception("Failed while draining ssh vault")
        try:
            from .sources import http_pool

            await http_pool.aclose_all()
        except Exception:
            logger.exception("Failed while closing upstream HTTP clients")
        try:
            watches_task = getattr(app.state, "watches_task", None)
            if watches_task is not None:
                watches_task.cancel()
                try:
                    await watches_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Failed while awaiting watch loop shutdown")
            sched_task = getattr(app.state, "schedules_task", None)
            if sched_task is not None:
                sched_task.cancel()
                try:
                    await sched_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Failed while awaiting schedule loop shutdown")
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Failed while awaiting background refresh shutdown")
            if walk_task is not None:
                walk_task.cancel()
                try:
                    await walk_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Failed while awaiting usage walk shutdown")
            if maint_task is not None:
                maint_task.cancel()
                try:
                    await maint_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("Failed while awaiting maintenance loop shutdown")
        finally:
            try:
                stop_pools = getattr(sources_module, "stop_pools", None)
                if callable(stop_pools):
                    result = stop_pools()
                    if inspect.isawaitable(result):
                        await result
            except Exception:
                logger.exception("Failed while stopping background pools")
            finally:
                db.close()
                if worker_lock is not None:
                    worker_lock.close()
                    worker_lease.owner = None


class DatabaseAdmission:
    """Shed new database work before submitting to the shared I/O executor.
    Never gate health, static assets, cancellation or permission answers."""

    def __init__(self, app):
        self.app = app
        self.readers = 0
        self.limit = max(2, settings.database_pool_size // 2)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        read = scope["method"] in ("GET", "HEAD") and path != "/v1/health" and not path.startswith("/static/")
        heavy = read and (path.startswith("/chat/threads") or path in ("/chat/sync", "/usage.json", "/admin/telemetry.json"))
        new_turn = path.endswith("/turns") or path in ("/v1/chat/completions", "/chat/completions")
        if (heavy and self.readers >= self.limit) or ((read or new_turn) and db.saturated()):
            return await JSONResponse({"error": {"message": "Server busy; retry shortly"}}, status_code=503,
                                      headers={"Retry-After": "1"})(scope, receive, send)
        if not heavy:
            return await self.app(scope, receive, send)
        self.readers += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.readers -= 1


class ReadMemoMiddleware:
    """GET and HEAD requests reuse identical config reads (db.read_memo):
    a model-listing page otherwise re-reads the same pool rows dozens of
    times."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        with db.read_memo():
            await self.app(scope, receive, send)


class DisplayZoneMiddleware:
    """Server-rendered times (stats.format_when, usage day buckets) follow the
    viewer's time zone from the fuse_tz cookie static/time.js writes; UTC
    without one or when it names no zone."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        name = HTTPConnection(scope).cookies.get("fuse_tz", "") if scope["type"] == "http" else ""
        try:
            zone = cron.parse_tz(name) if name else None
        except ValueError:
            zone = None
        if zone is None:
            await self.app(scope, receive, send)
            return
        token = stats.display_zone.set(zone)
        try:
            await self.app(scope, receive, send)
        finally:
            stats.display_zone.reset(token)


app = FastAPI(title="Fuse", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(ReadMemoMiddleware)
app.add_middleware(DisplayZoneMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
# Bodies under 512 KiB compress inline (at most ~5 ms at level 3): a hop to
# the worker thread held a streamed thread snapshot's first line ~20 ms.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=3, thread_minimum_size=512 * 1024)
app.add_middleware(MaxBodyMiddleware)
app.add_middleware(DatabaseAdmission)
hosts = [h.strip() for h in settings.trusted_hosts.split(",") if h.strip()]
if hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.app_secret,
    same_site="lax",
    https_only=True,
    max_age=7 * 24 * 60 * 60,
)
_VERSIONED = re.compile(rb"(?:^|&)v=[^&]")


class VersionedStaticFiles(StaticFiles):
    """Scripts and stylesheets are served with every local import rewritten to
    its content version (app/static_assets.py), and templates link entries the
    same way, so a ?v= URL names exact bytes and is cached without
    revalidation. Everything else must revalidate: without a Cache-Control
    header browsers cache heuristically (a fraction of the file's age), so a
    phone could pair a new chat.js with hours-old internal modules it never
    re-requested, and the mismatched module graph failed at init (the chat
    sidebar went dead)."""

    async def get_response(self, path, scope):
        versioned = settings.static_immutable and _VERSIONED.search(scope.get("query_string", b""))
        cache = "public, max-age=31536000, immutable" if versioned else "no-cache"
        if scope.get("method") in ("GET", "HEAD") and path.endswith(static_assets._TEXT):
            request_headers = dict(
                (k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in scope.get("headers") or []
            )
            found = await asyncio.to_thread(static_assets.served, path, request_headers.get("accept-encoding", ""))
            if found:
                version, body, encoding = found
                # Only the current bytes are immutable under their version. A
                # page rendered before a deploy can still ask for an old ?v=;
                # it gets today's file, which must not be cached as that URL.
                if versioned and (b"v=" + version.encode()) not in scope.get("query_string", b"").split(b"&"):
                    cache = "no-cache"
                # Each coding is its own representation: a validator for the
                # gzip bytes must never revalidate a cached br copy.
                etag = f'"{version}-{encoding}"' if encoding else f'"{version}"'
                media = "text/css; charset=utf-8" if path.endswith(".css") else "text/javascript; charset=utf-8"
                headers = {"ETag": etag, "Cache-Control": cache, "Vary": "Accept-Encoding"}
                if encoding:
                    # Precompressed: GZipMiddleware passes an encoded body through.
                    headers["Content-Encoding"] = encoding
                match = [tag.strip() for tag in request_headers.get("if-none-match", "").split(",")]
                if etag in match or "*" in match:
                    return Response(status_code=304, headers=headers)
                if scope.get("method") == "HEAD":
                    return Response(headers={**headers, "Content-Length": str(len(body))}, media_type=media)
                if not encoding:
                    # GZipMiddleware adds its own Vary to a plain body it
                    # could compress; one below its minimum never varies.
                    del headers["Vary"]
                return Response(body, headers=headers, media_type=media)
        response = await super().get_response(path, scope)
        if response.status_code not in (200, 304):
            return response
        response.headers["Cache-Control"] = cache
        if path.endswith(".gz"):
            # Compressed already (the spell dictionary, which the page
            # inflates itself): GZipMiddleware leaves this type alone.
            response.headers["Content-Type"] = "application/gzip"
        return response


app.mount("/static", VersionedStaticFiles(directory=str(ROOT / "static")), name="static")
app.mount("/desktop", StaticFiles(directory=str(ROOT / "data" / "desktop-releases")), name="desktop")
app.include_router(api_router)
app.include_router(web_router)
app.include_router(chat_events.router)
app.include_router(host_events.router)
app.include_router(terminal_ws_router)
app.include_router(call_routes.router)
app.include_router(agent_http_router)

app.add_exception_handler(StarletteHTTPException, http_errors)


# The provider refresh can wait for a parallel wave and three sequential
# jobs (120 s each) plus the normal 60 s pause.
_CRITICAL_LOOPS = {"refresh": 600, "maintenance": 300, "walk": 300, "schedules": 180, "watches": 180}


def _stopped_loops(state, now):
    stopped = []
    for name, limit in _CRITICAL_LOOPS.items():
        task = getattr(state, ("usage_walk" if name == "walk" else name) + "_task", None)
        if task is None or task.done() or now - getattr(state, name + "_beat", 0) > limit:
            stopped.append(name)
    return stopped


_health_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fuse-health")


def _database_health():
    with db.tx(health=True) as conn:
        if worker_lease.owner is None:
            return bool(conn.execute("SELECT 1 AS ok").fetchone()[0]), False
        try:
            worker_lease.verify(conn)
        except worker_lease.LostWorker:
            return True, False
        return True, True


# Seconds a finished database check keeps answering.
_HEALTH_FRESH = 1.0
_database_check: asyncio.Task | None = None


async def _check_database():
    try:
        check = asyncio.get_running_loop().run_in_executor(_health_pool, _database_health)
        database_ok, owned = await asyncio.wait_for(check, 5)
    except Exception:
        database_ok, owned = False, False
    return database_ok, owned, asyncio.get_running_loop().time()


async def _database_state():
    """One check answers every caller that arrives while it runs or just
    after: the health route needs no sign-in."""
    global _database_check
    loop, check = asyncio.get_running_loop(), _database_check
    if check is None or check.get_loop() is not loop or check.done() and (
        check.cancelled() or loop.time() - check.result()[2] > _HEALTH_FRESH
    ):
        check = _database_check = loop.create_task(_check_database())
    database_ok, owned, _at = await asyncio.shield(check)
    return database_ok, owned


async def _health_state():
    """healthy: the server can do its work. A failed provider refresh or
    usage walk only degrades `background`."""
    database_ok, owned = await _database_state()
    stopped = _stopped_loops(app.state, asyncio.get_running_loop().time())
    task_running = not stopped and owned
    refresh_ok = bool(getattr(app.state, "refresh_healthy", False))
    walk_ok = bool(getattr(app.state, "walk_healthy", True))
    healthy = bool(database_ok and task_running)
    errors = list(getattr(app.state, "refresh_errors", [])) + list(getattr(app.state, "walk_errors", []))
    if worker_lease.owner is not None:
        errors.extend(f"{name} stopped or overdue" for name in stopped)
        if not owned:
            errors.append("worker ownership unavailable")
    background = {
        "running": task_running,
        "healthy": task_running and refresh_ok and walk_ok,
        "last_cycle": getattr(app.state, "refresh_last_cycle", None),
    }
    return healthy, database_ok, background, errors


@app.get("/v1/health")
async def health(request: Request):
    healthy, database_ok, background, errors = await _health_state()
    # Failure detail (exception types, job names) is for signed-in admins;
    # everyone else gets a count so the health contract stays stable.
    viewer = None
    if database_ok and request.session.get("uid"):
        try:
            viewer = await asyncio.wait_for(asyncio.to_thread(accounts.session_user, request.session), 5)
        except Exception:
            logger.warning("Could not identify health-check viewer", exc_info=True)
    if viewer and viewer["is_admin"]:
        background["errors"] = errors
    else:
        background["error_count"] = len(errors)
    payload = {
        "ok": healthy,
        "database": {"ok": database_ok, "backend": "mariadb"},
        "background": background,
    }
    return JSONResponse(payload, status_code=200 if healthy else 503)
