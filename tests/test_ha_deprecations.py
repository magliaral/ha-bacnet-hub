"""The integration imports nothing the tested Home Assistant version deprecates."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components" / "bacnet_hub"


def test_no_deprecated_home_assistant_constants() -> None:
    # Home Assistant keeps a deprecated constant as _DEPRECATED_<name> and
    # logs a warning when the integration imports it.
    deprecated: list[str] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
                continue
            if node.module.split(".")[0] != "homeassistant":
                continue
            module = importlib.import_module(node.module)
            deprecated += [
                f"{path.relative_to(PACKAGE)}: {node.module}.{alias.name}"
                for alias in node.names
                if hasattr(module, f"_DEPRECATED_{alias.name}")
            ]
    assert deprecated == []
