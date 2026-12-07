---
name: linkedin-newsletter-optimizer
description: Optimize LinkedIn newsletter packages before SocialAuto publishing. Enforces no-dash editorial constraints, citation discipline, scannability, SEO lengths, CTA and UTM hygiene, media metadata, accessibility, brand consistency, and LinkedIn newsletter settings. Use whenever creating, auditing, or preparing a LinkedIn newsletter issue.
---

# LinkedIn Newsletter Optimizer

Use this before enqueueing any LinkedIn newsletter issue through SocialAuto. It makes newsletter quality inspectable instead of relying only on prompt review.

## Package contract

A package directory normally contains:

- `newsletter.html` article body fragment
- `post_description.txt` LinkedIn commentary
- one or more PNG or JPEG infographics
- `newsletter-meta.json` with slug, title, SEO fields, category, media, brand, and CTA
- `enqueue_issue.py` for the SocialAuto newsletter queue

## Editorial and platform rules

1. Title should be about 45 to 75 chars.
2. SEO title must stay within 60 chars. SEO description should be 130 to 170 chars, targeting 140 to 160.
3. Put the problem and reader payoff in the first 150 words.
4. Use informative headings, short paragraphs, meaningful lists, descriptive links, and a clear CTA.
5. Research, statistics, vulnerability claims, quantum claims, AI claims, and expert statements need numbered citations plus a source list. Prefer primary sources.
6. CTA uses only `cloudless.gr` and carries UTM parameters matching the campaign.
7. Visible body and commentary must not use em dashes, en dashes, figure dashes, horizontal bars, minus signs, or dash bullets. Minimize hyphenated compounds where natural language allows.
8. Infographics must use Cloudless brand elements: dark navy `#0b1220`, teal `#22d3e6`, Work Sans when available, Cloudless wordmark text, `cloudless.gr`, and the approved tagline where it fits.
9. Media must exist locally, have dimensions, and have alt text planned in metadata.
10. Publishing must go through SocialAuto. Never publish directly to LinkedIn.

## Commands

Audit only:

```bash
python3 .devin/skills/linkedin-newsletter-optimizer/scripts/newsletter_optimizer.py \
  --package pipeline-assets/newsletter-java-gap --mode audit
```

Apply safe editorial fixes and write `newsletter-audit.json`:

```bash
python3 .devin/skills/linkedin-newsletter-optimizer/scripts/newsletter_optimizer.py \
  --package pipeline-assets/newsletter-java-gap --mode fix
```

Print LinkedIn editor settings:

```bash
python3 .devin/skills/linkedin-newsletter-optimizer/scripts/newsletter_optimizer.py \
  --package pipeline-assets/newsletter-java-gap --mode settings
```

Render the branded infographic set:

```bash
python3 .devin/skills/linkedin-newsletter-optimizer/scripts/render_security_infographics.py \
  --out pipeline-assets/newsletter-java-gap
```

## Operating sequence

1. Draft or update the article and commentary.
2. Run `--mode fix`; inspect `newsletter-audit.json`.
3. Correct every `fail`; review every `warn` consciously.
4. Upload infographic images through the SocialAuto media library.
5. Enqueue through `POST /api/v1/newsletter/issues`, normally via the package enqueue script.
6. Verify the issue state before retrying. Timeouts do not prove failure.

The optimizer does not decide factual truth. It enforces presentation, citation, CTA, media, and publishing constraints; humans still own technical accuracy.
