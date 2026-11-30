"""FastAPI application factory for Grimoire."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import AsyncIterator

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from grimoire.actions.loader import load_actions
from grimoire.actions.router import router as actions_router
from grimoire.actions.router import set_actions_state
from grimoire.actions.scheduler import register_actions
from grimoire.checks.engine import CheckConflictError, run_check_for_all_targets
from grimoire.checks.loader import CheckDefinition, load_checks
from grimoire.checks.router import router as checks_router
from grimoire.checks.router import set_checks_state
from grimoire.checks.scheduler import register_checks, run_all_checks_once
from grimoire.config import load_config, resolve_config_path
from grimoire.database import (
    RUN_LEASE_SECONDS,
    as_utc,
    create_tables,
    ensure_schema_compatibility,
    get_engine,
    reclaim_expired_runs,
    restore_action_toggles,
    restore_check_toggles,
)
from grimoire.github.client import GitHubClient
from grimoire.github.router import (
    _cache,
    get_last_refresh,
    refresh_router,
    set_refresh_callback,
    update_cache,
)
from grimoire.github.router import (
    router as repos_router,
)
from grimoire.github.service import (
    RefreshAlreadyRunning,
    load_stats_from_db,
    prune_removed_repos,
    prune_stale_data,
    refresh_all_stats,
)
from grimoire.mcp import create_mcp_server, mount_mcp_server
from grimoire.models import TrackedRepository
from grimoire.observability.logging import setup_logging
from grimoire.observability.metrics import DATA_REFRESH_DURATION, update_repo_metrics
from grimoire.observability.metrics import router as metrics_router
from grimoire.web.router import router as web_router
from grimoire.web.router import (
    set_backlog_config,
    set_refresh_schedule,
    set_staleness_config,
)
from grimoire.workspace.manager import WorkspaceManager

logger = logging.getLogger(__name__)

try:
    VERSION = version("grimoire-dashboard")
except Exception:
    VERSION = "0.5.0"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Application startup and shutdown lifecycle."""
    setup_logging()
    logger.info("Grimoire starting up")

    scheduler: AsyncIOScheduler | None = None
    client: GitHubClient | None = None

    try:
        config = load_config()
    except FileNotFoundError as exc:
        logger.warning("Config not loaded — running in empty mode: %s", exc)
        yield
        return

    # Resolve the config file path for the save-weights API. Use the same
    # resolver as load_config so the API can never write a different file.
    config_file_path = resolve_config_path()

    # Ensure data directories exist
    config.database_path.parent.mkdir(parents=True, exist_ok=True)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.workspace_dir.mkdir(parents=True, exist_ok=True)
    config.log_file.parent.mkdir(parents=True, exist_ok=True)

    # Database
    engine = await get_engine(str(config.database_path))
    await create_tables(engine)
    await ensure_schema_compatibility(engine)

    # Clean up any run records left in 'running' state from a previous crash
    from grimoire.database import cleanup_stale_runs

    await cleanup_stale_runs(engine)

    # Expose staleness thresholds to web layer
    set_staleness_config(config.staleness)

    # Expose backlog config to web layer
    set_backlog_config(config.backlog, config_file_path)

    # Expose refresh schedule to web layer
    set_refresh_schedule(config.refresh_schedule)

    # Prune DB-cached repos that are no longer in the config
    await prune_removed_repos(engine, config)

    # GitHub client
    client = GitHubClient(config.github.token, engine)

    # Load data — prefer DB cache if fresh enough, otherwise do API refresh
    repos: list[TrackedRepository] = []
    need_background_refresh = False
    try:
        cached_repos, cached_stats = await load_stats_from_db(engine)
        cache_is_fresh = False
        newest_fetched_at: datetime | None = None
        if cached_repos:
            oldest = min(
                (as_utc(s.fetched_at) for s in cached_stats if s.fetched_at),
                default=None,
            )
            # The newest fetched_at represents when the last refresh completed
            newest_fetched_at = max(
                (as_utc(s.fetched_at) for s in cached_stats if s.fetched_at),
                default=None,
            )
            if oldest:
                age_minutes = (
                    datetime.now(tz=timezone.utc) - oldest
                ).total_seconds() / 60
                # Compute expected interval from the cron schedule
                trigger = CronTrigger.from_crontab(config.refresh_schedule)
                now = datetime.now(tz=timezone.utc)
                next1 = trigger.get_next_fire_time(None, now)
                next2 = trigger.get_next_fire_time(next1, next1) if next1 else None
                interval_minutes = (
                    (next2 - next1).total_seconds() / 60 if next1 and next2 else 5
                )
                cache_is_fresh = age_minutes < interval_minutes
                logger.info(
                    "DB cache: %d repos, oldest data %.1f min ago (%s)",
                    len(cached_repos),
                    age_minutes,
                    "fresh" if cache_is_fresh else "stale",
                )

        if cached_repos and cache_is_fresh:
            update_cache(cached_repos, cached_stats, timestamp=newest_fetched_at)
            update_repo_metrics(cached_stats)
            repos = cached_repos
            logger.info("Using cached data — %d repositories loaded", len(repos))
        elif cached_repos:
            # Stale cache — serve it immediately, refresh in background
            update_cache(cached_repos, cached_stats, timestamp=newest_fetched_at)
            update_repo_metrics(cached_stats)
            repos = cached_repos
            need_background_refresh = True
            logger.info(
                "Serving stale cache (%d repos) — background refresh scheduled",
                len(repos),
            )
        else:
            # No cache at all — start server immediately, refresh in background
            need_background_refresh = True
            logger.info("No cached data — background refresh scheduled")
    except Exception:
        logger.exception("Data loading failed — falling back to cached data")
        try:
            cached_repos, cached_stats = await load_stats_from_db(engine)
            if cached_repos:
                newest_fetched_at = max(
                    (as_utc(s.fetched_at) for s in cached_stats if s.fetched_at),
                    default=None,
                )
                update_cache(cached_repos, cached_stats, timestamp=newest_fetched_at)
                update_repo_metrics(cached_stats)
                repos = cached_repos
                logger.info(
                    "Loaded %d repositories from cache (fallback)", len(cached_repos)
                )
        except Exception:
            logger.exception("Failed to load cached data from database")

    # Workspace manager
    workspace = WorkspaceManager(config)
    try:
        await workspace.setup(repos)
        logger.info("Workspace setup complete for %d repositories", len(repos))
    except Exception:
        logger.exception("Workspace setup failed — checks/actions may not work")

    # Checks & actions
    checks = load_checks(config.data_dir)
    actions = load_actions(config.data_dir)

    # Restore persisted toggle state from DB
    await restore_check_toggles(engine, checks)
    await restore_action_toggles(engine, actions)

    set_checks_state(checks, repos, workspace, engine)
    set_actions_state(actions, repos, workspace, engine)

    if config.mcp.enabled:
        mcp_server = create_mcp_server(engine, checks, repos, workspace)
        mount_mcp_server(
            app=_app,
            mcp=mcp_server,
            endpoint_path=config.mcp.endpoint_path,
            token=config.mcp.token,
        )
        logger.info(
            "MCP server mounted at %s (token auth: %s)",
            config.mcp.endpoint_path,
            "enabled" if config.mcp.token else "disabled",
        )

    # Refresh callback for POST /api/refresh
    async def _do_refresh(
        *, run_schedule_less_checks: bool = True
    ) -> list[TrackedRepository]:
        try:
            with DATA_REFRESH_DURATION.time():
                refreshed_repos, refreshed_stats = await refresh_all_stats(
                    config, client
                )
        except RefreshAlreadyRunning:
            logger.info("Refresh already in progress — skipping duplicate request")
            return list(repos)
        update_cache(refreshed_repos, refreshed_stats)
        update_repo_metrics(refreshed_stats)
        # Pruning the DB cache and syncing local clones are independent, so run
        # them concurrently instead of paying both latencies back-to-back.
        await asyncio.gather(
            prune_stale_data(engine, refreshed_repos, config.workspace_dir),
            workspace.sync_all(refreshed_repos),
        )

        # Mutate the original list in-place so scheduler closures see updated repos
        repos.clear()
        repos.extend(refreshed_repos)
        set_checks_state(checks, refreshed_repos, workspace, engine)
        set_actions_state(actions, refreshed_repos, workspace, engine)

        # Run default-schedule checks (those without a cron schedule) concurrently.
        # Bounded so a large check set cannot multiply the engine's own fan-out.
        # The startup refresh turns this off: the startup pass runs *every*
        # enabled check once, so these would otherwise run twice on every boot.
        default_checks = (
            []
            if not run_schedule_less_checks
            else [c for c in checks if c.enabled and not c.schedule]
        )
        checks_sem = asyncio.Semaphore(5)

        async def _run_default_check(check: CheckDefinition) -> None:
            async with checks_sem:
                try:
                    await run_check_for_all_targets(
                        check,
                        refreshed_repos,
                        workspace,
                        engine,
                        triggered_by="refresh",
                    )
                except CheckConflictError:
                    logger.info(
                        "Default check '%s' already running; refresh skipped",
                        check.slug,
                    )
                except Exception:
                    logger.exception("Default-schedule check '%s' failed", check.slug)

        await asyncio.gather(*(_run_default_check(c) for c in default_checks))

        return refreshed_repos

    set_refresh_callback(_do_refresh)

    # Scheduler
    scheduler = AsyncIOScheduler()

    # Periodic data refresh
    refresh_trigger = CronTrigger.from_crontab(config.refresh_schedule)
    scheduler.add_job(
        _do_refresh,
        trigger=refresh_trigger,
        id="data-refresh",
        replace_existing=True,
    )

    register_checks(scheduler, checks, repos, workspace, engine)
    register_actions(scheduler, actions, repos, workspace, engine)

    # Reclaim runs whose owner stopped heartbeating (multi-worker safety).
    scheduler.add_job(
        reclaim_expired_runs,
        "interval",
        seconds=RUN_LEASE_SECONDS,
        args=[engine],
        id="reclaim-runs",
        replace_existing=True,
    )

    scheduler.start()
    logger.info("Scheduler started (refresh schedule: %s)", config.refresh_schedule)

    # Launch background refresh if needed (server is already accepting requests)
    if need_background_refresh:

        async def _initial_refresh() -> None:
            try:
                logger.info("Background initial refresh starting")
                refreshed_repos = await _do_refresh(run_schedule_less_checks=False)
                try:
                    await workspace.setup(refreshed_repos)
                except Exception:
                    logger.exception("Workspace re-setup failed after initial refresh")
                logger.info(
                    "Background initial refresh complete — %d repos",
                    len(refreshed_repos),
                )
                await run_all_checks_once(
                    checks,
                    refreshed_repos,
                    workspace,
                    engine,
                    triggered_by="startup",
                    enabled=config.checks.run_on_startup,
                )
            except asyncio.CancelledError:
                # Shutdown cancelled us mid-refresh; that is not a failure.
                logger.info("Background initial refresh cancelled at shutdown")
                raise
            except Exception:
                logger.exception("Background initial refresh failed")

        # Tracked on app.state so shutdown can stop it. A fire-and-forget task
        # kept issuing queries against a closing engine after the lifespan
        # returned, which produced an SAWarning about a connection already in a
        # transaction. Provenance: registry.yaml e2e-session-transaction-warning.
        _app.state.initial_refresh_task = asyncio.create_task(_initial_refresh())

    elif config.checks.run_on_startup:

        async def _startup_checks_only() -> None:
            try:
                await run_all_checks_once(
                    checks,
                    repos,
                    workspace,
                    engine,
                    triggered_by="startup",
                    enabled=True,
                )
            except asyncio.CancelledError:
                logger.info("Startup check pass cancelled at shutdown")
                raise
            except Exception:
                logger.exception("Startup check pass failed")

        _app.state.initial_checks_task = asyncio.create_task(_startup_checks_only())

    yield

    # Shutdown
    refresh_task: asyncio.Task[None] | None = getattr(
        _app.state, "initial_refresh_task", None
    )
    if refresh_task is not None and not refresh_task.done():
        refresh_task.cancel()
        with suppress(asyncio.CancelledError):
            await refresh_task

    checks_task: asyncio.Task[None] | None = getattr(
        _app.state, "initial_checks_task", None
    )
    if checks_task is not None and not checks_task.done():
        checks_task.cancel()
        with suppress(asyncio.CancelledError):
            await checks_task

    if scheduler:
        scheduler.shutdown(wait=False)
    if client:
        await client.close()
    logger.info("Grimoire shutting down")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    import os

    if _sentry_dsn := os.getenv("SENTRY_DSN"):
        try:
            import sentry_sdk

            sentry_sdk.init(
                dsn=_sentry_dsn,
                release=f"grimoire@{VERSION}",
                environment=os.getenv("GRIMOIRE_ENV", "production"),
                send_default_pii=False,
                traces_sample_rate=0.0,
            )
        except Exception:
            pass

    app = FastAPI(
        title="Grimoire",
        description="Self-hostable GitHub repository monitoring dashboard",
        version=VERSION,
        lifespan=lifespan,
        docs_url="/api/docs",
    )

    # API routers
    app.include_router(repos_router, prefix="/api")
    app.include_router(refresh_router, prefix="/api")
    app.include_router(checks_router, prefix="/api")
    app.include_router(actions_router, prefix="/api")

    # Observability
    app.include_router(metrics_router)

    # Web pages
    app.include_router(web_router)

    # Static files
    static_dir = Path(__file__).parent / "web" / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/health", tags=["health"])
    async def health() -> JSONResponse:
        """Health check endpoint."""
        status = "ok"
        details: dict[str, object] = {}

        last_refresh = get_last_refresh()
        if last_refresh:
            age = (datetime.now(tz=timezone.utc) - last_refresh).total_seconds()
            details["cache_age_seconds"] = int(age)

        if _cache:
            details["tracked_repos"] = len(_cache)

        return JSONResponse({"status": status, "version": VERSION, **details})

    return app
