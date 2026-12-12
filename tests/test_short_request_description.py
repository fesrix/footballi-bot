import unittest

from test_editorial_description import editorial_upload
import source_packaging as packaging


class ShortRequestDescriptionTests(unittest.TestCase):
    def test_nominal_request_preserves_actor_recipient_purpose_and_minute(self):
        title = "درخواست عجیب مربی نمونه از نوید نمونه در دقیقه ۸۸ برای حفظ نتیجه مقابل تیم ساحل!"
        caption = ".\n💬" + title + "\n\n#سپیدار"
        expected = "درخواست مربی نمونه از نوید نمونه در دقیقه ۸۸ برای حفظ نتیجه مقابل تیم ساحل بود."
        body, basis = packaging.authored_description("", caption, title, title, "", "",
                                                      allow_source_headline=True)
        self.assertEqual((body, basis), (expected, "source_headline"))
        for reply in (None, {"refusal": "fixture"}, {"title": 0, "context": [], "prose": expected}):
            with self.subTest(reply=reply):
                ok, insert, card, *_ = editorial_upload(title, "", caption=caption, short=True,
                                                        instagram=True, reply=reply)
                self.assertTrue(ok)
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], title)
                self.assertEqual(snippet["description"], caption)
                self.assertIn("FootballiUpload" + card["button_id"], snippet["tags"])

    def test_marked_interview_heading_with_multiple_speakers_is_not_discarded(self):
        title = "گفت‌وگو با هواداران سپیدار پس از پیروزی مقابل تیم ساحل:"
        caption = ".\n💬" + title + "\n\n💬ما حامی تیم هستیم.\n\n💬اگر آماده باشیم شاید قهرمان شویم.\n\n#سپیدار"
        expected = "این گفت‌وگو با هواداران سپیدار پس از پیروزی مقابل تیم ساحل انجام شد."
        body, basis = packaging.authored_description("", caption, title, title, "", "",
                                                      allow_source_headline=True)
        self.assertEqual((body, basis), (expected, "source_headline"))
        for reply in (None, {"refusal": "fixture"}, {"title": 0, "context": [], "prose": expected}):
            with self.subTest(reply=reply):
                ok, insert, *_ = editorial_upload(title, "", caption=caption, short=True,
                                                 instagram=True, reply=reply)
                self.assertTrue(ok)
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], title.rstrip(":"))
                self.assertEqual(snippet["description"], caption)
                self.assertIn("شاید قهرمان شویم", snippet["description"])

    def test_ambiguous_or_qualified_event_is_not_made_certain(self):
        import source_packaging as packaging
        cases = ("درخواست احتمالی مربی نمونه از نوید نمونه برای حفظ نتیجه",
                 "درخواست مربی نمونه از نوید نمونه برای حفظ نتیجه؟",
                 "درخواست مربی نمونه از نوید نمونه برای حفظ نتیجه اما هنوز مشخص نیست",
                 "گفت‌وگو با هواداران سپیدار پس از پیروزی مقابل")
        for title in cases:
            with self.subTest(title=title):
                self.assertFalse(packaging._nominal_event_prose(title))
