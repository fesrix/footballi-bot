import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from googleapiclient.errors import HttpError
from config import PLAYLIST_DEFINITIONS, STATIC_PLAYLIST_IDS
from footballi_uploader import (
    add_video_to_playlists,
    detect_all_matching_playlists,
    ensure_all_playlists,
    organize_existing_channel_videos,
    playlist_demand,
)


def response(data):
    return SimpleNamespace(execute=lambda: data)


class PlaylistTests(unittest.TestCase):
    def test_headline_evidence_and_verified_shorts(self):
        keys = detect_all_matching_playlists("خلاصه بازی پرسپولیس و فجرسپاسی",
                                             "برچسب: سپاهان #Shorts")
        self.assertEqual(keys, ["SUMMARY", "PERSEPOLIS", "FAJR_SEPASI"])
        keys = detect_all_matching_playlists("اعتراض هواداران فجر سپاسی", is_short=True)
        self.assertEqual(keys, ["SHORTS", "FANS_STADIUM", "FAJR_SEPASI"])

    def test_generic_suffix_or_club_surname_does_not_create_a_match(self):
        self.assertEqual(detect_all_matching_playlists("حضور حسینی در تمرینات | حواشی لیگ برتر"), [])
        self.assertEqual(detect_all_matching_playlists("بازگشت دروازه‌بان به استقلال خوزستان"), [])
        self.assertEqual(detect_all_matching_playlists("روی سکوهای خالی، گزارش بازار"), [])
        self.assertIn("INTERVIEW", detect_all_matching_playlists("گفت‌وگو با هادی طباطبایی"))

    def test_original_title_can_keep_editorial_playlist(self):
        self.assertIn("POSHTE_KHAT", detect_all_matching_playlists(
            "واکنش فرزاد آشوبی به مصاحبه محمودی", source_title="پُشتِ خَط / گفت‌وگو با فرزاد آشوبی"))
        self.assertNotIn("SECOND_TIER", detect_all_matching_playlists("آلومینیوم و مس شهر بابک در جام حذفی"))
        self.assertIn("SECOND_TIER", detect_all_matching_playlists("درگیری در بازی آریو در لیگ آزادگان"))

    def test_demand_counts_distinct_public_video_ids(self):
        public = {"video_id": "a", "title": "باشگاه فجر سپاسی", "public": True}
        private = {"video_id": "b", "title": public["title"], "public": False}
        self.assertEqual(playlist_demand([public, public, private], {}), {"FAJR_SEPASI": 1})

    def test_creates_only_when_ready_and_reuses_a_manual_playlist(self):
        state = {"playlists": {key: key for key, value in PLAYLIST_DEFINITIONS.items()
                               if not value.get("minimum_public_videos")}}
        yt = Mock()
        yt.playlists.return_value.list.side_effect = [
            response({"items": [], "nextPageToken": "next"}),
            response({"items": [{"id": "fajr-existing",
                                 "snippet": {"title": PLAYLIST_DEFINITIONS["FAJR_SEPASI"]["title"]},
                                 "status": {"privacyStatus": "public"}}]}),
        ]
        yt.playlists.return_value.insert.return_value = response({"id": "fans-created"})
        with patch("footballi_uploader.save_state"):
            result = ensure_all_playlists(yt, state, {"FAJR_SEPASI": 4, "FANS_STADIUM": 3, "TACTICAL": 2})
        self.assertEqual(result["FAJR_SEPASI"], "fajr-existing")
        self.assertEqual(result["FANS_STADIUM"], STATIC_PLAYLIST_IDS["FANS_STADIUM"])
        self.assertNotIn("TACTICAL", result)
        yt.playlists.return_value.insert.assert_not_called()

    def test_backfill_avoids_duplicate_items_and_private_videos(self):
        yt = Mock()
        yt.playlistItems.return_value.list.return_value = response({"items": [{"id": "existing-item"}]})
        playlists = {"FAJR_SEPASI": "playlist"}
        state = {}
        videos = [{"video_id": "hidden", "title": "فجر سپاسی", "public": False},
                  {"video_id": "already-present", "title": "فجر سپاسی", "public": True}]
        organize_existing_channel_videos(yt, videos, playlists, state, max_ops_per_run=1)
        yt.playlistItems.return_value.insert.assert_not_called()
        self.assertEqual(state["playlist_assignments"], {"already-present": ["FAJR_SEPASI"]})
        self.assertEqual(add_video_to_playlists(
            yt, "already-present", ["FAJR_SEPASI"], playlists, state), 0)
        yt.playlistItems.return_value.list.assert_called_once()

    def test_unreadable_new_playlist_is_kept_for_retry(self):
        yt = Mock()
        yt.playlistItems.return_value.list.return_value.execute.side_effect = HttpError(
            SimpleNamespace(status=404, reason="Not Found"),
            b'{"error":{"message":"playlistNotFound"}}',
        )
        state = {"playlists": {"FAJR_SEPASI": "new-playlist"}}
        add_video_to_playlists(yt, "a", ["FAJR_SEPASI"], state["playlists"], state)
        self.assertEqual(state["playlists"]["FAJR_SEPASI"], "new-playlist")
        self.assertNotIn("a", state["playlist_assignments"])
        yt.playlistItems.return_value.insert.assert_not_called()

    def test_pinned_static_writer_and_reserved_ids(self):
        from test_archive_playlist_worker import api, record
        for key, pid in STATIC_PLAYLIST_IDS.items():
            title = PLAYLIST_DEFINITIONS[key]["title"]
            for row in (record(pid, title), record(pid, title + "!"), record(pid, title, public=False),
                        record(pid, title, channel="other")):
                yt = api(playlists=[row])
                state = {}
                for _ in range(2):
                    add_video_to_playlists(yt, "fixture0001", [key, "SHORTS"],
                                           {key: "wrong", "SHORTS": pid}, state)
                insert = yt.playlistItems.return_value.insert
                self.assertEqual(insert.call_count, int(row == record(pid, title)))
                if insert.called:
                    self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["playlistId"], pid)

    def test_program_source_topic_without_bare_club_suffix(self):
        keys = detect_all_matching_playlists("پشت خط | استقلال", source_title="پُشتِ خَط | کارشناسی داوری دربی | سپاهان")
        self.assertEqual(keys, ["POSHTE_KHAT", "REFEREE"])
        self.assertEqual(detect_all_matching_playlists("ویدیوکست فوتبالی | تیم ملی ایران",
                         source_title="ویدیوکست فوتبالی | استقبال هواداران"), ["VIDEOCAST", "FANS_STADIUM"])
        self.assertNotIn("TEAM_MELLI", detect_all_matching_playlists("نظر وحید شمسایی درباره تیم ملی ایران"))
        self.assertNotIn("TEAM_MELLI", detect_all_matching_playlists(
            "وحید شمسایی درباره تیم ملی ایران", source_title="نشست خبری سرمربی تیم ملی فوتسال ایران"))

    def test_dynamic_does_not_compete_for_static_or_futsal_destinations(self):
        import dynamic_playlists as smart
        additions = {pid: {} for pid in STATIC_PLAYLIST_IDS.values()}
        additions.update(PLTpDdHE7GA5A={}, other={})
        candidates = [{"title": smart.FUTSAL_TITLE, "required": 5}]
        smart.exclude_archive_destinations({}, [], additions, candidates, Mock())
        self.assertEqual(additions, {"other": {}})
        self.assertEqual(candidates[0]["required"], 0)

    def test_static_hint_survives_missing_public_snapshot_and_uses_single_writer(self):
        from footballi_uploader import remember_static_matches
        from test_archive_playlist_worker import api, record
        key = "POSHTE_KHAT"
        pid = STATIC_PLAYLIST_IDS[key]
        metadata = {}
        remember_static_matches(metadata, "پُشتِ خَط | مهمان برنامه")
        state = {"published_metadata": {"fixture0001": metadata}}
        service = api(playlists=[record(pid, PLAYLIST_DEFINITIONS[key]["title"])])
        organize_existing_channel_videos(service, [], STATIC_PLAYLIST_IDS, state)
        self.assertIn("pending_static", metadata)
        row = {"video_id": "fixture0001", "title": "مهمان برنامه", "public": True}
        for _ in range(2):
            organize_existing_channel_videos(service, [row], STATIC_PLAYLIST_IDS, state)
        service.playlistItems.return_value.insert.assert_called_once()
        self.assertNotIn("pending_static", metadata)


