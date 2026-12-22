import os

bind = "0.0.0.0:" + str(int(os.getenv("PORT", "10000")))
workers = 1
worker_class = "gthread"
threads = 4
worker_connections = 48
backlog = 64
keepalive = 3
timeout = 45
graceful_timeout = 28
preload_app = False
accesslog = None


def post_worker_init(worker):
    from bot import start_bot

    start_bot()


def worker_exit(server, worker):
    from bot import service

    service.stop()
