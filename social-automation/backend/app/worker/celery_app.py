import os
import sys
from datetime import timedelta
from pathlib import Path

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings
from app.worker.schedules import RotatingPhaseSchedule

# The `celery` console script does not put the cwd on sys.path and the
# editable install only exposes the `app` package — lazy `import scripts.*`
# in worker tasks (workforce_audit, trend_ingest) raised ModuleNotFoundError.
# Bootstrap /app (this file's grandparent dir) so `scripts/` resolves in
# every worker + beat process and their prefork children.
_APP_ROOT = str(Path(__file__).resolve().parents[2])
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

celery_app = Celery(
    "social_automation",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=[
        "app.worker.tasks.publishing",
        "app.worker.tasks.workflows",
        "app.worker.tasks.analytics",
        "app.worker.tasks.digest",
        "app.worker.tasks.talk_digest",
        "app.worker.tasks.talk_anomaly_alerter",
        "app.worker.tasks.media",
        "app.worker.tasks.avatar_video",
        "app.worker.tasks.media_enhance",
        "app.worker.tasks.nextcloud",
        "app.worker.tasks.nextcloud_sync",
        "app.worker.tasks.nextcloud_docs",
        "app.worker.tasks.company_brain",
        "app.worker.tasks.central_brain",
        "app.worker.tasks.slack_ops_journal",
        "app.worker.tasks.crm_hygiene",
        "app.worker.tasks.crm_lifecycle",
        "app.worker.tasks.crm_engagement",
        "app.worker.tasks.mautic_winback",
        "app.worker.tasks.engagement",
        "app.worker.tasks.engagement_ingest",
        "app.worker.tasks.engagement_ingest_li",
        "app.worker.tasks.engagement_ingest_tt",
        "app.worker.tasks.engagement_ingest_ig",
        "app.worker.tasks.engagement_ingest_fb",
        "app.worker.tasks.engagement_ingest_bsky",
        "app.worker.tasks.engagement_tiers",
        "app.worker.tasks.engagement_archive",
        "app.worker.tasks.engagement_report",
        "app.worker.tasks.email_drip",
        "app.worker.tasks.lead_research",
        "app.worker.tasks.token_refresh",
        "app.worker.tasks.recurring",
        "app.worker.tasks.instagram_session_check",
        "app.worker.tasks.facebook_token_check",
        "app.worker.tasks.account_status_reconcile",
        "app.worker.tasks.leads_crm_reconcile",
        "app.worker.tasks.publish_verify",
        "app.worker.tasks.report_videos",
        "app.worker.tasks.linkedin_session_check",
        "app.worker.tasks.linkedin_token_check",
        "app.worker.tasks.personal_messenger",
        "app.worker.tasks.matrix_messenger",
        "app.worker.tasks.linkedin_messenger",
        "app.worker.tasks.threads_messenger",
        "app.worker.tasks.twitter_messenger",
        "app.worker.tasks.tiktok_messenger",
        "app.worker.tasks.tiktok_inbox_reconcile",
        "app.worker.tasks.instagram_messenger",
        "app.worker.tasks.instagram_token_refresh",
        "app.worker.tasks.instagram_lane_guard",
        "app.worker.tasks.linkedin_session_refresh",
        "app.worker.tasks.whatsapp_verify",
        "app.worker.tasks.whatsapp_templates",
        "app.worker.tasks.telegram_digest",
        "app.worker.tasks.synigoros_status",
        "app.worker.tasks.synigoros_case",
        "app.worker.tasks.mastersheet_watch",
        "app.worker.tasks.datalake_executor",
        "app.worker.tasks.datalake_rewards",
        "app.worker.tasks.telegram_agent",
        "app.worker.tasks.dmr_health",
        "app.worker.tasks.fleet_brain",
        "app.worker.tasks.auto_gates",
        "app.worker.tasks.consent_healers",
        "app.worker.tasks.linkedin_engagement_score",
        "app.worker.tasks.linkedin_lead_boost",
        "app.worker.tasks.linkedin_portability_sync",
        "app.worker.tasks.linkedin_demographics",
        "app.worker.tasks.token_expiry",
        "app.worker.tasks.tiktok_reauth",
        "app.worker.tasks.threads_reauth",
        "app.worker.tasks.instagram_reauth",
        "app.worker.tasks.meta_infra_retry",
        "app.worker.tasks.log_intel",
        "app.worker.tasks.dodo_live_check",
        "app.worker.tasks.datalake_export",
        "app.worker.tasks.datalake_insights",
        "app.worker.tasks.devapps_sync",
        "app.worker.tasks.trend_ingest",
        "app.worker.tasks.swetrix_sync",
        "app.worker.tasks.clarity_sync",
        "app.worker.tasks.devapp_channel_actions",
        "app.worker.tasks.linkedin_invites",
        "app.worker.tasks.linkedin_invite_outreach",
        "app.worker.tasks.linkedin_ads_report",
        "app.worker.tasks.linkedin_ads_control",
        "app.worker.tasks.linkedin_intel",
        "app.worker.tasks.linkedin_conversion_audit",
        "app.worker.tasks.linkedin_dmp_sync",
        "app.worker.tasks.linkedin_engagement",
        "app.worker.tasks.linkedin_conversion_ensure",
        "app.worker.tasks.linkedin_community",
        "app.worker.tasks.comment_autoreply",
        "app.worker.tasks.social_community",
        "app.worker.tasks.linkedin_offline_conversions",
        "app.worker.tasks.linkedin_ads_guard",
        "app.worker.tasks.notebook_reports",
        "app.worker.tasks.paddle_digest",
        "app.worker.tasks.session_healer",
        "app.worker.tasks.lead_emails",
        "app.worker.tasks.email_campaigns",
        "app.worker.tasks.skool_watch",
        "app.worker.tasks.monetization",
        "app.worker.tasks.promo_scan",
        "app.worker.tasks.failure_learning",
        "app.worker.tasks.edit_diff",
        "app.worker.tasks.kakkava_sync",
        "app.worker.tasks.agency",
        "app.worker.tasks.notebooks",
        "app.worker.tasks.human_gate",
        "app.worker.tasks.nurture",
        "app.worker.tasks.funnel_sync",
        "app.worker.tasks.funnel_score",
        "app.worker.tasks.funnel_audit",
        "app.worker.tasks.funnel_brain",
        "app.worker.tasks.funnel_brain_proof",
        "app.worker.tasks.meta_brain",
        "app.worker.tasks.meta_ops_orchestrator",
        "app.worker.tasks.sidecar_landscape",
        "app.worker.tasks.gate_sweep",
        "app.worker.tasks.publish_retry",
        "app.worker.tasks.publish_resurrect",
        "app.worker.tasks.media_heal",
        "app.worker.tasks.media_integrity",
        "app.worker.tasks.newsletter_subs",
        "app.worker.tasks.newsletter_issues",
        "app.worker.tasks.ops_agent",
        "app.worker.tasks.engineering_brain",
        "app.worker.tasks.telegram_incidents",
        "app.worker.tasks.notify_archive",
        "app.worker.tasks.workforce_audit",
        "app.worker.tasks.bluesky_credential",
        "app.worker.tasks.meeting_notes",
        "app.worker.tasks.funnel_reports",
        "app.worker.tasks.inbox_snapshot",
        "app.worker.tasks.talk_bridge",
        "app.worker.tasks.talk_call_ingest",
    ],
)

# Ensure @shared_task and Task.delay() from the API process use Redis, not default AMQP.
celery_app.set_default()
celery_app.set_current()

