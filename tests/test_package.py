from __future__ import annotations

import insidefolio


def test_version_is_a_string() -> None:
    assert isinstance(insidefolio.__version__, str)
