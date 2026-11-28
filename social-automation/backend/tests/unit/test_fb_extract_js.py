"""EXTRACT_JS / GROUP_GATE_JS evaluated against anonymized real-shaped
HTML fixtures with a real DOM engine (Playwright Chromium).

Skipped when no Playwright browser binary is installed (CI has none) —
the Python ingest paths around the JS are covered in
test_engagement_tasks.py. To run locally:

    python -m playwright install chromium
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.worker.tasks import engagement_ingest_fb as ING_FB

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def browser_page():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True)
    except Exception:
        pw.stop()
        pytest.skip("no Playwright browser binary installed")
    page = browser.new_page()
    yield page
    browser.close()
    pw.stop()


def test_extract_js_group_feed(browser_page):
    """Real-shaped feed: 3 posts found, permalinks preferred, chat dock ignored."""
    browser_page.set_content((FIXTURES / "facebook_group_feed.html").read_text(encoding="utf-8"))
    out = json.loads(browser_page.evaluate(ING_FB.EXTRACT_JS) or "[]")
    assert len(out) == 3
    hrefs = [p["href"] for p in out]
    assert any("/groups/testgroup/posts/4811588362403085/" in h for h in hrefs)
    assert any("/groups/testgroup/permalink/1234567890/" in h for h in hrefs)
    # The unhydrated "is with" post only has its ?__cft__ tracking link.
    assert any("__cft__" in h for h in hrefs)
    authors = {p["author"] for p in out}
    assert {"Ana Writer", "Bob Maker"} <= authors
    # Messenger chat-dock bubbles (div[role=article] outside the feed) are
    # structurally unreachable — assert none of their text leaked in.
    for p in out:
        assert "reaching out" not in p["txt"]
        assert "Typically replies" not in p["txt"]


def test_extract_js_pending_group_returns_empty(browser_page):
    browser_page.set_content((FIXTURES / "facebook_group_pending.html").read_text(encoding="utf-8"))
    out = json.loads(browser_page.evaluate(ING_FB.EXTRACT_JS) or "[]")
    assert out == []


def test_group_gate_js_pending_fixture(browser_page):
    browser_page.set_content((FIXTURES / "facebook_group_pending.html").read_text(encoding="utf-8"))
    assert browser_page.evaluate(ING_FB.GROUP_GATE_JS) == "join required"


@pytest.mark.parametrize(
    "html,expected",
    [
        ("<div role='feed'></div>", ""),
        ("<div role='main'><div>Your membership request is pending</div></div>", "membership pending"),
        ("<div role='main'><div>Request sent</div></div>", "membership pending"),
        ("<div role='main'><div role='button'>Join group</div><div>Private group</div></div>", "join required"),
        ("<div role='main'><div role='button'>Request to join</div></div>", "join required"),
        ("<div role='main'><div>Only members can see who is in the group</div></div>", "members only"),
        ("<div role='main'><div>Public group</div></div>", ""),
    ],
)
def test_group_gate_js_variants(browser_page, html, expected):
    browser_page.set_content(f"<!DOCTYPE html><html><body>{html}</body></html>")
    assert browser_page.evaluate(ING_FB.GROUP_GATE_JS) == expected