celery_app.conf.update(
    broker_connection_retry_on_startup=True,
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone=settings.APP_TIMEZONE,
    enable_utc=True,
    task_track_started=True,
    # ── Reliability ──────────────────────────────────────────────────────
    # Ack after completion (not receipt) so a worker crash mid-task
    # triggers redelivery instead of silent loss.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Auto-clean Redis result backend — prevents unbounded growth.
    result_expires=3600,
    # Redis visibility timeout must exceed the longest task time limit.
    # 7200s: Wan2.2 renders get a 50-min hard limit plus queue/ComfyUI
    # overhead — 3600s left too little margin for duplicate redelivery.
    broker_transport_options={"visibility_timeout": 7200},
    # ── Global limits (overridden per-task via task_annotations) ──────────
    task_time_limit=3600,
    task_soft_time_limit=3000,
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=100,
    # ── Per-task time limits ─────────────────────────────────────────────
    # Publishing tasks are I/O-bound API calls — fail fast instead of
    # hanging for the global 1-hour limit.  Media tasks are CPU-heavy
    # (Pillow, AI) and get a longer window.  Analytics/digest/workflow
    # tasks get intermediate limits based on their expected duration.
    task_annotations={
        # ── publishing queue: fail fast ──────────────────────────────────
        # One run processes all pending rows; a browser-fallback row under
        # poller contention needs ~5-7 min (lock wait + 409 retries +
        # force-preempt + compose), so the soft limit must exceed that or
        # the batch dies mid-row and strands the rest in "processing".
        "app.worker.tasks.publishing.process_publish_queue": {
            # LinkedIn org image publishes legitimately take ~15-25min
            # (quality gate → LanguageTool wake → image init/PUT/poll →
            # post create → D1 sync). 900s was killing them mid-publish
            # and stranding the row in 'processing' — observed 2026-10-28.
            "soft_time_limit": 2700,
            "time_limit": 3000,
        },
        # Meta lane mirrors the main sweep — FB sidecar video posts can
        # legitimately take ~5-10min (browser upload + processing poll).
        "app.worker.tasks.publishing.process_meta_publish_queue": {
            "soft_time_limit": 2700,
            "time_limit": 3000,
        },
        "app.worker.tasks.publishing.check_scheduled_posts": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        "app.worker.tasks.publishing.publish_post_now": {
            "soft_time_limit": 300,
            "time_limit": 600,
        },
        # Newsletter issue publish drives the LinkedIn sidecar editor —
        # same multi-minute envelope as the org-image publish path.
        "app.worker.tasks.newsletter_issues.dispatch_newsletter_issues": {
            "soft_time_limit": 2700,
            "time_limit": 3000,
        },
        "app.worker.tasks.newsletter_issues.verify_newsletter_issues": {
            "soft_time_limit": 300,
            "time_limit": 420,
        },
        "app.worker.tasks.token_refresh.refresh_expiring_tokens": {
            "soft_time_limit": 300,
            "time_limit": 600,
        },
        "app.worker.tasks.recurring.process_recurring_posts": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        # ── media queue: CPU-heavy, allow up to 40 min ───────────────────
        # auto-tag runs up to two sequential DMR vision calls; a cold vision
        # model pays the multi-minute GGUF load per call, so 120s guaranteed
        # SoftTimeLimitExceeded on cold starts. Advisory tagging can afford it.
        "app.worker.tasks.media.auto_tag_asset_task": {
            "soft_time_limit": 600,
            "time_limit": 720,
        },
        # WebDAV PUT to the omv Nextcloud — I/O bound, same budget as auto-tag.
        "app.worker.tasks.nextcloud.export_media_to_nextcloud": {
            "soft_time_limit": 120,
            "time_limit": 300,
        },
        # ComfyUI T2V: LTXV ~15min worst case; Wan2.2-5B 720p ~35min+
        # (slow temporal VAE decode on the 8GB card).
        "app.worker.tasks.media.generate_video_asset_task": {
            "soft_time_limit": 2700,
            "time_limit": 3000,
        },
        # Branded slideshow video: PIL slides + per-slide Kokoro CPU TTS +
        # ffmpeg zoompan/xfade. The narrated TikTok path renders ≥60s of
        # 1080x1920 — under mediafast concurrency=2 two jobs contend for CPU
        # and BOTH exceeded the old 600s soft limit on 2026-12-06. 1200s
        # still fails fast on a true hang while fitting the real envelope.
        "app.worker.tasks.media.generate_branded_video_asset_task": {
            "soft_time_limit": 1200,
            "time_limit": 1500,
        },
        "app.worker.tasks.media_enhance.batch_enhance_task": {
            "soft_time_limit": 1800,
            "time_limit": 2400,
        },
        # Avatar story: FLUX img2img per scene + ffmpeg mux — cheaper than
        # a Wan2.2 T2V render but still media-queue work (GPU lock + mux).
        "app.worker.tasks.avatar_video.generate_avatar_story": {
            "soft_time_limit": 1800,
            "time_limit": 2400,
        },
        # ── default queue: intermediate ─────────────────────────────────
        "app.worker.tasks.analytics.sync_all_analytics": {
            "soft_time_limit": 900,
            "time_limit": 1200,
        },
        "app.worker.tasks.analytics.sync_team_analytics_task": {
            "soft_time_limit": 600,
            "time_limit": 900,
        },
        # Talk bridge fleet sweeps are multi-minute I/O work. Keep them on the
        # messenger lane (their domain) with a hard ceiling so they can never
        # occupy the short-task default queue beside comment-autoreply.
        "app.worker.tasks.talk_bridge.talk_bridge_sync": {
            "soft_time_limit": 600,
            "time_limit": 720,
        },
        "app.worker.tasks.media_integrity.run_media_integrity_sweep": {
            "soft_time_limit": 900,
            "time_limit": 1200,
        },
        "app.worker.tasks.workflows.execute_workflow": {
            "soft_time_limit": 360,
            "time_limit": 420,
        },
        "app.worker.tasks.workflows.deploy_workflow": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        "app.worker.tasks.digest.send_daily_slack_digest": {
            "soft_time_limit": 300,
            "time_limit": 600,
        },
        "app.worker.tasks.digest.send_weekly_slack_digest": {
            "soft_time_limit": 600,
            "time_limit": 900,
        },
        # Agency pipeline — outbound site fetches, bounded per run.
        "app.worker.tasks.agency.run_agency_triage_sweep": {
            "soft_time_limit": 300,
            "time_limit": 420,
        },
        "app.worker.tasks.agency.run_agency_audit_sweep": {
            "soft_time_limit": 300,
            "time_limit": 420,
        },
        "app.worker.tasks.agency.run_agency_proposal_sweep": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        "app.worker.tasks.agency.run_agency_pm_sweep": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        "app.worker.tasks.agency.run_agency_engineer_sweep": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        "app.worker.tasks.agency.run_agency_proposal_followup_sweep": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        "app.worker.tasks.agency.run_agency_won_sweep": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        "app.worker.tasks.agency.run_agency_post_consult_sweep": {
            "soft_time_limit": 120,
            "time_limit": 180,
        },
        # Meeting notes: ffmpeg + Whisper + DMR on a recording — the
        # longest single artifact in the sweep; still bounded.
        "app.worker.tasks.meeting_notes.run_meeting_notes_sweep": {
            "soft_time_limit": 900,
            "time_limit": 1200,
        },
        # Talk chat sweep fetches every room in parallel waves of 6 —
        # with the omv endpoint unreachable each wave burns the full
        # httpx timeout, so the limit must cover rooms/6 x timeout with
        # headroom; 120s was under-budget and fired SoftTimeLimitExceeded.
        "app.worker.tasks.talk_call_ingest.talk_call_ingest": {
            "soft_time_limit": 240,
            "time_limit": 300,
        },
        "app.worker.tasks.telegram_digest.send_telegram_group_digests": {
            "soft_time_limit": 300,
            "time_limit": 600,
        },
        # Weekly Ad Library watch — up to ~7 watches × 10 pages × 5s pacing.
        "app.worker.tasks.linkedin_intel.run_linkedin_ad_library_watch": {
            "soft_time_limit": 1800,
            "time_limit": 2100,
        },
    },
    # Queue routing: time-sensitive publishing tasks are isolated from
    # CPU-heavy media/AI tasks so a long-running batch enhance never blocks
    # a "publish now" or scheduled-post dispatch.
    task_routes={
        # ── publishing queue: time-sensitive, user-facing ──────────────────
        "app.worker.tasks.publishing.process_publish_queue": {"queue": "publishing"},
        "app.worker.tasks.publishing.check_scheduled_posts": {"queue": "publishing"},
        "app.worker.tasks.publishing.publish_post_now": {"queue": "publishing"},
        # ── meta queue: Meta-platform publish sweep + Meta-only tasks ──────
        "app.worker.tasks.publishing.process_meta_publish_queue": {"queue": "meta"},
        "app.worker.tasks.publishing.reconcile_instagram_publish": {"queue": "meta"},
        "app.worker.tasks.token_refresh.refresh_expiring_tokens": {"queue": "publishing"},
        # ── media lanes: split by resource class (celery long/short-task ───
        # guidance). media-gpu serializes everything that contends for the
        # host GPU/RAM lock — queue order then matches the gpu lock order,
        # so a 40-min Wan2.2 render can no longer starve fast media tasks
        # (observed 2026-12-05: one stuck auto_tag wedged the conc=1 lane
        # and blocked branded-video generation behind it).
        # media-gpu: Wan2.2/FLUX renders + DMR lock holders ────────────────
        "app.worker.tasks.media.generate_video_asset_task": {"queue": "media-gpu"},
        # FLUX img2img + ffmpeg — GPU-adjacent, belongs on the gpu lane.
        "app.worker.tasks.avatar_video.generate_avatar_story": {"queue": "media-gpu"},
        # DMR keep-warm/health fire every 90s and can hold a worker slot ~10min
        # via gpu:dmr_lock — they serialize on the same host resource as the
        # renders, so the gpu lane is the semantically correct home.
        "app.worker.tasks.dmr_health.keep_warm_dmr_models": {"queue": "media-gpu"},
        "app.worker.tasks.dmr_health.check_dmr_health": {"queue": "media-gpu"},
        # media-fast: seconds-to-minutes CPU/IO tasks ──────────────────────
        "app.worker.tasks.media.auto_tag_asset_task": {"queue": "media-fast"},
        "app.worker.tasks.media.generate_branded_video_asset_task": {"queue": "media-fast"},
        "app.worker.tasks.media_enhance.batch_enhance_task": {"queue": "media-fast"},
        "app.worker.tasks.nextcloud.export_media_to_nextcloud": {"queue": "media-fast"},
        # ── reports queue: email-producing reports — isolated from the ─────
        # beat flood on `default`/`celery` so multi-minute papermill runs and
        # report sends are never starved (observed 2026-11-28: ~2.9k backlog
        # buried delivery-watch resends for hours).
        "app.worker.tasks.notebook_reports.run_notebook_report": {"queue": "reports"},
        "app.worker.tasks.digest.send_daily_slack_digest": {"queue": "reports"},
        "app.worker.tasks.digest.send_weekly_slack_digest": {"queue": "reports"},
        "app.worker.tasks.digest.send_daily_strategy_report": {"queue": "reports"},
        "app.worker.tasks.talk_digest.send_talk_datalake_digest": {"queue": "reports"},
        "app.worker.tasks.talk_anomaly_alerter.run_talk_anomaly_alerts": {"queue": "reports"},
        "app.worker.tasks.promo_scan.run_promo_scan": {"queue": "reports"},
        "app.worker.tasks.linkedin_ads_report.send_linkedin_ads_report": {"queue": "reports"},
        "app.worker.tasks.funnel_reports.run_exec_digest": {"queue": "reports"},
        "app.worker.tasks.funnel_reports.run_lead_pulse": {"queue": "reports"},
        "app.worker.tasks.funnel_reports.run_attribution_digest": {"queue": "reports"},
        "app.worker.tasks.funnel_reports.run_content_weekly": {"queue": "reports"},
        "app.worker.tasks.funnel_reports.run_funnel_monthly": {"queue": "reports"},
        "app.worker.tasks.report_videos.materialize_report_videos": {"queue": "reports"},
        # ── default queue: analytics, workflows, digests, everything else ──
        "app.worker.tasks.analytics.sync_all_analytics": {"queue": "default"},
        "app.worker.tasks.analytics.sync_team_analytics_task": {"queue": "default"},
        "app.worker.tasks.workflows.execute_workflow": {"queue": "default"},
        "app.worker.tasks.workflows.deploy_workflow": {"queue": "default"},
        "app.worker.tasks.telegram_digest.send_telegram_group_digests": {"queue": "default"},
        "app.worker.tasks.synigoros_status.poll_synigoros": {"queue": "default"},
        "app.worker.tasks.synigoros_case.run_synigoros_followups": {"queue": "default"},
        "app.worker.tasks.synigoros_case.watch_synigoros_replies": {"queue": "default"},
        "app.worker.tasks.mastersheet_watch.watch_mastersheet": {"queue": "default"},
        "app.worker.tasks.datalake_executor.execute_actions": {"queue": "default"},
        "app.worker.tasks.datalake_rewards.datalake_reward_sweep": {"queue": "default"},
        "app.worker.tasks.telegram_agent.run_channel_agent_daily": {"queue": "default"},
        "app.worker.tasks.recurring.process_recurring_posts": {"queue": "publishing"},
        "app.worker.tasks.publishing.cleanup_publish_queue": {"queue": "default"},
        "app.worker.tasks.publishing.requeue_capacity_stuck_x_targets": {"queue": "default"},
        "app.worker.tasks.instagram_session_check.check_instagram_sessions": {"queue": "default"},
        "app.worker.tasks.facebook_token_check.check_facebook_tokens": {"queue": "meta"},
        "app.worker.tasks.meta_infra_retry.run_meta_infra_retry": {"queue": "meta"},
        "app.worker.tasks.account_status_reconcile.reconcile_account_status": {"queue": "default"},
        "app.worker.tasks.publish_verify.verify_publish_paths": {"queue": "default"},
        "app.worker.tasks.linkedin_session_check.check_linkedin_sessions": {"queue": "default"},
        "app.worker.tasks.linkedin_token_check.check_linkedin_tokens": {"queue": "default"},
        "app.worker.tasks.session_healer.heal_sessions": {"queue": "default"},
        "app.worker.tasks.dodo_live_check.check_dodo_live": {"queue": "default"},
        "app.worker.tasks.skool_watch.watch_skool_vec": {"queue": "default"},
        "app.worker.tasks.datalake_export.export_datalake": {"queue": "default"},
        "app.worker.tasks.datalake_insights.datalake_insights_sweep": {"queue": "default"},
        "app.worker.tasks.trend_ingest.ingest_trends": {"queue": "default"},
        "app.worker.tasks.devapp_channel_actions.run_channel_actions": {"queue": "default"},
        "app.worker.tasks.company_brain.write_company_brain_journal": {"queue": "default"},
        "app.worker.tasks.slack_ops_journal.slack_ops_journal_task": {"queue": "default"},
        "app.worker.tasks.ops_agent.ops_agent_sweep": {"queue": "default"},
        "app.worker.tasks.engineering_brain.engineering_brain_sweep": {"queue": "default"},
        "app.worker.tasks.notify_archive.notify_archive_ingest": {"queue": "default"},
        "app.worker.tasks.workforce_audit.run_workforce_audit": {"queue": "default"},
        "app.worker.tasks.bluesky_credential.run_bluesky_credential_sweep": {"queue": "default"},
        "app.worker.tasks.central_brain.run_central_brain": {"queue": "default"},
        "app.worker.tasks.crm_hygiene.run_crm_hygiene": {"queue": "default"},
        "app.worker.tasks.linkedin_invites.send_linkedin_invites": {"queue": "default"},
        "app.worker.tasks.lead_emails.send_playbook_email": {"queue": "default"},
        "app.worker.tasks.email_campaigns.send_campaign": {"queue": "default"},
        "app.worker.tasks.auto_gates.survey_autosend": {"queue": "default"},
        "app.worker.tasks.auto_gates.post_autoapprove": {"queue": "default"},
        "app.worker.tasks.linkedin_ads_control.linkedin_ads_control": {"queue": "default"},
        "app.worker.tasks.linkedin_intel.run_linkedin_ad_library_watch": {"queue": "default"},
        "app.worker.tasks.linkedin_engagement_score.score_linkedin_posts": {"queue": "default"},
        "app.worker.tasks.linkedin_portability_sync.sync_linkedin_portability": {"queue": "default"},
        "app.worker.tasks.linkedin_demographics.sync_linkedin_demographics": {"queue": "default"},
        "app.worker.tasks.linkedin_conversion_audit.audit_linkedin_conversions": {"queue": "default"},
        "app.worker.tasks.linkedin_dmp_sync.sync_linkedin_dmp_audiences": {"queue": "default"},
        "app.worker.tasks.linkedin_engagement.engage_linkedin_watchlist": {"queue": "default"},
        "app.worker.tasks.linkedin_conversion_ensure.ensure_linkedin_conversion_rules": {"queue": "default"},
        "app.worker.tasks.linkedin_community.moderate_linkedin_community": {"queue": "default"},
        "app.worker.tasks.comment_autoreply.comment_autoreply_sweep": {"queue": "default"},
        "app.worker.tasks.social_community.moderate_social_community": {"queue": "default"},
        "app.worker.tasks.linkedin_offline_conversions.sync_linkedin_offline_conversions": {"queue": "default"},
        "app.worker.tasks.linkedin_ads_guard.guard_linkedin_ads": {"queue": "default"},
        "app.worker.tasks.tiktok_inbox_reconcile.reconcile_tiktok_inbox": {"queue": "default"},
        "app.worker.tasks.failure_learning.run_failure_learning_sweep": {"queue": "default"},
        "app.worker.tasks.edit_diff.run_edit_diff_sweep": {"queue": "default"},
        "app.worker.tasks.kakkava_sync.sync_kakkava_corpus": {"queue": "default"},
        # ── agency pipeline: lead triage → site audit → proposal → PM ──
        "app.worker.tasks.agency.run_agency_triage_sweep": {"queue": "default"},
        "app.worker.tasks.agency.run_agency_audit_sweep": {"queue": "default"},
        "app.worker.tasks.agency.run_agency_proposal_sweep": {"queue": "default"},
        "app.worker.tasks.agency.run_agency_pm_sweep": {"queue": "default"},
        "app.worker.tasks.agency.run_agency_engineer_sweep": {"queue": "default"},
        "app.worker.tasks.agency.run_agency_proposal_followup_sweep": {"queue": "default"},
        "app.worker.tasks.agency.run_agency_won_sweep": {"queue": "default"},
        "app.worker.tasks.agency.run_agency_post_consult_sweep": {"queue": "default"},
        "app.worker.tasks.meeting_notes.run_meeting_notes_sweep": {"queue": "default"},
        "app.worker.tasks.talk_call_ingest.talk_call_ingest": {"queue": "default"},
        "app.worker.tasks.notebooks.run_weekly_analytics": {"queue": "default"},
        "app.worker.tasks.human_gate.run_human_gate_watch": {"queue": "default"},
        "app.worker.tasks.nurture.run_nurture_sweep": {"queue": "default"},
        "app.worker.tasks.mautic_winback.run_mautic_winback_sweep": {"queue": "default"},
        "app.worker.tasks.funnel_sync.run_funnel_sync": {"queue": "default"},
        "app.worker.tasks.funnel_score.run_funnel_score": {"queue": "default"},
        "app.worker.tasks.funnel_audit.run_funnel_audit": {"queue": "default"},
        "app.worker.tasks.funnel_brain.run_funnel_brain": {"queue": "default"},
        "app.worker.tasks.meta_brain.run_meta_brain": {"queue": "default"},
        "app.worker.tasks.funnel_brain_proof.run_funnel_brain_proof_watch": {"queue": "default"},
        "app.worker.tasks.meta_ops_orchestrator.drain_meta_ops_inbox": {"queue": "meta"},
        "app.worker.tasks.sidecar_landscape.run_sidecar_landscape_audit": {"queue": "default"},
        "app.worker.tasks.auto_gates.engagement_autoapprove": {"queue": "default"},
        "app.worker.tasks.engagement.dispatch_engagements": {"queue": "default"},
        "app.worker.tasks.engagement_ingest.ingest_x_feed": {"queue": "default"},
        "app.worker.tasks.engagement_ingest_li.ingest_linkedin_feed": {"queue": "default"},
        "app.worker.tasks.engagement_ingest_li.scout_linkedin_prospects": {"queue": "default"},
        "app.worker.tasks.engagement_ingest_li.warm_linkedin_prospects": {"queue": "default"},
        "app.worker.tasks.engagement_ingest_tt.ingest_tiktok_tags": {"queue": "default"},
        "app.worker.tasks.engagement_ingest_ig.ingest_ig_feed": {"queue": "default"},
        "app.worker.tasks.engagement_ingest_fb.ingest_fb_groups": {"queue": "default"},
        "app.worker.tasks.engagement_ingest_bsky.ingest_bluesky_feed": {"queue": "default"},
        "app.worker.tasks.engagement_tiers.update_connection_tiers": {"queue": "default"},
        "app.worker.tasks.engagement_archive.compact_ledger": {"queue": "default"},
        "app.worker.tasks.gate_sweep.run_gate_sweep": {"queue": "default"},
        "app.worker.tasks.newsletter_subs.run_newsletter_subscriber_sync": {"queue": "default"},
        # Newsletter issue dispatch — drives the LinkedIn sidecar browser
        # (multi-minute publish), serialized by a Redis mutex inside the task.
        "app.worker.tasks.newsletter_issues.dispatch_newsletter_issues": {"queue": "publishing"},
        "app.worker.tasks.newsletter_issues.verify_newsletter_issues": {"queue": "publishing"},
        "app.worker.tasks.publish_retry.run_publish_retry_sweep": {"queue": "publishing"},
        "app.worker.tasks.publish_resurrect.run_publish_resurrect_sweep": {"queue": "publishing"},
        "app.worker.tasks.media_heal.run_media_heal_sweep": {"queue": "publishing"},
        "app.worker.tasks.media_integrity.run_media_integrity_sweep": {"queue": "default"},
        "app.worker.tasks.personal_messenger.poll_personal_messenger": {"queue": "messenger"},
        "app.worker.tasks.matrix_messenger.poll_matrix_messenger": {"queue": "messenger"},
        "app.worker.tasks.linkedin_messenger.poll_linkedin_messenger": {"queue": "messenger"},
        "app.worker.tasks.threads_messenger.poll_threads_messenger": {"queue": "messenger"},
        "app.worker.tasks.twitter_messenger.poll_twitter_messenger": {"queue": "messenger"},
        "app.worker.tasks.tiktok_messenger.poll_tiktok_messenger": {"queue": "messenger"},
        "app.worker.tasks.instagram_messenger.poll_instagram_messenger": {"queue": "messenger"},
        # DM bridging is messenger-domain fleet I/O. It previously fell through
        # to the catch-all queue consumed by social-worker-default, where a
        # ~7-minute sweep plus sync_all_analytics consumed both default slots
        # and starved comment-autoreply (observed 2026-12-12).
        "app.worker.tasks.talk_bridge.talk_bridge_sync": {"queue": "messenger"},
    },
    beat_schedule={
        # Weekly publish/agency/audit KPI digest → ops channel (notebook twin).
        "weekly-analytics-digest": {
            "task": "app.worker.tasks.notebooks.run_weekly_analytics",
            "schedule": crontab(day_of_week="mon", hour=8, minute=0),
        },
        # Datalake → Talk digest — funnel/engagement/channel analytics into
        # the Nextcloud Talk ops room (owner directive 2026-12-09: reports
        # delivered where the owner reads them).
        "talk-datalake-digest": {
            "task": "app.worker.tasks.talk_digest.send_talk_datalake_digest",
            "schedule": crontab(hour=7, minute=45),
        },
        "talk-anomaly-alerts": {
            "task": "app.worker.tasks.talk_anomaly_alerter.run_talk_anomaly_alerts",
            "schedule": crontab(minute="*/30"),
        },
        # Human-gate watcher: sidecar checkpoints (LinkedIn 2FA, Meta
        # restriction) → ops nudge, deduped 6h per gate in Redis.
        "human-gate-watch": {
            "task": "app.worker.tasks.human_gate.run_human_gate_watch",
            "schedule": crontab(minute="*/30"),
        },
        # Meta infra retry — idempotent provisioning chain (sysuser ->
        # token -> WABA -> ad account -> appeals); silent while the
        # personal-account restriction gates mutations (id/hub owns it).
        "meta-infra-retry": {
            "task": "app.worker.tasks.meta_infra_retry.run_meta_infra_retry",
            "schedule": crontab(hour=10, minute=0),
        },
        # Fleet-brain — LLM policy layer over the stack-ops control plane.
        # Whitelist-sanitized wake/sleep/keepawake only; advise mode by
        # default (FLEET_BRAIN_MODE), deterministic mesh stays authoritative.
        "fleet-brain-orchestrate": {
            "task": "app.worker.tasks.fleet_brain.run_fleet_brain_orchestrate",
            "schedule": crontab(minute="*/15"),
        },
        # Meta ops orchestrator — drains the meta_ops:inbox task queue every
        # 15 min: whitelisted ops handlers -> company-brain journal -> TG alert.
        "meta-ops-orchestrator": {
            "task": "app.worker.tasks.meta_ops_orchestrator.drain_meta_ops_inbox",
            "schedule": crontab(minute="*/15"),
        },
        # Platform-truth reconciliation — re-reads each connected account's
        # live status and flags drift (issue #986).
        "account-status-reconcile": {
            "task": "app.worker.tasks.account_status_reconcile.reconcile_account_status",
            "schedule": crontab(minute=40, hour="*/6"),
        },
        # Lead→CRM write-back reconciliation — heals espocrm_lead_id drift
        # (the 'In CRM' funnel metric) left by lost fire-and-forget webhooks.
        "leads-crm-reconcile": {
            "task": "app.worker.tasks.leads_crm_reconcile.reconcile_leads_crm",
            "schedule": crontab(minute=50, hour="*/6"),
        },
        # Engagement-gate auto-approve — AUTONOMY_LEVEL dial (2=safe, 3=full).
        "engagement-autoapprove": {
            "task": "app.worker.tasks.auto_gates.engagement_autoapprove",
            "schedule": crontab(minute="*/10"),
        },
        # Gate-sweep — fires pending human-gates via the CDP bridge when
        # the debug Chrome is live (consent/OAuth stops queuing for clicks).
        "gate-sweep": {
            "task": "app.worker.tasks.gate_sweep.run_gate_sweep",
            "schedule": crontab(minute=15),
        },
        # Funnel sync — EspoCRM→Mautic contacts + MinIO funnel-zone export.
        "funnel-score": {
            "task": "app.worker.tasks.funnel_score.run_funnel_score",
            "schedule": crontab(minute=15),
        },
        "funnel-sync": {
            "task": "app.worker.tasks.funnel_sync.run_funnel_sync",
            "schedule": crontab(minute=20),
        },
        # Meta-brain — supervisor sweep over the brains themselves:
        # projection freshness, lane stalls, watcher failures, publish
        # pipeline. Auto-actuation limited to idempotent requeues; everything
        # human-shaped escalates to Telegram #ops. 30min cadence.
        "meta-brain-sweep": {
            "task": "app.worker.tasks.meta_brain.run_meta_brain",
            "schedule": crontab(minute="7,37"),
        },
        # Funnel brain — daily decision sweep over the funnel_persons
        # projection; Phase 3 dispatches reversible kinds through the
        # existing gated executors. 06:45 Athens, after central-brain.
        "funnel-brain-daily": {
            "task": "app.worker.tasks.funnel_brain.run_funnel_brain",
            "schedule": crontab(
                hour=settings.FUNNEL_BRAIN_HOUR,
                minute=settings.FUNNEL_BRAIN_MINUTE,
            ),
        },
        # Read-only proof watcher — silence after the decision sweep is itself
        # an ops exception. It never re-queues the brain because dispatch may
        # send real nurture mail.
        "funnel-brain-proof-watch": {
            "task": "app.worker.tasks.funnel_brain_proof.run_funnel_brain_proof_watch",
            "schedule": crontab(
                hour=settings.FUNNEL_BRAIN_PROOF_HOUR,
                minute=settings.FUNNEL_BRAIN_PROOF_MINUTE,
            ),
        },
        # Weekly funnel stage audit (Tolstova & Silakova) — weakest-link
        # report to Slack; exit-1 on a broken stage escalates to alerts.
        "funnel-audit": {
            "task": "app.worker.tasks.funnel_audit.run_funnel_audit",
            "schedule": crontab(day_of_week="wed", hour=8, minute=0),
        },
        # Daily sidecar/browser-automation landscape audit — refreshes the
        # rolling Nextcloud Notes entry, alerts on deltas (archived/stale
        # tracked repos, new entrants above the stars threshold).
        "sidecar-landscape-audit": {
            "task": "app.worker.tasks.sidecar_landscape.run_sidecar_landscape_audit",
            "schedule": crontab(hour=9, minute=50),
        },
        # Public-lead nurture sequence — day 3/7/14 touches on
        # newsletter + free-audit leads (idempotent meta_data stamps).
        "nurture-sweep": {
            "task": "app.worker.tasks.nurture.run_nurture_sweep",
            "schedule": crontab(hour=11, minute=0),
        },
        # Mautic win-back — cold EspoCRM leads get the Day 0 / +5 / +14
        # re-engagement sequence (value drop → proof → breakup). Runs before
        # nurture-sweep; engagement pauses the sequence via lastActive.
        "mautic-winback": {
            "task": "app.worker.tasks.mautic_winback.run_mautic_winback_sweep",
            "schedule": crontab(hour=10, minute=45),
        },
        # Weekly LinkedIn newsletter subscribers → EspoCRM (sidecar voyager call).
        "newsletter-subs-sync": {
            "task": "app.worker.tasks.newsletter_subs.run_newsletter_subscriber_sync",
            "schedule": crontab(day_of_week="sun", hour=9, minute=15),
        },
        # Queued LinkedIn newsletter issues → sidecar/bridge publish. Claims
        # one due row per sweep; scheduled_for supports future editions.
        "newsletter-issue-dispatch": {
            "task": "app.worker.tasks.newsletter_issues.dispatch_newsletter_issues",
            "schedule": 300.0,
        },
        # Verify published article_urls live in the sidecar browser — the
        # platform replacement for newsletter_verify_published.sh.
        "newsletter-issue-verify": {
            "task": "app.worker.tasks.newsletter_issues.verify_newsletter_issues",
            "schedule": crontab(minute="*/15"),
        },
        # Daily LinkedIn conversions lane audit — rules exist/enabled and
        # env URNs match live ids; alerts #ops on drift.
        "linkedin-conversion-audit": {
            "task": "app.worker.tasks.linkedin_conversion_audit.audit_linkedin_conversions",
            "schedule": crontab(hour=7, minute=45),
        },
        # Daily Matched Audiences sync — EspoCRM lead emails (SHA256) →
        # espo-crm-leads DMP segment; self-gates until rw_dmp_segments lands.
        "linkedin-dmp-sync": {
            "task": "app.worker.tasks.linkedin_dmp_sync.sync_linkedin_dmp_audiences",
            "schedule": crontab(hour=8, minute=30),
        },
        # LinkedIn Community Management engagement watchlist — read posts on
        # LINKEDIN_ENGAGE_AUTHORS, react/comment with daily caps + dedup.
        # Writes self-gate unless LINKEDIN_FEED_WRITES=1.
        "linkedin-engage": {
            "task": "app.worker.tasks.linkedin_engagement.engage_linkedin_watchlist",
            "schedule": crontab(minute="*/45"),
        },
        # Daily: ensure every mapped conversion event has a CONVERSIONS_API
        # rule on the ads account; auto-create + persist rule URNs.
        "linkedin-conversion-ensure": {
            "task": "app.worker.tasks.linkedin_conversion_ensure.ensure_linkedin_conversion_rules",
            "schedule": crontab(hour=5, minute=10),
        },
        # Every 2h: Company Page comment moderation — spam delete
        # (LINKEDIN_COMMENT_HIDE gated), lead/question alerts, dedup ledger.
        "linkedin-community-moderation": {
            "task": "app.worker.tasks.linkedin_community.moderate_linkedin_community",
            # Every 2h on a daily-rotating even/odd-hour lattice — was fixed */2 at :07.
            "schedule": RotatingPhaseSchedule(
                2,
                7,
                salt="linkedin-community-moderation",
                app=celery_app,
            ),
        },
        # comment-autoreply: full-auto inbound comment replies on our own posts
        # (owner directive 2026-12-12). Master kill switch COMMENT_AUTOREPLY_ENABLED
        # (default false) — the task itself no-ops cleanly when disabled.
        "comment-autoreply-sweep": {
            "task": "app.worker.tasks.comment_autoreply.comment_autoreply_sweep",
            "schedule": int(os.getenv("COMMENT_AUTOREPLY_INTERVAL_MIN", "30")) * 60.0,
            # Periodic sweep work is re-discovered on the next cadence; never
            # let a backlog of stale queued copies accumulate behind a worker
            # disruption. Expiry applies only before execution starts.
            "options": {
                "queue": "default",
                "expires": max(300, int(os.getenv("COMMENT_AUTOREPLY_INTERVAL_MIN", "30")) * 60 - 300),
            },
        },
        # Every 2h (staggered lattice): IG + FB Page comment moderation —
        # spam hide (IG_COMMENT_HIDE / FB_COMMENT_HIDE gated), lead/question
        # ops alerts; legacy gated reply seeding is opt-in and deduped.
        "social-community-moderation": {
            "task": "app.worker.tasks.social_community.moderate_social_community",
            "schedule": RotatingPhaseSchedule(
                2,
                37,
                salt="social-community-moderation",
                app=celery_app,
            ),
        },
        # Daily: closed-loop conversions — EspoCRM Converted leads that
        # came from LinkedIn → lead_won Conversions API events w/ value.
        "linkedin-offline-conversions": {
            "task": "app.worker.tasks.linkedin_offline_conversions.sync_linkedin_offline_conversions",
            "schedule": crontab(hour=6, minute=40),
        },
        # Daily: ads spend guard — alert on ACTIVE campaigns not on the
        # LINKEDIN_ADS_ALLOWED_ACTIVE allowlist (r_ads read-only lane).
        "linkedin-ads-guard": {
            "task": "app.worker.tasks.linkedin_ads_guard.guard_linkedin_ads",
            "schedule": crontab(hour=8, minute=0),
        },
        # Weekly LinkedIn Ad Library watch → linkedin_ad_intel + #intel digest.
        # ~7 watches × up to 10 pages × 5s pacing — runs well inside 30 min.
        "linkedin-ad-library-watch": {
            "task": "app.worker.tasks.linkedin_intel.run_linkedin_ad_library_watch",
            "schedule": crontab(day_of_week="mon", hour=9, minute=0),
        },
        "process-publish-queue": {
            "task": "app.worker.tasks.publishing.process_publish_queue",
            "schedule": 30.0,
        },
        "process-meta-publish-queue": {
            "task": "app.worker.tasks.publishing.process_meta_publish_queue",
            "schedule": 30.0,
        },
        # Retry failed publish targets — transient causes (media URL
        # expiry, token contention) resolve on requeue. 15min cadence.
        "publish-verify": {
            "task": "app.worker.tasks.publish_verify.verify_publish_paths",
            "schedule": crontab(minute=45, hour="*/2"),
        },
        # Attach finished ComfyUI video renders to report-dispatched posts.
        "materialize-report-videos": {
            "task": "app.worker.tasks.report_videos.materialize_report_videos",
            "schedule": crontab(minute="*/20"),
        },
        "publish-retry-sweep": {
            "task": "app.worker.tasks.publish_retry.run_publish_retry_sweep",
            "schedule": crontab(minute="*/15"),
        },
        # Resurrection sweep (every 30min) — re-arms infra-class failures that
        # aged out of publish_retry's 72h/TERMINAL skips: auth-broken targets
        # (credential may have been repaired since) and video posts whose
        # render budget expired during a ComfyUI/stack outage.
        "publish-resurrect-sweep": {
            "task": "app.worker.tasks.publish_resurrect.run_publish_resurrect_sweep",
            "schedule": crontab(minute="7,37"),
        },
        # Media-heal sweep (every 6h) — posts whose targets skipped/failed on
        # media grounds get a fresh branded slide built from their own copy,
        # then requeue via publish_post_now. Capped at 2 heals/post, then a
        # one-time Slack alert. Complements publish_retry (which only touches
        # status='failed' targets and skips TERMINAL media errors by design).
        "media-heal-sweep": {
            "task": "app.worker.tasks.media_heal.run_media_heal_sweep",
            "schedule": crontab(minute=55, hour="*/6"),
        },
        # Media integrity sweep — verifies media_assets rows against local/
        # MinIO/R2 objects, repairs backend-label drift, quarantines missing
        # objects, and leaves an AuditLog artifact even when quiet.
        "media-integrity-sweep": {
            "task": "app.worker.tasks.media_integrity.run_media_integrity_sweep",
            "schedule": crontab(minute=35, hour="*/6"),
        },
        "sync-analytics": {
            "task": "app.worker.tasks.analytics.sync_all_analytics",
            "schedule": 1800.0,
            # Frequent analytics are incremental-by-window. A full-year scan
            # every 30 minutes kept a default slot busy for many minutes;
            # 30d captures the metrics that still move, while the deep pass
            # below repairs late-arriving older corrections once a day.
            "kwargs": {"days": int(os.getenv("ANALYTICS_SYNC_DAYS", "30"))},
            "options": {"expires": 1500},
        },
        "sync-analytics-deep": {
            "task": "app.worker.tasks.analytics.sync_all_analytics",
            "schedule": crontab(hour=3, minute=40),
            "kwargs": {"days": int(os.getenv("ANALYTICS_SYNC_DEEP_DAYS", "365"))},
            "options": {"expires": 3600},
        },
        # Export SocialAuto data to the cloudless.gr R2 datalake every 6h.
        # Snapshot-style overwrite of lake/socialauto-*/ JSON tables; the
        # site's materialize-datalake-snapshots ETL builds gold sections.
        "export-datalake": {
            "task": "app.worker.tasks.datalake_export.export_datalake",
            "schedule": crontab(minute=10, hour="*/6"),  # every 6h at :10
            # Drop runs that sat queued >55min (worker downtime) — the next
            # scheduled sweep supersedes them; prevents post-outage pile-up.
            "options": {"expires": 3300},
        },
        # Read the lake source tables back into decision signals every 6h,
        # right after the export — persists an AnalyticsEvent the next
        # export carries into the gold layer + pings the alert channel.
        "datalake-insights-sweep": {
            "task": "app.worker.tasks.datalake_insights.datalake_insights_sweep",
            "schedule": crontab(minute=20, hour="*/6"),  # every 6h at :20
            "options": {"expires": 3300},
        },
        # Developer-app ingest — live health/insights/demographics/quota per
        # connected account, 5min before the export so the same pass lands
        # the fresh devapp_snapshot events in the lake.
        "devapps-sync": {
            "task": "app.worker.tasks.devapps_sync.sync_devapps",
            "schedule": crontab(minute=5, hour="*/6"),  # every 6h at :05
        },
        # Swetrix CE site-traffic ingest — cookieless top-of-funnel truth for
        # owned domains, 2min before the datalake export so the rollup lands
        # in lake/site-traffic/ on the same pass.
        "swetrix-sync": {
            "task": "app.worker.tasks.swetrix_sync.sync_swetrix",
            "schedule": crontab(minute=8, hour="*/6"),  # every 6h at :08
        },
        # Microsoft Clarity UX-friction ingest — consent-gated sessions on
        # cloudless.gr (dead/rage/error clicks, scroll depth, script errors).
        # ONE call per day (PageURL x Device x Source): the export API caps
        # at 10 requests/project/day — the cloudless.gr ETL spends 9 pulling
        # all dimensions into lake/clarity-insights, this lane keeps the
        # cross-dimension copy in analytics_events for SocialAuto reporting.
        "clarity-sync": {
            "task": "app.worker.tasks.clarity_sync.sync_clarity",
            "schedule": crontab(minute=11, hour=0),  # daily at 00:11 UTC (post-quota-reset)
        },
        # Report → publish hop: latest devapp snapshots → channel actions →
        # schedule_report_actions per team (copy → quality → media →
        # compliance → scheduled/draft). Deduped per day, so only the
        # first run of the day materialises posts.
        "devapp-channel-actions": {
            "task": "app.worker.tasks.devapp_channel_actions.run_channel_actions",
            "schedule": crontab(minute=30, hour="*/6"),  # every 6h at :30
        },
        # Push real follower metrics → Nextcloud Tables and mirror the
        # post pipeline → Deck board (idempotent, deduped by post:<uuid>
        # markers + date/platform/metric row keys).
        "sync-nextcloud-surfaces": {
            "task": "app.worker.tasks.nextcloud_sync.sync_nextcloud_surfaces",
            "schedule": crontab(minute=25, hour="*/3"),  # every 3h at :25
        },
        # Extended Nextcloud lanes — CRM leads → Tables, repo deploys →
        # Talk/Announce, check-status + failed-publish Talk alerts,
        # scheduled posts → Calendar, Forms submissions → EspoCRM leads.
        "sync-nextcloud-extras": {
            "task": "app.worker.tasks.nextcloud_sync.sync_nextcloud_extras",
            "schedule": crontab(minute="*/30"),
        },
        # Mirror repo documentation/architecture (AGENTS.md, docs/, deploy/,
        # .devin/) into Nextcloud Files at SocialAuto/docs/repo/ — manifest is
        # read from GitHub master so it always reflects merged docs; per-file
        # blob SHAs in Redis mean only changed files are re-uploaded.
        # (Restored 2026-11-08 — wiring was dropped by the #1526 squash.)
        "sync-nextcloud-docs": {
            "task": "app.worker.tasks.nextcloud_docs.sync_nextcloud_docs_task",
            "schedule": crontab(minute=45, hour="*/6"),  # every 6h at :45
        },
        # Nightly company-brain journal — real publish/follower outcomes →
        # Chroma team_<id>_brain (semantic recall) + Nextcloud Notes entry.
        # Runs after the day's work settles so the morning strategy brief
        # can recall what actually happened (services.company_brain.recall).
        "company-brain-journal": {
            "task": "app.worker.tasks.company_brain.write_company_brain_journal",
            "schedule": crontab(
                hour=settings.COMPANY_BRAIN_HOUR,
                minute=settings.COMPANY_BRAIN_MINUTE,
            ),
        },
        # Trend ingest — persist Google/TikTok market signals before the
        # central brain reads them. The task upserts by
        # (source, query, geo, period_key), so manual/meta-brain requeues are
        # idempotent. 05:50 Athens leaves a 40min fetch+persist margin.
        "trend-ingest-daily": {
            "task": "app.worker.tasks.trend_ingest.ingest_trends",
            "schedule": crontab(hour=5, minute=50),
            # A stale morning run is worse than none: the next day supersedes
            # it and the meta-brain can requeue a fresh one inside 3h.
            "options": {"expires": 3 * 3600},
        },
        # Central brain — daily snapshot → decide → journal → dispatch.
        # 06:30 Athens, before the monetization report so its scheduled
        # posts are already on the calendar when briefs generate.
        "central-brain-daily": {
            "task": "app.worker.tasks.central_brain.run_central_brain",
            "schedule": crontab(
                hour=settings.CENTRAL_BRAIN_HOUR,
                minute=settings.CENTRAL_BRAIN_MINUTE,
            ),
        },
        # Morning Slack ops journal — scans the SocialAuto workspace alert
        # channels (alerts, engagement-gate, publishing, approvals, leads,
        # #socialauto) for the last 24h, classifies incidents/warnings, and
        # writes a Nextcloud Note "Slack Ops — YYYY-MM-DD" (category Ops)
        # plus a company-brain memory line per team.
        "slack-ops-journal": {
            "task": "app.worker.tasks.slack_ops_journal.slack_ops_journal_task",
            "schedule": crontab(
                hour=settings.SLACK_OPS_JOURNAL_HOUR,
                minute=settings.SLACK_OPS_JOURNAL_MINUTE,
            ),
        },
        # Ops-agent sweep — triages open ops_incidents (LLM RCA + whitelisted
        # task reruns + severity-routed Telegram escalation). Cheap when the
        # table is empty; the LLM pass only runs per open incident.
        "ops-agent-sweep": {
            "task": "app.worker.tasks.ops_agent.ops_agent_sweep",
            "schedule": crontab(minute="*/5"),
        },
        # Engineering brain — delegates automation-exhausted incidents as
        # agent-ready GitHub issues; reconciles issues whose incidents
        # resolved. Read-only against the stack; interval via settings.
        "engineering-brain-sweep": {
            "task": "app.worker.tasks.engineering_brain.engineering_brain_sweep",
            "schedule": timedelta(minutes=settings.ENG_BRAIN_INTERVAL_MINUTES),
        },
        # Telegram channel -> ops_incidents bridge — classifies new archived
        # #critical/#ops posts into incidents the ops-agent sweep triages.
        "telegram-incidents-ingest": {
            "task": "app.worker.tasks.telegram_incidents.telegram_incidents_ingest",
            "schedule": crontab(minute="*/5"),
        },
        # Slack + ntfy -> same archive/incident pipeline (5-min, offset :03).
        "notify-archive-ingest": {
            "task": "app.worker.tasks.notify_archive.notify_archive_ingest",
            "schedule": crontab(minute="3-59/5"),
        },
        # Agent-workforce audit — verifies every registered worker clocked
        # in (presence + evidence freshness + escalations) and pushes the
        # attention list to Slack. Was CLI-only; now self-running.
        "workforce-audit": {
            "task": "app.worker.tasks.workforce_audit.run_workforce_audit",
            "schedule": crontab(minute="*/30"),
        },
        # Daily Bluesky app-password rotation check — rotates via
        # createAppPassword when recent targets show 401 auth failures and
        # BSKY_MAIN_PASSWORD is configured; alerts once otherwise.
        "bluesky-credential-sweep": {
            "task": "app.worker.tasks.bluesky_credential.run_bluesky_credential_sweep",
            "schedule": crontab(minute=20),  # hourly — one createSession probe/run, well under quota
        },
        # Weekly EspoCRM hygiene (Monday 07:30) — dedupe leads, quarantine
        # CI/test probes, surface stale New leads past the follow-up SLA.
        # Runs before the week's campaigns so audiences stay clean.
        "crm-hygiene": {
            "task": "app.worker.tasks.crm_hygiene.run_crm_hygiene",
            "schedule": crontab(hour=7, minute=30, day_of_week="mon"),
        },
        # Daily autonomous email drip — clones the drip-template campaigns
        # (meta_data.drip_template) and mails only recipients never mailed
        # for that drip/cycle: first-approach to new EspoCRM leads, renewal
        # to contacts/opportunities entering their annual window.
        "email-drip-sweep": {
            "task": "app.worker.tasks.email_drip.run_email_drip_sweep",
            "schedule": crontab(
                hour=settings.EMAIL_DRIP_HOUR,
                minute=settings.EMAIL_DRIP_MINUTE,
            ),
        },
        # Daily lead diligence — attaches a research note (website summary +
        # Wikipedia + CRM context) to each un-researched EspoCRM lead so the
        # Sales dept's next touch is informed. The note is the dedupe marker.
        "lead-research-sweep": {
            "task": "app.worker.tasks.lead_research.run_lead_research_sweep",
            "schedule": crontab(
                hour=settings.LEAD_RESEARCH_HOUR,
                minute=settings.LEAD_RESEARCH_MINUTE,
            ),
        },
        # CRM lifecycle — score every unscored live lead (covers playbook/
        # Messenger/manual ingress the cloudless.gr contact-path scorer
        # misses) and auto-convert hot real-email leads via Espo's own
        # /Lead/action/convert. Runs just after the research sweep so a new
        # lead gets diligence → score → convert in the same morning.
        "crm-lifecycle-sweep": {
            "task": "app.worker.tasks.crm_lifecycle.run_crm_lifecycle_sweep",
            "schedule": crontab(hour=8, minute=50),  # 08:50 after lead research
        },
        # CRM engagement — poll the dovecot mailbox every 30 min; a reply
        # from a CRM email attaches a "Reply received" note and bumps the
        # lead to In Process. Closes the loop that drip-send notes open.
        # Engagement pipeline — the tasks existed but were never scheduled:
        # per-platform feed ingestion feeds engagement_candidates, the
        # dispatcher executes queued/pending actions through the actors,
        # tiers recompute RYR weights, archive compacts the ledger.
        "engagement-dispatch": {
            "task": "app.worker.tasks.engagement.dispatch_engagements",
            "schedule": crontab(minute="*/10"),
        },
        "engagement-ingest-li-feed": {
            "task": "app.worker.tasks.engagement_ingest_li.ingest_linkedin_feed",
            "schedule": crontab(minute=20),
        },
        # ICP scout every 6h — seeds the prospect registry from LinkedIn
        # people-search (3 keywords per pass, own cursor) since the feed
        # never surfaces buyer titles on its own.
        "engagement-scout-li-prospects": {
            "task": "app.worker.tasks.engagement_ingest_li.scout_linkedin_prospects",
            # Owner directive 2026-12-10: engagement strategies run at
            # different hours every day — 4 runs/day on a daily-rotating
            # 6h lattice instead of fixed 00/06/12/18:50.
            "schedule": RotatingPhaseSchedule(
                6,
                50,
                salt="engagement-scout-li-prospects",
                app=celery_app,
            ),
        },
        # Warm-up every 4h — seeds like-candidates from top prospects'
        # activity pages so signals.engaged accrues toward the warm invite.
        "engagement-warm-li-prospects": {
            "task": "app.worker.tasks.engagement_ingest_li.warm_linkedin_prospects",
            "schedule": RotatingPhaseSchedule(
                4,
                55,
                salt="engagement-warm-li-prospects",
                app=celery_app,
            ),
        },
        "engagement-ingest-ig-feed": {
            "task": "app.worker.tasks.engagement_ingest_ig.ingest_ig_feed",
            "schedule": crontab(minute=35),
        },
        "engagement-ingest-tt-tags": {
            "task": "app.worker.tasks.engagement_ingest_tt.ingest_tiktok_tags",
            "schedule": crontab(minute="15,45"),
        },
        "engagement-ingest-fb-groups": {
            "task": "app.worker.tasks.engagement_ingest_fb.ingest_fb_groups",
            "schedule": crontab(minute="0,30"),
        },
        "engagement-ingest-bsky-feed": {
            "task": "app.worker.tasks.engagement_ingest_bsky.ingest_bluesky_feed",
            "schedule": crontab(minute=10),
        },
        "engagement-tiers": {
            "task": "app.worker.tasks.engagement_tiers.update_connection_tiers",
            # Daily at a rotating daytime hour (8-22 Athens) — was fixed 07:30.
            "schedule": RotatingPhaseSchedule(
                24,
                30,
                salt="engagement-tiers",
                window_start=8,
                window_end=22,
                app=celery_app,
            ),
        },
        "engagement-archive": {
            "task": "app.worker.tasks.engagement_archive.compact_ledger",
            "schedule": crontab(hour=4, minute=10),
        },
        # Daily engagement-strategy summary → owner email (cloudless.gr
        # pipeline). 23:50 Athens — after the rotating 8-22 window incl. the
        # evening phone/PWA passes; same-day Redis claim dedupes reruns.
        "daily-engagement-summary": {
            "task": "app.worker.tasks.engagement_report.run_engagement_daily_summary",
            "schedule": crontab(hour=23, minute=50),
        },
        "crm-engagement-sweep": {
            "task": "app.worker.tasks.crm_engagement.run_crm_engagement_sweep",
            "schedule": crontab(minute="*/30"),
        },
        # ── Autonomous agency (agent-led fixed-scope pipeline) ─────────
        # Front Desk: classify new leads into the service catalog and
        # queue a site audit when an auditable domain is found.
        "agency-triage-sweep": {
            "task": "app.worker.tasks.agency.run_agency_triage_sweep",
            "schedule": crontab(minute="*/15"),
        },
        # Architect: run the deterministic site audit for pending rows —
        # demand-driven, only works while audits wait.
        "agency-audit-sweep": {
            "task": "app.worker.tasks.agency.run_agency_audit_sweep",
            "schedule": crontab(minute="*/10"),
        },
        # Sales drafter: completed audits become priced proposals in the
        # Slack review lane — approval is always a human click.
        "agency-proposal-sweep": {
            "task": "app.worker.tasks.agency.run_agency_proposal_sweep",
            "schedule": crontab(minute="*/30"),
        },
        # Supervisor: 14-day milestone loop for won engagements, after the
        # 09:00 digest so the PM report rides the morning batch.
        "agency-pm-sweep": {
            "task": "app.worker.tasks.agency.run_agency_pm_sweep",
            "schedule": crontab(hour=9, minute=20),
        },
        # Engineers (Joshi 2025 agentic-DevOps): draft PR manifests for
        # sent proposals — plans only, humans/Devin implement.
        "agency-engineer-sweep": {
            "task": "app.worker.tasks.agency.run_agency_engineer_sweep",
            "schedule": crontab(hour=9, minute=40),
        },
        # Sales follow-up: sent proposals get the day-3/7/14 chase ladder;
        # replies (crm-engagement matcher) pause it automatically.
        "agency-proposal-followup-sweep": {
            "task": "app.worker.tasks.agency.run_agency_proposal_followup_sweep",
            "schedule": crontab(hour=10, minute=15),
        },
        # Closer: EspoCRM Opportunity → Closed Won starts the 14-day
        # project (kickoff mail + PM loop picks it up). Hourly so a
        # Stripe/manual close never sits unacknowledged overnight.
        "agency-won-sweep": {
            "task": "app.worker.tasks.agency.run_agency_won_sweep",
            "schedule": crontab(minute=35),
        },
        # Front Desk follow-on: consultation day passed → thank-you +
        # next-steps mail. Every 3h catches next-day sends promptly.
        "agency-post-consult-sweep": {
            "task": "app.worker.tasks.agency.run_agency_post_consult_sweep",
            "schedule": crontab(minute=40, hour="*/3"),
        },
        # Consultation → Talk room → recording → transcript → EspoCRM
        # minutes. Every 30 min: upcoming appointments get a guest-joinable
        # Talk room + CRM note; past ones get their shared recording
        # transcribed (Workers AI Whisper) and summarised (DMR) into a
        # Meeting notes: note. Marker notes are the dedupe keys.
        "talk-meeting-notes": {
            "task": "app.worker.tasks.meeting_notes.run_meeting_notes_sweep",
            "schedule": crontab(minute="7,37"),
        },
        # Token expiry — refresh-ahead sweep; warns inside per-provider
        # lead times and escalates reauth_required (non-refreshable lanes)
        # to Slack instead of silently dying on next publish. Hourly.
        "token-expiry-sweep": {
            "task": "app.worker.tasks.token_expiry.run_token_expiry_sweep",
            "schedule": crontab(minute=50),
        },
        # TikTok OAuth re-auth — drives tiktok-browser-sidecar through the
        # PKCE authorize flow when an account is expired/near expiry.
        # Self-throttles inside the script (1/hr, 3 fails → daily).
        "tiktok-reauth": {
            "task": "app.worker.tasks.tiktok_reauth.run_tiktok_reauth",
            "schedule": crontab(minute=55),
            "options": {"queue": "default"},
        },
        # Threads OAuth re-auth — drives the shared browser bridge
        # (browser-novnc:9223) through the threads.net authorize flow when
        # an account is expired/revoked/near expiry. Self-throttles
        # (1/hr, 3 fails → daily).
        "threads-reauth": {
            "task": "app.worker.tasks.threads_reauth.run_threads_reauth",
            "schedule": crontab(minute=51),
            "options": {"queue": "default"},
        },
        # Instagram OAuth re-auth — drives facebook-browser-sidecar through
        # the Facebook-Login authorize flow when an account is
        # expired/revoked/near expiry. Self-throttles (1/hr, 3 fails → daily).
        "instagram-reauth": {
            "task": "app.worker.tasks.instagram_reauth.run_instagram_reauth",
            "schedule": crontab(minute=52),
            "options": {"queue": "default"},
        },
        "check-scheduled-posts": {
            "task": "app.worker.tasks.publishing.check_scheduled_posts",
            "schedule": 60.0,
        },
        # Failure-trajectory learning — classify failed post_targets into
        # the signature taxonomy; signatures recurring >=3x in 7d escalate
        # as remediation proposals (Slack + audit_logs, human stays the
        # approval gate). Daily after the publish/analytics dust settles.
        "failure-learning-sweep": {
            "task": "app.worker.tasks.failure_learning.run_failure_learning_sweep",
            "schedule": crontab(hour=10, minute=5),
        },
        # Weekly edit-diff voice learning (Sunday 07:00) — diffs generated
        # vs kept copy on edited posts and proposes voice_signature
        # improvements to the human (never auto-applies).
        "edit-diff-sweep": {
            "task": "app.worker.tasks.edit_diff.run_edit_diff_sweep",
            "schedule": crontab(hour=7, minute=0, day_of_week="sun"),
        },
        # Daily SocialAuto report → Slack #socialauto is triggered by the
        # n8n workflow `socialauto-daily-slack-digest` (cron 0 9 * * * →
        # POST /api/v1/ops/daily-digest), NOT by beat — a beat entry here
        # double-posts the digest every morning (observed 2026-09-18/21/22).
        # Weekly SocialAuto rollup → Slack #socialauto + owner email
        # (Monday 09:00 Europe/Athens)
        "weekly-slack-rollup": {
            "task": "app.worker.tasks.digest.send_weekly_slack_digest",
            "schedule": crontab(hour=settings.SLACK_DIGEST_HOUR, minute=0, day_of_week=1),
            "kwargs": {"days": 7, "post_to_slack": True, "post_to_email": True},
        },
        # Monthly rollup → Slack + owner email (1st of month). The 30-day
        # window adds MoM follower deltas, a linear next-month forecast,
        # and the impressions→engagement→clicks funnel per platform.
        "monthly-slack-rollup": {
            "task": "app.worker.tasks.digest.send_weekly_slack_digest",
            "schedule": crontab(hour=settings.SLACK_DIGEST_HOUR, minute=0, day_of_month=1),
            "kwargs": {"days": 30, "post_to_slack": True, "post_to_email": True},
        },
        # Daily free-promotion scan → email. Sweeps the digest mailbox for
        # ad-credit/coupon/promo-offer mail (how every platform delivers
        # credits), pulls live LinkedIn credit state, flags near/unlocked
        # creator-program gates, and lists console-only promo surfaces to
        # check by hand. Read-only — reports before the monetization report
        # so the morning batch leads with what's exploitable for free.
        "daily-promo-scan": {
            "task": "app.worker.tasks.promo_scan.run_promo_scan",
            "schedule": crontab(
                hour=settings.PROMO_SCAN_HOUR,
                minute=settings.PROMO_SCAN_MINUTE,
            ),
            "kwargs": {"send": True},
        },
        # Daily monetization report → email + auto-scheduled posts. Runs
        # before the strategy brief: evaluates every account against its
        # creator-program gate, writes per-platform strategy via the
        # inference chain, and schedules the resulting actions as real
        # posts through the normal publish queue. Notebook-generated so
        # the layout/charts are editable from the Jupyter UI; falls back
        # to the code-path report (build → execute → email) on failure.
        "daily-monetization-report": {
            "task": "app.worker.tasks.notebook_reports.run_notebook_report",
            "schedule": crontab(
                hour=settings.MONETIZATION_REPORT_HOUR,
                minute=settings.MONETIZATION_REPORT_MINUTE,
            ),
            "kwargs": {
                "notebook": "monetization_daily",
                "parameters": {"insight_days": 30, "execute": True},
                "send": True,
                "fallback_to_code": True,
            },
        },
        # Morning strategy brief → email. Notebook-generated (papermill in
        # the worker env) so the report layout/charts are editable from the
        # Jupyter UI; falls back to the code-path report on notebook failure.
        "daily-strategy-report": {
            "task": "app.worker.tasks.notebook_reports.run_notebook_report",
            "schedule": crontab(
                hour=settings.STRATEGY_REPORT_HOUR,
                minute=settings.STRATEGY_REPORT_MINUTE,
            ),
            "kwargs": {
                "notebook": "daily_strategy_brief",
                "parameters": {"insight_days": 30},
                "send": True,
                "fallback_to_code": True,
            },
        },
        # Ops health check 15min after the strategy brief — queue state,
        # failed targets, follower-series anomalies, sync freshness, content
        # scoreboard. No code-path equivalent, so a notebook failure must not
        # substitute a strategy brief.
        "daily-ops-health": {
            "task": "app.worker.tasks.notebook_reports.run_notebook_report",
            "schedule": crontab(
                hour=settings.STRATEGY_REPORT_HOUR,
                minute=(settings.STRATEGY_REPORT_MINUTE + 15) % 60,
            ),
            "kwargs": {
                "notebook": "ops_health",
                "send": True,
                "fallback_to_code": False,
            },
        },
        # Morning executive digest → email + Slack. One email that answers
        # "what matters today": publishing truth (per-platform targets with a
        # real platform_post_id, not status counts), real failures split from
        # guard-rail skips, funnel pulse (leads/bookings/inbox) and money
        # exceptions (ad spend vs credit). Replaces the standalone daily
        # lead-pulse and attribution emails — those builders still run
        # on-demand via the report-send endpoint.
        "daily-exec-digest": {
            "task": "app.worker.tasks.funnel_reports.run_exec_digest",
            "schedule": crontab(
                hour=settings.EXEC_DIGEST_HOUR,
                minute=settings.EXEC_DIGEST_MINUTE,
            ),
            "kwargs": {"send": True},
        },
        # Weekly top/flop content review → email (Monday). Compares the last
        # 7 days of post snapshots against the prior 7, surfaces per-platform
        # totals and follower movement — the input for next week's content
        # allocation decisions.
        "weekly-content-scoreboard": {
            "task": "app.worker.tasks.funnel_reports.run_content_weekly",
            "schedule": crontab(
                day_of_week=str(settings.CONTENT_WEEKLY_DAY),
                hour=settings.CONTENT_WEEKLY_HOUR,
                minute=settings.CONTENT_WEEKLY_MINUTE,
            ),
            "kwargs": {"send": True},
        },
        # Monthly funnel economics → email (1st of month). CRM leads →
        # opportunities → won, Polar orders and LinkedIn ad spend for the
        # closing month.
        "monthly-funnel-economics": {
            "task": "app.worker.tasks.funnel_reports.run_funnel_monthly",
            "schedule": crontab(
                day_of_month=str(settings.FUNNEL_MONTHLY_DAY),
                hour=settings.FUNNEL_MONTHLY_HOUR,
                minute=settings.FUNNEL_MONTHLY_MINUTE,
            ),
            "kwargs": {"send": True},
        },
        # Unified-inbox snapshot every 6h — persists Messenger/IG/WhatsApp
        # conversation state so the lead-pulse report and future SLA trends
        # don't depend on live provider calls.
        "inbox-snapshot": {
            "task": "app.worker.tasks.inbox_snapshot.run_inbox_snapshot",
            "schedule": crontab(minute=15, hour="*/6"),
        },
        # Nextcloud Talk ↔ FB/IG/LinkedIn DM bridge — map rooms and mirror
        # inbound messages into per-contact Talk rooms (outbound is webhook-
        # driven via the Talk bot endpoint).
        "talk-bridge-sync": {
            "task": "app.worker.tasks.talk_bridge.talk_bridge_sync",
            "schedule": timedelta(seconds=settings.TALK_BRIDGE_POLL_S),
            # The bridge has its own run-in-progress mutex, but that mutex only
            # helps AFTER a task starts. Expire queued duplicates before the
            # next cadence so a busy messenger lane cannot accumulate a backlog.
            "options": {"expires": max(60, settings.TALK_BRIDGE_POLL_S - 30)},
        },
        # Talk call events → analytics_events → datalake. Talk exposes call
        # lifecycle only as chat system messages (no webhook), so a 15-min
        # sweep backfills call_started/ended/left per room. Chat history is
        # the source of truth — nothing is lost between sweeps.
        "talk-call-ingest": {
            "task": "app.worker.tasks.talk_call_ingest.talk_call_ingest",
            "schedule": crontab(minute="5,20,35,50"),
        },
        # Daily billing usage/revenue digest → Slack billing channel (10:00 Europe/Athens)
        "daily-paddle-digest": {
            "task": "app.worker.tasks.paddle_digest.send_paddle_slack_digest",
            "schedule": crontab(
                hour=settings.SLACK_BILLING_DIGEST_HOUR if settings.SLACK_BILLING_DIGEST_HOUR is not None else settings.SLACK_PADDLE_DIGEST_HOUR,
                minute=0,
            ),
            "kwargs": {"post_to_slack": True},
        },
        # Auto-refresh expiring OAuth tokens (TikTok expires in 24h,
        # Twitter in 2h, Meta/Threads in ~60 days). Refreshes tokens expiring
        # within the next 4 hours so accounts never go offline unexpectedly.
        # Runs at :15 and :45 — a failed run retries in 30min instead of
        # leaving a 2h-lifetime X token to lapse into 401s for a full hour.
        "refresh-expiring-tokens": {
            "task": "app.worker.tasks.token_refresh.refresh_expiring_tokens",
            "schedule": crontab(minute="15,45"),
        },
        # Daily Ombudsman complaint-status poll → Telegram on change
        # FB/Threads Graph token health — alert on expiry/7-day horizon (P2)
        "facebook-token-check": {
            "task": "app.worker.tasks.facebook_token_check.check_facebook_tokens",
            "schedule": crontab(minute=5, hour="*/6"),
        },
        "synigoros-status": {
            "task": "app.worker.tasks.synigoros_status.poll_synigoros",
            "schedule": crontab(hour=7, minute=30),
        },
        # Ombudsman/DYPA/SEPE case follow-up emails + reply watch —
        # platform port of scripts/synigoros-monitor (parallel-run lane).
        "synigoros-followups": {
            "task": "app.worker.tasks.synigoros_case.run_synigoros_followups",
            "schedule": crontab(minute=7),
        },
        "synigoros-reply-watch": {
            "task": "app.worker.tasks.synigoros_case.watch_synigoros_replies",
            "schedule": 900.0,
        },
        # Founders' Circle mastersheet watcher — Telegram + datalake on change
        "mastersheet-watch": {
            "task": "app.worker.tasks.mastersheet_watch.watch_mastersheet",
            "schedule": crontab(hour=8, minute=15),
        },
        # Execute datalake actions — drafts, pings, weights (+25min after sweep)
        "datalake-executor": {
            "task": "app.worker.tasks.datalake_executor.execute_actions",
            "schedule": crontab(hour="*/6", minute=45),
            "options": {"expires": 3300},
        },
        # Score executed actions against post metrics (+5min after executor)
        "datalake-reward-sweep": {
            "task": "app.worker.tasks.datalake_rewards.datalake_reward_sweep",
            "schedule": crontab(hour="*/6", minute=50),
        },
        # Purge terminal publish_queue rows (failed/cancelled) older than 3
        # days — keeps the queue bounded and the failed-count metric
        # meaningful. Error details persist on posts/post_targets.
        # Safety net for X targets stuck failed/skipped by a capacity error
        # (credits/quota/fallback cap) — re-queues each at most once.
        "requeue-capacity-stuck-x": {
            "task": "app.worker.tasks.publishing.requeue_capacity_stuck_x_targets",
            "schedule": crontab(minute="*/30"),
        },
        "cleanup-publish-queue": {
            "task": "app.worker.tasks.publishing.cleanup_publish_queue",
            "schedule": crontab(hour=3, minute=0, day_of_week=0),  # Sunday 03:00
        },
        # Check for due recurring posts every 5 minutes — clones published
        # posts flagged as recurring into new scheduled posts.
        "process-recurring-posts": {
            "task": "app.worker.tasks.recurring.process_recurring_posts",
            "schedule": 300.0,
        },
        # Check Instagram private-API sidecar sessions every 6 hours.
        # Marks expired sessions and alerts the team owner via email.
        "check-instagram-sessions": {
            "task": "app.worker.tasks.instagram_session_check.check_instagram_sessions",
            "schedule": crontab(minute=30, hour="*/6"),  # every 6h at :30
        },
        # LinkedIn OAuth token health — /v2/userinfo probe per active
        # account; P2 alert on 401/403 or <7d expiry. Covers the silent
        # grant-revocation class the sidecar session check can't see.
        "linkedin-token-check": {
            "task": "app.worker.tasks.linkedin_token_check.check_linkedin_tokens",
            "schedule": crontab(minute=20, hour="*/6"),
        },
        # Check and refresh LinkedIn browser sidecar session every 12 hours.
        # Exports fresh cookies and persists them to the secret store.
        "check-linkedin-sessions": {
            "task": "app.worker.tasks.linkedin_session_check.check_linkedin_sessions",
            "schedule": crontab(minute=45, hour="*/12"),  # every 12h at :45
        },
        # Self-healing session sweep every hour at :20 — probes the
        # LinkedIn/Facebook sidecars and all shared-bridge platforms,
        # attempts the cheapest recovery (cookie re-inject, credential
        # login, Threads IG-SSO bootstrap), persists fresh session
        # material, and Slack-alerts only when human action is needed.
        "heal-sessions": {
            "task": "app.worker.tasks.session_healer.heal_sessions",
            "schedule": crontab(minute=20),
        },
        # Keep-warm ping every 90s — refreshes keep_alive on the warm-tier
        # DMR model (0.6B embedding only; mid-4B + llama3.2 pinning removed
        # 2026-10-28 for VRAM/daemon stability). Interval stays below the
        # embedding model's 15m keep_alive; the task skips itself while a
        # media job owns the GPU.
        "survey-autosend": {
            "task": "app.worker.tasks.auto_gates.survey_autosend",
            "schedule": 900.0,  # every 15 min — fires flagged survey campaigns
            "options": {"queue": "default"},
        },
        "log-intel": {
            "task": "app.worker.tasks.log_intel.digest",
            "schedule": 1800.0,  # 30 min — syslog→LLM triage digest
            "options": {"queue": "default"},
        },
        "consent-healers": {
            "task": "app.worker.tasks.consent_healers.heal_consents",
            "schedule": 3600.0,  # hourly — finish the chain when consent lands
        },
        "linkedin-engagement-score": {
            "task": "app.worker.tasks.linkedin_engagement_score.score_linkedin_posts",
            "schedule": 3600.0,  # hourly — CM Standard per-post stats → boost flags + commenter candidates
        },
        "linkedin-lead-routing": {
            "task": "app.worker.tasks.linkedin_lead_boost.route_linkedin_leads",
            "schedule": 1800.0,  # 30m — Lead Sync responses → audit funnel (LINKEDIN_ADVANCED)
        },
        "linkedin-boost-winner": {
            "task": "app.worker.tasks.linkedin_lead_boost.boost_linkedin_winners",
            "schedule": 3600.0,  # hourly — >2σ posts → promo-credit boost queue
        },
        # Daily DMA portability export — Member DP snapshot + Pages DP feed/
        # analytics. Self-gates on scope pre-check + live 403 until the
        # portal product grants land; writes linkedin_portability_* events.
        "linkedin-portability-sync": {
            "task": "app.worker.tasks.linkedin_portability_sync.sync_linkedin_portability",
            "schedule": crontab(hour=9, minute=30),
        },
        # Org follower demographics + page stats via the Community
        # Management token (r_organization_followers / r_organization_social)
        # — the free sanctioned lane that replaces Windsor.ai's paid pull.
        "linkedin-demographics": {
            "task": "app.worker.tasks.linkedin_demographics.sync_linkedin_demographics",
            "schedule": crontab(hour=9, minute=45),
        },
        "media-backfill": {
            "task": "app.worker.tasks.consent_healers.media_backfill",
            "schedule": 3600.0,  # hourly — attach media to needs_media drafts
            "options": {"queue": "default"},
        },
        "post-autoapprove": {
            "task": "app.worker.tasks.auto_gates.post_autoapprove",
            "schedule": 600.0,  # every 10 min — promotes REVIEW when enabled
            "options": {"queue": "default"},
        },
        "keep-warm-dmr-models": {
            "task": "app.worker.tasks.dmr_health.keep_warm_dmr_models",
            "schedule": 90.0,
        },
        # Daily LinkedIn Page invite-to-follow batch (10:30 Europe/Athens).
        # Monthly invite credits expire unused at refill — NLP-scored top-N
        # selection via browser bridge; idles automatically when credits hit 0.
        "send-linkedin-invites": {
            "task": "app.worker.tasks.linkedin_invites.send_linkedin_invites",
            # Daily at a rotating daytime hour (8-22 Athens) — was fixed 10:30.
            "schedule": RotatingPhaseSchedule(
                24,
                30,
                salt="send-linkedin-invites",
                window_start=8,
                window_end=22,
                app=celery_app,
            ),
            "kwargs": {"batch_size": 40},
        },
        # Daily personal-profile invite outreach (11:15 Europe/Athens) —
        # 5/day cap, sidecar people-search scrape + voyager /connect,
        # Redis-deduped. Staggered after the Page-invite batch.
        "send-linkedin-profile-invites": {
            "task": "app.worker.tasks.linkedin_invite_outreach.send_profile_invites",
            # Daily at a rotating daytime hour (8-22 Athens) — was fixed 11:15.
            "schedule": RotatingPhaseSchedule(
                24,
                15,
                salt="send-linkedin-profile-invites",
                window_start=8,
                window_end=22,
                app=celery_app,
            ),
            "kwargs": {"count": 5},
        },
        # Daily LinkedIn Ads report — retired 2026-12-06: the BF 2026 campaign
        # completed 2026-12-03 and sent its final report; the beat only
        # re-dispatched a task that self-skips. Re-add when a campaign launches.
        # Reconcile TikTok MEDIA_UPLOAD inbox drafts — upgrade publish_ids to
        # real video ids when the draft is finished in-app, flag stale drafts
        # (>24h) with an actionable error_message.
        "reconcile-tiktok-inbox": {
            "task": "app.worker.tasks.tiktok_inbox_reconcile.reconcile_tiktok_inbox",
            "schedule": crontab(minute=20, hour="*/6"),  # every 6h at :20
        },
        # Poll personal Messenger conversations for new messages and send
        # AI auto-replies via browser bridge. Personal Messenger has no
        # webhook support, so polling is the only option.
        "poll-personal-messenger": {
            "task": "app.worker.tasks.personal_messenger.poll_personal_messenger",
            "schedule": 120.0,  # every 2 minutes
            "options": {"queue": "messenger"},
        },
        # Poll Matrix rooms bridged from personal Messenger (mautrix-meta
        # on continuwuity) for new messages and send AI auto-replies via
        # the Matrix client API — protocol-level lane, no browser needed.
        "poll-matrix-messenger": {
            "task": "app.worker.tasks.matrix_messenger.poll_matrix_messenger",
            "schedule": 60.0,  # every minute
            "options": {"queue": "messenger"},
        },
        # Poll LinkedIn DM conversations for new messages and send AI
        # auto-replies via the browser sidecar. LinkedIn has no DM API,
        # so polling is the only option.
        "poll-linkedin-messenger": {
            "task": "app.worker.tasks.linkedin_messenger.poll_linkedin_messenger",
            "schedule": 21600.0,  # every 6 hours — LinkedIn rate-limits browser DM polling hard
            "options": {"queue": "messenger"},
        },
        # Poll Threads DM conversations for new messages and send AI
        # auto-replies via the browser bridge. Threads has no DM API,
        # so polling is the only option.
        "poll-threads-messenger": {
            "task": "app.worker.tasks.threads_messenger.poll_threads_messenger",
            "schedule": 180.0,  # every 3 minutes
            "options": {"queue": "messenger"},
        },
        # Poll Twitter DM events for new messages and send AI auto-replies
        # via the official X API v2. Twitter has strict rate limits, so we
        # poll less frequently (every 5 minutes). Requires dm.read + dm.write
        # scopes and a paid tier (Basic $200/mo or Pro $5000/mo).
        "poll-twitter-messenger": {
            "task": "app.worker.tasks.twitter_messenger.poll_twitter_messenger",
            "schedule": 300.0,  # every 5 minutes
            "options": {"queue": "messenger"},
        },
        # Poll TikTok DM conversations for new messages and send AI auto-replies
        # via the Business Messaging API (Open Beta — not yet in EU).
        # Runs every 5 minutes; gracefully skips accounts without API access.
        "poll-tiktok-messenger": {
            "task": "app.worker.tasks.tiktok_messenger.poll_tiktok_messenger",
            "schedule": 300.0,  # every 5 minutes
            "options": {"queue": "messenger"},
        },
        # Poll Instagram DM conversations for new messages and send AI auto-replies
        # via the Instagram Messaging API (same as Messenger Platform API).
        # Runs every 3 minutes; gracefully skips accounts without OAuth token.
        "poll-instagram-messenger": {
            "task": "app.worker.tasks.instagram_messenger.poll_instagram_messenger",
            "schedule": 180.0,  # every 3 minutes
            "options": {"queue": "messenger"},
        },
        # Instagram publish-lane guard — auto-failover permission-failed
        # (#10 / instagram_content_publish) IG targets from the fb_onboarding
        # row to the healthy business_login row (graph.instagram.com lane,
        # immune to the Page instagram_business_account Graph bug).
        "instagram-lane-guard": {
            "task": "app.worker.tasks.instagram_lane_guard.run_instagram_lane_guard",
            "schedule": 900.0,  # every 15 minutes
            "options": {"queue": "default"},
        },
        # Refresh Instagram long-lived access tokens before they expire (60 days).
        # Runs daily to refresh tokens that will expire within 14 days (the
        # old weekly/5-day pairing left a gap where tokens expired unrefreshed).
        "refresh-instagram-tokens": {
            "task": "app.worker.tasks.instagram_token_refresh.refresh_instagram_tokens",
            "schedule": crontab(hour=3, minute=20),  # daily
            "options": {"queue": "default"},
        },
        # Validate and refresh LinkedIn browser sessions weekly.
        # Clears stale rate limits and reports session health.
        "refresh-linkedin-sessions": {
            "task": "app.worker.tasks.linkedin_session_refresh.refresh_linkedin_sessions",
            "schedule": 604800.0,  # every 7 days
            "options": {"queue": "default"},
        },
        # Check WhatsApp phone numbers with NOT_VERIFIED status and attempt
        # to request a verification code via the Meta Cloud API. The 72h
        # rate limit window (10 requests) is enforced by Meta, so this task
        # is a no-op when rate-limited. When a code is sent successfully,
        # the user must complete verify + register steps manually.
        "check-whatsapp-verification": {
            "task": "app.worker.tasks.whatsapp_verify.check_whatsapp_verification",
            "schedule": crontab(minute="*/30"),  # every 30 minutes
            "options": {"queue": "default"},
        },
        # WhatsApp template status poller — authoritative fallback for the
        # message_template_status_update webhook; alerts Slack on transitions.
        "whatsapp-template-status": {
            "task": "app.worker.tasks.whatsapp_templates.poll_whatsapp_templates",
            "schedule": crontab(minute="*/15"),  # every 15 minutes
            "options": {"queue": "default"},
        },
        # Telegram channel agent — daily autopilot for the managed channel
        # (supersedes the n8n cloudless-telegram-channel workflow): pillar
        # content Mon/Wed/Fri, Sunday poll, adaptation from funnel analytics.
        # Welcomes + join-request approvals are webhook-driven, not scheduled.
        "telegram-channel-agent": {
            "task": "app.worker.tasks.telegram_agent.run_channel_agent_daily",
            "schedule": crontab(hour=11, minute=0),
            "options": {"queue": "default"},
        },
        # Telegram group digests → owner DM via Bot API sendMessage.
        # Runs hourly; each account only sends when local hour == digest_hour.
        "telegram-group-digests": {
            "task": "app.worker.tasks.telegram_digest.send_telegram_group_digests",
            "schedule": crontab(minute=5),  # :05 every hour
            "options": {"queue": "default"},
        },
        # DMR GPU runner health — probes the models endpoint + validates the
        # model store every 5 min, publishes `dmr:status` to Redis. On failure
        # the inference circuit breaker already fails over to Cloudflare; this
        # exists for visibility. Runner restarts are handled by dmr-watchdog.
        "dmr-health-check": {
            "task": "app.worker.tasks.dmr_health.check_dmr_health",
            "schedule": 300.0,  # every 5 minutes
            "options": {"queue": "default"},
        },
        # Watch for Dodo approving live payments (merchant review). Once the
        # MERCHANT_NOT_LIVE gate lifts this alerts Slack and self-disables via
        # the billing:dodo_live_confirmed Redis flag.
        "dodo-live-check": {
            "task": "app.worker.tasks.dodo_live_check.check_dodo_live",
            "schedule": 1800.0,  # every 30 minutes
            "options": {"queue": "default"},
        },
        # Watch the Sofia Kakkava VEC Skool community (classroom + feed)
        # through the browser bridge; new DAY lessons auto-draft a LinkedIn
        # post and Slack-alert, other changes post to the digest channel.
        "skool-vec-watch": {
            "task": "app.worker.tasks.skool_watch.watch_skool_vec",
            "schedule": 10800.0,  # every 3 hours
            "options": {"queue": "default"},
        },
        # Daily Kakkava doctrine sync — re-walk the read-only corpus mount,
        # embed new/changed chunks into team_<id>_doctrine so generation
        # recalls the current source material (services.kakkava.sync_corpus).
        "kakkava-corpus-sync": {
            "task": "app.worker.tasks.kakkava_sync.sync_kakkava_corpus",
            "schedule": crontab(
                hour=settings.KAKKAVA_SYNC_HOUR,
                minute=settings.KAKKAVA_SYNC_MINUTE,
            ),
        },
    },
)

