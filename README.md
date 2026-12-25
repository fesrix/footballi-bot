# Footballi Bot

**A scheduled Python pipeline for discovering, preparing, and publishing football videos and Shorts to YouTube.**

[![Scheduled publishing workflow](https://github.com/fesrix/footballi-bot/actions/workflows/uploader.yml/badge.svg)](https://github.com/fesrix/footballi-bot/actions/workflows/uploader.yml)

[Workflow runs](https://github.com/fesrix/footballi-bot/actions) · [Pipeline entry point](footballi_uploader.py) · [Growth report](growth_report.md)

## How it works

```mermaid
flowchart LR
    A["Discover candidates"] --> B["Filter and deduplicate"]
    B --> C["Apply upload windows and quota"]
    C --> D["Prepare media and metadata"]
    D --> E["Publish to YouTube"]
    E --> F["Update upload history"]
```

- **Discovery** collects candidates from Footballi and, when configured, Instagram. Persian text normalization and title matching help identify duplicate candidates.
- **Publishing controls** apply separate scheduling and pacing rules for videos and Shorts. The uploader checks its saved history and channel uploads before publishing.
- **Media preparation** uses FFmpeg and FFprobe to handle video and inspect its dimensions. The pipeline also prepares thumbnails, titles, descriptions, and playlist assignments.
- **Operations** include a scheduled Actions run, comment moderation, channel analytics, and a generated growth report.

## Code map

| Area | Entry point |
| --- | --- |
| Candidate discovery and source parsing | [`scrapers.py`](scrapers.py) |
| Queue, quotas, playlists, and publisher | [`footballi_uploader.py`](footballi_uploader.py) |
| FFmpeg, video inspection, and thumbnail preparation | [`media_utils.py`](media_utils.py) |
| AI-assisted ranking and metadata | [`ai_seo.py`](ai_seo.py) |
| Upload windows, pacing, and limits | [`config.py`](config.py) |
| Comment moderation and reporting | [`comment_manager.py`](comment_manager.py), [`analytics.py`](analytics.py), [`growth_report.py`](growth_report.py) |

## Run and operate

The [publisher workflow](.github/workflows/uploader.yml) runs on a 30-minute cron schedule and supports manual dispatch. An individual run can skip publication when the queue, time window, pacing rules, or quota prevents it.

The workflow uses **Python 3.12**, the packages in [`requirements.txt`](requirements.txt), FFmpeg, FFprobe, and Chrome. For local code review, install the Python dependencies with:

```bash
python -m venv .venv
# Activate .venv for your shell before installing dependencies.
python -m pip install -r requirements.txt
```

The workflow reads `YOUTUBE_TOKEN` and `CLIENT_SECRETS` for YouTube authentication, `GEMINI_API_KEY` and `ARVAN_API_KEY` for AI integrations, and `APIFY_TOKEN` for Instagram discovery. Configure credentials through GitHub Actions secrets. Treat manual dispatch and the uploader entry point as live operations when a real channel is connected.

For troubleshooting, start with the job summary and stage logs in the [Actions run](https://github.com/fesrix/footballi-bot/actions/workflows/uploader.yml), then check the [upload history](uploaded_matches.json) for the recorded state.

## Metadata for future uploads

The normal upload path asks the AI to select Persian source-backed copy. It
favors the named person or team and the verified subject in long videos, and
the identifiable moment in Shorts. Descriptions use up to two supplied context
sentences that add to the headline. When the downloader has the exact
Footballi website video, the same-ID editorial description takes precedence
over its generic page blurb. Source credit still comes from the uploader.
The uploader retains complete source headlines, including captions from
Instagram, and defers an upload if the final title is still incomplete.
If selected copy has no prose, it adds supported source context or a plain
source attribution before the existing credit, hashtags, and approval marker.

The AI selects up to two visible topic hashtags for long videos or one for
Shorts. The uploader adds the Footballi brand hashtag and adds `#Shorts` only
for the verified Short format. Hidden YouTube tags use a separate list. If a
provider is unavailable or returns an unsupported selection, the usual fallback
providers or deterministic source choices keep the upload path moving.

## Approved large-video retries

The regular queue keeps its 105-second per-source download limit. A retry for
an already-approved Footballi website video can move to a separate stage when
the CDN confirms a size of at least 48 MiB using a strong ETag. The stage runs
after the ordinary queue, comments, playlists, and digest. When the optional
owner-enabled Dropbox Basic handoff is available, approved exact files are
checked for cache hits before any late-stage origin transfer. Up to three
cached files can be verified and published in one run; at most six eligible
cache lookups and one fallback origin transfer are attempted. A cache miss or
unavailable storage does not prevent normal retry. The original source,
approval, rate-limit and quota checks still apply. If no approved origin is
ready, the worker can review up to three due official website files within
the same 28-minute transfer budget.

Transfers accept 48 MiB through 1 GiB, reserve 256 MiB of free disk beyond the
file size, and allow up to 48 requests in 28 minutes. An interrupted response
can resume from the last written byte using the same ETag. An ignored range,
changed validator, unexpected range, or encoding aborts the transfer.
Publishing then uses the normal queue to check the approval hash, audio,
dimensions, duration, duplicates, publication timing, and quota.

Partial transfers live only in the current runner's temporary directory; a fresh
runner starts a new source transfer at byte zero. Complete approved-review
handoff files may be temporarily encrypted in the dedicated owner-enabled
Dropbox Basic App Folder (1 GB aggregate cap, 500 MB free-space reserve, 24-hour
reuse TTL, up to three operations within 48 requests and 90 seconds per worker).
No transfer files or raw approval state are saved as GitHub Actions artifacts or
cache entries. The existing Git state save and
Telegram checkpoint are still used for bot state. A run that reaches the late
stage may occupy the serialized workflow for longer than one half-hour slot,
so a later scheduled run can wait even though the current run's ordinary
queue and comments have already finished.

## Renew YouTube access

If Google returns `invalid_grant`, authorize the bot again from a computer
using the **Desktop app** OAuth client JSON from the Google Cloud project that
has YouTube Data API and YouTube Analytics API enabled.

```powershell
python renew_youtube_oauth.py "C:\path\to\client_secret.json" --channel-id UCPGCQK4sFYpENqfP_ssCtoQ
```

Sign in as the channel owner in the browser and grant all requested scopes.
The script verifies token refresh and the expected channel before saving a
temporary JSON file outside the repository. Paste that file's contents into
the GitHub Actions secret `YOUTUBE_TOKEN`, then delete the temporary file.
Keep the OAuth client JSON and temporary token file out of source control.

Check the OAuth app's publishing status if this recurs weekly. Google
[expires refresh tokens after seven days](https://developers.google.com/identity/protocols/oauth2#expiration)
for external apps in Testing when using these scopes.

# Emergency editorial approvals

Originals-only publishing is active by default. Set the GitHub Actions
repository variable `FOOTBALLI_ORIGINALS_ONLY=false` only after explicitly
resuming ordinary uploads. The separate programme hold has its own setting.

### Telegram review

Create a dedicated bot in [BotFather](https://t.me/BotFather) and send it
`/start` from the reviewer's private chat. Configure `TELEGRAM_BOT_TOKEN` and
the reviewer's numeric Telegram user ID as `TELEGRAM_REVIEWER_ID` in the
repository's GitHub Actions secrets. Use a bot without an active webhook or
another update consumer. Keep the token out of chat, commits, and logs.

With originals-only mode active, each run discovers media and sends up to
ten review cards within its time budget. Outstanding cards stay open
between runs. The reply keyboard shows recent cards, and every new card
includes copyable decision commands that work even after it leaves the keyboard.
AI screening warnings are included in the card. Approve only when Footballi produced the video
and holds permission to publish its picture and sound on YouTube. A decision
from the configured owner's private chat is final for the reviewed source
and exact file. When generated metadata conflicts with the editorial screening,
the uploader uses the original source copy. A different file requires a fresh
decision. The separate programme hold, duplicate checks, media checks, and
YouTube limits still apply. Rejecting a card removes that source from automatic
consideration. Current status and the YouTube URL are added to the original card.

Fresh episodes of Footballi's Videocast and Posht-e Khat publish automatically
when the official source identifies the programme and the exact file passes
the media checks. Broadcast and programme exclusions still apply to discovery.

To request direct publication, send a single HTTPS Footballi video-page link
to the bot's private chat. Sending the link attests that you have checked
the publication rights for its picture and sound. This route can override
content exclusions and an earlier Telegram rejection for that source.
The next run verifies the official source and exact file, runs media and
duplicate checks, and generates the title and description. Results are
sent as replies to the link message.

For near-duplicate titles, clearly different club pairings are not blocked
just for similar wording. In ambiguous cases with two identifiable clubs
per title, the existing Gemini/Arvan setup may confirm that both titles are
actually about different matches. Missing or inconclusive AI results do not
override the duplicate check. An owner can resend a link after a title-only
skip; source/file checks and the exact-file publication checks still apply.

To test on the live schedule, set the repository variable
`FOOTBALLI_TELEGRAM_PREVIEW_ONLY=true` before configuring the secrets.
Wait for a card and click a button, then confirm the result on the following
run. Preview approvals cannot authorize publication. Remove the variable
to resume publication and review the new production cards.

### Editorial approval file

Editorial clearance can also be entered in `approved_originals.json`. The
object keys are official Footballi video or Instagram post URLs. Each record
requires a non-empty `production_evidence` describing how the production and
rights were verified, boolean `visual_rights_confirmed` and
`audio_rights_confirmed` set to `true`, and the 64-character `sha256` of the
exact file the bot will upload. Recovery requires the hash of the recovered
output. Keep private evidence and credentials out of the repository. Use the
existing Gemini credential for the AI evidence review.

Run `python footballi_uploader.py --audit-originals-queue` to review the
queue without touching YouTube or writing state. The SHA-256 and AI checks
run on the actual upload path after file retrieval.

## Persian packaging pilot

The pilot runs for up to eight weeks. To start it after the workflow dry run passes,
set the repository variables `FOOTBALLI_PACKAGING_PILOT=true` and
`FOOTBALLI_PACKAGING_START=YYYY-MM-DD` using the Tehran start date. Turning the
flag off restores the existing packaging path for future uploads. Routine regular
videos get a stable control or treatment assignment by source ID. Shorts,
priority uploads, and direct-link requests follow their existing routes.

Keep the first-24-hour Studio measurements on a private machine. In Studio,
use Advanced Mode → First 24 hours video performance for the pilot uploads.
Save the selected data as an English-language table or enter it in a UTF-8 CSV
with `video_id,views,impressions,ctr` as the header. Use the actual 11-character
YouTube ID, enter CTR in percentage points, and leave metrics blank when Studio
doesn't show them. Include only completed first-24-hour windows.

```powershell
python packaging_report.py --start YYYY-MM-DD --studio-first-day "C:\private\footballi-first-day.csv"
```

Add `--sync-complete-days` with the existing authorized `YOUTUBE_TOKEN` in the
local environment to add Analytics API results for the first 3 and 7 complete
Pacific calendar days after the publication date. This is a private read-only
report run. It prints aggregate results and does not edit the bot state. Keep
the Studio export and pilot analytics outside this public repository.

Review after at least four weeks and 20 completed first-day observations per arm.
The first-day target is a 15% lift in median views. Also check seven-day watch
minutes, retention within duration groups, category coverage, thumbnail outcomes,
and results with the top two uploads removed. Missing metrics have their own
sample counts. If the result is inconclusive after eight weeks, the pilot ends
with the existing prompt as the default. Queue ranking, alternate thumbnails,
and Shorts opening edits are separate experiments.

## Six-video Persian title trial

Preview a proposed title locally using the exact headline from the official
Footballi page. This command uses no credentials, network, or bot state.

```bash
python packaging_pilot.py 'واکنش سرمربی فرد البرز به تساوی ۳-۳ مقابل مس رفسنجان'
```

The trial defaults to off. To prepare it for a later run, choose six upcoming
official Footballi videos with comparable topics, durations, and publication
times. Review each preview against its source. If approved to start the trial,
set `FOOTBALLI_TITLE_PILOT_SOURCES` to the six space-separated source IDs
(`footballi:<numeric-id>`), then set `FOOTBALLI_TITLE_PILOT=true`. The bot freezes
the roster at the first eligible upload attempt and assigns three IDs to each
arm using a stable hash. Only regular long videos on the ordinary Telegram
approval route are eligible. Ineligible or unpublished sources leave gaps.

Controls use ordinary metadata. Treatment uses the same description, tags, and
upload path, with a source-grounded title where one passes the checks. The older
packaging test is bypassed for the six enrolled uploads. The bot records arm,
variant, and whether the proposed title was applied. A treatment fallback
stays in the treatment arm. Turning the title flag off stops new trial
assignments.

The optional weekly digest includes arm, variant, publication time, Browse
and Home impressions and CTR, and all-source watch minutes for trial uploads
from its two reporting weeks. Compare the publication date and following two
Pacific dates for every upload. Publication day is partial, so compare similar
Pacific publication times. Use Browse CTR with its impressions and check watch
minutes alongside it. Compare the same traffic source for reach, flag unmatched
topics or durations, and keep unavailable metrics as missing. The six uploads
are a feasibility check.

## Six-video Persian description trial

The description trial defaults to off. Choose six upcoming, comparable regular
long videos from Footballi's site that will use the usual Telegram approval
route. Preview using the exact official page headline and description, and
supply the expected final title when available.

```bash
python packaging_pilot.py 'واکنش سرمربی فرد البرز به تساوی' \
  --source-description 'این مصاحبه پس از پایان بازی در ورزشگاه انقلاب کرج ضبط شد.'
```

After approval to start, set `FOOTBALLI_DESCRIPTION_PILOT_SOURCES` to the six
space-separated `footballi:<numeric-id>` values and set
`FOOTBALLI_DESCRIPTION_PILOT=true`. The bot freezes the roster at the first
eligible upload attempt and assigns three stable controls and three treatments.
Run only one of the title and description trials at a time. When both flags
are on, enrollment pauses for both. Their configured and frozen rosters must
use different source IDs. An overlap blocks enrollment for the selected trial.

The six enrolled videos use ordinary title and tag generation, with the older
combined packaging pilot bypassed for those uploads. Controls retain the
ordinary description. Treatment copies one or two complete Persian
sentences from the official source when they add context to the headline.
Source credit and the Telegram approval marker follow the copied text. If the
official copy is missing, redundant, truncated, ambiguous, or fails the
publication checks, the usual description is used and the reason is recorded.
A fallback stays in its assigned arm. The digest shows the description arm
and outcome with the same per-video reporting windows and missing-value rules
as for the title trial.

## Smart playlists

The scheduled workflow defaults to `FOOTBALLI_DYNAMIC_PLAYLISTS=report`.
It verifies public uploads, scans the complete channel archive in pages,
classifies fresh and existing videos, and writes proposals to the growth report.
Use **Scan and report smart playlist proposals without modifying YouTube**
on a manual workflow run to run this stage without publishing, updating
comments, or running the old playlist curator.

Set the repository variable `FOOTBALLI_DYNAMIC_PLAYLISTS=auto` to apply
confirmed memberships and create eligible playlists as the archive scan
progresses. For a manual run that only applies smart playlist changes, select
**Apply smart playlist changes only**. Requests with both smart playlist
options selected use report mode.

The smart stage attempts up to six additions per Tehran day and reserves at
most one new playlist per Tehran week. It seeds a new playlist privately before
publishing it, and resumes incomplete work on a later run. Existing playlists
are reused when equivalent. To pause smart writes, set the variable to
`report`. Use `off` to skip this stage entirely.

Compare playlist views and watch time in Studio after 28 days. The report
lists the new public playlists and shows additions and outstanding work.


## Weekly long-video digest on Telegram

Set the GitHub Actions repository variable `FOOTBALLI_TELEGRAM_WEEKLY_REPORT` to
`true` to enable it. It uses the existing Telegram bot and private
`TELEGRAM_REVIEWER_ID`; no new token or destination is needed. It runs after
9 a.m. Tehran time on the first normal scheduled run each week. Preview mode
suppresses it. The workflow never changes videos, titles, or thumbnails for
this report.

Enable **YouTube Reporting API** in the Google Cloud project for the existing
`YOUTUBE_TOKEN` if it isn't already enabled. The first enabled run can request
YouTube's Reach Combined report; CSVs may take up to 48 hours to start
appearing. The digest waits for measured Browse impressions and CTR, shows
other unavailable figures as `n/a`, and compares the
first three Pacific reporting days across adjacent long-video upload weeks.
Browse includes all Browse features; the narrower Home line reflects
YouTube's `what-to-watch` detail when available. Shorts are excluded.

### Grounded YouTube comment replies
The existing Gemini/Arvan route receives the comment, its video metadata and
only directly relevant, dated evidence from Footballi's public news/score page.
Final scores and attributed headlines are rendered from the selected record;
model-written scores or transfer claims are not used. If a date, match or
headline cannot be matched, it skips the factual reply. This feed is bounded to
recent results and articles, not a complete fixture or player database.

Conversational replies need a specific point from the viewer's comment and an
unambiguous tone. Sarcasm and friendly banter are not taken as literal praise or
moderation violations. Direct top-level questions about AI get an honest answer
when eligible. Replies inside a thread are still moderated, but the bot does
not post their answers beneath the wrong top-level comment. Moderation
and prior-reply checks are retained; stale unsent drafts are reviewed again
rather than posted unchanged.

The bot budgets up to 50 comment write attempts per Pacific day, with the
last 10 available for replies only (a maximum of 40 moderation writes). Unused
moderation capacity can still be spent on replies. The per-run reply cap is
12 and the ordinary AI review pass still evaluates up to 96 comments in
batches. At the daily write cap, discovery and the queue are preserved but
the bot does not spend model calls drafting replies it cannot send.

### Controlled archive playlist review

The **Archive playlist review** workflow uses its own concurrency group.
Scheduled runs remain inactive until `FOOTBALLI_ARCHIVE_PLAYLISTS_MODE` is set
to `report` or `maintain`. Dispatch `report` from main first to verify the
existing `YOUTUBE_TOKEN` can read the official channel and see the manifest's
membership gaps and ambiguous destinations. Report has read-only repository
permissions, reads the isolated checkpoint if present, and creates no
checkpoint or AI request.

After reviewing the output, set `FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES=true`.
Allow any already-running older playlist writer to finish before the first
apply. Dispatch `manifest` from main to apply the reviewed entries in
`approved_archive_playlists.json`; repeats are safe after verified outcomes.
Select `maintain` for periodic additions to existing approved destinations.
With an existing AI key, maintenance can classify ambiguous, evidenced titles
within its one-call budget. Legacy dynamic routing retains unrelated targets
and defers the archive destinations while the write guard is enabled. The
archive runner will also defer a destination already registered by the
uploader's static playlist routes.

The first write creates the `archive-playlists-state` branch with the intent
checkpoint. The workflow token must be permitted to create and fast-forward
that ref. Each checkpoint compares the prior ref before proceeding. A proven
rejection allows independent work; an uncertain outcome is read back and
held until verified. Inspect both the playlist and the checkpoint before
resolving a pending intent manually.
