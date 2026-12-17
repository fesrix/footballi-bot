import hashlib
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests
from googleapiclient.errors import HttpError
from httplib2 import Response

import dynamic_playlists as smart


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
TODAY = NOW.date()
GROUP = ("ملوان", "", "")
IDS = [f"Video{i:06}" for i in range(10)]


def video(day, title="ملوان"):
    return {"title": title, "published_at": day.isoformat()}


def playlist(pid, title, *, privacy="public", description=""):
    return {"id": pid, "snippet": {"title": title, "description": description},
            "status": {"privacyStatus": privacy}}


class ClassificationTests(unittest.TestCase):
    def test_archive_review_covers_an_already_throttled_video(self):
        source = "باورنکردنی"
        title = "جزئیات وام ۴ میلیون دلاری هلدینگ به باشگاه استقلال"
        review = {"title_sha256": hashlib.sha256(f"{source}\n{title}".encode()).hexdigest(),
                  "clubs": ["استقلال"], "topic": "other"}
        state = {"published_metadata": {IDS[0]: {"source_title": source}}}
        dynamic = {"videos": {IDS[0]: video(NOW, title)}, "started_at": NOW.isoformat(),
                   "daily": {"classified_attempts": 96}}
        with patch.object(smart, "load_archive_review", return_value={IDS[0]: review}), \
             patch.object(smart, "request_classification") as model:
            self.assertEqual(smart.classify_videos(state, dynamic, TODAY.isoformat(), Mock()), "ready")
            model.assert_not_called()
        self.assertEqual(dynamic["videos"][IDS[0]]["classification"]["clubs"], ["استقلال"])
        self.assertIsNone(smart.reviewed_decision({"title": source, "fixture_teams": ""}, "عنوان تازه", review))

    def test_classifier_uses_arvan_if_gemini_returns_unavailable(self):
        unavailable = requests.Response()
        unavailable.status_code = 503
        secondary = Mock()
        secondary.json.return_value = {"choices": [{"message": {"content": '```json\n{"video": {}}\n```'}}]}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "ARVAN_API_KEY": "test-fallback"}), \
             patch.object(smart.requests, "post", side_effect=[unavailable, requests.Timeout(), secondary]) as send:
            self.assertEqual(smart.request_classification([]), {"video": {}})
        self.assertIn("ai.najafivip.ir", send.call_args.args[0])
        self.assertEqual([call.kwargs["json"]["model"] for call in send.call_args_list[1:]],
                         ["GPT-4o-mini", "GPT-4.1-Nano"])
        self.assertTrue(all(not call.kwargs["allow_redirects"] for call in send.call_args_list[1:]))

    def test_complete_club_names_and_evidence(self):
        source = "خلاصه بازی استقلال خوزستان و فولاد خوزستان"
        item = {"title": source, "fixture_teams": "", "allowed_clubs": sorted(smart.clubs_in_text(source))}
        self.assertEqual(item["allowed_clubs"], ["استقلال خوزستان", "فولاد"])
        relevant = {"clubs": ["استقلال خوزستان", "فولاد"], "topic": "highlights", "evidence": source}
        self.assertIsNotNone(smart.validate_classification(item, relevant))
        self.assertIsNone(smart.validate_classification(item, relevant | {"clubs": ["استقلال"]}))
        self.assertIsNone(smart.validate_classification(item, relevant | {"topic": "interview"}))
        self.assertIsNone(smart.validate_classification(item, relevant | {"evidence": "استقلال و فولاد"}))

    def test_inconclusive_rows_are_retried_then_held_out_of_memberships(self):
        state = {}
        dynamic = {"videos": {IDS[0]: video(NOW)}, "started_at": NOW.isoformat(),
                   "daily": {"classified_attempts": 0}}
        bad = {IDS[0]: {"clubs": ["پرسپولیس"], "topic": "other", "evidence": "ملوان"}}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             patch.object(smart, "request_classification", return_value=bad):
            self.assertEqual(smart.classify_videos(state, dynamic, TODAY.isoformat(), Mock()),
                             "invalid_classifications")
            self.assertNotIn("classification", dynamic["videos"][IDS[0]])
            next_day = (TODAY + timedelta(days=1)).isoformat()
            self.assertEqual(smart.classify_videos(state, dynamic, next_day, Mock()), "ready")
        self.assertTrue(dynamic["videos"][IDS[0]]["classification"]["ambiguous"])
        self.assertEqual(smart.group_videos(state, dynamic["videos"]), {})

    def test_club_and_topic_mean_different_playlists_and_shorts_stay_separate(self):
        records = {vid: {"classification": {"clubs": ["ملوان"], "topic": "highlights"}}
                   for vid in IDS[:3]}
        state = {"published_metadata": {IDS[0]: {"format": "main"}, IDS[1]: {"format": "short"}}}
        groups = smart.group_videos(state, records)
        self.assertEqual(groups[GROUP], IDS[:3])
        self.assertEqual(groups[("ملوان", "highlights", "main")], [IDS[0]])
        self.assertEqual(groups[("ملوان", "highlights", "short")], [IDS[1]])
        self.assertNotEqual(smart.definition(("ملوان", "highlights", "main"))[0],
                            smart.definition(("ملوان", "highlights", "short"))[0])

    def test_recent_and_archive_have_independent_demand_gates(self):
        recent = {vid: video(NOW - timedelta(days=i)) for i, vid in enumerate(IDS[:5])}
        archived = {vid: video(NOW - timedelta(days=100 + i)) for i, vid in enumerate(IDS[:8])}
        self.assertEqual(smart.qualification(GROUP, recent, recent, set(IDS[:2]), set(), TODAY)[:2],
                         (5, "recent_demand"))
        self.assertEqual(smart.qualification(GROUP, recent, recent, {IDS[0]}, set(), TODAY)[0], 0)
        recent[IDS[1]] = video(NOW)
        self.assertEqual(smart.qualification(GROUP, recent, recent, set(IDS[:2]), set(), TODAY)[0], 0)
        self.assertEqual(smart.qualification(GROUP, archived, archived, set(), set(IDS[:2]), TODAY)[:2],
                         (8, "archive_demand"))

    def test_existing_team_list_needs_relevance_but_no_analytics(self):
        records = {IDS[0]: {**video(NOW - timedelta(days=180)),
                            "classification": {"clubs": ["ملوان"], "topic": "other"}}}
        _, additions, candidates = smart.proposed_changes(
            {}, {"videos": records}, [playlist("PLexample", "باشگاه فوتبال ملوان بندر انزلی")], TODAY, set(),
        )
        self.assertEqual(additions["PLexample"]["ids"], {IDS[0]})
        self.assertEqual(candidates, [])


