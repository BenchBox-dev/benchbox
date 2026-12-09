from __future__ import annotations

import json
import sys
import time

from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark


def main(scale_factor: float, output_dir: str) -> None:
    import resource

    start = time.monotonic()
    TPCDSOBTBenchmark(scale_factor=scale_factor, output_dir=output_dir).generate_data()
    wall = time.monotonic() - start
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_bytes = peak if sys.platform == "darwin" else peak * 1024
    print(
        json.dumps({"scale_factor": scale_factor, "wall_s": round(wall, 2), "peak_rss_mib": round(peak_bytes / 2**20)})
    )


if __name__ == "__main__":
    main(float(sys.argv[1]), sys.argv[2])
