---
name: test-driven-development
description: Use for Footballi bug fixes, features, refactors and behavior changes to reproduce failures with offline tests, write the smallest safe implementation, and verify the full suite.
---

# Test-Driven Development (TDD)

**Adapted for Footballi.** Based on [obra/superpowers test-driven-development](https://github.com/obra/superpowers/blob/22f0b463e7a5e579904dd6211a520321035526f7/skills/test-driven-development/SKILL.md), pinned revision `22f0b463e7a5e579904dd6211a520321035526f7`. Copyright (c) 2025 Jesse Vincent; [MIT license and notice](../LICENSE.superpowers.md). The adaptation uses the project's Python tests, preserves existing work, and replaces upstream destructive reset instructions and blanket process requirements with safe isolated verification.

## Red → green → refactor

For new behavior, start with a test that describes the user-visible contract before changing implementation. Read [Writing Good Tests](writing-good-tests.md) when writing or changing a test.

### Red: reproduce the bug

- Trace the actual path used by the bot from source discovery and Telegram/editorial approval to the publication or other relevant boundary. Identify which existing safeguards must remain unchanged.
- Add a focused regression test with synthetic, independently checked inputs and expectations. Prefer the exact entry point or a behavior-level helper plus entry-point coverage.
- Run the test against the existing implementation in an isolated local worktree. Check that it fails for the intended behavioral reason, not missing dependencies, a typo, bad fixture or a real network request.
- If existing work already contains the fix, preserve it. Where feasible, reproduce the test against an independently checked clean baseline in a separate worktree. If red cannot safely be demonstrated, document this limitation and add a meaningful green characterization or regression test. Do not remove, revert, discard or rewrite existing work to force a red result.

### Green: smallest safe change

- Implement only the behavior needed to pass the test and satisfy the requested scope. Avoid unrelated refactors or weakening safeguards to obtain green.
- Run the same focused test. Inspect the real result, and add regression examples for relevant boundary cases.
- Run the full existing offline Python suite after the focused tests. Report any failures, including unrelated or pre-existing ones. Keep implementation and tests together in the local review deliverable.

### Refactor, if needed

Only refactor within scope, when behavior is covered. Re-run affected tests and the full suite after the final code changes. Prefer a small shared helper over repeated logic in discovery, review and the final payload when they enforce the same contract.

## Footballi test boundaries

Use the existing test modules and fixtures (such as `tests/test_complete_metadata.py`, `tests/test_editorial_description.py`, `tests/test_source_metadata_gate.py`, and `tests/telegram_fixtures.py`). Keep the real source/approval/metadata logic under test; substitute external HTTP/model/Telegram/YouTube clients, time, and media I/O only as required. Use synthetic Persian source facts, temporary files and independently computed expected results, not captured private captions, real identifiers, credentials or production state.

For a metadata regression, cover relevant cases, not merely two reported strings:

- Meaningful official facts, multiple sports or editorial genres, long or multiline captions, and sparse/promotional source material;
- Model unavailable, malformed/refusing, supported response and unsupported added names, scores, quotes, comparisons, negation or uncertainty;
- Telegram proposal and actual mocked final insert payload (including older queued review cards);
- Approved exact-file and source identity, rights, deduplication, programme policy, manual locks, title size, source link/markers, hashtags and source-thumbnail path, as applicable.

Do not require every example for unrelated tasks. For non-metadata changes, test the real user-facing boundary of the changed path and its relevant failure modes.

Run the existing Python test commands in an isolated local worktree using the installed environment:

```bash
python -m unittest discover -s tests -p 'test_complete_metadata.py'
python -m unittest discover -s tests
```

The first command is an example for metadata; choose the relevant test file. Remove live service credentials from the test environment and ensure external calls are mocked or disabled. Never exercise production publication, comments, Telegram, provider, OAuth, live downloads, or thumbnail repair through a test. Do not add test-only methods to production code; place fixtures and cleanup in tests. Do not install packages or change project/global settings as a side effect of this skill.

## Completion

Use [verification-before-completion](../verification-before-completion/SKILL.md) to distinguish observed red/green results, the final full offline suite, CI and actual live behavior. Report missing verification instead of inventing evidence. This skill does not authorize PRs, pushes, merges, deployments or other external actions; follow the user's separate authorization and repository safeguards.
