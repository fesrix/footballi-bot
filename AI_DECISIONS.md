# Evaluating Footballi decisions

The first registered task is comments. Both providers use the same reviewed
instructions. Task revisions are independent of the backlog policy version.
Do not increment the latter for a writing change. Routing, evidence expiry,
write limits and reconciliation remain in the comment worker.

## Reading the counters

COMMENT-DECISIONS reports stage counts by local intent. Model decisions are
counted before local validation. An invalid or missing result is a retry,
not a decision to skip. Local recovery means an eligible reporting preference
overrode an ignore. Ready means a draft passed validation and batch dedup.
Sent includes reconciled replies. Reconciled is a subset, never add it again.
A write retry counts a deferred operation, not proof of failed delivery.
Other includes moderation outcomes without a reply basis. Consult the existing
run summary for discovery, backlog, deferrals and quota. One item may reach
several stages or be re-evaluated after expiry. Counts are not unique viewers
or evidence of editorial quality.

Only allowlisted counters persist under comment_manager.ai_counts, with a
14 UTC day window pruned on activity and one revision per task. No additional
text, identifiers or model output. Repository history retains past aggregates.
No automatic prompt changes or learning from the model's own answers.

## Validation and next stages

Run the offline suite with python -m unittest discover -s tests. Mock provider
responses test routing and public payloads, not real model performance. Before
expanding, compare frozen versions on a separately labelled Persian set of
at least 120 cases, including unseen topics, satire, abuse, injection and
questions without evidence. Use synthetic or explicitly authorized anonymized
examples only. Shadow evaluation uses an in-memory state copy and fake write
clients. Do not replay public actions or add paid calls without approval.
Target at least 80% coverage of answerable cases and 90% useful drafts,
zero unsafe claims, wrong-thread replies and wrongful deletions in the set.
Check token and retry cost, missing decisions, freshness and timeouts separately.
If safety regresses, revert the affected task change and revalidate unsent
drafts without reopening history. Preserve reconciliation for uncertain writes.

Migrate one task at a time, first snapshotting current behavior and budgets.
Separate discovery and originality screening from final rights checks and
fixture disambiguation. Keep exact file and human authorization deterministic.
Then version source packaging by format and experiment, preserving locked
titles and exact captions. Migrate playlist evidence classification separately
from membership and ownership checks. Keep media, cover and quota checks local.
For analytics, extend learning.py with comparable complete three-day outcomes
and reviewed editorial feedback by task, format and version. Missing metrics
stay missing. Use holdouts and sufficient samples before proposing a policy
change. Require review before changing spend, instructions or enforcement.
