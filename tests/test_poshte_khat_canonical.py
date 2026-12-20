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
                    self.assertEqual(snippet["title"], BRAND + " | آیا تیم نمونه در رقابت حاضر می‌شود؟")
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
        self.assertEqual(snippet["title"], BRAND + " | " + utterance)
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
