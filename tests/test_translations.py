"""strings.json and the shipped translations stay in step."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "bacnet_hub"
SOURCE = COMPONENT / "strings.json"
TRANSLATIONS = sorted((COMPONENT / "translations").glob("*.json"))


def _texts(node: Any, prefix: str = "") -> dict[str, str]:
    """Every text by its dotted key path."""
    if isinstance(node, dict):
        texts: dict[str, str] = {}
        for key, value in node.items():
            texts.update(_texts(value, f"{prefix}{key}."))
        return texts
    return {prefix.rstrip("."): str(node)}


def _placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


def _load(path: Path) -> dict[str, str]:
    return _texts(json.loads(path.read_text(encoding="utf-8")))


def test_english_translation_is_strings_json() -> None:
    assert _load(COMPONENT / "translations" / "en.json") == _load(SOURCE)


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda path: path.stem)
def test_translation_has_the_keys_and_placeholders_of_strings_json(path: Path) -> None:
    source = _load(SOURCE)
    translation = _load(path)
    assert sorted(translation) == sorted(source)
    for key, text in source.items():
        assert _placeholders(translation[key]) == _placeholders(text), key


def test_translation_keys_used_in_code_exist() -> None:
    source = json.loads(SOURCE.read_text(encoding="utf-8"))
    code = "\n".join(path.read_text(encoding="utf-8") for path in COMPONENT.rglob("*.py"))
    for key in re.findall(r'translation_key="(\w+)"', code):
        assert key in source["issues"] or key in source["exceptions"], key
    for key in ("connection", "cov_subscriptions", "polled_points"):
        assert key in source["entity"]["binary_sensor"] or key in source["entity"]["sensor"], key
