# CI watch pass — coverage_misses fix + rebuild-lane lesson (2026-12-12 ~00:30)

## coverage_misses.py — silent-parse bug fixed (PR #3634 merged)

`gh run view --job <id> --log` prefixes EVERY line with `job<TAB>step<TAB>timestamp` (e.g. `test\tRun tests\t2026-12-11T23:19:45.979Z <content>`). The step name contains spaces, and ROW_RE anchors `^\s*(\S+\.py)` at line start — so no coverage row ever matched and the tool printed "no coverage table rows parsed" on a REAL gate failure (PR #3594's `test` job 150375438649: line coverage exactly at the 99.0% floor).

Fix: PREFIX_RE strips `^\S+\t[^\t]+\t\S+Z\s+` (gh tab-prefix) and `^\d{4}-\d{2}-\d{2}T\S+Z\s+` (raw job-log ISOZ prefix) before ROW_RE/GATE_RE matching. Verified — the same job now parses the full missed-lines table.

Lesson: any tool parsing `gh run view --log` output must strip the 3-field tab prefix; step names are not single tokens.

## pr_rebuild lane drops post-DIRTY fixes — re-verify after every rebuild

PR #3640 (meta-community-replies) failed `test` on a stale expectation: `test_ig_non_like_skips` expected `ig: comment not auto-acted`, but the new reply lane returns `ig comment reply missing reply_to_comment` for comment acts without meta_data.reply_to_comment (same skip semantics — comments route through the reply lane first). I merged master + pushed the test fix to the branch, then the pr_rebuild lane closed #3640 DIRTY and replayed the file diff as #3642 — WITHOUT my merge commit, so the stale test came back. Pushed the same one-line fix onto feat/meta-community-replies-rebuilt (cd313971c).

Rule: when a PR you fixed goes DIRTY and gets rebuilt, re-check your fix survived — rebuilds replay the PR's own file list, not merge commits from other agents.

## #3625 conflict resolution pattern

add/add conflict on `comment-autoreply-ops/SKILL.md` (both .cursor and .devin mirrors): the rebuilt docs PR #3632 had already landed the superset version (covers comment_autoreply_sweep AND social_community lanes). Resolution: take theirs on doc-file add/add conflicts when master already landed the same skill — master's version is canonical.

## State at write

- Open+armed: #3625, #3628, #3642 — zero real failures, all waiting on the merge treadmill.
- ~15 PRs landed in the ~90-min watch window; fleet sessions running parallel merges.
- Working-tree edits can vanish under the dw-auto stash cycle around `git pull` — re-apply and commit promptly rather than leaving fixes dirty.
