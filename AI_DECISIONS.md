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

## Offline outcome report

Run `python -B ai_outcomes.py` in a checkout with the existing
`uploaded_matches.json`. The command prints only aggregate JSON. It has no
API client, provider request, scheduler, state write or publication action.
It reconstructs a bounded view from existing durable checkpoints, so a rerun
does not append events. No new historical data store is needed.

* **comments.v3** reads allowlisted stage counts from the last 14 UTC days.
  An empty map means no usable counters. Sent is a delivery outcome, never
  a judgement that the reply was helpful.
* **editorial.v1** describes ordinary private cards decided within 90 days.
  Check card identity, generation, message and exact digest. For published
  cards, revalidate the saved rights attestation as it stood before the
  terminal status change, and require matching upload route, source and time.
  Count structurally valid declines separately. They carry no model rating
  or verified explanation. This trusts the existing authenticated checkpoint
  writer and does not independently authenticate historical users. Manual,
  preview, trusted, ambiguous and conflicting records cannot train a policy.
* **first_three_days** joins only matched publications with complete YouTube
  Analytics metrics for the Pacific publication day and next two days. Require
  fresh channel coverage and reject conflicting row dates. Historical first
  windows can exist without a rolling row end. No replacement with lifetime
  totals. Less than five samples yields a count only. Pilot subsets overlap
  format totals. Assignment, selection and fallback describe recorded paths,
  not model provenance, causal effects or recommendations. Never sum those
  subsets into totals again. Exclusions at different stages have different
  denominators.

The curator, fixture and playlist prompts are registered as revision 1 with
byte parity tests at both provider boundaries. Their version numbers do not
retroactively label old decisions. Keep dynamic packaging and originality
instructions local until all conditional branches have paired payload tests.
Future labelled feedback needs a separately reviewed, authenticated decision
linked to the relevant task and revision. Never infer a rating from a file
approval, engagement counts, or the model's own output.

## Comment provider diagnostics

Version 3 pairs actions and reasons in one allowlisted decision string. The
previous explicit action and reason format still passes through its validator.
Never infer a decision from free text. Each batch uses at most one request per
configured model, passing only unresolved opaque keys onward. A full set of
invalid mapped decisions for two or more items pauses that model for this run.
A transient timeout or 503 does not. The 36-second batch admission deadline
bounds new attempts. Requests timeouts are connect/read inactivity limits, not
a hard wall-clock kill. Existing outer workflow and review deadlines still apply.

A retry-led batch takes up to four items on its next due review. Existing pass
and output-token caps remain. Smaller groups can repeat prompt overhead, so
compare requests per resolved comment as well as retries. No price ranking is
inferred from model names. The revision starts new aggregate stage counters.
Provider errors and unresolved counts overlap across attempts. Do not add them
to terminal dispositions or interpret sent counts as quality labels.

## Controlled review, revision 1

Run `python -B outcome_guidance.py` from a trusted offline checkout. Record
the revision and report date for review. The command reads the current
uploaded_matches.json snapshot, prints aggregates and has no production consumer.
It does not load a model, submit examples, or update learning preferences.

* Private Telegram file decisions expire after 90 days. An exact title override
  is counted separately on the verified approval. The saved title lacks an
  independent correction time and prompt revision, so even five overrides
  cannot rate the current prompt. Declines are dispositions only.
* For the historical packaging pilot, require a unique verified approval,
  file, publication and official source join, a matching deterministic arm,
  a fresh closed analytics period on both snapshot and row, and complete
  first-three-Pacific-day metrics with positive exposure. Keep source fallbacks
  in their assigned treatment. Recorded versions identify the assignment,
  not proof of model execution. No comparison across experiments or routes.
* Compare medians within each Pacific release day and duration band (under 5,
  5 to under 15, or 15+ minutes). Require at least five days with both arms
  in that band. Only unanimous direction on views and average percentage
  viewed merits an independent replication check. A single mixed day or tie
  abstains. This exploratory screen cannot adjust for audience, release hour,
  topic, missing outcomes or changes to production during a pilot. Never
  label a video wrong from performance or use the report to switch policy.
* Current-version comment stage counters expire after 14 UTC days. Provider
  errors are only in runtime diagnostics. Unknown error counts remain null.
  Stage counts cannot reconstruct unique reviews or quality labels.

A reviewer should reproduce any signal on a disjoint later set of matched
release days before considering a separately authorized experiment. Do not
pool overlapping snapshots. Real prompt-quality comparisons would require
separately approved labels bound to the task, revision and decision time.

## Reviewing comments.v4

The provider contract stays at the v3 wire shape. Use the v4 histogram for
new review events only. The active histogram rotates on the first new count,
without reopening old comments. For each insufficient_reply_quality event,
one draft_* counter records the first failing check. These overlap, so do
not add them together. A missing or mismatched anchor concerns the exact
shared words. A blocked mechanism or reporting scope means the relevant
specialized gate did not accept the draft. A provider outage, missing fact,
nested thread, batch duplicate and unconfirmed write remain separate stages.

Compare valid model_reply proposals with ready and sent by intent. Review
whether missing anchors decrease alongside unchanged safety on held-out
criticism, irony and missing-fact examples. Never treat more posts as proof
of quality. No draft regeneration request or new provider is used.

## Reviewing comments.v5

Count draft_equivalent_anchor as a subset of accepted drafts before batch
deduplication. It records a whole viewer term paired with a reviewed
football equivalent and a relevant detail in a general explanation.
It does not confirm delivery. Check ready, duplicate and sent separately.
The active histogram rotates with this revision. No backlog policy change.

The synthetic runner cases in test_comment_football_terms.py intentionally
target this failure. They measure local acceptance for supplied proposals,
not provider judgment, how many viewers warranted replies, or live quality.
Evaluate future missed questions separately from draft rejections. Do not
infer that a recorded mismatch would have been safe to publish.
