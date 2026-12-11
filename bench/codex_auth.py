"""The dedicated Codex bench login (DESIGN §5.1): what a trial gets, and why nothing comes back.

The master login lives in `local/secrets/codex-home/auth.json`, made once with
`codex login --device-auth`. Each trial gets a copy plus a `config.toml` that forces ChatGPT
login. Nothing a trial writes ever replaces the master:
- Codex refreshes its login at `auth.openai.com`, which the trial's allowlist (`chatgpt.com`
  only) blocks, so a genuine refresh can't happen inside a trial (checked in Codex 0.174.0);
- the trial's copy is agent-writable, and an independent review showed that a schema, account
  and timestamp check can't tell a forged "refresh" from a real one.
So the bench only learns whether the trial changed or deleted its copy, and refuses to start a
Codex trial whose access token would expire before the trial could end. Renew the login with
`codex login --device-auth` when it does.

Never print these files: only key names, times and decisions leave this module.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

from bench.errors import BenchError
from bench.paths import REPO_ROOT

MASTER = REPO_ROOT / "local" / "secrets" / "codex-home" / "auth.json"
MAX_AUTH = 64 << 10
TOKEN_KEYS = ("id_token", "access_token", "refresh_token")
TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z")
JWT_RE = re.compile(r"[A-Za-z0-9_-]+\.([A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+")
EXPIRY_MARGIN_S = 15 * 60
CONFIG_TOML = (
    "# Written by the bench for each trial (DESIGN §5.1). Codex refuses every API-key route.\n"
    'forced_login_method = "chatgpt"\n'
    'sandbox_mode = "workspace-write"\n'
    'approval_policy = "never"\n'
)


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def parse(raw: bytes) -> object:
    """Strict JSON, as Codex reads it: UTF-8 only and no duplicate keys."""
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)


def jwt_claims(token: object) -> dict | None:
    m = JWT_RE.fullmatch(token) if isinstance(token, str) and len(token) <= 16384 else None
    if not m:
        return None
    body = m.group(1) + "=" * (-len(m.group(1)) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(body))
    except (ValueError, RecursionError):
        return None
    return claims if isinstance(claims, dict) else None


def access_expiry(doc: dict) -> int | None:
    """When the access token stops working (its `exp` claim), in Unix seconds."""
    tokens = doc.get("tokens")
    claims = jwt_claims(tokens.get("access_token")) if isinstance(tokens, dict) else None
    exp = (claims or {}).get("exp")
    return exp if type(exp) is int and exp > 0 else None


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
        if access_expiry(doc) is None:
            out.append("tokens.access_token has no expiry")
    refreshed = doc.get("last_refresh")
    if not isinstance(refreshed, str) or not TIME_RE.fullmatch(refreshed):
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
    if not path.exists() and not path.is_symlink():
        raise BenchError(
            f"no Codex bench login at {path}: run `CODEX_HOME={path.parent} codex login "
            "--device-auth` once (a dedicated login, not your daily ~/.codex)"
        )
    raw = _read(path)
    try:
        doc = parse(raw)
    except (ValueError, RecursionError):
        raise BenchError(f"{path} is not strict UTF-8 JSON") from None
    bad = problems(doc)
    if bad:
        raise BenchError(f"{path} is not a ChatGPT login the bench accepts: {'; '.join(bad)}")
    return raw, doc


def expiry_problem(doc: dict, seconds: float, now: float | None = None) -> str | None:
    """Why this login can't last a trial of `seconds`, or None. A trial can't refresh it."""
    exp = access_expiry(doc)
    now = time.time() if now is None else now
    if exp is None or exp < now + seconds + EXPIRY_MARGIN_S:
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(exp or 0))
        return (
            f"the Codex bench login's access token expires at {when}, before this trial could "
            "end, and a trial can't refresh it (DESIGN §5.1). Renew it with "
            "`CODEX_HOME=local/secrets/codex-home codex login --device-auth`"
        )
    return None


def secrets(doc: dict) -> list[str]:
    """The master's token values, to redact from every artifact."""
    tokens = doc.get("tokens") if isinstance(doc, dict) else None
    if not isinstance(tokens, dict):
        return []
    return [v for k in TOKEN_KEYS if isinstance(v := tokens.get(k), str) and len(v) >= 8]


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()
