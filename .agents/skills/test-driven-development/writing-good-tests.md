# Writing Good Tests

**Adapted for Footballi.** Reference derived from [obra/superpowers writing-good-tests.md](https://github.com/obra/superpowers/blob/22f0b463e7a5e579904dd6211a520321035526f7/skills/test-driven-development/writing-good-tests.md), pinned revision `22f0b463e7a5e579904dd6211a520321035526f7`. Copyright (c) 2025 Jesse Vincent; [MIT license and notice](../LICENSE.superpowers.md). Examples and safety boundaries use Footballi's Python workflow.

## Name the break

Before writing a test, name the production error that it would catch. Good targets include a wrong branch, dropped qualifier, mismatched approval hash, missing duplicate check or malformed final payload. Avoid tests that merely check private implementation details, text in a source file or an intentional configuration value. Derive expected values independently from the fixture, not from the code being tested.

For example, with a synthetic website source of “مربی تیم سپیدار: هنوز نتیجه نهایی مشخص نیست”, a test for an overconfident metadata model should assert that the final submitted title does not turn the uncertainty into a known result and retains a meaningful source-backed title. The expected title should come from the fixture, not a second call to the production formatter.

Use clear test names that indicate the observed behavior, and table-driven subtests where several independent examples test the same contract.

## Exercise the real thing

- Keep formatting, source evidence selection, authorization, rights and publication-preparation functions real when testing their behavior.
- Make the external boundary a fake. Inspect the outgoing `snippet.title`, `snippet.description`, tags and relevant calls on the mocked YouTube insert after calling the real publication entry point. Verify required negative routes never call insert.
- Mock model/HTTP responses with the relevant documented structure and separate success, refusal, timeout and malformed response fixtures. Do not assert only the mock's configured return value.
- Learn necessary side effects before mocking a dependency. Preserve the state transition or validation being tested; mock the network under it rather than the whole decision function.
- When a real local tiny file or local synthetic HTTP fixture will safely exercise behavior, prefer it over elaborate mocks. Never use actual source media solely to test a local change.
- Keep temporary files, cleanup and fixture construction in test utilities. Do not add production methods used only by tests.

An assertion like `insert.assert_not_called()` is useful if non-publication is the contract; asserting that a mocked formatter returned the value supplied when configuring it is not informative.

## Check the test's ability to catch regressions

Mentally vary the implementation: would a test fail if it dropped a source fact, flipped a negation, ignored an incorrect SHA-256, accepted a fabricated score, bypassed a rights check, or submitted an overlong title? If the relevant wrong behavior would pass, improve the assertion or fixture. Do not mutate or roll back existing work for this check; a deliberate real mutation, if appropriate and authorized, belongs only in a separate disposable copy.

For the exact final boundary, inspect an independent expected payload or relevant fields, including source credit and reconciliation marker. Verify that unrelated title, description, thumbnail and hashtag choices remain as intended. Do not require an exact wording match when a documented set of safe alternatives is the intended contract.

## Finish honestly

- Confirm red for the intended reason when feasible and green after the fix.
- Run the applicable focused and full offline suites. Keep failures and skipped checks visible.
- For a skill document, validate layout/frontmatter and relative references; only consumer behavior demonstrates that an agent follows the skill. Do not infer auto-discovery from the file existing.
- No tests may perform real publication or external messages. Do not disclose private source data, state, media or tokens in fixtures or the review artifact.

Return to [Test-Driven Development](SKILL.md) and [Verification Before Completion](../verification-before-completion/SKILL.md).