# LinkedIn restriction throttle — while LINKEDIN_SCRAPE_PAUSED is set, drop
# every beat lane that reads LinkedIn profile/feed/DM data through the
# browser sidecar or bridge. Official-API lanes (CM stats, ads, lead sync)
# and the publish queue are untouched.
if settings.LINKEDIN_SCRAPE_PAUSED:
    for _paused_key in (
        # engagement-ingest-li-feed intentionally NOT paused: the voyager
        # feed ingest is read-only and the engagement write lanes
        # (dispatch/actors) already run ungated — pausing the read starves
        # the pipeline while writes continue anyway.
        "poll-linkedin-messenger",
        "send-linkedin-invites",
        "newsletter-subs-sync",
        "check-linkedin-sessions",
        "refresh-linkedin-sessions",
    ):
        celery_app.conf.beat_schedule.pop(_paused_key, None)

# ── Worker-process async loop ────────────────────────────────────────────────
# One asyncio loop per prefork child, created AFTER the fork. Tasks submit
# coroutines via app.worker._async.run_async; the pooled DB engine lives as
# long as the child. Building it here (not at import time) is what prevents
# forked parents from sharing connections into children.

from celery.signals import task_failure, worker_process_init, worker_process_shutdown  # noqa: E402


@worker_process_init.connect
def _start_worker_async_loop(**_kwargs):
    from app.worker._async import start_worker_loop

    start_worker_loop()


