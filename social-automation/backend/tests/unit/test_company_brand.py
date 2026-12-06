"""Battle tests for the unified company-brand signature infra.

Owner directive: every customer-facing email — campaigns, funnel,
proposals, nurture, transactional — renders through a branded shell
and ends with the canonical ``— cloudless.gr team`` sign-off.
"""

from app.services.company_brand import SIGNATURE_TEXT, ensure_signature
from app.services.email_brand import render_branded_html
from app.services.funnel_email import render_funnel_html


def test_ensure_signature_appends_when_missing():
    out = ensure_signature("Hi there,\n\nwe audited your site.")
    assert out.endswith(SIGNATURE_TEXT)
    assert "audited your site." in out


def test_ensure_signature_replaces_named_signoff():
    for stale in (
        "— Themistoklis, Cloudless",
        "— Themis, Founder, Cloudless",
        "— Themis @ Cloudless",
        "— The SocialAuto Team",
        "— Themistoklis Baltzakis, cloudless.gr",
    ):
        out = ensure_signature(f"Body text here.\n\n{stale}")
        assert out.endswith(SIGNATURE_TEXT), stale
        assert stale not in out


def test_ensure_signature_idempotent():
    once = ensure_signature("Hello.")
    assert ensure_signature(once) == once


def test_ensure_signature_empty_body():
    assert ensure_signature("") == SIGNATURE_TEXT
    assert ensure_signature(None) == SIGNATURE_TEXT


def test_ensure_signature_leaves_midcopy_dash_lines():
    body = "List:\n\n1. point — with a dash\n\nclosing line"
    out = ensure_signature(body)
    assert "point — with a dash" in out
    assert out.endswith(SIGNATURE_TEXT)


def test_campaign_shell_carries_brand_and_signature():
    html_out = render_branded_html("Hi {{first_name}},\n\nan update worth reading.")
    assert SIGNATURE_TEXT in html_out
    assert "cloudless" in html_out
    assert "#0a0f1a" in html_out  # navy brand background


def test_campaign_shell_normalizes_stale_signoff():
    html_out = render_branded_html("Body.\n\n— Themistoklis, Cloudless")
    assert SIGNATURE_TEXT in html_out
    assert "Themistoklis, Cloudless" not in html_out


def test_funnel_shell_carries_signature():
    html_out = render_funnel_html(
        "Hi Dimitrios,\n\nyour audit is attached.\n\nCTA: Book a call | https://cloudless.gr/en/consultation",
        subject="Your audit",
    )
    assert SIGNATURE_TEXT in html_out


def test_funnel_shell_normalizes_stale_signoff():
    html_out = render_funnel_html(
        "Body.\n\n— Themistoklis, Cloudless", subject="x"
    )
    assert SIGNATURE_TEXT in html_out
    assert "Themistoklis, Cloudless" not in html_out


def test_transactional_templates_use_team_signature():
    import inspect

    import app.services.email_templates as et

    src = inspect.getsource(et)
    assert "The SocialAuto Team" not in src
    assert SIGNATURE_TEXT in src


def test_no_stale_signoffs_left_in_email_services():
    import inspect

    import app.services.nurture_sequence as ns
    import app.services.proposal_followup as pf

    for mod in (ns, pf):
        src = inspect.getsource(mod)
        assert "Themistoklis, Cloudless" not in src
        assert "Themis, Founder" not in src
    assert pf.FROM_NAME == "cloudless.gr team"
