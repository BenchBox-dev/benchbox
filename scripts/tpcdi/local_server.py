#!/usr/bin/env python3
from __future__ import annotations

import importlib
import os
import sys
import threading
import time
from pathlib import Path

SERVER_ARGUMENTS = {
    "hardcharger": {},
    "gizmosql": {"username": "benchbox", "password": "benchbox-tpcdi", "startup_timeout": 120},
}


def serve(engine: str, environment: str, log: str) -> int:
    module = importlib.import_module(engine)
    if engine == "hardcharger":
        server = module.Server(log_file=log, **SERVER_ARGUMENTS[engine])
    else:
        handle = Path(log).open("wb")
        server = module.Server(stdout=handle, stderr=handle, **SERVER_ARGUMENTS[engine])
    server.start()
    options = [f"host={server.host}", f"port={server.port}", "tls=false", "allow_insecure_connection=true"]
    options += [f"username={server.username}", f"password={server.password}"]
    with Path(environment).open("a", encoding="utf-8") as target:
        target.write(f"TPCDI_SERVER_OPTIONS={' '.join(options)}\n")
    threading.Event().wait()
    return 0


def start(engine: str, environment: str, log: str) -> int:
    path = Path(environment)
    child = os.fork()
    if child == 0:
        os.setsid()
        group = Path("/sys/fs/cgroup/tpcdi-server/cgroup.procs")
        if group.exists():
            group.write_text(str(os.getpid()), encoding="utf-8")
        output = os.open(f"{log}.start", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        os.dup2(output, 1)
        os.dup2(output, 2)
        os._exit(serve(engine, environment, log))
    for _ in range(180):
        if path.exists() and "TPCDI_SERVER_OPTIONS" in path.read_text(encoding="utf-8"):
            return 0
        if os.waitpid(child, os.WNOHANG) != (0, 0):
            break
        time.sleep(1)
    print(Path(f"{log}.start").read_text(encoding="utf-8", errors="replace"))
    return 1


def main(action: str, *arguments: str) -> int:
    return {"serve": serve, "start": start}[action](*arguments)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
