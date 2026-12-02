from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.integration._cli_e2e_utils import (
    run_cli_command,
)

pytestmark = [pytest.mark.integration, pytest.mark.medium]


def test_anonymized_export_subprocess_writes_its_salt_only_under_the_given_home(tmp_path: Path) -> None:
    from tests.integration.test_export_cli import make_v2_result_data

    home = tmp_path / "home"
    home.mkdir()
    result_file = tmp_path / "result.json"
    result_file.write_text(json.dumps(make_v2_result_data()), encoding="utf-8")
    output_dir = tmp_path / "exports"

    result = run_cli_command(
        ["export", str(result_file), "--format", "json", "--output-dir", str(output_dir), "--force"],
        cwd=tmp_path,
        env={"BENCHBOX_MACHINE_ID_SALT": ""},
        home=home,
    )

    assert result.returncode == 0, result.stderr
    salt = (home / ".benchbox" / "submission_salt").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9a-f]{64}", salt)
    assert salt not in result.stdout + result.stderr
    assert salt not in "".join(path.read_text(encoding="utf-8") for path in output_dir.glob("*.json"))