class ArchiveAndPublicationTests(unittest.TestCase):
    def setUp(self):
        self.youtube = Mock()
        self.youtube.channels.return_value.list.return_value.execute.return_value = {"items": [{
            "id": smart.CHANNEL_ID, "contentDetails": {"relatedPlaylists": {"uploads": "UUtest"}},
        }]}
        self.youtube.playlists.return_value.list.return_value.execute.return_value = {"items": []}
        self.uploads_page = self.youtube.playlistItems.return_value.list
        self.public_query = self.youtube.videos.return_value.list

    def test_archive_resume_and_public_check(self):
        def ids_page(**kwargs):
            token = kwargs["pageToken"]
            return Mock(**{"execute.return_value": {
                "items": [{"contentDetails": {"videoId": vid}} for vid in (IDS[:2] if not token else IDS[2:3])],
                **({"nextPageToken": "archive-page"} if not token else {}),
            }})

        def verify(**kwargs):
            return Mock(**{"execute.return_value": {"items": [{
                "id": vid, "snippet": {"title": "ملوان", "publishedAt": NOW.isoformat()},
                "status": {"privacyStatus": "private" if vid == IDS[1] else "public"},
            } for vid in kwargs["id"].split(",")]}})

        self.uploads_page.side_effect = ids_page
        self.public_query.side_effect = verify
        state = {}
        smart.refresh_archive(self.youtube, "UUtest", state, TODAY, Mock())
        self.assertEqual(state["scan"]["cursor"], "archive-page")
        smart.refresh_archive(self.youtube, "UUtest", state, TODAY, Mock())
        self.assertTrue(state["scan"]["complete"])
        self.assertEqual(set(state["videos"]), {IDS[0], IDS[2]})

    def test_report_does_not_call_youtube_write_methods(self):
        self.uploads_page.return_value.execute.return_value = {
            "items": [{"contentDetails": {"videoId": IDS[0]}}]}
        self.public_query.return_value.execute.return_value = {"items": [{
            "id": IDS[0], "snippet": {"title": "ملوان", "publishedAt": NOW.isoformat()},
            "status": {"privacyStatus": "public"},
        }]}
        self.youtube.playlists.return_value.list.return_value.execute.return_value = {
            "items": [playlist("PLexample", "باشگاه ملوان")]}
        state = {}
        decision = {IDS[0]: {"clubs": ["ملوان"], "topic": "other", "evidence": "ملوان"}}
        # Membership lookups share the API resource with uploads listing.
        original_page = self.uploads_page.return_value
        self.uploads_page.side_effect = lambda **kwargs: (
            Mock(**{"execute.return_value": {"items": []}}) if "videoId" in kwargs else original_page)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             patch.object(smart, "request_classification", return_value=decision), \
             patch.object(smart, "archived_watch_evidence", return_value=[]):
            smart.run(self.youtube, state, "report", Mock(), now=NOW)
        dynamic = state["dynamic_playlists"]
        self.assertEqual(dynamic["summary"]["mode"], "report")
        self.assertEqual(dynamic["summary"]["missing_examples"], [{"playlist": "PLexample", "video": IDS[0]}])
        self.youtube.playlists.return_value.insert.assert_not_called()
        self.youtube.playlists.return_value.update.assert_not_called()
        self.youtube.playlistItems.return_value.insert.assert_not_called()

    def test_seeds_private_list_and_reuses_it_after_interruption(self):
        state = {"first_day": TODAY.isoformat(), "started_at": NOW.isoformat(),
                 "videos": {vid: video(NOW - timedelta(days=1)) for vid in IDS},
                 "daily": {"day": TODAY.isoformat(), "attempts": 0, "added": 0, "new_added": 0, "archive_added": 0},
                 "weekly": {"new_added": 0, "archive_added": 0}}
        draft = playlist("PLexample", "باشگاه ملوان", privacy="private", description=smart.marker(GROUP))
        api = self.youtube.playlists.return_value
        api.insert.return_value.execute.return_value = draft
        save = Mock()
        created = smart.ensure_pending(self.youtube, state, (GROUP, 5), [], TODAY, save)
        self.assertEqual(api.insert.call_args.kwargs["body"]["status"], {"privacyStatus": "private"})
        state["pending"].pop("id")  # Response was lost after YouTube created the list.
        self.assertEqual(smart.ensure_pending(self.youtube, state, None, [draft], TODAY, save), created)
        api.insert.assert_called_once()

        members = set()
        open_public = self.youtube.playlistItems.return_value.insert
        open_public.side_effect = lambda **kwargs: Mock(**{"execute.side_effect": lambda: members.add(
            kwargs["body"]["snippet"]["resourceId"]["videoId"])})
        with patch.object(smart, "is_public", return_value=True), \
             patch.object(smart, "membership", side_effect=lambda _, __, vid: vid in members):
            smart.finish_pending(self.youtube, state, created, IDS[:4], save, time.monotonic() + 10)
            api.update.assert_not_called()
            smart.finish_pending(self.youtube, state, created, IDS, save, time.monotonic() + 10)
        self.assertEqual(state["daily"]["archive_added"], 5)
        self.assertEqual(api.update.call_args.kwargs["body"]["status"], {"privacyStatus": "public"})
        self.assertNotIn("pending", state)
        self.assertIsNone(smart.ensure_pending(self.youtube, state, (("پیکان", "", ""), 5), [], TODAY, save))
        self.assertEqual(len(members), 5)

    def test_auto_reserves_archive_destinations_without_the_write_variable(self):
        from archive_playlist_worker import MANIFEST

        spec = json.loads(MANIFEST.read_text(encoding="utf-8"))
        unrelated = playlist("PLunrelated", "باشگاه ملوان")
        reserved = playlist("PLarchive", spec["abadan"]["title"])
        archive_group = ("صنعت نفت", "", "")
        candidate = {"group": archive_group, "title": "گفت‌وگوهای نفت آبادان", "required": 5}
        state = {"dynamic_playlists": {"pending": {"id": reserved["id"], "group": archive_group}}}

        def refresh(_youtube, _uploads, dynamic, _today, _save):
            dynamic.update(videos={IDS[0]: video(NOW)}, scan={})

        additions = {row["id"]: {"title": row["snippet"]["title"], "ids": {IDS[0]}}
                     for row in (unrelated, reserved)}
        self.uploads_page.return_value.execute.return_value = {"items": []}
        self.public_query.return_value.execute.return_value = {
            "items": [{"id": IDS[0], "status": {"privacyStatus": "public"}}]}
        self.youtube.playlistItems.return_value.insert.return_value.execute.return_value = {"id": "member"}
        with patch.dict(os.environ), \
             patch.object(smart, "refresh_archive", side_effect=refresh), \
             patch.object(smart, "classify_videos", return_value="ready"), \
             patch.object(smart, "recover_archive_formats"), \
             patch.object(smart, "playlist_inventory", return_value=[unrelated, reserved]), \
             patch.object(smart, "proposed_changes", return_value=({archive_group: {IDS[0]}}, additions, [candidate])):
            os.environ.pop("FOOTBALLI_ARCHIVE_PLAYLISTS_ALLOW_WRITES", None)
            smart.run(self.youtube, state, "auto", Mock(), now=NOW)

        dynamic = state["dynamic_playlists"]
        self.assertNotIn("pending", dynamic)
        self.assertEqual(dynamic["archive_reserved_pending"][smart.marker(archive_group)]["id"], reserved["id"])
        self.assertEqual(dynamic["summary"]["proposed"][0]["reason"], "managed_by_archive")
        self.youtube.playlists.return_value.insert.assert_not_called()
        self.youtube.playlists.return_value.update.assert_not_called()
        insert = self.youtube.playlistItems.return_value.insert
        insert.assert_called_once()
        self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["playlistId"], unrelated["id"])

    def test_auto_applies_verified_memberships_immediately_with_archive_pending(self):
        state = {}
        self.uploads_page.return_value.execute.return_value = {"items": [
            {"contentDetails": {"videoId": vid}} for vid in IDS], "nextPageToken": "archive-next"}
        self.youtube.playlists.return_value.list.return_value.execute.return_value = {
            "items": [playlist("PLexample", "باشگاه ملوان")]}
        first_page = self.uploads_page.return_value
        members = {IDS[0]}
        self.uploads_page.side_effect = lambda **kwargs: (
            Mock(**{"execute.return_value": {"items": [{"id": "exists"}] if kwargs["videoId"] in members else []}})
            if "videoId" in kwargs else first_page)
        self.public_query.side_effect = lambda **kwargs: Mock(**{"execute.return_value": {"items": [{
            "id": vid, "snippet": {"title": "ملوان", "publishedAt": (NOW - timedelta(days=30)).isoformat()},
            "status": {"privacyStatus": "public"},
        } for vid in kwargs["id"].split(",")]}})
        insert = self.youtube.playlistItems.return_value.insert
        insert.side_effect = lambda **kwargs: Mock(**{"execute.side_effect": lambda: members.add(
            kwargs["body"]["snippet"]["resourceId"]["videoId"])})
        decisions = {vid: {"clubs": ["ملوان"], "topic": "other", "evidence": "ملوان"} for vid in IDS}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             patch.object(smart, "request_classification", return_value=decisions), \
             patch.object(smart, "archived_watch_evidence", return_value=[]):
            smart.run(self.youtube, state, "auto", Mock(), now=NOW)
            dynamic = state["dynamic_playlists"]
            smart.run(self.youtube, state, "auto", Mock(), now=NOW)
        self.assertEqual(dynamic["summary"]["mode"], "auto")
        self.assertFalse(dynamic["summary"]["archive_complete"])
        self.assertEqual(dynamic["summary"]["archive_added_today"], 6)
        self.assertEqual(insert.call_count, 6)
        self.assertEqual(len(members), 7)
        self.youtube.playlists.return_value.insert.assert_not_called()

