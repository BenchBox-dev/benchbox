from __future__ import annotations

import json
import sys

from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark


def main(scale_factor: float, output_dir: str, threads: int) -> None:
    import functools
    import resource

    from benchbox.core.tpcds_obt import benchmark

    benchmark.write_native_obt = functools.partial(benchmark.write_native_obt, threads=threads)
    TPCDSOBTBenchmark(scale_factor=scale_factor, output_dir=output_dir).generate_data()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps(peak if sys.platform == "darwin" else peak * 1024))


if __name__ == "__main__":
    main(float(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
