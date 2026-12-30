#!/usr/bin/env python3
from __future__ import annotations

import importlib
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from benchbox.core.tpcdi.ci_cells import CI_PLATFORM_OPTIONS
from benchbox.core.tpcdi.platform_profile import profile_for

LOCAL_SERVERS = ("gizmosql", "hardcharger", "lakesail-df")
SAIL_PORT = 50051


def server_options(engine: str) -> dict[str, str]:
    return dict(option.split("=", 1) for option in CI_PLATFORM_OPTIONS[engine])


def server_port(engine: str) -> int:
    return SAIL_PORT if engine == "lakesail-df" else int(server_options(engine)["port"])


def serve(engine: str, log: str) -> int:
    if engine == "lakesail-df":
        command = [sys.executable, "-m", "pysail", "spark", "server", "--port", str(SAIL_PORT)]
        return subprocess.run(command, check=False).returncode
    options = server_options(engine)
    module = importlib.import_module(engine)
    settings: dict[str, object] = {"port": server_port(engine), "password": options["password"]}
    if engine == "hardcharger":
        settings["log_file"] = log
    else:
        output = Path(log).open("wb")
        settings |= {"username": options["username"], "startup_timeout": 120, "stdout": output, "stderr": output}
    module.Server(**settings).start()
    threading.Event().wait()
    return 0


def start(engine: str, log: str = "local-server.log") -> int:
    if engine not in LOCAL_SERVERS:
        return 0
    if engine == "lakesail-df":
        version = profile_for("lakesail", "dataframe").qualified_version
        subprocess.run(["uv", "pip", "install", f"pysail=={version}"], check=True)
    child = os.fork()
    if child == 0:
        os.setsid()
        output = os.open(f"{log}.start", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        os.dup2(output, 1)
        os.dup2(output, 2)
        os._exit(serve(engine, log))
    for _ in range(180):
        try:
            socket.create_connection(("127.0.0.1", server_port(engine)), timeout=1).close()
            return 0
        except OSError:
            if os.waitpid(child, os.WNOHANG) != (0, 0):
                break
            time.sleep(1)
    print(Path(f"{log}.start").read_text(encoding="utf-8", errors="replace"))
    return 1


if __name__ == "__main__":
    sys.exit(start(*sys.argv[1:]))
