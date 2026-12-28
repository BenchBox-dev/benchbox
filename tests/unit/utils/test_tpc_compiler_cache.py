from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.utils.tpc_compilation import get_tpc_compiler

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@patch("benchbox.utils.tpc_compilation._discovered_paths", {})
@patch("benchbox.utils.tpc_compilation._compiler_cache", {})
def test_a_lookup_that_found_no_binaries_is_not_remembered():
    with patch.object(Path, "exists", return_value=False):
        assert get_tpc_compiler(auto_compile=True).precompiled_base is None

    assert get_tpc_compiler(auto_compile=False).precompiled_base is not None
    assert get_tpc_compiler(auto_compile=True).precompiled_base is not None


@patch("benchbox.utils.tpc_compilation._discovered_paths", {})
@patch("benchbox.utils.tpc_compilation._compiler_cache", {})
def test_a_compiler_for_another_platform_is_not_reused():
    with patch("platform.system", return_value="Plan9"), patch("platform.machine", return_value="mips"):
        other = get_tpc_compiler(auto_compile=False).binaries["dsqgen"].precompiled_path
    assert "plan9-mips" in str(other)

    assert "plan9-mips" not in str(get_tpc_compiler(auto_compile=False).binaries["dsqgen"].precompiled_path)
