# LinkedIn engagement strategy — cloudless.gr (2026-11-29)

The "who and why" layer for the engagement engine. Machinery lives in
`engagement-ops` (pipeline/gates) and `linkedin-scope-infra-ops` /
`linkedin-org-engage` (lanes/tools). This doc says what the machinery is
*for*.

## Objective

Move Greek SMB decision-makers from **awareness → conversation → the free
30-min audit** (`cloudless.gr/contact`). Engagement is the top-of-funnel
expander: every act puts cloudless.gr / Themistoklis in front of a
specific buyer audience *or* earns reciprocity that multiplies our own
posts' reach. An act that does neither is noise — drop it.

## ICP

**Primary**: Greek SMB owner/founder or GM — 5–100 headcount, services or
commerce, no in-house dev team, feeling pain from IT sprawl, hosting
costs, or manual processes. Buyers of the Full Digital Department offer.

**Secondary (adjacency, not pipeline)**: cloud/devops ecosystem —
vendors, partners, peers. Their reactions raise domain authority; they
never book audits.

**Who we already engage (ledger truth, 2026-11-29)**: the Following-feed
ingest produced mostly random international tech connections — not ICP.
The fix below shifts targeting weight to the two layers that carry real
buyers.

**Member-content mix (audit 2026-11-30)**: the ~3.5 posts/week member
cadence is on target, but the last posts skew offer-pitch ("I help small
teams…") over the value-first rotation the MSP playbook prescribes —
client-question, problem-fixed, checklist, opinion, market take. One
Greek-ecosystem share (Project Future) and one personality+insight post
(GTA-6/cloud bills) were the right shape. Rebalance toward ~80% value /
~20% offer; the founder profile does the converting, not the pitch.

## Targeting — three audiences (researched)

Per 2026 B2B engagement guidance, comments/reactions land where buyers
already read:

1. **ICP-adjacent orgs** — where Greek SMB owners actually consume
   content. Now in `LINKEDIN_ENGAGE_AUTHORS`:
   `epixeiro.gr 2960821`, `insider.gr 80755457`,
   `Hellenic-American Chamber 58515633`, `Endeavor Greece 10159899`,
   `GRECA 1257645`, `Corallia 546568`, `found.ation 5188842`,
   `EEDE Business School 33457438`.
2. **Niche peers / ecosystem vendors** — brand-adjacency reach:
   Cloudflare `407222`, Docker `1301808`, GitHub `1418841`,
   Databricks `3477522`, OpenAI `11130470`, Anthropic `7936402`,
   Vercel `16181286`, Supabase `31546644`.
3. **Connections' posts** — the sidecar Following-feed ingest; these are
   the reciprocity engine (people who can like back). Highest-value
   subset = anyone matching ICP signals below.

**Buying signals to escalate (candidate score boost / human attention)**:
job change into owner/GM/IT-lead role, "we're hiring IT/devops/ops"
posts, funding/expansion/renovation announcements, posts describing a
manual-process or hosting-cost pain we solve, anyone who viewed our page/
profile repeatedly (page-view = LinkedIn's own intent signal).

## Voice split

| Actor | Reacts | Comments | Why |
|---|---|---|---|
| Member (Themistoklis) | yes, warm (APPRECIATION/PRAISE/INTEREST) | yes — grounded 3C drafts, **always human-gated** | people engage people; personal comments are ~the dominant reach signal (comments ≫ reactions; personal ≫ page reach) |
| Org page (cloudless.gr) | yes, plain LIKE only | **never** | brand commenting reads as bot; reactions keep the page visible without spam risk |

## Platform-reality guardrails (2026 enforcement era)

- **LinkedIn actively demotes automated comments** (Feb-2026
  announcement): detected auto-comments are removed from "Most Relevant",
  lose distribution, and repeat offenders get restricted. → All comments
  stay `pending_human_gate` + groundedness-checked. No bulk same-day
  comment sprees; ≤3/day cap stands.
- Reactions are the volume-safe act; comments are the high-value act —
  spend them only on posts with real substance to respond to.
- Never run pods/engagement-exchange patterns — flagged explicitly as
  reach-killers.
- Post-restriction resumption always ramps (`_warmup_factor`) — never
  slide-then-spike.
- Engage within ~60-90 min of a target post when possible — early
  engagement is the legible signal; the 72h age cap is a ceiling, not a
  target.

## Lane → strategy map (the full LI infra surface)

| Infra lane | Strategic role |
|---|---|
| `ingest_linkedin_feed` (sidecar voyager) | Reciprocity pool — connections' posts. Off during restriction; re-enable when circuit clears |
| `engage_linkedin_watchlist` (REST, */45m) | ICP-adjacent + ecosystem reactions — member + org actors |
| `li_org_engage.py` CLI | Manual passes with same caps/ledger — deliberate engagement pushes |
| `dispatch_engagements` + `linkedin_actor` | Act layer — sidecar permalink likes, voyager groupPost comments (post-#2852), REST comments |
| `linkedin_community` (*/2h) | **Reply to comments on OUR posts** — buying signals land here first; spam hide + lead/question alerts |
| `linkedin_messenger` / DM lane | Conversation stage — InMail/DM replies; the audit CTA handoff |
| `linkedin_invites` / `li_connect.py` | ICP connect requests — the pipeline builder; paused during restriction |
| `linkedin_invite_outreach` (daily, 5/day) | Cold prospecting — keyword people-search + paced invites. Keywords retargeted 2026-11-30 to Greek SMB owner titles (Greek + English); note sells "whole digital presence, no IT dept", not platform guides |
| `linkedin_leads_sync` + lead routing | People who raised hands (Lead Gen Forms) → nurture; the engagement→CRM writeback |
| `linkedin_intel` (Ad Library watch) | What competitors/ecosystem advertise → content + target-post intelligence |
| `linkedin_ads_*` + `linkedin_lead_boost` | Paid amplification of winning organic posts — boost after engagement proves a post |
| `linkedin_demographics` / follower snapshots | Who follows us — ICP-fit signal for audience quality |
| `linkedin_portability` + `linkedin_dmp` | Member data + matched audiences — retargeting pool for engaged audiences |
| `linkedin_conversion_*` / offline conversions | Proof loop — engagement → site → audit-booking attribution |
| `linkedin_newsletter_bridge` | Owned-audience capture — newsletter subs compound engagement into a channel we control |
| `linkedin_token_check` + session healers | Keep the lanes alive — the restriction-era infra that made today possible |
| `linkedin-mcp-server` | Agent-facing LI surface — MCP-driven ops |

## Funnel flow

```
watchlist/feed posts → react (visibility) + human-gated comment (credibility)
   → author reciprocates (update_connection_tiers lifts them)
   → profile/page visits → community comments on our posts (buying signals)
   → DM/InMail or audit CTA (cloudless.gr/contact)
   → lead sync / portability → CRM (EspoCRM) → nurture ladder
```

## Measurement

- `analytics_events.linkedin_engagement` — act ledger (member vs org split)
- `update_connection_tiers` — reciprocity rate = % engaged authors who
  engage back within ~30d; the strategy's north star
- `funnel_conversions` + UTM-tagged site traffic — engagement → audit
  bookings attribution
- Follower demographics drift toward ICP (Greek SMB roles) = targeting
  is working; drift toward international tech followers = it isn't
