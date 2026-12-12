import unittest

from test_editorial_description import editorial_upload


class GroundedEventMetadataTests(unittest.TestCase):
    def test_website_title_claim_and_official_context_survive_in_all_model_paths(self):
        for route in ("telegram_review", "manual_link"):
            for reply in (None, {"refusal": "fixture"}, {"title": 0, "context": [],
                    "prose": "این ویدیو شامل نشست خبری مربی سپیدار است."}):
                with self.subTest(route=route, reply=reply):
                    title = "مربی سپیدار: شاید در نیم فصل بازیکن دیگری بگیریم"
                    published, insert, _, _, _, _ = editorial_upload(
                        title, "نشست خبری مربی سپیدار پس از مسابقه", route=route, reply=reply)
                    self.assertTrue(published)
                    body = insert.call_args.kwargs["body"]["snippet"]["description"].splitlines()[0]
                    self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"], title)
                    self.assertEqual(body, "نشست خبری مربی سپیدار پس از مسابقه")

    def test_no_other_match_score_in_claim(self):
        title = "نوید نمونه: بازی سختی مقابل تیم سپیدار خواهیم داشت"
        editorial = "صحبت‌های نوید نمونه بعد از بازی دوستانه با تیم ساحل تیم ساحل امروز ۴-۱ شکست خورد."
        published, insert, *_ = editorial_upload(title, editorial)
        self.assertTrue(published)
        body = insert.call_args.kwargs["body"]["snippet"]["description"].splitlines()[0]
        self.assertIn("بازی سختی مقابل تیم سپیدار", body)
        self.assertNotIn("۴-۱", body)

    def test_long_caption_event_before_purpose_clause(self):
        title = ("نوید نمونه در مسابقه با تیم سپیدار موفق شد گلزنی کند تا برای هواداران "
                 "تیمش آن موقعیت دشواری را که در مسابقه قبلی نتوانسته بود استفاده کند جبران کند!")
        published, insert, *_ = editorial_upload(title, "", caption=title, instagram=True, short=True)
        self.assertTrue(published)
        snippet = insert.call_args.kwargs["body"]["snippet"]
        self.assertIn("گلزنی کند", snippet["title"])
        self.assertIn("نوید نمونه", snippet["title"])
        self.assertIn("گلزنی", snippet["description"])

    def test_attributed_multiline_caption(self):
        title = "هوادار نوجوان سپیدار: به عشق آقا نوید"
        caption = ".\n" + title + "\n اومدیم، امیدواریم که لباسش را بگیریم\n\n#سپیدار"
        published, insert, *_ = editorial_upload(title, "", caption=caption, instagram=True, short=True)
        self.assertTrue(published)
        self.assertIn("امیدواریم", insert.call_args.kwargs["body"]["snippet"]["description"])

    def test_independent_prose_survives_invalid_title_index(self):
        import io
        from contextlib import redirect_stdout
        title = "مربی سپیدار: هنوز بازیکن جدیدی نگرفته‌ایم"
        body = "مربی سپیدار می‌گوید: هنوز بازیکن جدیدی نگرفته‌ایم."
        reply = {"title": 999, "context": [], "prose": body}
        log = io.StringIO()
        with redirect_stdout(log):
            ok, insert, *_ = editorial_upload(title, "", reply=reply)
        self.assertTrue(ok)
        self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["description"].splitlines()[0], body)
        self.assertIn("outcome=package_rejected", log.getvalue())
        self.assertIn("independent_prose_retained=true", log.getvalue())

    def test_alias_hashtags_are_deduplicated(self):
        import source_packaging as packaging
        title = "صحبت‌های بازیکنان سپیدارنو در پایان بازی با تیم سپیدار نو"
        body = packaging.caption_hashtags("#سپیدارنو #سپیدار_نو", title, "", False)
        self.assertEqual(sum(tag in body.split() for tag in ("#سپیدارنو", "#سپیدار_نو")), 1)

    def test_cannot_promote_claim_or_condition_to_completed_event(self):
        import source_packaging as packaging
        for prefix in ("نوید نمونه گفت تیم سپیدار", "اگر تیم سپیدار", "به گفته نوید نمونه تیم سپیدار"):
            self.assertFalse(packaging.independent_event_title(
                prefix + " موفق شد گلزنی کند تا برای هوادارانش خاطره بسازد"))

    def test_unrelated_editorial_result_does_not_replace_actual_event(self):
        title = "تیم سپیدار در دیدار دوستانه با تیم ساحل با نتیجه ۲ بر ۱ پیروز شد"
        editorial = "نشست خبری مربی تیم منطقه پیش از مسابقه با تیم دیگر"
        ok, insert, *_ = editorial_upload(title, editorial, short=True)
        self.assertTrue(ok)
        body = insert.call_args.kwargs["body"]["snippet"]["description"].splitlines()[0]
        self.assertIn("۲ بر ۱", body)
        self.assertNotIn("تیم منطقه", body)
