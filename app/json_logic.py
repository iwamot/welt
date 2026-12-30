"""Pure logic for reading JSON from outside, whatever it holds."""

from __future__ import annotations

import json
from collections.abc import Mapping

# How deep the JSON Welt reads may be nested. What is deeper cannot be walked
# through or written again: Python's own limits stop both.
MAX_JSON_DEPTH = 200


def read_json(text: str | bytes) -> object:
    """
    Read JSON.

    Args:
        text (str | bytes): What should be JSON.

    Returns:
        object: The value; or a `ValueError`, returned rather than raised,
            when the text is no JSON or is nested too deeply.
    """
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return ValueError("it is not JSON")
    if not _is_within_depth(value, MAX_JSON_DEPTH):
        return ValueError("its JSON is nested too deeply")
    return value


def _is_within_depth(value: object, limit: int) -> bool:
    """Tell whether no value lies under more lists and objects than a limit."""
    level = [value]
    for _ in range(limit + 1):
        level = [
            child
            for parent in level
            if isinstance(parent, dict | list)
            for child in (parent.values() if isinstance(parent, dict) else parent)
        ]
        if not level:
            return True
    return False


def text_in(data: object, key: str) -> str | None:
    """
    Read a field that holds text.

    Args:
        data (object): What should hold the field.
        key (str): The field's name.

    Returns:
        str | None: The text, or None when there is none there.
    """
    value = data.get(key) if isinstance(data, Mapping) else None
    return value if isinstance(value, str) else None


def fields_in(data: object, key: str) -> dict:
    """
    Read a field that holds fields of its own.

    Args:
        data (object): What should hold the field.
        key (str): The field's name.

    Returns:
        dict: Those fields; empty when there are none there.
    """
    value = data.get(key) if isinstance(data, Mapping) else None
    return value if isinstance(value, dict) else {}


def entries_in(data: object, key: str) -> list:
    """
    Read a field that holds a list.

    Args:
        data (object): What should hold the field.
        key (str): The field's name.

    Returns:
        list: What is listed; empty when there is no list there.
    """
    value = data.get(key) if isinstance(data, Mapping) else None
    return value if isinstance(value, list) else []
