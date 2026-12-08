"""Production entrypoint for the local Windows origin.

Runs the Flask app under Waitress instead of app.run, and keeps a rotating
application log. The Cloudflare Tunnel still points at 127.0.0.1:5000.
"""

import logging
import os
from logging.handlers import RotatingFileHandler

from waitress import serve

import app as app_module

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.environ.get("PC_PARTS_LOG_DIR") or os.path.join(BASE_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "app.log")


def _configure_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"
    ))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(item, RotatingFileHandler) for item in root.handlers):
        root.addHandler(handler)
    logging.getLogger("waitress").setLevel(logging.INFO)


def main():
    _configure_logging()
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "127.0.0.1")
    try:
        threads = max(1, int(os.environ.get("WAITRESS_THREADS", "8")))
    except ValueError:
        threads = 8
    # Preserve the old app.py startup behavior: load the US cache immediately
    # and let the existing background refresh thread handle staleness.
    app_module.get_data(region="us")
    serve(
        app_module.app,
        host=host,
        port=port,
        threads=threads,
        channel_timeout=120,
        cleanup_interval=30,
    )


if __name__ == "__main__":
    main()
