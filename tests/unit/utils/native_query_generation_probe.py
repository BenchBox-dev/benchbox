import sys

import benchbox.utils.tpc_compilation as compilation


def refuse(*args, **kwargs):
    raise AssertionError("a query generator was constructed")


compilation.ensure_tpc_binaries = refuse

from benchbox import TPCDS, TPCH
from benchbox.core.tpcds.c_tools import DSQGenBinary
from benchbox.core.tpch.queries import QGenBinary
from benchbox.utils.native_datagen import bind_datagen_backend

DSQGenBinary.__init__ = refuse
QGenBinary.__init__ = refuse
for cls in (TPCH, TPCDS):
    benchmark = cls(scale_factor=1.0, output_dir=sys.argv[1])
    bind_datagen_backend(benchmark, "native", "0.1.0")
    benchmark.get_create_tables_sql()
loaded = {"benchbox.core.tpch.native_qgen", "benchbox.core.tpcds.native_dsqgen", "benchbox_datagen"}
assert not loaded & set(sys.modules), sorted(loaded & set(sys.modules))
