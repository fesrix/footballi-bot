import json
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import renew_youtube_oauth


class YoutubeOAuthRecoveryTests(unittest.TestCase):
    def test_refresh_error_preserves_telegram_and_discovery(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(uploader, "STATE_FILE", str(Path(directory) / "state.json")), \
             patch.object(uploader, "get_youtube_client", side_effect=uploader.RefreshError("invalid_grant")), \
             patch.object(uploader.telegram.TelegramReview, "from_env", return_value=Mock()) as telegram, \
             patch.object(uploader, "fetch_live_fixtures", return_value=[]), \
             patch.object(uploader, "crawl_footballi_videos", return_value=[]) as crawl, \
             patch.object(uploader, "fetch_instagram_reels", return_value=[]), \
             patch.object(uploader, "propose_telegram_reviews") as propose, \
             patch.object(uploader, "prepare_telegram_link_requests") as prepare, \
             patch.dict("os.environ", {"FOOTBALLI_ORIGINALS_ONLY": "true"}):
            with self.assertRaisesRegex(SystemExit, "YouTube authentication failed"):
                uploader.main()
            self.assertIn("last_run", json.loads(Path(uploader.STATE_FILE).read_text(encoding="utf-8")))
        telegram.return_value.poll.assert_called_once()
        crawl.assert_called_once()
        propose.assert_called_once()
        prepare.assert_not_called()

    def test_quota_probe_uses_the_same_channel_as_the_existing_playlist_owner_guard(self):
        import dynamic_playlists
        self.assertEqual(uploader.QUOTA_PROBE_CHANNEL_ID, dynamic_playlists.CHANNEL_ID)
        self.assertEqual(uploader.QUOTA_PROBE_CHANNEL_ID, "UCPGCQK4sFYpENqfP_ssCtoQ")

    def test_quota_probe_is_bounded_and_recovers_read_pause(self):
        day = uploader.get_quota_reset_key()
        state = {"quota_exhausted_date": day, "upload_limit_cooldown_until": 9999999999}
        now = 100000.0
        youtube = Mock()
        check = youtube.channels.return_value.list.return_value.execute
        error = uploader.HttpError(SimpleNamespace(status=403, reason="Forbidden"),
            b'{"error":{"message":"Quota exhausted","errors":[{"reason":"quotaExceeded"}]}}')
        check.side_effect = [error, {"items":[{"id":"UCPGCQK4sFYpENqfP_ssCtoQ"}]}]
        with patch.object(uploader,"save_state"), patch.object(uploader,"get_youtube_client",return_value=youtube) as connect, \
             patch.dict("os.environ",{"FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false"}):
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=now),(None,True))
            self.assertEqual(state["youtube_quota_probe"]["status"],"quota_exhausted")
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=now+60),(None,False))
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=now+60,force=True),(None,False))
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=now+301,force=True),(youtube,True))
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=now+7200),(None,False))
        self.assertEqual(connect.call_count,2)
        self.assertEqual(check.call_count,2)
        youtube.videos.assert_not_called()
        self.assertEqual(state["quota_exhausted_date"],"")
        self.assertEqual(state["upload_limit_cooldown_until"],9999999999)

    def test_quota_probe_does_not_clear_upload_only_or_unverified_channel(self):
        day = uploader.get_quota_reset_key()
        youtube = Mock()
        check = youtube.channels.return_value.list.return_value.execute
        with patch.object(uploader,"save_state"), patch.object(uploader,"get_youtube_client",return_value=youtube), \
             patch.dict("os.environ",{"FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false"}):
            state = {"quota_exhausted_date":day}
            uploader.note_quota_exhausted(state,day,"video_insert")
            uploader.note_quota_exhausted(state,day,"data_read")
            check.return_value = {"items":[{"id":"UCPGCQK4sFYpENqfP_ssCtoQ"}]}
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=100000),(None,True))
            self.assertEqual(state["quota_exhausted_date"],day)
            self.assertEqual(state["youtube_quota_probe"]["status"],"reads_available_upload_unverified")
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=107199),(None,False))
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=107200),(None,True))
            state = {"quota_exhausted_date":day}
            check.return_value = {"items":[{"id":"other"}]}
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=100000),(None,True))
            self.assertEqual(state["quota_exhausted_date"],day)
            self.assertEqual(state["youtube_quota_probe"]["status"],"owner_channel_unverified")
            check.side_effect = TimeoutError()
            self.assertEqual(uploader.probe_youtube_quota(state,day,now=107200),(None,True))
            self.assertEqual(state["quota_exhausted_date"],day)
        youtube.videos.assert_not_called()

    def test_main_manual_probe_reuses_verified_client_and_preserves_approval_gates(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(uploader,"STATE_FILE",str(Path(directory)/"state.json")), \
             patch.dict("os.environ",{"FOOTBALLI_ORIGINALS_ONLY":"true","FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false",
                                      "FOOTBALLI_FORCE_QUOTA_CHECK":"true"}), \
             patch.object(uploader.telegram.TelegramReview,"from_env",return_value=Mock()), \
             patch.object(uploader,"fetch_live_fixtures",return_value=[]), \
             patch.object(uploader,"crawl_footballi_videos",return_value=[]), \
             patch.object(uploader,"fetch_instagram_reels",return_value=[]), \
             patch.object(uploader,"propose_telegram_reviews",return_value=0), \
             patch.object(uploader,"process_queue") as queue, \
             patch.object(uploader,"curate_channel_playlists"), \
             patch.object(uploader.instagram_cover,"process"), \
             patch.object(uploader,"prepare_telegram_link_requests",return_value=[]), \
             patch.object(uploader,"fetch_channel_existing_videos",return_value=[]) as index:
            state = uploader.load_state()
            state["quota_exhausted_date"] = uploader.get_quota_reset_key()
            uploader.save_state(state)
            youtube = Mock()
            youtube.channels.return_value.list.return_value.execute.return_value = {"items":[{"id":"UCPGCQK4sFYpENqfP_ssCtoQ"}]}
            with patch.object(uploader,"get_youtube_client",return_value=youtube) as connect:
                uploader.main()
                saved = uploader.load_state()
            connect.assert_called_once()
            self.assertEqual(saved["quota_exhausted_date"],"")
            self.assertEqual(saved["youtube_quota_probe"]["status"],"read_available")
            index.assert_called_once()
            self.assertTrue(queue.called)
            youtube.videos.assert_not_called()

    def test_verified_channel_required_before_exporting_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "client.json"
            config.write_text('{"installed": {"client_id": "mock"}}', encoding="utf-8")
            with patch.object(renew_youtube_oauth.InstalledAppFlow, "from_client_config") as factory, \
                 patch.object(renew_youtube_oauth, "build") as build, \
                 patch.object(renew_youtube_oauth.tempfile, "mkstemp") as create_file:
                build.return_value.channels.return_value.list.return_value.execute.return_value = {
                    "items": [{"id": "wrong-channel"}],
                }
                with self.assertRaisesRegex(ValueError, "expected YouTube channel"):
                    renew_youtube_oauth.export_token(config, "footballi-channel")
                factory.return_value.run_local_server.return_value.refresh.assert_called_once()
                create_file.assert_not_called()
