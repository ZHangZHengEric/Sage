from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from http.client import HTTPConnection

import pytest
import uvicorn
from fastapi import FastAPI
from starlette.responses import StreamingResponse

from app.v2.server import shutdown


def test_repeated_stop_signals_do_not_extend_deadline(monkeypatch):
    armed = []
    monkeypatch.setattr(shutdown.faulthandler, "dump_traceback_later",
                        lambda seconds, *, exit: armed.append((seconds, exit)))
    server = shutdown.SageServer(uvicorn.Config("app"))
    server.handle_exit(signal.SIGTERM, None)
    server.handle_exit(signal.SIGTERM, None)
    assert armed == [(shutdown.PROCESS_EXIT_SECONDS, True)]
    assert server.should_exit


def serve_stream(fd: int, stuck: bool) -> None:
    @asynccontextmanager
    async def lifespan(app):
        yield
        print("closing service", flush=True)
        if stuck:
            time.sleep(60)  # Block the event loop itself.
        print("closed service", flush=True)

    app = FastAPI(lifespan=lifespan)

    @app.get("/")
    async def events():
        async def stream():
            yield b"data: ready\n\n"
            await asyncio.Event().wait()

        return StreamingResponse(stream(), media_type="text/event-stream")

    shutdown.PROCESS_EXIT_SECONDS = 2
    config = uvicorn.Config(app, timeout_graceful_shutdown=0, log_config=None)
    with socket.socket(fileno=fd) as listener:
        shutdown.SageServer(config).run(sockets=[listener])


@pytest.mark.skipif(os.name != "posix", reason="uses POSIX signal delivery and inherited sockets")
@pytest.mark.parametrize("stuck", [False, True])
def test_signal_bounds_open_stream_and_application_cleanup(stuck):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        client = HTTPConnection(*listener.getsockname(), timeout=10)
        fd = listener.fileno()
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.app.v2.server.test_shutdown", str(fd), str(int(stuck))],
            pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            client.request("GET", "/")
            response = client.getresponse()
            assert response.readline() == b"data: ready\n"
            proc.terminate()
            out, err = proc.communicate(timeout=5)
            assert "closing service" in out
            if stuck:
                assert proc.returncode == 1
                assert "Timeout" in err and "lifespan" in err
                assert "closed service" not in out
            else:
                assert proc.returncode in (0, -signal.SIGTERM)
                assert "closed service" in out
        finally:
            client.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    serve_stream(int(sys.argv[1]), bool(int(sys.argv[2])))
