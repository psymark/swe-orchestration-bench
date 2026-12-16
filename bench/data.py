"""Loading structured data safely: yaml.safe_load and json only, with size limits."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from bench.errors import FormatError

MAX_DOC_BYTES = 1 << 20  # task.yaml and arm files are small; refuse anything huge


def _read_bytes(path: Path, limit: int = MAX_DOC_BYTES) -> bytes:
    size = path.stat().st_size
    if size > limit:
        raise FormatError(f"{path}: {size} bytes is larger than the {limit}-byte limit")
    return path.read_bytes()


def load_yaml_hashed(path: Path) -> tuple[dict[str, Any], str]:
    """A YAML mapping and the SHA-256 of the bytes it was parsed from. The file is read once, so
    the hash can't describe a version the bench didn't parse."""
    data = _read_bytes(path)
    try:
        doc = yaml.safe_load(data.decode("utf-8"))
    except yaml.YAMLError as e:
        raise FormatError(f"{path}: invalid YAML: {e}") from None
    if not isinstance(doc, dict):
        raise FormatError(f"{path}: expected a mapping at the top level")
    return doc, hashlib.sha256(data).hexdigest()


def load_yaml_mapping(path: Path) -> dict[str, Any]:
    return load_yaml_hashed(path)[0]


def load_json(path: Path, limit: int = MAX_DOC_BYTES) -> Any:
    try:
        return json.loads(_read_bytes(path, limit).decode("utf-8"))
    except json.JSONDecodeError as e:
        raise FormatError(f"{path}: invalid JSON: {e}") from None


class Fields:
    """Strict reader for one mapping: typed getters, and unknown keys are an error."""

    def __init__(self, where: str, doc: Any):
        if not isinstance(doc, dict):
            raise FormatError(f"{where}: expected a mapping")
        if not all(isinstance(k, str) for k in doc):
            raise FormatError(f"{where}: expected string keys")
        self.where = where
        self.doc = doc
        self.seen: set[str] = set()

    def _get(self, key: str, required: bool) -> Any:
        self.seen.add(key)
        if key not in self.doc:
            if required:
                raise FormatError(f"{self.where}: missing required field '{key}'")
            return None
        value = self.doc[key]
        if required and value is None:
            raise FormatError(f"{self.where}.{key}: required field cannot be null")
        return value

    def str(self, key: str, required: bool = True, default: str | None = None) -> str | None:
        v = self._get(key, required)
        if v is None:
            return default
        if not isinstance(v, str):
            raise FormatError(f"{self.where}.{key}: expected a string")
        return v

    def int(self, key: str, required: bool = True, default: int | None = None) -> int | None:
        v = self._get(key, required)
        if v is None:
            return default
        if isinstance(v, bool) or not isinstance(v, int):
            raise FormatError(f"{self.where}.{key}: expected an integer")
        return v

    def num(self, key: str, required: bool = True, default: float | None = None) -> float | None:
        v = self._get(key, required)
        if v is None:
            return default
        if isinstance(v, bool) or not isinstance(v, int | float):
            raise FormatError(f"{self.where}.{key}: expected a number")
        return float(v)

    def str_list(self, key: str, required: bool = True) -> list[str]:
        v = self._get(key, required)
        if v is None:
            return []
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise FormatError(f"{self.where}.{key}: expected a list of strings")
        return list(v)

    def sub(self, key: str, required: bool = True) -> Fields | None:
        v = self._get(key, required)
        if v is None:
            return None
        return Fields(f"{self.where}.{key}", v)

    def done(self) -> None:
        unknown = sorted(set(self.doc) - self.seen)
        if unknown:
            raise FormatError(f"{self.where}: unknown field(s): {', '.join(map(str, unknown))}")
