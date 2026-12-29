import hashlib
import importlib.metadata
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import benchbox_datagen

scale, table_format, output = float(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
result = {}
with TemporaryDirectory(prefix="obt-") as target:
    for item in benchbox_datagen.write_source_files("tpcds_obt", scale, target, options={"format": table_format}):
        path = Path(item.path)
        if path.suffix == ".json":
            manifest = json.loads(path.read_text(encoding="utf-8"))
            result[path.name] = {k: v for k, v in manifest.items() if "version" not in k and "seconds" not in k}
        else:
            with path.open("rb") as handle:
                result[path.name] = [path.stat().st_size, hashlib.file_digest(handle, "sha256").hexdigest()]
output.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
print(importlib.metadata.version("benchbox-datagen"), scale, table_format, json.dumps(result)[:300])
