"""Unit tests for per-profile IG TOTP secret-key resolution.

The ig-session autoheal chain (autoheal.py `ig-session` probe →
meta-web-auth-ops/scripts/ig_session_heal.py) must pick the per-profile
secret-store key first — TOTP enrollments are per-IG-account in Accounts
Center (verified 2026-12-10/11), so e.g. t_baltzakis uses
INSTAGRAM_TOTP_SECRET_T_BALTZAKIS and never cloudless.gr's seed.

These tests key off KEY NAMES only — never secret values.
"""

import importlib.util
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
HEAL_SCRIPT = (
    REPO_ROOT
    / ".devin/skills/meta-web-auth-ops/scripts/ig_session_heal.py"
)
AUTOHEAL_SCRIPT = (
    REPO_ROOT
    / ".devin/skills/daily-report-triage/scripts/autoheal.py"
)
CURSOR_HEAL_MIRROR = (
    REPO_ROOT
    / ".cursor/skills/meta-web-auth-ops/scripts/ig_session_heal.py"
)
CURSOR_AUTOHEAL_MIRROR = (
    REPO_ROOT
    / ".cursor/skills/daily-report-triage/scripts/autoheal.py"
)


def _load_heal_module():
    spec = importlib.util.spec_from_file_location("ig_session_heal", HEAL_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_heal_script_exists():
    assert HEAL_SCRIPT.exists(), f"missing {HEAL_SCRIPT}"


def test_tbaltzakis_prefers_per_profile_key():
    mod = _load_heal_module()
    keys = mod.profile_totp_keys("t_baltzakis")
    assert keys[0] == "INSTAGRAM_TOTP_SECRET_T_BALTZAKIS"
    assert keys[1] == "INSTAGRAM_TOTP_SECRET"
    assert keys[-1] == "META_TOTP_SECRET"


def test_key_ordering_per_profile_first():
    mod = _load_heal_module()
    for user in ("cloudless.gr", "some.user-name"):
        keys = mod.profile_totp_keys(user)
        assert len(keys) == 3
        assert keys[0].startswith("INSTAGRAM_TOTP_SECRET_")
        assert keys.index("INSTAGRAM_TOTP_SECRET") < keys.index("META_TOTP_SECRET")


def test_username_normalization_matches_autoheal():
    """The probe in autoheal.py and the heal script must normalize the
    username to the same secret-key suffix — otherwise the probe wakes
    for a key the heal chain never reads."""
    mod = _load_heal_module()
    for user in ("t_baltzakis", "cloudless.gr"):
        suffix = re.sub(r"[^A-Z0-9]+", "_", user.upper()).strip("_")
        expected = f"INSTAGRAM_TOTP_SECRET_{suffix}"
        assert mod.profile_totp_keys(user)[0] == expected
    # explicit contract for the two live profiles
    assert mod.profile_totp_keys("t_baltzakis")[0] == "INSTAGRAM_TOTP_SECRET_T_BALTZAKIS"
    assert mod.profile_totp_keys("cloudless.gr")[0] == "INSTAGRAM_TOTP_SECRET_CLOUDLESS_GR"


def test_blank_username_falls_back_to_global_keys():
    mod = _load_heal_module()
    keys = mod.profile_totp_keys("")
    assert keys == ["INSTAGRAM_TOTP_SECRET", "META_TOTP_SECRET"]


def test_mirrors_are_identical():
    """Repo convention: .devin/skills and .cursor/skills carry the same
    script content — a fix in only one mirror silently splits behavior."""
    assert HEAL_SCRIPT.read_text() == CURSOR_HEAL_MIRROR.read_text()
    assert AUTOHEAL_SCRIPT.read_text() == CURSOR_AUTOHEAL_MIRROR.read_text()


def test_no_secret_values_in_scripts():
    """TOTP seeds are base32 — 16/32-char uppercase A-Z2-7 strings. The
    scripts must reference keys by NAME, never embed a seed literal."""
    for path in (HEAL_SCRIPT, AUTOHEAL_SCRIPT):
        text = path.read_text()
        # flag any assignment-like literal that looks like a raw base32 seed
        assert not re.search(r"(?i)(seed|secret)\s*=\s*[\"'][A-Z2-7]{16,32}[\"']", text), (
            f"possible plaintext TOTP seed in {path}"
        )
