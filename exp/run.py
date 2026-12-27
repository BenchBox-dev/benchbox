import sys

from benchbox.cli.app import main
from benchbox.core.tpcdi import phases

original_info = phases.logger.info


def info(message, *args):
    if "slowest steps" in message:
        print("STEPLINE " + message % args, flush=True)
    original_info(message, *args)


if __name__ == "__main__":
    phases.SLOWEST_STEPS_LOGGED = 100
    phases.logger.info = info
    sys.argv = ["benchbox", *sys.argv[1:]]
    main()
