"""11-13: the `types` job type-checks `dev/` (the gates, the release signer and the real-card kit, which is
the only check run on the GPU PC). `installer/` is not in the list yet: it still has errors of its own."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pyright_covers_the_dev_scripts() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pyright"]
    assert "dev" in config["include"], config["include"]
    for folder in config["include"]:
        assert (ROOT / folder).is_dir(), f"pyright is told to read {folder}, which is not a folder here"
