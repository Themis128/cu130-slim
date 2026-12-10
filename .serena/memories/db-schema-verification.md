# DB schema verification mandate (owner directive 2026-12-09)

Serena must check ALL databases for correct schema — every DB in the estate
(social_automation postgres, mariadb instances, sqlite files, chroma stores)
gets verified against the expected schema: tables present, columns correct,
migrations at head (alembic version match), no drift between checkout and
container. Schema drift is a first-class finding — 2026-12-09 example: ops
queries hit `linkedin_newsletter_issues` but the real table is
`newsletter_issues`; stale names in skills/docs are drift too. Findings flow
into serena memory and produce fixes through the owning lane.
