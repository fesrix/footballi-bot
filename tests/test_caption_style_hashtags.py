import unittest

import source_packaging
from test_editorial_description import editorial_upload


class CaptionStyleHashtagTests(unittest.TestCase):
    def test_missing_model_hashtags_still_use_the_long_videos_real_subjects(self):
        title = "اعتراض هواداران به تاجرنیا؛ تمرکزتان روی تیم فوتبال استقلال باشد!"
        editorial = 'گفت و گوی اختصاصی فوتبالی با هواداران پیش از بازی استقلال ">استقلال و شمس آذر'
        for reply in (None, {"refusal": "test"}, {"title": 0, "context": [],
                                                "hashtags": ["وایرال", "پرسپولیس"]}):
            with self.subTest(reply=reply):
                ok, insert, _, _, verify, _ = editorial_upload(title, editorial, reply=reply)
                self.assertTrue(ok)
                verify.assert_called_once()
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], title)
                description = snippet["description"]
                self.assertTrue(description.startswith(
                    "فوتبالی قبل از بازی استقلال و شمس آذر با هواداران گفت‌وگوی اختصاصی داشته."))
                for tag in ("#استقلال", "#شمس_آذر", "#تاجرنیا"):
                    self.assertIn(tag, description)
                self.assertNotIn("#پرسپولیس", description)
                self.assertNotIn("#وایرال", description)
                self.assertNotIn("#Shorts", description)
                self.assertIn("در سایت فوتبالی ببینید:", description.splitlines()[-1])

    def test_short_retains_source_based_club_tag_without_model(self):
        ok, insert, _, _, _, _ = editorial_upload(
            "فجری‌ها به ورزشگاه پارس رسیدند", "ویدیوی جدید صفحه رسمی باشگاه فجر‌سپاسی شیراز",
            caption="حواشی جنجالی را در سایت فوتبالی مشاهده کنید | پرسپولیس,لیدز", short=True)
        self.assertTrue(ok)
        snippet = insert.call_args.kwargs["body"]["snippet"]
        self.assertIn("فجری‌ها به ورزشگاه پارس رسیدند.", snippet["description"])
        self.assertRegex(snippet["description"], r"#فجر_?سپاسی\b")
        self.assertEqual(snippet["description"].count("#Shorts"), 1)
        self.assertNotIn("#پرسپولیس", snippet["description"])
        self.assertEqual(snippet["tags"], ["فوتبالی", "Footballi"])

    def test_keeps_quoted_and_attributed_wording_without_forcing_a_casual_voice(self):
        quote = "او گفت: «پیش از بازی توضیحاتی ارائه کردم.»"
        self.assertEqual(source_packaging.plain_caption_style(quote), quote)
        claim = "نوید می‌گوید بازی هنوز قطعی نیست."
        self.assertEqual(source_packaging.plain_caption_style(claim), claim)

    def test_does_not_conflate_nearby_club_names_or_add_generic_hashtags(self):
        desc = source_packaging.caption_hashtags(
            "موضوع روز.\n\n#فوتبال_ایران #استقلال #ترند",
            "نشست خبری استقلال خوزستان پیش از بازی", " ", False)
        self.assertIn("#استقلال_خوزستان", desc)
        self.assertNotIn("#استقلال", desc.split())
        self.assertNotIn("#فوتبال_ایران", desc)
        self.assertIn("#نشست_خبری", desc)
