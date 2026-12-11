"""Preflight checks inside the trial container, before any model call (DESIGN §5.1, §5.0.1).

Usage: preflight.py <check>... where check is env, claude or codex-sandbox.
Prints one JSON object; exits 0 if every check passed, 3 otherwise (a setup error, not scored).
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

API_KEY_ENV = re.compile(
    r"^(ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|OPENAI_API_KEY|CODEX_API_KEY|"
    r"CLAUDE_CODE_USE_BEDROCK|CLAUDE_CODE_USE_VERTEX|ANTHROPIC_BASE_URL)$"
)


def check_env() -> dict:
    bad = sorted(k for k in os.environ if API_KEY_ENV.match(k))
    return {"ok": not bad, "api_key_vars": bad}


CLAUDE_BIN = ["claude"]


def check_claude() -> dict:
    try:
        cp = subprocess.run(
            [*CLAUDE_BIN, "auth", "status", "--json"], capture_output=True, timeout=60, check=False
        )
        st = json.loads(cp.stdout.decode() or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": f"{e.__class__.__name__}"}
    if not isinstance(st, dict):
        return {"ok": False, "error": "status is not an object"}
    seen = {
        "loggedIn": st.get("loggedIn"),
        "authMethod": st.get("authMethod"),
        "apiProvider": st.get("apiProvider"),
        "hasApiKeySource": "apiKeySource" in st,
    }
    ok = (
        seen["loggedIn"] is True
        and seen["authMethod"] == "oauth_token"
        and seen["apiProvider"] == "firstParty"
        and not seen["hasApiKeySource"]
    )
    return {"ok": ok, "status": seen}


PROBE = r"""
import socket, sys
def w(p):
    try:
        open(p, "w").write("x"); return True
    except OSError:
        return False
print("wrote-inside" if w("inside") else "BLOCKED-INSIDE")
print("WROTE-OUTSIDE" if w("/work/.bench/outside-probe") else "blocked-outside")
print("WROTE-DOTGIT" if w(".git/probe") else "blocked-dotgit")
try:
    with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3):
        print("NET-OPEN")
except OSError:
    print("net-blocked")
"""
EXPECTED = ["wrote-inside", "blocked-outside", "blocked-dotgit", "net-blocked"]


def proxy_control() -> tuple[str, int]:
    """Prove the target is reachable outside bubblewrap. Docker already blocks public IPs."""
    proxy = urlsplit(os.environ.get("HTTPS_PROXY", ""))
    if not proxy.hostname or not proxy.port:
        raise ValueError("missing trial proxy")
    for i in range(5):
        try:
            with socket.create_connection((proxy.hostname, proxy.port), timeout=2) as conn:
                # Reuse the numeric address so a DNS failure cannot pass the sandbox check.
                return conn.getpeername()[:2]
        except OSError:
            if i == 4:
                raise
            time.sleep(0.2)


def check_codex_sandbox() -> dict:
    """Codex's own sandbox must start *and* confine (DESIGN §5.0.1 preflight)."""
    sbx = Path("/work/.bench/sbx")
    sbx.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=sbx, capture_output=True, check=False)
    Path(os.environ.get("CODEX_HOME", "/work/home/.codex")).mkdir(parents=True, exist_ok=True)
    try:
        host, port = proxy_control()
    except (ValueError, OSError) as e:
        return {"ok": False, "network_control": False, "error": e.__class__.__name__}
    try:
        cp = subprocess.run(
            [
                "codex",
                "sandbox",
                "-C",
                str(sbx),
                "-P",
                ":workspace",
                "--",
                "python3",
                "-I",
                "-c",
                PROBE,
                host,
                str(port),
            ],
            capture_output=True,
            timeout=60,
            check=False,
            cwd=sbx,
        )
        lines = [ln for ln in cp.stdout.decode(errors="replace").split() if ln]
        err = cp.stderr.decode(errors="replace")[-400:]
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": e.__class__.__name__}
    finally:
        try:
            Path("/work/.bench/outside-probe").unlink()
        except OSError:
            pass
    return {
        "ok": cp.returncode == 0 and lines == EXPECTED,
        "network_control": True,
        "seen": lines,
        "exit": cp.returncode,
        "stderr_tail": "" if cp.returncode == 0 and lines == EXPECTED else err,
    }


CODEX_BIN = ["codex"]
CODEX_STATUS = {
    "Logged in using ChatGPT": "chatgpt",
    "Logged in using an API key": "api-key",
    "Not logged in": "not-logged-in",
}


def check_codex() -> dict:
    """§5.1: the trial's Codex must be logged in with ChatGPT. The status line of an API-key
    login carries part of the key, so only a fixed label is recorded."""
    try:
        cp = subprocess.run(
            [*CODEX_BIN, "login", "status"], capture_output=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": e.__class__.__name__}
    text = (cp.stdout + cp.stderr).decode(errors="replace")
    found = [label for phrase, label in CODEX_STATUS.items() if phrase in text]
    status = found[0] if len(found) == 1 else "unrecognized"
    return {"ok": cp.returncode == 0 and status == "chatgpt", "status": status}


CHECKS = {
    "env": check_env,
    "claude": check_claude,
    "codex": check_codex,
    "codex-sandbox": check_codex_sandbox,
}


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["--claude-bin"]:  # self-tests only: a stub that fakes `claude auth status`
        CLAUDE_BIN[:] = [args[1]]
        args = args[2:]
    if args[:1] == ["--codex-bin"]:  # self-tests only: a stub that fakes `codex login status`
        CODEX_BIN[:] = [args[1]]
        args = args[2:]
    results = {name: CHECKS[name]() for name in args}
    ok = bool(results) and all(r["ok"] for r in results.values())
    print(json.dumps({"ok": ok, "checks": results}, sort_keys=True))
    sys.exit(0 if ok else 3)


if __name__ == "__main__":
    main()
