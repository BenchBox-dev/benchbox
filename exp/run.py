import os
import sys

from benchbox.cli.app import main
from benchbox.core.tpcdi import phases
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark

original_info = phases.logger.info


def info(message, *args):
    if "slowest steps" in message:
        print("STEPLINE " + message % args, flush=True)
    original_info(message, *args)


def skip_audit(self, connection, **_):
    measured, self._measured_phases = self._measured_phases, None
    if measured is not None:
        measured[2].close()


if __name__ == "__main__":
    if os.environ.get("SKIP_AUDIT"):
        TPCDIBenchmark.finish_power_test = skip_audit
    phases.SLOWEST_STEPS_LOGGED = 100
    phases.logger.info = info
    sys.argv = ["benchbox", *sys.argv[1:]]
    main()
