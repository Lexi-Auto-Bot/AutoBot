"""Run a command against a disposable, loopback-only replica set. No production URI."""

import os
import subprocess
import sys
import tempfile

from pymongo import MongoClient

URI = "mongodb://127.0.0.1:27081/?replicaSet=rs0"


def main():
    with tempfile.TemporaryDirectory() as path:
        proc = subprocess.Popen(
            [
                os.environ.get("MONGOD_BIN", "mongod"),
                "--port",
                "27081",
                "--bind_ip",
                "127.0.0.1",
                "--dbpath",
                path,
                "--replSet",
                "rs0",
                "--wiredTigerCacheSizeGB",
                "0.25",
                "--logpath",
                path + "/mongo.log",
                "--oplogSize",
                "64",
                "--nounixsocket",
            ]
        )
        try:
            with MongoClient(
                "mongodb://127.0.0.1:27081/?directConnection=true",
                serverSelectionTimeoutMS=15000,
            ) as client:
                if proc.poll() is not None:
                    raise RuntimeError("Test server failed to start")
                client.admin.command(
                    "replSetInitiate",
                    {"_id": "rs0", "members": [{"_id": 0, "host": "127.0.0.1:27081"}]},
                )
            with MongoClient(URI) as client:
                client.admin.command("ping")
            os.environ["AUTOBOT_TEST_REPLICA"] = "1"
            return subprocess.call(
                sys.argv[1:] or [sys.executable, "-m", "unittest", "discover", "-v"]
            )
        finally:
            proc.terminate()
            proc.wait(timeout=20)


if __name__ == "__main__":
    sys.exit(main())
