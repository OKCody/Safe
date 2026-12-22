"""Production Waitress WSGI entrypoint for Safe File Archive Backend."""

from __future__ import annotations

import logging
import sys

from waitress import serve

from safe_server.app import create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)

app = create_app()


def main() -> None:
    cfg = app.config["SAFE_CONFIG"].data["server"]
    host = cfg.get("host", "0.0.0.0")
    port = int(cfg.get("port", 5000))
    threads = int(cfg.get("threads", 4))
    max_body = int(cfg.get("max_content_length_bytes", 10 * 1024 * 1024 * 1024))
    channel_timeout = int(cfg.get("channel_timeout_seconds", 600))

    logging.getLogger("safe_server").info(
        "Starting SafeServer via Waitress on %s:%s (threads=%d, max_body=%d, timeout=%ds)",
        host, port, threads, max_body, channel_timeout,
    )
    serve(
        app,
        host=host,
        port=port,
        threads=threads,
        max_request_body_size=max_body,
        channel_timeout=channel_timeout,
        ident="SafeServer/2.0",
    )


if __name__ == "__main__":
    main()
