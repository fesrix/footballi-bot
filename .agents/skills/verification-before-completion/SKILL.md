---
name: verification-before-completion
description: Use before reporting a Footballi change fixed, complete, tested, reviewed, or deployed; obtain current evidence at the relevant boundary and distinguish local verification from CI and actual publication.
---

# Verification Before Completion

**Adapted for Footballi.** Based on [obra/superpowers verification-before-completion](https://github.com/obra/superpowers/blob/22f0b463e7a5e579904dd6211a520321035526f7/skills/verification-before-completion/SKILL.md), pinned revision `22f0b463e7a5e579904dd6211a520321035526f7`. Copyright (c) 2025 Jesse Vincent; [MIT license and notice](../LICENSE.superpowers.md). This adaptation adds Footballi's offline verification boundaries and replaces upstream instructions that could alter existing work or imply authorization for external actions.

## Evidence before claims

Before making a completion or correctness claim:

1. Identify the exact behavior, requirement, or revision being claimed and the observation that would establish it.
2. Run the appropriate verification on the final candidate revision in an isolated, disposable test environment, with external boundaries faked. If the task is documentation-only, check applicable document structure, references, and consumer discovery instead.
3. Inspect the command output and exit status, including test counts, failed/skipped tests, warnings relevant to the claim, and unexpected changes to tracked state.
4. Compare the observed outcome with the requirement. Correct failures within the authorized scope, or report them explicitly; do not treat absence of evidence as success.
5. Report the observed result, command, revision, and material limits. Do not promote an earlier result to proof for a subsequently changed revision.

## Footballi verification ladder

| Claim | Evidence needed |
| --- | --- |
| Regression reproduced | A focused test or controlled replay of the prior behavior, with a known expected failure |
| Corrected metadata | Actual proposal formatter and final publication preparation with a synthetic source, mocked model, and mocked YouTube insert; inspect the submitted snippet |
| Approval and rights safeguards preserved | Exact-file hash, approval, duplicate, rights and relevant negative cases still behave as required |
| Offline suite passed | Fresh complete suite output with exit status and pass/fail/skip count |
| CI passed | Completed checks associated with the exact reviewed commit, not a check from another revision |
| Live behavior verified | Separately authorized and observed actual production execution; offline mocks and CI do not establish this |
| Project skill discovered | The Codex consumer lists the skill in a project-scoped context; static file validation alone does not establish discovery |

Use the repository's existing commands from its root when applicable, with an existing Python environment and fixture-only inputs:

```bash
python -m unittest discover -s tests
python footballi_uploader.py --audit-originals-queue
git diff --check
git status --short
```

For a fast focused check, use a relevant existing test filename; for example `python -m unittest discover -s tests -p 'test_complete_metadata.py'`. A focused check is not the full suite.

Run in an isolated local review worktree, without actual tokens, with network/external services mocked or disabled. Inspect test-generated file changes; avoid exposing private state, real source payloads, media or credentials. The queue audit is the dedicated audit option, not the normal publishing entry point. Do not run production upload, thumbnail repair, recovery, comment, Telegram, provider or OAuth actions to prove an offline change. Do not install dependencies, contact external services, create PRs, push, merge or deploy merely because this skill applies. Those require separate authorization where applicable. Do not delete, revert, discard or rewrite existing work to obtain a red/green result; use a clean baseline or other isolated reproduction.

## Review before reporting

- Re-read the requested scope and check each requirement against evidence, including explicit non-goals.
- Inspect the actual diff and test the user-facing entry point, not just a helper. If relying on another worker's result, independently inspect the evidence.
- For Persian title/description changes, check grounded meaning, qualifiers, attribution, limits, old queue entries, fallback, source links and relevant approval checks. Preserve title/description/thumbnail behavior outside the requested scope.
- Treat tests, CI and live results as separate statuses. A missing or intentionally skipped check is not a pass. A known pre-existing failure is still a failure to report.

Example report: “Local offline: 42 tests passed at commit X; mocked final snippet matched the expected Persian title. CI: not run. Live upload: not run. No production changes.” Use real observed counts, never the example count by default.

For test design, see the related [test-driven-development skill](../test-driven-development/SKILL.md). User instructions and repository safety constraints remain controlling; this skill grants no extra permissions.
