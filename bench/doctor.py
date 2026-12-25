"""`bench doctor`: is this machine ready to run trials, and if not, what to do (DESIGN §12).

It starts no container and makes no model call, so it can't tell whether a provider still accepts
a login: that shows at a trial's first model call. It never prints a token.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path

from bench import codex_auth, images, sandbox
from bench.errors import BenchError
from bench.runners import claude_code
from bench.security import profile

OK, WARN, FAIL, NOTE = "ok", "warn", "FAIL", "note"
# The converted large tasks' time limit: a Codex login must outlast the trial it starts (§5.1).
LONG_TRIAL_S = 240 * 60
SHORT_TRIAL_S = 15 * 60  # starter/hello's time limit
PLAN_RE = re.compile(r"[A-Za-z0-9_ -]{1,40}")
CLAUDE_STEPS = (
    "To create it (needs a Claude subscription):",
    "  claude setup-token",
    "  (umask 077; mkdir -p local/secrets && rm -f local/secrets/claude-oauth-token)",
    "  (umask 077; cat > local/secrets/claude-oauth-token)",
    "Paste the token into the last command, press Enter, then Ctrl-D.",
)
CODEX_STEPS = (
    "To create or renew it (needs a ChatGPT subscription):",
    "  (umask 077; mkdir -p local/secrets/codex-home)",
    "  CODEX_HOME=local/secrets/codex-home codex login --device-auth",
    "  chmod 600 local/secrets/codex-home/auth.json",
)


@dataclass(frozen=True)
class Check:
    status: str
    text: str
    steps: tuple[str, ...] = ()
    ready: bool = False  # this check's part of the setup can be used


def _plan(value: object) -> str | None:
    return value if isinstance(value, str) and PLAN_RE.fullmatch(value) else None


def _why(error: Exception, path: Path) -> str:
    """The bench's own errors name no value. Any other could quote the file, so it isn't shown."""
    return str(error) if isinstance(error, BenchError) else f"cannot read {path}"


def check_engine() -> Check:
    try:
        return Check(OK, f"Docker Engine {sandbox.require_engine()}", ready=True)
    except BenchError as e:
        return Check(FAIL, str(e), ("Start, install or update Docker, then run this again.",))


def check_base_image() -> Check:
    ref = images.base_tag()
    if sandbox.image_id(ref):
        return Check(OK, f"base image {ref}", ready=True)
    return Check(FAIL, f"base image {ref} is not built", ("  python3 -m bench image build",))


def check_claude_login() -> Check:
    path = claude_code.TOKEN_FILE
    try:
        if not path.exists() and not path.is_symlink():
            return Check(NOTE, "no Claude token: Claude arms can't run", CLAUDE_STEPS)
        claude_code.read_token(path)
    except (BenchError, OSError, ValueError) as e:
        return Check(WARN, f"Claude token refused: {_why(e, path)}", CLAUDE_STEPS)
    return Check(OK, "Claude token present (only a trial shows that it still works)", ready=True)


def check_claude_plan() -> Check:
    status = sandbox.host_claude_status()
    if status is None:
        return Check(NOTE, "couldn't read a login from this machine's own `claude`")
    plan = _plan(status.get("subscriptionType"))
    if status.get("authMethod") != "claude.ai" or plan is None:
        return Check(NOTE, "this machine's own `claude` isn't on a subscription login")
    return Check(
        OK,
        f"this machine's own `claude` is on the {plan} plan (the token may be another account's)",
    )


def check_codex_login(now: float | None = None) -> Check:
    now = time.time() if now is None else now
    path = codex_auth.MASTER
    try:
        if not path.exists() and not path.is_symlink():
            return Check(NOTE, "no Codex bench login: Codex arms can't run", CODEX_STEPS)
        _, doc = codex_auth.load_master(path)
        exp = codex_auth.access_expiry(doc) or 0
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(exp))
    except (BenchError, OSError, ValueError, OverflowError) as e:
        return Check(WARN, f"Codex bench login refused: {_why(e, path)}", CODEX_STEPS)
    if exp <= now:
        return Check(WARN, f"the Codex bench login expired at {when}", CODEX_STEPS)
    if codex_auth.expiry_problem(doc, SHORT_TRIAL_S, now):
        return Check(
            WARN, f"the Codex bench login expires at {when}, too soon for any trial", CODEX_STEPS
        )
    if codex_auth.expiry_problem(doc, LONG_TRIAL_S, now):
        return Check(
            WARN,
            f"the Codex bench login expires at {when}, too soon for a four-hour trial",
            CODEX_STEPS,
            ready=True,
        )
    return Check(OK, f"Codex bench login, valid until {when}", ready=True)


def check_codex_host() -> Check:
    if why := sandbox.codex_host_problem():
        return Check(WARN, why)
    engine, vendored = sandbox.engine_version(), profile.SECCOMP_DEFAULT_ENGINE
    if engine != vendored:
        return Check(
            WARN,
            f"Codex arms use the default seccomp profile of Docker Engine {vendored}, and this "
            f"is {engine}",
            ("Prove that the sandbox holds here:", "  python3 -m bench selftest --only attacks"),
            ready=True,
        )
    return Check(OK, "Codex's sandbox can run on this Docker host", ready=True)


def overflow_reminder(claude: bool, codex: bool) -> Check:
    names = [n for n, on in (("Claude extra usage", claude), ("ChatGPT credits", codex)) if on]
    return Check(
        NOTE,
        f"confirm in your account settings that paid overflow is off: {' and '.join(names)}",
        (
            "The bench sees it only once a trial runs. A Claude trial that used extra usage, or a",
            "Codex trial on an account with credits, then fails its audit.",
        ),
    )


def _show(check: Check) -> Check:
    print(f"{check.status:<5} {check.text}")
    for line in check.steps:
        print(f"      {line}")
    return check


def run() -> int:
    """Print every check. 0 if at least one kind of arm can run."""
    # Without an engine there is no image to look up and no host to ask about Codex's sandbox.
    engine = _show(check_engine()).ready
    docker_ok = engine and _show(check_base_image()).ready
    codex_host = engine and _show(check_codex_host()).ready
    claude = _show(check_claude_login()).ready
    _show(check_claude_plan())
    codex_login = _show(check_codex_login()).ready
    codex = codex_login and codex_host
    if claude or codex_login:
        _show(overflow_reminder(claude, codex_login))
    kinds = [name for name, on in (("Claude", claude), ("Codex", codex)) if on]
    if docker_ok and kinds:
        print(f"\nready to run {' and '.join(kinds)} arms")
        return 0
    print("\nnot ready: " + ("set up Docker first" if not docker_ok else "set up a login"))
    return 1
