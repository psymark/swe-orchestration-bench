"""Secret redaction for everything that leaves a trial (DESIGN §5.0 "Secrets leaking into results").

Two layers: the exact values of the secrets the harness handed to the trial, and patterns for
credential shapes we know (Anthropic and OpenAI keys and tokens, JWTs, GitHub and AWS keys).
It can't catch a secret the agent has encoded or split, which is why no API key ever enters a
trial in the first place (DESIGN §5.1).
"""

from __future__ import annotations

import heapq
import mmap
import os
import re
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from bench.errors import UnsafePathError

PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("anthropic", re.compile(rb"(?<![A-Za-z0-9])sk-ant-[a-z]{2,8}\d{2}-[A-Za-z0-9_\-]{16,}")),
    ("openai", re.compile(rb"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{32,}")),
    # Try once per base64url run. Retrying an unbounded header at every "eyJ" is quadratic.
    # Include a glued-on prefix so that embedding a JWT in a word cannot hide it.
    (
        "jwt",
        re.compile(
            rb"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*eyJ[A-Za-z0-9_-]{8})"
            rb"[A-Za-z0-9_-]{11,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        ),
    ),
    ("github", re.compile(rb"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{30,}")),
    ("aws", re.compile(rb"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")),
)
MIN_SECRET_LEN = 12


@dataclass
class Finding:
    path: str
    kind: str
    offset: int


class Redactor:
    def __init__(self, secrets: Iterable[str] = ()):
        vals = {s for s in secrets if s and len(s) >= MIN_SECRET_LEN}
        # Longest first, so a secret that contains another is replaced whole.
        self.secrets = sorted((v.encode() for v in vals), key=len, reverse=True)

    def redact(self, data: bytes) -> tuple[bytes, int]:
        n = 0
        for s in self.secrets:
            c = data.count(s)
            if c:
                data = data.replace(s, b"[REDACTED:secret]")
                n += c
        for kind, rx in PATTERNS:
            data, c = rx.subn(b"[REDACTED:" + kind.encode() + b"]", data)
            n += c
        return data, n

    def scan(self, data: bytes | mmap.mmap) -> list[tuple[str, int]]:
        out = []
        for s in self.secrets:
            i = data.find(s)
            if i >= 0:
                out.append(("secret", i))
        for kind, rx in PATTERNS:
            m = rx.search(data)
            if m:
                out.append((kind, m.start()))
        return out

    def _matches(self, data: mmap.mmap) -> Iterator[tuple[int, int, str]]:
        # Scan the file in place. Neither a token nor a JWT has a fixed maximum length,
        # so a fixed overlap between blocks could publish part of a credential.
        def spans(kind: str, rx: re.Pattern[bytes]):
            for match in rx.finditer(data):
                yield match.start(), match.end(), kind

        rules = [("secret", re.compile(re.escape(s))) for s in self.secrets]
        yield from heapq.merge(*(spans(k, rx) for k, rx in [*rules, *PATTERNS]))

    def copy_file(self, src: Path, dst: Path) -> int:
        """Stream unmatched ranges to disk, coalescing overlapping credential matches."""
        count = 0
        with src.open("rb") as f, dst.open("wb") as out:
            if not os.fstat(f.fileno()).st_size:
                return 0
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                pos = 0

                def copy_until(end: int) -> None:
                    nonlocal pos
                    while pos < end:
                        stop = min(pos + (1 << 16), end)
                        out.write(data[pos:stop])
                        pos = stop

                for start, end, kind in self._matches(data):
                    if start >= pos:
                        copy_until(start)
                        out.write(f"[REDACTED:{kind}]".encode())
                        count += 1
                    pos = max(pos, end)
                copy_until(len(data))
        return count

    def copy_tree(self, src: Path, dst: Path) -> int:
        """Copy regular files from src to dst, redacting each. Symlinks and special files are
        skipped, never followed. Count a dropped secret-bearing name as one replacement."""
        total = 0

        def safe_name(name: str) -> bool:
            nonlocal total
            if self.scan(os.fsencode(name)):
                total += 1
                return False
            return True

        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            rel = Path(dirpath).relative_to(src)
            (dst / rel).mkdir(parents=True, exist_ok=True)
            dirnames[:] = [
                d for d in dirnames if safe_name(d) and not (Path(dirpath) / d).is_symlink()
            ]
            for name in filenames:
                s = Path(dirpath) / name
                if not safe_name(name) or not stat.S_ISREG(s.lstat().st_mode):
                    continue
                total += self.copy_file(s, dst / rel / name)
        return total

    def scan_tree(self, root: Path) -> list[Finding]:
        found = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for name in dirnames + filenames:
                p = Path(dirpath) / name
                if p.is_symlink():
                    raise UnsafePathError("symlink in results")
                for kind, off in self.scan(os.fsencode(name)):
                    found.append(Finding("[REDACTED:path]", kind, off))
            for name in filenames:
                p = Path(dirpath) / name
                with p.open("rb") as f:
                    if os.fstat(f.fileno()).st_size:
                        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                            for kind, off in self.scan(data):
                                path, _ = self.redact(os.fsencode(p.relative_to(root)))
                                found.append(Finding(os.fsdecode(path), kind, off))
        return found
