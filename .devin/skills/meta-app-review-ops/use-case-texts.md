# Meta App Review use-case texts — app 1936126137016578 (Cloudless)

Prepared 2026-12-09 for the staged submission (leads_retrieval, pages_manage_ads,
pages_show_list, pages_manage_metadata, pages_messaging, pages_read_engagement,
business_management, instagram_business_basic, instagram_manage_* etc).
Reviewer-facing voice: factual, singular product, no marketing adjectives.

## Use-case description (shared core, adapt per permission)

Cloudless is a single-tenant social media operations platform operated by
Cloudless IKE for its own brand channels (cloudless.gr). A user signs in with
Facebook Login for Business, connects the Facebook Pages and Instagram
professional accounts the business owns, and the platform then performs the
publishing, inbox, analytics and lead-sync operations the user configured.
No data of any user outside the operating business is accessed; every Page
and account in the workspace belongs to the same Business Manager
(cloudless.gr, 1558125105019725) that owns this app.

## leads_retrieval

The platform subscribes to the leadgen webhook for the business's own Pages.
When a lead form is submitted on one of those Pages, the webhook deliveries
are received by our server, the lead data is retrieved with this permission,
and the contact details are stored in the business's own CRM (self-hosted
EspoCRM) where the sales team follows up. Leads are never sold, shared, or
used for any purpose beyond the business's own follow-up. The screencast
shows: a test lead submitted through the lead form on our own Page, the
webhook delivery arriving, and the contact appearing in the CRM.

## pages_manage_ads / ads_read / Marketing API Access Tier

The platform reads the performance of the business's own ad campaigns and
manages creative for posts the business itself publishes. All ad accounts
belong to the same Business Manager that owns the app; no other business's
ad data is accessed. The screencast shows the ads reporting screen in the
Cloudless dashboard reading metrics for one of the business's own campaigns.

## pages_messaging / instagram_business_manage_messages

The platform operates the business's own customer-service inbox: messages
sent to the business's Facebook Page or Instagram professional account are
aggregated into one inbox where staff reply, and the bot posts the
auto-replies the business configured. The screencast shows a test message
to our own Page appearing in the unified inbox and a reply being sent.

## pages_manage_metadata / pages_show_list / pages_read_engagement

pages_show_list lists the business's own Pages so the user can connect them
in onboarding. pages_manage_metadata updates the business's own Page profile
fields (description, contact links) when staff edit them in the dashboard.
pages_read_engagement reads post insights for the analytics digest of the
business's own content. All operations are scoped to Pages owned by the same
Business Manager as the app.

## instagram_business_basic / instagram_manage_comments / instagram_manage_engagement / instagram_manage_contents / instagram_content_publish / instagram_manage_messages / instagram_business_manage_comments

The platform publishes the business's own content to its own Instagram
professional account (cloudless.gr), reads its insights for the analytics
digest, and moderates/replies to comments on the business's own posts. All
operations target only the professional accounts linked to Pages owned by
the same Business Manager. The screencast shows composing a post in the
Cloudless dashboard, publishing it to the business's own Instagram account,
and the post insights appearing in the analytics screen.

## business_management

Used only to enumerate the assets (Pages, Instagram accounts, ad accounts)
inside the business's own Business Manager during onboarding, so the user
can connect them. No cross-business access.

## Testing instructions for reviewers

1. Open https://social.cloudless.gr/login and sign in with the test user
   credentials provided in the review notes.
2. In Settings → Accounts observe the connected cloudless.gr Facebook Page
   and Instagram professional account — all owned by Business Manager
   1558125105019725.
3. Open the unified inbox: send a message to the cloudless.gr Page from any
   account and watch it appear; reply from the inbox.
4. Open Analytics: the digest shows post insights read with
   pages_read_engagement and Instagram insights.
5. Leads: submit the test lead form linked in the review notes on the
   cloudless.gr Page; within a minute the contact appears in the CRM panel.
