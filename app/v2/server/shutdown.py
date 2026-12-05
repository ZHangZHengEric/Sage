from __future__ import annotations

import faulthandler
from contextlib import contextmanager
from time import monotonic
from types import FrameType

import uvicorn

from sagents.v2.runtime.observability.logs import get_logger

LOGGER = get_logger(__name__)
HTTP_DRAIN_SECONDS = 15
PROCESS_EXIT_SECONDS = 60


class SageServer(uvicorn.Server):
    """The CLI owns this process until exit, including interpreter teardown."""

    _deadline_armed = False

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if not self._deadline_armed:
            self._deadline_armed = True
            # CPython's native watchdog can dump stacks and call _exit(1) even
            # when the event loop or a Python thread is stuck during cleanup.
            faulthandler.dump_traceback_later(PROCESS_EXIT_SECONDS, exit=True)
            LOGGER.warning(
                "server.shutdown.requested", "received server stop signal",
                signal=sig, http_drain_seconds=self.config.timeout_graceful_shutdown,
                process_exit_seconds=PROCESS_EXIT_SECONDS,
            )
        super().handle_exit(sig, frame)


@contextmanager
def shutdown_phase(name: str):
    start = monotonic()
    LOGGER.info("server.shutdown.phase_started", "closing component", phase=name)
    try:
        yield
    except BaseException as exc:
        LOGGER.exception(
            "server.shutdown.phase_failed", "component shutdown interrupted", exc,
            phase=name, elapsed_ms=round((monotonic() - start) * 1000),
        )
        raise
    else:
        LOGGER.info(
            "server.shutdown.phase_completed", "component closed",
            phase=name, elapsed_ms=round((monotonic() - start) * 1000),
        )
