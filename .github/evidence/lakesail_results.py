import os
import subprocess
import sys

from pysail.spark import SparkConnectServer

server = SparkConnectServer("127.0.0.1", 50051)
server.start(background=True)
try:
    subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "resource_heavy", "-n", "0", "-v", *sys.argv[1:]],
        check=True,
        env={**os.environ, "BENCHBOX_REQUIRE_LAKESAIL": "1"},
    )
finally:
    server.stop()
