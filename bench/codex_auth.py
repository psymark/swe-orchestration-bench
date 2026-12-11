"""The dedicated Codex bench login (DESIGN §5.1): what a trial gets, and when its refresh is kept.

The master login lives in `local/secrets/codex-home/auth.json`, made once with
`codex login --device-auth`. Each trial gets a copy plus a `config.toml` that forces ChatGPT
login. Codex may refresh the copy during a trial. The refreshed file is agent-writable (an
orchestrator's Bash isn't inside Codex's sandbox), so it replaces the master only if it parses
against a strict schema, has exactly the master's shape, belongs to the same account, says
ChatGPT with no API key, and was refreshed later than the master. Anything else is discarded
and the next trial starts again from the master.

Never print these files: only key names, lengths and decisions leave this module.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from pathlib import Path

from bench.errors import BenchError
from bench.paths import REPO_ROOT

MASTER = REPO_ROOT / "local" / "secrets" / "codex-home" / "auth.json"
MAX_AUTH = 64 << 10
TOKEN_KEYS = ("id_token", "access_token", "refresh_token")
TIME_RE = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]00:00)")
CONFIG_TOML = (
    "# Written by the bench for each trial (DESIGN §5.1). Codex refuses every API-key route.\n"
    'forced_login_method = "chatgpt"\n'
    'sandbox_mode = "workspace-write"\n'
    'approval_policy = "never"\n'
)


def _shape(value: object) -> object:
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in sorted(value.items())}
    return type(value).__name__


def refreshed_at(doc: dict) -> tuple[str, int] | None:
    """`last_refresh` as a sortable (seconds, nanoseconds) pair, UTC only."""
    m = TIME_RE.fullmatch(doc.get("last_refresh") or "")
    if not m:
        return None
    return m.group(1), int((m.group(2) or "0").ljust(9, "0"))


def problems(doc: object) -> list[str]:
    """Why a parsed auth.json isn't a ChatGPT login the bench accepts. Names only, no values."""
    if not isinstance(doc, dict):
        return ["not an object"]
    out = []
    if doc.get("auth_mode") != "chatgpt":
        out.append("auth_mode is not chatgpt")
    if "OPENAI_API_KEY" not in doc or doc["OPENAI_API_KEY"] is not None:
        out.append("OPENAI_API_KEY is not null")
    tokens = doc.get("tokens")
    if not isinstance(tokens, dict):
        out.append("no tokens")
    else:
        for k in (*TOKEN_KEYS, "account_id"):
            v = tokens.get(k)
            if not isinstance(v, str) or not v or len(v) > 16384 or any(c.isspace() for c in v):
                out.append(f"tokens.{k} missing or malformed")
    if refreshed_at(doc) is None:
        out.append("last_refresh missing or malformed")
    return out


def _read(path: Path) -> bytes:
    """A small regular file owned by the user, never through a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise BenchError(f"cannot open {path}: {e.strerror}") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_AUTH:
            raise BenchError(f"{path} is not a small regular file")
        if stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.getuid():
            raise BenchError(f"{path} must be owned by you with mode 600 (chmod 600 {path})")
        return f.read(MAX_AUTH + 1)


def load_master(path: Path = MASTER) -> tuple[bytes, dict]:
    if not path.exists():
        raise BenchError(
            f"no Codex bench login at {path}: run `CODEX_HOME={path.parent} codex login "
            "--device-auth` once (a dedicated login, not your daily ~/.codex)"
        )
    raw = _read(path)
    try:
        doc = json.loads(raw)
    except ValueError:
        raise BenchError(f"{path} is not JSON") from None
    bad = problems(doc)
    if bad:
        raise BenchError(f"{path} is not a ChatGPT login the bench accepts: {'; '.join(bad)}")
    return raw, doc


def secrets(doc: dict) -> list[str]:
    """Token values to redact from every artifact."""
    tokens = doc.get("tokens") if isinstance(doc, dict) else None
    if not isinstance(tokens, dict):
        return []
    return [v for k in TOKEN_KEYS if isinstance(v := tokens.get(k), str) and len(v) >= 8]


def copy_back(candidate: bytes | None, master: Path = MASTER) -> dict:
    """Keep a trial's refreshed login only if it passes every rule. Never raises on bad input."""
    if candidate is None:
        return {"action": "kept", "reason": "auth.json missing after the trial"}
    if len(candidate) > MAX_AUTH:
        return {"action": "kept", "reason": "auth.json too large"}
    try:
        doc = json.loads(candidate)
    except (ValueError, RecursionError):
        return {"action": "kept", "reason": "auth.json is not JSON"}
    bad = problems(doc)
    if bad:
        return {"action": "kept", "reason": "; ".join(bad)}
    lock_path = master.parent / ".bench-copy-back.lock"
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # concurrent bench runs compare against the latest
        try:
            raw, current = load_master(master)
        except BenchError as e:
            return {"action": "kept", "reason": f"master unreadable: {e}"}
        if candidate == raw:
            return {"action": "kept", "reason": "unchanged"}
        if _shape(doc) != _shape(current):
            return {"action": "kept", "reason": "keys differ from the master"}
        if doc["tokens"]["account_id"] != current["tokens"]["account_id"]:
            return {"action": "kept", "reason": "a different account"}
        if refreshed_at(doc) <= refreshed_at(current):
            return {"action": "kept", "reason": "not refreshed later than the master"}
        tmp = master.parent / f".auth.json.{os.getpid()}.tmp"
        tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(tfd, "wb") as f:
                f.write(candidate)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, master)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return {"action": "replaced", "reason": "refreshed by the trial"}
