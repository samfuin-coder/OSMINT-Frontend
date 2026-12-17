"""Local server launcher for OSMINTFrontEnd (127.0.0.1:8000 with optional browser auto-open)."""

from __future__ import annotations

import argparse
import socket
import threading
import time
import webbrowser

import uvicorn


def _wait_and_open_browser(host: str, port: int, timeout_sec: float = 15.0) -> None:
    url = f"http://{host}:{port}"
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                webbrowser.open(url)
                return
        except OSError:
            time.sleep(0.25)


def main() -> None:
    parser = argparse.ArgumentParser(description="Start OSMINTFrontEnd web GUI")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser on startup",
    )
    args = parser.parse_args()

    if not args.no_browser:
        threading.Thread(
            target=_wait_and_open_browser,
            args=(args.host, args.port),
            daemon=True,
        ).start()

    uvicorn.run("app.main:app", host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
