"""LINKEDIN_SIDECAR_ENABLED=0 kill switch — API-only mode gates."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.linkedin_sidecar import LinkedInSidecarClient, LinkedInSidecarError


def test_flag_defaults_enabled():
    from app.core.config import get_settings

    assert get_settings().LINKEDIN_SIDECAR_ENABLED is True


def test_client_raises_when_disabled(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    client = LinkedInSidecarClient()
    with pytest.raises(LinkedInSidecarError) as exc:
        _ = client._client
    assert exc.value.status_code == 503
    assert "API-only" in exc.value.detail


def test_session_check_skips_when_disabled(monkeypatch):
    from app.core.config import get_settings
    from app.worker._async import run_async
    from app.worker.tasks.linkedin_session_check import _run_check

    monkeypatch.setattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    result = run_async(_run_check())
    assert result["skipped"] == "sidecar_disabled"
    assert result["sidecar_up"] is False


def test_messenger_skips_when_disabled(monkeypatch):
    from app.core.config import get_settings
    from app.worker._async import run_async
    from app.worker.tasks.linkedin_messenger import _poll_linkedin_messenger_async

    monkeypatch.setattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    result = run_async(_poll_linkedin_messenger_async())
    assert result["skipped"] == "sidecar_disabled"
    assert result["accounts_checked"] == 0


def test_engagement_warmup_factor_ignores_sidecar(monkeypatch):
    from app.core.config import get_settings
    from app.worker.tasks.linkedin_engagement import _warmup_factor

    monkeypatch.setattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    # Must not even attempt the health probe — plain 1.0, no cooldown state exists.
    assert _warmup_factor() == 1.0


def test_publishing_skips_sidecar_lane_when_disabled(monkeypatch):
    """With a live browser session + flag off, the sidecar lane never runs."""
    import app.services.publishing as pub

    monkeypatch.setattr(pub._settings, "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    monkeypatch.setattr(pub, "_has_linkedin_browser_session", lambda account: True)
    sidecar = AsyncMock()
    monkeypatch.setattr(pub, "_publish_linkedin_via_sidecar", sidecar)
    monkeypatch.setattr(pub, "_linkedin_author_urn", lambda account, client: "urn:x")
    api_client = MagicMock()
    api_client.create_post = AsyncMock(return_value=pub.PublishResult(success=True, platform_post_id="urn:x"))
    monkeypatch.setattr(pub, "LinkedInAPIClient", lambda **kw: api_client)

    account = MagicMock()
    post = MagicMock()
    post.platform_specific = {}
    post.content_text = "hello"
    post.link_preview_override = {}
    post.link_url = None
    result = __import__("asyncio").run(pub._publish_linkedin("tok", "hello", account, post, []))
    sidecar.assert_not_awaited()
    api_client.create_post.assert_awaited_once()
    assert result.success is True


def test_warmup_sidecar_gate_skips_when_disabled(monkeypatch):
    """_sidecar_client must not probe or wake the container in API-only mode."""
    from app.core.config import get_settings
    from app.worker._async import run_async
    from app.worker.tasks.engagement_ingest_li import _sidecar_client

    monkeypatch.setattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    c, why = run_async(_sidecar_client())
    assert c is None
    assert why == "sidecar_disabled"


def test_actor_skips_sidecar_lane_when_disabled(monkeypatch):
    """linkedin_actor must honor the kill switch instead of DNS-failing."""
    from types import SimpleNamespace

    from app.core.config import get_settings
    from app.services.engagement_actors import linkedin_actor
    from app.worker._async import run_async

    monkeypatch.setattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    action = SimpleNamespace(action="like", target_post_id="urn:li:activity:1", comment_draft=None)
    out = run_async(linkedin_actor.act(action, None))
    assert out == {"error": "sidecar_disabled", "skip": True}


def test_newsletter_media_rejected_on_bridge_lane(monkeypatch):
    """Attachments would be silently stripped via the bridge — fail loudly."""
    from app.core.config import get_settings
    from app.services.linkedin_newsletter_bridge import LinkedInNewsletterBridgeError
    from app.services.newsletter_publisher import publish_with_fallback
    from app.worker._async import run_async

    monkeypatch.setattr(get_settings(), "LINKEDIN_SIDECAR_ENABLED", False, raising=False)
    with pytest.raises(LinkedInNewsletterBridgeError, match="attachments"):
        run_async(
            publish_with_fallback(
                title="t",
                text_body="body",
                media=[{"type": "image", "base64": "e30="}],
            )
        )
