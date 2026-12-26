"""Litestar ASGI app factory with zero import-time side effects."""

from __future__ import annotations

import asyncio

import structlog
from litestar import Litestar
from litestar.datastructures import State
from litestar.di import Provide

from ..config import AppConfig
from ..log import init_log
from .http import ThumbProxy, health, thumbnail_proxy
from .runtime import AppRuntime
from .ws import stream_state, ws_route

log = structlog.get_logger(__name__)


def _provide_runtime(state: State) -> AppRuntime:
    return state.runtime


async def _on_startup(app: Litestar) -> None:
    runtime: AppRuntime = app.state.runtime
    await asyncio.to_thread(runtime.write_pidfile)
    runtime.bind_loop()
    await asyncio.to_thread(runtime.tasks.restore)
    settings = runtime.settings()
    if runtime.aria2.is_enabled(settings):
        try:
            await runtime.aria2.ensure_running(settings)
            await runtime.restore_torrents()
        except Exception as exc:
            log.warning("aria2-next startup warm-up failed", error=str(exc))
    else:
        await asyncio.to_thread(runtime.finish_seeding_without_engine)
    runtime.spawn(stream_state(runtime))


async def _on_shutdown(app: Litestar) -> None:
    runtime: AppRuntime = app.state.runtime
    await runtime.shutdown()


def create_app(config: AppConfig | None = None, *, configure_logging: bool = True) -> Litestar:
    """Create a fresh backend app instance bound to `config` (default: env/OS data dir)."""
    cfg = config if config is not None else AppConfig.from_env()
    if configure_logging:
        init_log(cfg.log_path)
    runtime = AppRuntime(cfg)
    return Litestar(
        route_handlers=[health, ws_route, thumbnail_proxy],
        state=State({"runtime": runtime, "thumbs": ThumbProxy()}),
        dependencies={"runtime": Provide(_provide_runtime, sync_to_thread=False)},
        on_startup=[_on_startup],
        on_shutdown=[_on_shutdown],
        openapi_config=None,  # type: ignore[call-arg]
        logging_config=None,  # type: ignore[call-arg]
    )
