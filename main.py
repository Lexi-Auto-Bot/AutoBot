"""Original Render command and local entry point both use Gunicorn."""

import os
import sys


def serve():
    os.execv(
        sys.executable,
        [sys.executable, "-m", "gunicorn", "--config", "gunicorn.conf.py", "bot:app"],
    )


if __name__ == "__main__":
    serve()
else:
    from bot import app, start_bot

    __all__ = ["app", "start_bot"]
