import unittest

import source_packaging as packaging
from test_editorial_description import editorial_upload

BRAND="پُشتِ خَط"
TITLE="پشت خط/ آیا تیم نمونه در رقابت حاضر می‌شود؟"
EXPECTED=BRAND+"/ آیا تیم نمونه در رقابت حاضر می‌شود؟"


class CanonicalProgrammeBrandTests(unittest.TestCase):
    def test_source_locked_web_long_and_all_approval_routes(self):
        for route in ("telegram_review","manual_link","trusted_show",""):
            for reply in (None,{"title":0,"context":[]}):
                with self.subTest(route=route,reply=reply):
                    ok,insert,card,post,verify,_=editorial_upload(TITLE,"",route=route,reply=reply,
                        programme="POSHTE_KHAT" if route=="trusted_show" else None,
                        website_fields={"source_website_title":TITLE,
                                        "source_website_description":"در برنامه پشت‌خط درباره وضعیت تیم نمونه توضیح داده شد."})
                    self.assertTrue(ok)
                    snippet=insert.call_args.kwargs["body"]["snippet"]
                    topic = "آیا تیم نمونه در رقابت حاضر می‌شود؟"
                    self.assertEqual(snippet["title"], topic + " | " + BRAND)
                    self.assertTrue(snippet["description"].startswith("در برنامه پشت خط فوتبالی درباره وضعیت تیم نمونه توضیح داده شد."))
                    self.assertLessEqual(len(snippet["title"]),100)
                    if card:
                        verify.assert_called_once()
                        self.assertEqual(verify.call_args.args[2],{k:snippet[k] for k in ("title","description","tags")})

    def test_exact_instagram_caption_is_untouched_and_title_is_marked(self):
        raw="پشت خط/ آیا تیم نمونه در رقابت حاضر می‌شود؟\n\n#پشت_خط"
        ok,insert,*_=editorial_upload(TITLE,"",instagram=True,short=True,caption=raw,raw_caption=raw)
        self.assertTrue(ok)
        snippet=insert.call_args.kwargs["body"]["snippet"]
        self.assertEqual(snippet["title"],EXPECTED)
        self.assertEqual(snippet["description"],raw)

    def test_only_actual_name_marked_and_safe_length(self):
        text="در برنامه پشت‌خط، مهدی از پشت خط دروازه صحبت کرد. #پشت_خط https://example.invalid/پشت-خط"
        self.assertEqual(packaging.canonicalize_poshte_khat(text,programme=True),
            "در برنامه "+BRAND+"، مهدی از پشت خط دروازه صحبت کرد. #پشت_خط https://example.invalid/پشت-خط")
        self.assertEqual(packaging.canonicalize_poshte_khat("پشت خط دروازه"),"پشت خط دروازه")
        self.assertEqual(packaging.canonicalize_poshte_khat("نشست خبری مربی تیم نمونه"),"نشست خبری مربی تیم نمونه")
        for spelling in ("پشت خط","پُشت خط","پشتِ خَط","پُشتِ‌ خَط","پشت‌خط","پشتخط"):
            self.assertEqual(packaging.canonicalize_poshte_khat(spelling+"/ صحبت درباره بازی"),BRAND+"/ صحبت درباره بازی")
        raw="پشت خط | گفت‌وگو با مربی تیم نمونه | "+"ب"*100
        fitted=packaging.website_source_title(raw,"","POSHTE_KHAT")
        self.assertTrue(fitted.startswith(BRAND))
        self.assertLessEqual(len(fitted),100)

    def test_bot_written_description_marks_only_programme_name(self):
        text="در برنامه پشت خط، کارشناس درباره وضعیت تیم نمونه توضیح داد."
        ok,insert,*_=editorial_upload(TITLE,"",short=True,caption=text,exact=False,
            supplied_metadata={"title":TITLE,"description":text,"tags":["فوتبالی"]})
        self.assertTrue(ok)
        snippet=insert.call_args.kwargs["body"]["snippet"]
        self.assertEqual(snippet["title"],EXPECTED)
        self.assertIn(BRAND,snippet["description"])
        self.assertNotIn("برنامه پشت خط",snippet["description"])
        # Normalization of ordinary website metadata must never invent a brand.
        plain="نشست خبری مربی تیم نمونه پیش از مسابقه"
        ok,insert,*_=editorial_upload(plain,"",website_fields={"source_website_title":plain,
                                         "source_website_description":"مربی درباره آمادگی تیم توضیح داد."})
        self.assertTrue(ok)
        self.assertNotIn(BRAND,insert.call_args.kwargs["body"]["snippet"]["title"])
        self.assertNotIn(BRAND,insert.call_args.kwargs["body"]["snippet"]["description"])

    def test_source_title_length_is_checked_after_marks_without_slicing(self):
        start="پشت خط/ "
        tail="گفت‌وگو با مربی درباره آماده‌سازی تیم و برنامه مسابقه "
        title=start+tail+"ب"*(100-len(start)-len(tail))
        self.assertEqual(len(title),100)
        self.assertEqual(packaging.website_source_title(title,"","POSHTE_KHAT"),"")
        fit=title[:-3]
        marked=packaging.website_source_title(fit,"","POSHTE_KHAT")
        self.assertLessEqual(len(marked),100)
        self.assertTrue(marked.startswith(BRAND))
        self.assertEqual(marked,BRAND+fit[len("پشت خط"):])

    def test_trusted_episode_keeps_utterance_and_remaining_source_copy(self):
        utterance = "کاظم اولیایی: در حق پرسپولیس ظلم شده!"
        title = "پشت خط/ " + utterance
        body = "در این قسمت از برنامه پشت خط با مهمان برنامه درباره فوتبال صحبت کردیم."
        rest = "\n\nگفت‌وگو درباره مسابقهٔ بعدی ادامه دارد."
        ok, insert, _, post, verify, _ = editorial_upload(
            title, body + rest, route="trusted_show", programme="POSHTE_KHAT")
        self.assertTrue(ok)
        post.assert_not_called()
        snippet = insert.call_args.kwargs["body"]["snippet"]
        self.assertEqual(snippet["title"], utterance + " | " + BRAND)
        self.assertTrue(snippet["description"].startswith(body.replace("پشت خط", "پشت خط فوتبالی") + rest))
        self.assertTrue(snippet["description"].endswith("https://footballi.net/video/123456"))
        self.assertIn("#فوتبالی", snippet["description"])
        self.assertEqual(verify.call_args.args[2], {k: snippet[k] for k in ("title", "description", "tags")})

    def test_episode_style_is_bounded_and_repeatable(self):
        tail = "مربی: شاید برنگردم / دلایل تصمیمم را توضیح دادم"
        for label in ("پشت خط/", "پُشتِ‌ خَط / ", "پشت‌خط／", "  پشت   خط  |  ", BRAND + " | "):
            self.assertTrue(packaging.poshte_khat_episode(label + tail))
            self.assertEqual(packaging.episode_title(label + tail), BRAND + " | " + tail)
        full = BRAND + "/" + "ب" * (99 - len(BRAND))
        self.assertEqual(packaging.episode_title(full), full)
        self.assertEqual(len(full), 100)
        footer = "\n\n#پشت_خط #فوتبالی\nhttps://footballi.net/video/123456/پشت-خط"
        for name in ("پشت‌خط", BRAND, "پشت خط فوتبالی", BRAND + " فوتبالی"):
            original = "در این قسمت از برنامه " + name + " با مربی صحبت کردیم." + footer
            styled = packaging.episode_intro(original)
            self.assertEqual(styled, "در این قسمت از برنامه پشت خط فوتبالی با مربی صحبت کردیم." + footer)
            self.assertEqual(packaging.episode_intro(styled), styled)
        full = "در برنامه پشت خط " + "ب" * (5000 - len("در برنامه پشت خط "))
        self.assertEqual(packaging.episode_intro(full), full)

    def test_incidental_mentions_do_not_style_an_episode(self):
        for title in ("پشت خط دروازه / نظر داور", "مصاحبه درباره برنامه پشت خط/ توضیح مربی",
                      "ویدیوکست | پشت خط", "پشت خط تلفن", "پشت خط/"):
            self.assertFalse(packaging.poshte_khat_episode(title))
        title = "یادآوری صحبت‌های مربی در برنامه پشت خط"
        ok, insert, *_ = editorial_upload(title, "در برنامه پشت خط مربی به پرسش‌ها پاسخ داد.")
        self.assertTrue(ok)
        snippet = insert.call_args.kwargs["body"]["snippet"]
        self.assertNotIn("پشت خط فوتبالی", snippet["description"])
        self.assertFalse(snippet["title"].startswith(BRAND + " | "))

    def test_trusted_website_title_edges_and_unchanged_metadata(self):
        topic = "مربی: شاید برنگردم / تصمیمی نگرفتم!"
        expected = topic + " | " + BRAND
        body = "در این قسمت از برنامه پشت خط درباره تصمیم مربی صحبت کردیم."
        for title in ("پشت خط/" + topic, "پُشتِ‌ خَط／" + topic, "پشت خط فوتبالی | " + topic,
                      topic + "/پشت‌خط", expected, "پشت خط | " + expected, "پشت خط/پشت خط/" + topic):
            with self.subTest(title=title):
                ok, insert, _, post, verify, _ = editorial_upload(
                    title, body, route="trusted_show", programme="POSHTE_KHAT")
                self.assertTrue(ok)
                snippet = insert.call_args.kwargs["body"]["snippet"]
                self.assertEqual(snippet["title"], expected)
                self.assertEqual(packaging.subject_first_episode_title(expected), expected)
                self.assertEqual(snippet["description"].splitlines()[0], body.replace("پشت خط", "پشت خط فوتبالی"))
                self.assertEqual(verify.call_args.args[2]["title"], expected)
                post.assert_not_called()

    def test_trusted_website_boundary_preserves_complete_subject_and_file_gate(self):
        for space in (1, 3):
            start = "مربی: هنوز درباره مسابقه بعدی تصمیمی نگرفته‌ایم "
            topic = start + "ب" * (100 - len(start) - space - len(BRAND))
            title = BRAND + "/" + topic
            ok, insert, *_ = editorial_upload(title, "برنامه با حضور مربی برگزار شد.",
                                               route="trusted_show", programme="POSHTE_KHAT")
            self.assertTrue(ok)
            self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"],
                             topic + ("|" if space == 1 else " | ") + BRAND)
        ok, insert, *_ = editorial_upload(TITLE, "گفت‌وگو درباره بازی آینده برگزار شد.", changed_file=True,
                                          route="trusted_show", programme="POSHTE_KHAT")
        self.assertFalse(ok)
        insert.assert_not_called()

    def test_overlong_episode_uses_whole_section_or_stays_on_title_hold(self):
        subject = "گفت‌وگو با مربی تیم نمونه درباره مسابقه آینده"
        for sep in (" | ", " "):
            title = "پشت خط | " + subject + sep + "ب" * 110
            ok, insert, *_ = editorial_upload(title, "", route="trusted_show", programme="POSHTE_KHAT")
            if sep == " ":
                self.assertFalse(ok)
                insert.assert_not_called()
            else:
                self.assertTrue(ok)
                self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"], subject + " | " + BRAND)

    def test_trusted_other_programme_and_incidental_phrase_are_unchanged(self):
        for title, programme in (("ویدیوکست | فوتبال ایران", "VIDEOCAST"),
                                 ("مربی: توپ از پشت خط دروازه برگشت", "POSHTE_KHAT")):
            ok, insert, *_ = editorial_upload(title, "مربی درباره مسابقه توضیح داد.",
                                              route="trusted_show", programme=programme)
            self.assertTrue(ok)
            self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"], title)

    def test_exact_page_identity_and_source_title_control_the_reorder(self):
        topic = "مهمان: هنوز برای فصل بعد تصمیمی نگرفته‌ام"
        body = "در برنامه پشت خط درباره تصمیم مهمان برای فصل بعد صحبت کردیم."
        for route in ("telegram_review", "manual_link", ""):
            for source in ("پشت‌خط/" + topic, topic + "/پشت خط", BRAND + " | " + topic + " | پشت خط"):
                with self.subTest(route=route, source=source):
                    ok, insert, _, _, verify, _ = editorial_upload(
                        "عنوان دیگر در صف", body, route=route,
                        website_fields={"source_website_title": source})
                    self.assertTrue(ok)
                    snippet = insert.call_args.kwargs["body"]["snippet"]
                    self.assertEqual(snippet["title"], topic + " | " + BRAND)
                    self.assertEqual(snippet["description"].splitlines()[0], body.replace("پشت خط", "پشت خط فوتبالی"))
                    if route:
                        self.assertEqual(verify.call_args.args[2]["title"], snippet["title"])

    def test_unverified_page_and_non_episode_mentions_do_not_move(self):
        for source, exact, expected in (
            (TITLE, False, BRAND + " | آیا تیم نمونه در رقابت حاضر می‌شود؟"),
            ("پشت خط/ ویدیوی فوتبالی", True, BRAND + " | ویدیوی فوتبالی"),
            ("گفت‌وگو درباره برنامه پشت خط", True, "گفت‌وگو درباره برنامه " + BRAND),
            ("ویدیوکست فوتبالی | بحث درباره فوتبال / پشت خط", True,
             "ویدیوکست فوتبالی | بحث درباره فوتبال / " + BRAND),
        ):
            with self.subTest(source=source):
                ok, insert, *_ = editorial_upload(source, "گفت‌وگوی این هفته درباره تیم نمونه بود.",
                                                   exact=exact, route="manual_link")
                self.assertTrue(ok)
                self.assertEqual(insert.call_args.kwargs["body"]["snippet"]["title"], expected)

    def test_reviewed_episode_still_requires_the_approved_bytes(self):
        for route in ("telegram_review", "manual_link"):
            ok, insert, _, _, verify, _ = editorial_upload(
                TITLE, "در برنامه پشت خط مربی درباره مسابقه توضیح داد.", route=route, changed_file=True)
            self.assertFalse(ok)
            self.assertTrue(verify.call_args.args[2]["title"].endswith(" | " + BRAND))
            insert.assert_not_called()
