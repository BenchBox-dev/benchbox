import os
import sys

from benchbox.platforms.dataframe import pandas_family_etl as etl


def one_by_one(self, frames):
    return [None if frame is None else joint(self, [frame])[0] for frame in frames]


joint = etl.PandasEtlContext.to_arrow_all

if __name__ == "__main__":
    if os.environ.get("EXP_VARIANT") == "A":
        etl.PandasEtlContext.to_arrow_all = one_by_one

    from benchbox.cli.app import main

    sys.argv = ["benchbox", *sys.argv[1:]]
    main()
