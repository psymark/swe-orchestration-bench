"""Bounded, incremental reading of agent-writable JSONL files."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime

MAX_LINE = 4 << 20  # the same per-event limit as the stream audit
READ_BUDGET = 16 << 20  # per file per pass, so one huge file cannot starve the others
MAX_MODELS = 50
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]@-]{0,99}")
# Long-context price bands: prompt sizes at which some models switch rates (pricing/*.yaml).
BAND_LIMITS = ((272_000, "272k+"), (100_000, "100k+"))


def epoch(value: object) -> float | None:
    """An ISO 8601 time with a zone, as epoch seconds; None for anything else."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        return None
    if t.tzinfo is None or not 2000 <= t.year <= 2100:
        return None
    return t.timestamp()


def band(prompt_tokens: int) -> str:
    for limit, name in BAND_LIMITS:
        if prompt_tokens > limit:
            return name
    return "base"


def model_name(value: object) -> str:
    return value if isinstance(value, str) and MODEL_RE.fullmatch(value) else "invalid-model"


def count(value: object) -> int:
    """A token count from untrusted data: a non-negative int, else 0."""
    return value if type(value) is int and 0 <= value < 1 << 53 else 0


class Tail:
    """Complete new lines of one growing file. A replaced or truncated file is re-read from the
    start: callers deduplicate, so a re-read can only confirm counts, never lower them."""

    def __init__(self) -> None:
        self.offset = 0
        self.ino: tuple[int, int] | None = None
        self.partial = b""
        self.skipping = False  # inside an over-long line
        self.line_no = 0
        self.at_eof = False  # the last read reached the end of the file

    def lines(self, path: str) -> tuple[list[bytes], int]:
        """Return (new complete lines, number of over-long lines dropped)."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            self.at_eof = True
            return [], 0
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                self.at_eof = True
                return [], 0
            ident = (st.st_dev, st.st_ino)
            if ident != self.ino or st.st_size < self.offset:
                self.__init__()
                self.ino = ident
            f.seek(self.offset)
            data = f.read(READ_BUDGET)
        self.offset += len(data)
        self.at_eof = len(data) < READ_BUDGET
        out: list[bytes] = []
        dropped = 0
        chunks = data.split(b"\n")
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            if self.skipping:
                if not last:
                    self.skipping = False
                continue
            if last:
                self.partial += chunk
                if len(self.partial) > MAX_LINE:
                    self.partial, self.skipping = b"", True
                    dropped += 1
                continue
            line, self.partial = self.partial + chunk, b""
            self.line_no += 1
            if len(line) > MAX_LINE:
                dropped += 1
            elif line.strip():
                out.append(line)
        return out, dropped


def parse(line: bytes) -> dict | None:
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def jsonl_files(root: str, max_files: int) -> tuple[list[str], bool]:
    """*.jsonl files under root, without following links. Returns (paths, over_limit)."""
    out: list[str] = []
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.name.endswith(".jsonl") and e.is_file(follow_symlinks=False):
                        out.append(e.path)
                except OSError:
                    continue
                if len(out) > max_files:
                    return sorted(out[:max_files]), True
    return sorted(out), False


class Totals:
    """Per model and price band, a fixed list of token classes. Bounded number of models:
    further names share one bucket, which pricing charges at the highest known rate."""

    def __init__(self, classes: tuple[str, ...]) -> None:
        self.classes = classes
        self.data: dict[str, dict[str, list[int]]] = {}

    def slot(self, model: str, band_name: str) -> list[int]:
        if model not in self.data and len(self.data) >= MAX_MODELS:
            model = "other-models"
        bands = self.data.setdefault(model, {})
        return bands.setdefault(band_name, [0] * len(self.classes))

    def add(self, model: str, band_name: str, values: list[int]) -> None:
        s = self.slot(model, band_name)
        for i, v in enumerate(values):
            s[i] += v

    def as_dict(self) -> dict[str, dict[str, dict[str, int]]]:
        out = {}
        for m, bands in sorted(self.data.items()):
            kept = {b: dict(zip(self.classes, v, strict=True)) for b, v in sorted(bands.items())}
            kept = {b: c for b, c in kept.items() if any(c.values())}
            if kept:
                out[m] = kept
        return out


class Repeats:
    """The longest run of identical consecutive tool calls in one session file."""

    def __init__(self) -> None:
        self.last: dict[str, tuple[str, int]] = {}
        self.max = 0

    def see(self, path: str, key: str) -> None:
        prev, n = self.last.get(path, ("", 0))
        n = n + 1 if key == prev else 1
        self.last[path] = (key, n)
        self.max = max(self.max, n)


Tokens = dict[str, dict[str, dict[str, int]]]  # model -> price band -> class -> count


def model_sums(tokens: Tokens) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for model, bands in tokens.items():
        acc = out.setdefault(model, {})
        for counts in bands.values():
            for k, v in counts.items():
                acc[k] = acc.get(k, 0) + v
    return out


def merge_lower_bounds(primary: Tokens, *others: Tokens) -> Tokens:
    """Keep primary's price bands, and raise each model's class total to the largest any source
    reports. Another source's excess is added to the base band (it has no request sizes)."""
    out = {m: {b: dict(c) for b, c in bands.items()} for m, bands in primary.items()}
    for other in others:
        have = model_sums(out)
        for model, sums in model_sums(other).items():
            for k, v in sums.items():
                extra = v - have.get(model, {}).get(k, 0)
                if extra > 0:
                    base = out.setdefault(model, {}).setdefault("base", {})
                    base[k] = base.get(k, 0) + extra
    return out


def same_totals(a: Tokens, b: Tokens) -> bool:
    def nonzero(t):
        return {m: {k: v for k, v in c.items() if v} for m, c in model_sums(t).items()}

    return {m: c for m, c in nonzero(a).items() if c} == {m: c for m, c in nonzero(b).items() if c}


def excess(a: Tokens, b: Tokens) -> dict[str, dict[str, int]]:
    """What a counts beyond b, per model and class: activity after the CLI's last total."""
    sa, sb = model_sums(a), model_sums(b)
    out = {}
    for model, sums in sa.items():
        diff = {k: v - sb.get(model, {}).get(k, 0) for k, v in sums.items()}
        diff = {k: v for k, v in diff.items() if v > 0}
        if diff:
            out[model] = diff
    return out