@worker_process_shutdown.connect
def _stop_worker_async_loop(**_kwargs):
    from app.worker._async import stop_worker_loop

    stop_worker_loop()


# Per-task cooldown for infra-transient failure alerts (engine flaps,
# Postgres crash recovery). First failure posts — visibility — then the
# same task stays quiet for the window; the dedicated infra watchers
# (worker-health, endpoint-watch, ops-agent probes) own the
# persistent-state signal. A *logic* failure always posts immediately.
_TASK_ALERT_INFRA_COOLDOWN_S = 1800
_task_alert_last: dict[str, float] = {}


def _suppress_infra_task_alert(name: str, exception: BaseException | None) -> bool:
    """True when this failure is an infra-transient repeat inside the
    cooldown window. Non-transient exceptions always alert."""
    if exception is None:
        return False
    from app.worker.tasks._infra_retry import is_infra_transient

    if not is_infra_transient(exception):
        return False
    import time

    now = time.time()
    last = _task_alert_last.get(name, 0.0)
    if now - last < _TASK_ALERT_INFRA_COOLDOWN_S:
        return True
    _task_alert_last[name] = now
    return False


@task_failure.connect
def _notify_task_failure(sender=None, task_id=None, exception=None, **_kwargs):
    """Post unexpected task failures to the ops channel — silent task
    deaths currently only surface in docker logs."""
    try:
        import asyncio

        from app.services.slack_notifications import post_alert_to_slack

        name = getattr(sender, "name", str(sender))
        if _suppress_infra_task_alert(name, exception):
            return
        msg = f":warning: Worker task failed `{name}`\n```{str(exception)[:300]}```"
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(post_alert_to_slack(msg))
            else:
                loop.run_until_complete(post_alert_to_slack(msg))
        except RuntimeError:
            asyncio.run(post_alert_to_slack(msg))
    except Exception:  # noqa: BLE001 — never let the notifier crash the worker
        pass


# Central watcher gate — ops_watchers.enabled=False skips registered
# celery-executor watchers before they run (see app/worker/watchdog_gate.py).
from app.worker.watchdog_gate import register as _register_watchdog_gate  # noqa: E402

_register_watchdog_gate(celery_app)