class FanCoverageTests(unittest.TestCase):
    def test_direct_opinion_or_reported_fans_only(self):
        for short in (False, True):
            for title in ("نظر هواداران آبی درباره تاکتیک سرمربی پس از بازی آبی و سبز",
                          "در پایان بازی روز گذشته آبی برابر سبز، هواداران آبی معتقد بودند که تیم دفاعی بازی کرد!",
                          "گفت‌وگو با هواداران تیم نمونه بعد از مسابقه"):
                keys = detect_all_matching_playlists(title, is_short=short)
                self.assertIn("FANS_STADIUM", keys)
                self.assertEqual("SHORTS" in keys, short)
            for title in ("سرمربی درباره هواداران صحبت کرد", "بازیکن: برد را به هواداران تقدیم می‌کنم",
                          "خبر روز | نظر هواداران آبی درباره بازی", "مربی: نظر هواداران درباره بازی مهم است"):
                self.assertNotIn("FANS_STADIUM", detect_all_matching_playlists(
                    title, "نظر هواداران درباره بازی", short))

    def test_anecdote_cannot_trigger_or_replay_national_team_hint(self):
        title = "مربی نمونه: قرار بود به استقلال بروم اما نشد"
        source = title + "، قلعه نویی هنوز هم از من می‌پرسد چرا به استقلال نیامدی"
        self.assertNotIn("TEAM_MELLI",detect_all_matching_playlists(title, is_short=True, source_title=source))
        self.assertIn("TEAM_MELLI",detect_all_matching_playlists("قلعه‌نویی درباره تیم ملی فوتبال ایران"))
        self.assertNotIn("TEAM_MELLI",detect_all_matching_playlists("نظر قلعه‌نویی درباره تیم ملی فوتسال ایران"))
        state = {"published_metadata":{"clip":{"source_title":source,
                 "pending_static":{"keys":["TEAM_MELLI"],"attempts":0}}}}
        api = Mock()
        organize_existing_channel_videos(api,[{"video_id":"clip","title":title,"public":True}],STATIC_PLAYLIST_IDS,state)
        api.playlists.assert_not_called()
        self.assertNotIn("pending_static",state["published_metadata"]["clip"])

    def test_display_only_fan_hint_survives_deadline_and_transient_failure(self):
        from footballi_uploader import remember_static_matches
        from test_archive_playlist_worker import api, record
        key = "FANS_STADIUM"
        pid = STATIC_PLAYLIST_IDS[key]
        meta = {"title":"دیدگاه هواداران آبی درباره بازی امروز"}
        remember_static_matches(meta, "حاشیه بازی")
        state = {"published_metadata":{"fixture0001":meta}}
        service = api(playlists=[record(pid, PLAYLIST_DEFINITIONS[key]["title"])])
        row = {"video_id":"fixture0001","title":meta["title"],"public":True}
        with patch.object(service.playlists.return_value, "list", side_effect=TimeoutError):
            organize_existing_channel_videos(service,[row],STATIC_PLAYLIST_IDS,state)
        self.assertEqual(meta["pending_static"],{"keys":[key],"attempts":1})
        for _ in range(2):
            organize_existing_channel_videos(service,[row],STATIC_PLAYLIST_IDS,state)
        service.playlistItems.return_value.insert.assert_called_once()
        self.assertNotIn("pending_static",meta)

    def test_approved_reel_transient_picture_retry_then_single_fan_insert(self):
        import hashlib
        import io
        import os
        import tempfile
        import time
        from contextlib import redirect_stdout
        from unittest.mock import MagicMock
        import footballi_uploader as u
        from test_archive_playlist_worker import api, record
        from test_instagram_audio_pair import candidate
        from telegram_fixtures import owner_card

        item = candidate()
        raw = "در پایان بازی روز گذشته استقلال برابر فجر، هواداران استقلال معتقد بودند که تاکتیک مربی حریف دفاعی بوده و جذاب نبود!"
        item.update(title=raw, description=raw, instagram_raw_caption=raw, verified_is_short=True,
                    instagram_title_hold=True, learning_factor=1)
        data = b"synthetic" * 1000
        card = owner_card(item,hashlib.sha256(data).hexdigest())
        card["instagram_title_required"] = True
        key = u.telegram.source_id(item)
        state = {"pending_queue":[item], "telegram_review":{"items":{key:card}},
                 "uploaded_urls":[], "seen_mp4s":[], "uploaded_titles":[], "seen_raw_titles":[],
                 "daily_uploads":{}, "last_run":{"uploads":{}, "learning":{}, "media_retries":{}},
                 "playlists":{"SHORTS":"shorts","ESTEGHLAL":"club"}}
        pid = STATIC_PLAYLIST_IDS["FANS_STADIUM"]
        yt = api(playlists=[record(pid,PLAYLIST_DEFINITIONS["FANS_STADIUM"]["title"])])
        insert = yt.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id":"fixture0001"}
        session = MagicMock()
        http = session.__enter__.return_value.get
        success = MagicMock(status_code=200,headers={})
        success.__enter__.return_value=success
        success.iter_content.return_value=[data]
        http.side_effect=[u.instagram_audio.requests.ConnectionError("private-query"), success]
        fresh = dict(item)
        fresh["mp4_url"] = item["mp4_url"] + "?fresh=1"
        fresh["instagram_audio_pair"] = dict(item["instagram_audio_pair"],video_url=fresh["mp4_url"])
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(output), \
             patch.dict(os.environ,{"FOOTBALLI_ORIGINALS_ONLY":"true","FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false",
                "FOOTBALLI_TELEGRAM_CHECKPOINT":"false","GEMINI_API_KEY":"","ARVAN_API_KEY":""}), \
             patch.object(u,"save_state"), patch.object(u,"MediaFileUpload"), \
             patch.object(u,"publication_block",return_value=""), patch.object(u,"call_prepare_thumbnail"), \
             patch.object(u,"get_exact_video_dimensions",return_value=(720,1280,16)), \
             patch.object(u.media_utils,"inspect_audio_file",return_value=("",-1.5)), \
             patch.object(u.instagram_audio.requests,"Session",return_value=session), \
             patch.object(u.instagram_audio,"recover_picture",return_value="existing_audio"), \
             patch.object(u,"fetch_instagram_reels",return_value=[fresh]) as refresh:
            def run():
                u.process_queue(yt,state,{"revision":"test"},"today",set(),set(),set(),tmp,
                                time.monotonic()+450,priority_only=True)
            run()
            run()
            self.assertEqual(http.call_count,1)
            refresh.assert_not_called()
            insert.assert_not_called()
            self.assertIn("Reel picture download: connection failed",output.getvalue())
            self.assertNotIn("private-query",output.getvalue())
            item["next_media_attempt"]=0
            run()
            run()
            refresh.assert_called_once()
            self.assertEqual(http.call_args.args[0],fresh["mp4_url"])
            insert.assert_called_once()
            self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["description"],raw)
            self.assertEqual(card["status"],"published")
            meta = state["published_metadata"]["fixture0001"]
            self.assertIn("FANS_STADIUM",meta["pending_static"]["keys"])
            organize_existing_channel_videos(yt,[{"video_id":"fixture0001","title":meta["title"],"public":True}],
                                             state["playlists"],state)
            ids = [c.kwargs["body"]["snippet"]["playlistId"] for c in yt.playlistItems.return_value.insert.call_args_list]
            self.assertCountEqual(ids,["shorts",pid,"club"])
