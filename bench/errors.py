"""Exception types. A SetupError aborts a trial without scoring it (DESIGN §5.1, §5.0.1)."""


class BenchError(Exception):
    """A user-facing error: bad input, missing prerequisite, refused configuration."""


class FormatError(BenchError):
    """An arm or task file doesn't match its format."""


class UnsafePathError(BenchError):
    """A path from task or arm data points outside where it is allowed to."""


class SetupError(BenchError):
    """The trial couldn't start safely (preflight failed, sandbox broken). Not scored."""


class CollectRefused(BenchError):
    """Collection failed on what the agent left behind: the trial is unscored, but the agent
    caused it (DESIGN §6). Every other collection failure is the harness's."""