class QueueErrorTests(unittest.TestCase):
    def setUp(self):
        self.youtube = Mock()
        self.items = self.youtube.playlistItems.return_value
        self.video_lookup = self.youtube.videos.return_value.list
        self.dynamic = {
            "started_at": NOW.isoformat(),
            "daily": {"attempts": 0, "added": 0, "new_added": 0, "archive_added": 0},
            "weekly": {"new_added": 0, "archive_added": 0},
            "videos": {vid: video(NOW - timedelta(days=1)) for vid in IDS[:3]},
        }

    @staticmethod
    def error(reason, status=404):
        body = {"error": {"message": "raw response must not be logged", "errors": [{"reason": reason}]}}
        return HttpError(Response({"status": str(status)}), json.dumps(body).encode(),
                         uri="https://example.test?key=must-not-be-logged")

    @staticmethod
    def request(result=None, *, failure=None):
        request = Mock()
        if failure is not None:
            request.execute.side_effect = failure
        else:
            request.execute.return_value = result or {"items": []}
        return request

    def apply(self, pairs, *, auto):
        additions = {pid: {"ids": set(ids)} for pid, ids in pairs.items()}
        return smart.apply_additions(self.youtube, self.dynamic, additions, Mock(),
                                     auto=auto, deadline=time.monotonic() + 10)

    def test_report_skips_missing_playlist_without_attempting_other_videos_in_it(self):
        failure = self.error("playlistNotFound")
        self.items.list.side_effect = lambda **kw: (
            self.request(failure=failure) if kw["playlistId"] == "PLa" else self.request())
        unavailable = [f"stale_{i:05d}" for i in range(30)]
        self.dynamic["videos"].update({vid: video(NOW - timedelta(days=2)) for vid in unavailable})
        with patch("builtins.print") as output:
            queued, missing = self.apply({"PLa": unavailable, "PLb": IDS[2:3]}, auto=False)
        self.assertEqual(self.items.list.call_count, 2)
        self.assertEqual(queued, 31)
        self.assertEqual(missing, [{"playlist": "PLb", "video": IDS[2]}])
        self.assertEqual(self.dynamic["known_members"], {})
        self.items.insert.assert_not_called()
        diagnostic = json.loads(output.call_args.args[1])
        self.assertEqual(diagnostic["operation"], "playlistItems.list")
        self.assertEqual(diagnostic["reason"], "playlistNotFound")
        self.assertEqual(diagnostic["playlist"], "PLa")
        self.assertNotIn("must-not-be-logged", str(output.call_args))
        self.assertNotIn("raw response", str(output.call_args))

    def test_auto_skips_missing_video_when_checking_public_status(self):
        failure = self.error("videoNotFound")
        self.items.list.return_value = self.request()
        self.video_lookup.side_effect = lambda **kw: (
            self.request(failure=failure) if kw["id"] == IDS[0]
            else self.request({"items": [{"id": kw["id"], "status": {"privacyStatus": "public"}}]}))
        with patch("builtins.print") as output:
            queued, _ = self.apply({"PLa": IDS[:2], "PLb": IDS[:1]}, auto=True)
        self.assertEqual(self.dynamic["known_members"], {"PLa": {IDS[1]: True}})
        self.items.insert.assert_called_once()
        self.assertEqual(self.dynamic["daily"]["attempts"], 1)
        self.assertEqual(queued, 2)
        self.assertEqual(self.video_lookup.call_count, 2)
        diagnostic = json.loads(output.call_args.args[1])
        self.assertEqual((diagnostic["operation"], diagnostic["playlist"], diagnostic["video"]),
                         ("videos.list", "PLa", IDS[0]))

    def test_auto_continues_after_playlist_disappears_during_insert(self):
        self.items.list.return_value = self.request()
        self.video_lookup.side_effect = lambda **kw: self.request(
            {"items": [{"id": kw["id"], "status": {"privacyStatus": "public"}}]})
        failure = self.error("playlistNotFound")
        self.items.insert.side_effect = lambda **kw: (
            self.request(failure=failure) if kw["body"]["snippet"]["playlistId"] == "PLa"
            else self.request())
        with patch("builtins.print") as output:
            self.apply({"PLa": IDS[:2], "PLb": IDS[2:3]}, auto=True)
        self.assertEqual(self.items.insert.call_count, 2)
        self.assertEqual(self.dynamic["daily"]["attempts"], 2)
        self.assertEqual(self.dynamic["daily"]["added"], 1)
        self.assertEqual(self.dynamic["known_members"], {"PLb": {IDS[2]: True}})
        self.assertEqual(json.loads(output.call_args.args[1])["operation"], "playlistItems.insert")

    def test_unexpected_error_is_still_raised(self):
        for failure in (self.error("notFound"), self.error("videoNotFound", status=403)):
            with self.subTest(failure=failure):
                self.items.list.return_value = self.request(failure=failure)
                with patch("builtins.print"), self.assertRaises(HttpError) as raised:
                    self.apply({"PLa": IDS[:1]}, auto=False)
                self.assertIs(raised.exception, failure)
