# Optional synthetic Dropbox check

Keep FOOTBALLI_DROPBOX_LIVE unset. This separate workflow runs only on manual dispatch from main. It has read-only repository access and never invokes the publisher. No credentials or Dropbox requests are needed for the offline suite.

## After separate owner consent only

1. Confirm eligibility under the [developer terms](https://www.dropbox.com/developers/reference/tos), Basic, a dedicated empty App Folder, no trial or billing, and at least 1.5 GB free. Confirm account_info.read, files.metadata.read, files.content.read and files.content.write only.
2. On the owner's private machine, use the reviewed bootstrap_dropbox.py PKCE helper. On Windows without gh, install PyNaCl in a local virtual environment and run the helper with --no-gh. Enter a temporary fine-grained token for this repository alone with Secrets read/write in the hidden prompt, authorize Dropbox in the local browser, and paste the single-use code only in the hidden terminal prompt. SAVE stores FOOTBALLI_DROPBOX_BUNDLE as an Actions secret. Revoke the temporary GitHub token. Never send credentials through chat, arguments, files or logs. Do not replace an existing bundle.
3. Only after approval for the external test, set FOOTBALLI_DROPBOX_BENCHMARK_SHA to the reviewed 40-character current main SHA. In Actions choose Synthetic Dropbox check, main, tick consent and run once. Remove the benchmark variable immediately after the run. New pushes require renewed SHA selection. Do not enable production.
4. Inspect both elapsed times, SHA match, one simulated source GET and confirmed removal from the active folder. A miss or timeout regenerates the sample locally and fails the check. If interrupted, throttled or cleanup is unconfirmed, inspect the dedicated folder before any new test. Respect Retry-After. No automatic repeat. Deletion may be deferred or require owner intervention after an outage. Production rejects reuse at 24 hours. This does not guarantee physical erasure. [Dropbox Basic normally retains deleted files for 30 days](https://help.dropbox.com/delete-restore/data-retention-policy).

## Decision rule

One 209,000,000-byte synthetic sample per run. Existing files or insufficient headroom prevent starting. No 606 MB mode in this version. This diagnostic has a 240-second overall timer with a 270-second outer stop. Production still allows 60 seconds per operation and 90 seconds per worker, including maintenance. Save and restore normally happen on different runs. Do not enable based on a single fast result. Require repeated separately approved measurements with both legs comfortably below 60 seconds (target 45 seconds), exact bytes, successful cleanup, and total overhead well below the avoided second source download (294 seconds in the 209 MB baseline). If slow, leave disabled and consider a smaller eligibility cap before any timeout change.

At 28 Mbps, 209 MB takes at least 59.7 seconds per leg. At 81 Mbps, 606 MB takes at least 59.9 seconds per leg. Neither leaves useful overhead. A 45-second target requires at least 37.2 and 107.8 Mbps respectively before protocol overhead. Do not extrapolate a 209 MB result to 606 MB.
