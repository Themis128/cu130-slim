"""Battle-test module for the PR agent-fix loop (round 2).

Round 1's `_BATTLE_FLAG` was toothless — repo config disables the
`assignment` error code, so `int = "oops"` never failed mypy and the
PR merged green without the lane firing. This round carries an enabled
error class: `return-value` inside a typed function the test never
calls — mypy fails, pytest stays green, clean `mypy` classification.
"""

_BATTLE_FLAG: int = "oops"


def battle_score(votes: int) -> int:
    return votes + 42


def battle_mode(enabled: bool) -> int:
    if enabled:
        return "not-an-int"
    return 0
