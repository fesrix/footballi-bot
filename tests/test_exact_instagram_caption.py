import copy
import hashlib
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import footballi_uploader as uploader
import scrapers
from telegram_fixtures import owner_card
from test_editorial_description import editorial_upload


class ExactInstagramCaptionTests(unittest.TestCase):
    title = "گفت‌وگو با هواداران تیم نمونه"
    url = "https://www.instagram.com/reel/CaptionDemo012/"

    def test_final_public_caption_exact_with_or_without_model(self):
        captions = ("  🎙️ سلام\r\n\nي ك نیم‌فاصله\t#تیم_نمونه#تیم‌‌نمونه\n  ",
                    "", "#Shorts #SHORTS#تیم", "x" * 5000)
        for caption in captions:
            for reply in (None, {"refusal": "fixture"},
                          {"title": 0, "context": [], "prose": "متن مدل."}):
                with self.subTest(length=len(caption), reply=reply):
                    ok, insert, card, post, verify, _ = editorial_upload(
                        self.title, "", instagram=True, short=True, caption=caption,
                        raw_caption=caption, reply=reply)
                    self.assertTrue(ok)
                    snippet = insert.call_args.kwargs["body"]["snippet"]
                    self.assertEqual(snippet["description"], caption)
                    self.assertEqual(snippet["title"], self.title)
                    self.assertEqual(snippet["tags"][-1], uploader.instagram_reconciliation_tag(card))
                    self.assertEqual(card["upload_reconciliation"], uploader.INSTAGRAM_TAG_RECONCILIATION)
                    self.assertEqual(verify.call_args.args[2], {key: snippet[key] for key in ("title", "description", "tags")})
                    if post.called:
                        self.assertNotIn("description_prose_options", str(post.call_args.kwargs["json"]))
                        self.assertIn("exact original Instagram caption", str(post.call_args.kwargs["json"]))

    def test_unsupported_or_missing_caption_retains_approval_and_does_not_insert(self):
        for raw, reason in (
            (None, "raw_caption_missing"), ("x" * 5001, "raw_caption_over_5000_characters"),
            ("a<b", "raw_caption_forbidden_angle_bracket"), ("a>b", "raw_caption_forbidden_angle_bracket"),
            ("\x00", "raw_caption_nul"), ("\ud800", "raw_caption_invalid_utf8"),
        ):
            with self.subTest(reason=reason):
                ok, insert, card, post, _, _ = editorial_upload(
                    self.title, "", instagram=True, short=True, caption="توصیف قدیمی", raw_caption=raw)
                self.assertFalse(ok)
                insert.assert_not_called()
                post.assert_not_called()
                self.assertEqual(card["status"], "approved")
                self.assertIn("به تعویق افتاد", card["notice"])

    def test_caption_does_not_override_exact_file_approval(self):
        ok, insert, card, _, verify, _ = editorial_upload(
            self.title, "", instagram=True, short=True, caption="متن خام", changed_file=True)
        self.assertFalse(ok)
        insert.assert_not_called()
        verify.assert_called_once()
        self.assertEqual(card["status"], "file_changed")

    def test_ingestion_distinguishes_preserved_raw_empty_and_missing(self):
        base = {"videoUrl": "https://example.invalid/test.mp4", "ownerUsername": "footballiapp",
                "timestamp": datetime.now(timezone.utc).isoformat()}
        raw = "  🎙️عنوان نمونه\r\n\n#تیم_نمونه  "
        rows = [{**base, "url": self.url, "caption": raw},
                {**base, "url": "https://www.instagram.com/reel/EmptyDemo012/", "caption": ""},
                {**base, "url": "https://www.instagram.com/reel/MissingDemo12/"}]
        client = Mock()
        client.actor.return_value.call.return_value = {"defaultDatasetId": "synthetic"}
        client.dataset.return_value.iterate_items.return_value = rows
        with patch.dict("os.environ", {"APIFY_TOKEN": "fixture"}), patch("apify_client.ApifyClient.with_custom_http_client", return_value=client):
            items = scrapers.fetch_instagram_reels({}, originals_review=True)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["instagram_raw_caption"], raw)
        self.assertEqual(items[0]["description"], raw.strip())
        self.assertEqual(items[1]["instagram_raw_caption"], "")
        self.assertNotIn("instagram_raw_caption", items[2])

    def test_legacy_raw_caption_recovery_checks_source_owner_and_identity(self):
        item = {"url": self.url, "title": self.title, "description": "کپشن قدیمی",
                "source": "instagram", "source_metadata": {"ownerUsername": "footballiapp"},
                "is_short": True, "mp4_url": "old.mp4"}
        card = owner_card(item, hashlib.sha256(b"fixture").hexdigest())
        state = {"telegram_review": {"items": {uploader.telegram.source_id(item): card}}, "seen_mp4s": []}
        fresh = dict(item, instagram_raw_caption="  متن جدید\n", mp4_url="new.mp4")
        wrong_source = dict(fresh, url="https://www.instagram.com/reel/OtherDemo012/")
        wrong_owner = dict(fresh, source_metadata={"ownerUsername": "not_footballi"})
        with patch.object(uploader, "fetch_instagram_reels", return_value=[wrong_source, wrong_owner, fresh]) as fetch, \
             patch.object(uploader.media_utils, "download_file", return_value=True):
            result = uploader.download_candidate(item, "fixture.mp4", state, time.monotonic() + 300)
        self.assertEqual(item["instagram_raw_caption"], fresh["instagram_raw_caption"])
        self.assertEqual(item["description"], "کپشن قدیمی")
        self.assertEqual(result, "new.mp4")
        self.assertTrue(fetch.call_args.kwargs["originals_review"])

    def build_state(self):
        item = {"url": self.url, "source_url": self.url, "source": "instagram",
                "title": self.title, "mp4_url": "fixture.mp4", "is_short": True}
        card = owner_card(item, hashlib.sha256(b"fixture").hexdigest())
        card.update(status="upload_uncertain", upload_reconciliation=uploader.INSTAGRAM_TAG_RECONCILIATION)
        return {"telegram_review": {"items": {uploader.telegram.source_id(item): card}},
                "pending_queue": [item], "published_metadata": {}, "uploaded_urls": [], "seen_mp4s": [],
                "uploaded_titles": [], "seen_raw_titles": []}, card

    def channel_rows(self, tag, *, duplicate=False, missing=False, other_channel=False, public=True):
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "own-channel", "contentDetails": {"relatedPlaylists": {"uploads": "own-uploads"}}}]}
        ids = ["video1", "video2"]
        youtube.playlistItems.return_value.list.return_value.execute.return_value = {"items": [
            {"snippet": {"title": "عنوان", "resourceId": {"videoId": vid},
                         "description": "توضیح"}, "contentDetails": {}} for vid in ids]}
        details = [{"id": vid, "status": {"privacyStatus": "public" if public else "private"},
                    "snippet": {"channelId": "other" if other_channel and index == 0 else "own-channel",
                                "tags": [tag] if index == 0 or duplicate else []}}
                   for index, vid in enumerate(ids)]
        if missing:
            details.pop()
        youtube.videos.return_value.list.return_value.execute.return_value = {"items": details}
        rows = uploader.fetch_channel_existing_videos(youtube, {})
        youtube.channels.return_value.list.assert_called_once_with(part="contentDetails", mine=True)
        self.assertEqual(youtube.videos.return_value.list.call_args.kwargs["part"], "snippet,status")
        return rows

    def test_authenticated_channel_tag_reconciliation_requires_one_complete_public_match(self):
        for options, success in (({}, True), ({"duplicate": True}, False), ({"missing": True}, False),
                                 ({"other_channel": True}, False), ({"public": False}, False)):
            with self.subTest(options=options):
                state, card = self.build_state()
                rows = self.channel_rows(uploader.instagram_reconciliation_tag(card), **options)
                uploader.reconcile_telegram_uploads(state, rows)
                self.assertEqual(card["status"], "published" if success else "upload_uncertain")
                self.assertEqual(len(state["pending_queue"]), 0 if success else 1)
                if success:
                    self.assertEqual(state["published_metadata"]["video1"]["source_url"], self.url)

    def test_tag_route_cannot_reconcile_legacy_description_or_partial_tag_list(self):
        state, card = self.build_state()
        marker = f"Footballi ID: {card['button_id']}"
        row = {"video_id": "video1", "title": "عنوان", "public": True, "description": marker,
               "reconciliation_tags": [uploader.instagram_reconciliation_tag(card)]}
        uploader.reconcile_telegram_uploads(state, [row])
        self.assertEqual(card["status"], "upload_uncertain")
        # Existing description-marked records remain backward compatible.
        card.pop("upload_reconciliation")
        uploader.reconcile_telegram_uploads(state, [row])
        self.assertEqual(card["status"], "published")

    def test_reconciliation_tag_has_reserved_budget(self):
        marker = "FootballiUpload" + "a" * 32
        tags = uploader.tags_with_reconciliation(["x" * 100] * 5 + ["two words"], marker)
        self.assertEqual(tags[-1], marker)
        self.assertLessEqual(sum(len(t) + (2 if " " in t else 0) for t in tags) + len(tags) - 1, 500)

    def test_exact_identity_is_checkpointed_before_insert(self):
        observed = []
        def persist(state, save):
            observed.append(copy.deepcopy(state))
            save(state)
        with patch.object(uploader.telegram, "checkpoint", side_effect=persist):
            ok, insert, card, _, _, _ = editorial_upload(
                self.title, "", caption="کپشن خام", instagram=True, short=True)
        self.assertTrue(ok)
        self.assertTrue(observed)
        saved_card = next(iter(observed[0]["telegram_review"]["items"].values()))
        self.assertEqual(saved_card["status"], "upload_uncertain")
        self.assertEqual(saved_card["upload_reconciliation"], uploader.INSTAGRAM_TAG_RECONCILIATION)
        self.assertIn(uploader.instagram_reconciliation_tag(saved_card), insert.call_args.kwargs["body"]["snippet"]["tags"])

    def test_private_duplicate_tag_prevents_reconciliation(self):
        state, card = self.build_state()
        tag = uploader.instagram_reconciliation_tag(card)
        rows = self.channel_rows(tag, duplicate=True)
        rows[1]["public"] = False
        uploader.reconcile_telegram_uploads(state, rows)
        self.assertEqual(card["status"], "upload_uncertain")

    def test_actual_caption_remains_subject_to_programme_gate(self):
        ok, insert, card, _, verify, _ = editorial_upload(
            self.title, "", instagram=True, short=True, caption="گفت‌وگو",
            raw_caption="برنامه فوتبال برتر")
        self.assertFalse(ok)
        insert.assert_not_called()
        verify.assert_called_once()
        self.assertEqual(card["status"], "approved")

    def test_website_and_instagram_long_retain_existing_description_credit(self):
        for options in ({"short": True}, {"instagram": True, "short": False}):
            with self.subTest(options=options):
                caption = "نشست خبری مربی تیم نمونه پیش از بازی با تیم دیگر"
                ok, insert, card, _, _, _ = editorial_upload(self.title, caption, caption=caption, **options)
                self.assertTrue(ok)
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertIn("Footballi ID: " + card["button_id"], snippet["description"])
                self.assertNotIn(uploader.instagram_reconciliation_tag(card), snippet["tags"])
                self.assertNotIn("upload_reconciliation", card)
                self.assertIn("ببینید:", snippet["description"])
