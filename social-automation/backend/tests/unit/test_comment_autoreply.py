"""Unit tests for the comment-autoreply guardrail layer.

The pure classification/prompt/key functions are the safety contract of the
full-auto lane — they decide what never gets a public answer. Platform I/O
and DMR drafting are integration-tested against the live stack.
"""

import os
from unittest import mock

import pytest

from app.services import comment_autoreply as car

# ── env contract ─────────────────────────────────────────────────────────


class TestEnvContract:
    def test_disabled_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert car.autoreply_enabled() is False

    def test_enabled_true(self):
        with mock.patch.dict(os.environ, {"COMMENT_AUTOREPLY_ENABLED": "true"}):
            assert car.autoreply_enabled() is True

    def test_platforms_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert car.autoreply_platforms() == {"linkedin", "facebook", "instagram"}

    def test_platforms_override(self):
        with mock.patch.dict(os.environ, {"COMMENT_AUTOREPLY_PLATFORMS": "linkedin, instagram"}):
            assert car.autoreply_platforms() == {"linkedin", "instagram"}

    def test_caps_have_sane_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert car.max_per_run() > 0
            assert car.max_per_hour() > 0
            assert car.max_post_age_days() > 0

    def test_instagram_identity_defaults_to_business_only(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert car.ig_account_allowed("cloudless.gr") is True
            assert car.ig_account_allowed("@cloudless.gr") is True
            assert car.ig_account_allowed("t_baltzakis") is False
            assert car.ig_account_allowed("other") is False

    def test_instagram_personal_account_stays_blocked_even_if_env_names_it(self):
        with mock.patch.dict(os.environ, {"COMMENT_AUTOREPLY_IG_USERNAMES": "cloudless.gr,t_baltzakis"}):
            assert car.ig_account_allowed("t_baltzakis") is False


# ── classification: the never-reply contract ─────────────────────────────


class TestClassifyInbound:
    @pytest.mark.parametrize(
        "text",
        [
            "I want a refund for your service",
            "You will hear from my lawyer",
            "This is a scam, total fraud",
            "Give me my money back or I file a chargeback",
            "νομική προσφυγή σε βάρος σας",
        ],
    )
    def test_escalate_bucket(self, text):
        assert car.classify_inbound(text) == "escalate"

    @pytest.mark.parametrize(
        "text",
        [
            "fuck you and your company",
            "you are an idiot",
            "stupid morons",
        ],
    )
    def test_abuse_bucket(self, text):
        assert car.classify_inbound(text) == "abuse"

    @pytest.mark.parametrize(
        "text",
        [
            "check my profile for hot content",
            "DM me for crypto gains",
            "follow me follow back f4f",
            "make money with passive income bit.ly/xyz",
            "whatsapp me for promotion",
        ],
    )
    def test_spam_bucket(self, text):
        assert car.classify_inbound(text) == "spam"

    @pytest.mark.parametrize(
        "text",
        [
            "how much does this cost?",
            "what is your pricing for SMBs",
            "πόσο κοστίζει η τιμή;",
        ],
    )
    def test_pricing_bucket(self, text):
        # pricing is a lead — gets the funnel CTA answer, never silence,
        # never invented numbers
        assert car.classify_inbound(text) == "pricing"

    @pytest.mark.parametrize(
        "text",
        [
            "How did you get p95 down to 10ms?",
            "Can this integrate with our CRM?",
            "what does the audit cover exactly",
        ],
    )
    def test_question_bucket(self, text):
        assert car.classify_inbound(text) == "question"

    @pytest.mark.parametrize(
        "text",
        [
            "Great post, thanks for sharing",
            "awesome work, very impressive",
            "ευχαριστούμε, μπράβο",
        ],
    )
    def test_praise_bucket(self, text):
        assert car.classify_inbound(text) == "praise"

    def test_other_bucket(self):
        assert car.classify_inbound("interesting perspective on the topic") == "other"

    def test_empty_is_other(self):
        assert car.classify_inbound("") == "other"
        assert car.classify_inbound("   ") == "other"

    def test_escalate_outranks_question(self):
        # "can I get a refund?" is a question syntactically but money-first
        assert car.classify_inbound("can I get a refund please?") == "escalate"

    def test_abuse_outranks_everything(self):
        assert car.classify_inbound("idiot, refund my money") == "abuse"


class TestReplyPolicy:
    def test_reply_buckets_replied(self):
        for bucket in ("question", "praise", "other", "pricing"):
            assert car.should_reply(bucket) is True

    def test_silent_buckets_never_replied(self):
        for bucket in ("spam", "abuse"):
            assert car.should_reply(bucket) is False
            assert bucket in car.SILENT_BUCKETS

    def test_escalate_never_replied_publicly(self):
        assert car.should_reply("escalate") is False
        assert "escalate" in car.ALERT_BUCKETS


# ── prompt construction ──────────────────────────────────────────────────


class TestBuildReplyPrompt:
    def test_prompt_carries_comment_and_post(self):
        p = car.build_reply_prompt("nice post!", "our post body", "Maria", "linkedin", "praise")
        assert "nice post!" in p
        assert "our post body" in p
        assert "Maria" in p

    def test_pricing_prompt_forbids_numbers_and_gives_cta(self):
        p = car.build_reply_prompt("how much?", "post", "Nikos", "linkedin", "pricing")
        assert "never invent numbers" in p.lower() or "never invent" in p
        assert "cloudless.gr/contact" in p

    def test_non_pricing_prompt_has_no_pricing_clause(self):
        p = car.build_reply_prompt("great!", "post", "Maria", "instagram", "praise")
        assert "PRICING QUESTION" not in p

    def test_platform_length_cap_present(self):
        p = car.build_reply_prompt("hi", "post", "X", "instagram", "other")
        assert "220" in p  # instagram cap is in the rules text

    def test_company_voice_no_ai_admission(self):
        p = car.build_reply_prompt("hi", "post", "X", "facebook", "other")
        assert "never admit being an AI" in p
        assert 'Never say "I"' in p


# ── dedupe key contract ──────────────────────────────────────────────────


class TestEventKeys:
    def test_key_format(self):
        assert car.event_key("linkedin", "123") == "comment:linkedin:123"

    def test_keys_platform_scoped(self):
        # the same numeric id on two platforms must not collide
        assert car.event_key("instagram", "42") != car.event_key("facebook", "42")

    def test_event_type_stable(self):
        # analytics_events dedupe depends on this string never changing
        assert car.EVENT_TYPE == "comment_autoreply"
