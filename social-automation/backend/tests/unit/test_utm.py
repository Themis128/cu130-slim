"""Unit tests for UTM tagging of owned-domain links."""

from app.services.utm import (
    _CTA_LINES_AUDIT,
    _CTA_LINES_PRICING,
    ensure_funnel_cta,
    fix_owned_domain_links,
    tag_owned_links,
    tracked_url,
)

KW = {"source": "linkedin", "medium": "organic_social", "campaign": "cmp", "content": "post-1"}


def test_tracked_url_tags_owned_host():
    out = tracked_url("https://cloudless.gr/contact", **KW)
    assert "utm_source=linkedin" in out
    assert "utm_medium=organic_social" in out
    assert "utm_campaign=cmp" in out
    assert "utm_content=post-1" in out


def test_tracked_url_subdomain_and_path_preserved():
    out = tracked_url("https://social.cloudless.gr/pricing?utm_source=x&ref=y", **KW)
    assert "ref=y" in out
    assert "utm_source=x" in out  # author-set params never clobbered


def test_tracked_url_passes_external_through():
    for url in (
        "https://example.com/x",
        "https://linkedin.com/company/cloudless-gr",
        "https://cloudless.gr.evil.com/phish",
        "not-a-url",
        "",
    ):
        assert tracked_url(url, **KW) == url


def test_tracked_url_is_idempotent():
    once = tracked_url("https://cloudless.gr/contact", **KW)
    twice = tracked_url(once, **{**KW, "source": "facebook"})
    assert "utm_source=linkedin" in twice  # first tag wins


def test_tag_owned_links_rewrites_only_owned_urls():
    text = "Book a free audit: https://cloudless.gr/contact — or see https://example.com for details."
    out = tag_owned_links(text, platform="instagram", campaign="c", content="p9")
    assert "utm_source=instagram" in out
    assert "example.com?" not in out  # external link untouched


def test_tag_owned_links_strips_trailing_punctuation():
    out = tag_owned_links("Visit https://cloudless.gr/pricing.", platform="x", campaign="c", content="p")
    assert out.endswith(".")
    assert "%3Futm" not in out.split(".")[-1]
    assert "pricing?utm_" in out


def test_tag_owned_links_no_owned_host_is_noop():
    text = "No links here, just https://example.com/x"
    assert tag_owned_links(text, platform="x", campaign="c", content="p") == text


def test_urlsplit_value_error_returns_url_unchanged():
    """Invalid bracketed URLs raise in urlsplit — passed through untouched."""
    bad = "http://[unclosed"
    assert tracked_url(bad, source="x", medium="y", campaign="z", content="c") == bad


def test_fix_owned_domain_links_rewrites_wrong_tld():
    assert fix_owned_domain_links("See https://www.cloudless.com/scale-your-business/") == "See https://www.cloudless.gr/scale-your-business/"
    assert fix_owned_domain_links("cloudless.com is wrong, cloudless.gr is right") == "https://cloudless.gr is wrong, https://cloudless.gr is right"
    # lookbehind: embedded domain-ish strings stay untouched
    assert fix_owned_domain_links("notcloudless.com stays") == "notcloudless.com stays"
    assert fix_owned_domain_links("") == ""
    assert fix_owned_domain_links("no domain here") == "no domain here"


def test_fix_owned_domain_links_rejects_lookalike_hosts():
    """cloudless.com must be a real host mention — not a subdomain of an
    attacker domain, userinfo, or glued suffix (CodeQL host-boundary)."""
    assert fix_owned_domain_links("https://cloudless.com.evil.com/x") == "https://cloudless.com.evil.com/x"
    assert fix_owned_domain_links("https://cloudless.com@evil.com/") == "https://cloudless.com@evil.com/"
    assert fix_owned_domain_links("cloudless.com-foo stays") == "cloudless.com-foo stays"
    # legitimate mentions still rewrite, incl. sentence-final period
    assert fix_owned_domain_links("Visit cloudless.com.") == "Visit https://cloudless.gr."
    assert fix_owned_domain_links("go to cloudless.com/pricing") == "go to https://cloudless.gr/pricing"


def test_fix_owned_domain_links_upgrades_schemeless_owned_domains():
    assert fix_owned_domain_links("Plans: cloudless.gr/pricing") == "Plans: https://cloudless.gr/pricing"
    assert fix_owned_domain_links("see social.cloudless.gr/pricing now") == "see https://social.cloudless.gr/pricing now"
    # already-schemed URLs and email addresses are untouched
    assert fix_owned_domain_links("https://cloudless.gr/x stays") == "https://cloudless.gr/x stays"
    assert fix_owned_domain_links("mail tbaltzakis@cloudless.gr") == "mail tbaltzakis@cloudless.gr"
    # sentence punctuation stays outside the URL
    assert fix_owned_domain_links("Visit cloudless.gr.") == "Visit https://cloudless.gr."


def test_schemeless_owned_link_gets_tagged_and_skips_duplicate_cta():
    text = fix_owned_domain_links("Grow faster — details at cloudless.gr/en/consultation")
    tagged = tag_owned_links(text, platform="linkedin", campaign="organic-social", content="post-1")
    assert "https://cloudless.gr/en/consultation?utm_source=linkedin" in tagged
    # the upgraded link counts as an owned URL — no second CTA appended
    assert ensure_funnel_cta(tagged, platform="linkedin", campaign="organic-social", content="post-1") == tagged


def test_ensure_funnel_cta_appends_tagged_link_when_missing():
    out = ensure_funnel_cta("Grow your business in 14 days.", platform="linkedin", campaign="organic-social", content="post-9")
    assert "cloudless.gr/en/consultation" in out
    assert "utm_source=linkedin" in out
    assert "utm_content=post-9" in out
    assert any(line in out for line in _CTA_LINES_AUDIT)


def test_ensure_funnel_cta_platform_pricing_surface():
    out = ensure_funnel_cta("Ship fast.", platform="twitter", campaign="c", content="p")
    assert "social.cloudless.gr/pricing" in out
    assert any(line in out for line in _CTA_LINES_PRICING)


def test_ensure_funnel_cta_rotates_line_deterministically():
    lines = {ensure_funnel_cta("Post body.", platform="linkedin", campaign="c", content=f"post-{i}").split("\n")[-1].split(":")[0] for i in range(12)}
    assert len(lines) > 1  # posts no longer share one identical CTA tail
    again = ensure_funnel_cta("Post body.", platform="linkedin", campaign="c", content="post-3")
    assert again == ensure_funnel_cta("Post body.", platform="linkedin", campaign="c", content="post-3")


def test_ensure_funnel_cta_noop_when_owned_url_present():
    text = "Audit here: https://cloudless.gr/contact"
    assert ensure_funnel_cta(text, platform="linkedin", campaign="c", content="p") == text
    # brand mention without a URL still gets the CTA
    out = ensure_funnel_cta("I tried Cloudless.gr — it works.", platform="facebook", campaign="c", content="p")
    assert "utm_source=facebook" in out


def test_ensure_funnel_cta_external_only_link_still_gets_cta():
    out = ensure_funnel_cta("See https://example.com/x", platform="instagram", campaign="c", content="p")
    assert "cloudless.gr/en/consultation?utm_source=instagram" in out
