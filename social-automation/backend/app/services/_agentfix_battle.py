"""Battle-test module for the PR agent-fix loop.

Deliberately carries a mypy error so the lane gets a real failure to
patch. Runtime-safe: the annotation lies but nothing executes it.
"""

_BATTLE_FLAG: int = "oops"


def battle_score(votes: int) -> int:
    return votes + 42
