import logging

from aiohttp import web

from .fs_client import FsHelper
from .routes import handle_create_session, handle_delete_file, handle_delete_session, handle_execute, handle_get_file, handle_health, handle_put_file
from .sessions import SessionManager

LOGGER = logging.getLogger(__name__)


async def on_startup(app: web.Application) -> None:
    fs_helper: FsHelper = app["fs_helper"]
    session_manager: SessionManager = app["session_manager"]
    # Raises if the helper cannot start, which keeps the server from starting: without it no
    # session file can be created, read or removed.
    await fs_helper.start()
    # No session is live yet, so any session directory on disk is a leftover from an earlier
    # run that could not delete it - a crash, a kill, or a helper lost mid-shutdown.
    await session_manager.remove_stale_sessions()
    session_manager.start_sweep()
    LOGGER.info("Server startup complete: file helper and session sweep task started")


async def on_cleanup(app: web.Application) -> None:
    session_manager: SessionManager = app["session_manager"]
    await session_manager.stop_sweep()
    await session_manager.delete_all()
    # After delete_all, which removes the session trees through the helper. It drops a session
    # from the registry even when its directory survived, so the final count comes from the
    # session root itself - the pass below also retries those removals, through a helper the
    # first call restarts if the old one died.
    remaining = await session_manager.remove_stale_sessions()
    fs_helper: FsHelper = app["fs_helper"]
    await fs_helper.stop()
    if remaining:
        LOGGER.error(
            "Server shutdown incomplete: %d session directories remain under %s",
            remaining, fs_helper.session_root,
        )
    else:
        LOGGER.info("Server shutdown complete: all sessions deleted")


def create_app() -> web.Application:
    app = web.Application()
    fs_helper = FsHelper()
    app["fs_helper"] = fs_helper
    app["session_manager"] = SessionManager(fs_helper)

    app.router.add_post("/sessions", handle_create_session)
    app.router.add_delete("/sessions/{session_id}", handle_delete_session)
    app.router.add_get("/sessions/{session_id}/files/{path:.*}", handle_get_file)
    app.router.add_put("/sessions/{session_id}/files/{path:.*}", handle_put_file)
    app.router.add_delete("/sessions/{session_id}/files/{path:.*}", handle_delete_file)
    app.router.add_post("/sessions/{session_id}/execute", handle_execute)
    app.router.add_post("/execute", handle_execute)
    app.router.add_get("/health", handle_health)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app
