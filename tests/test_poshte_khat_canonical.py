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
                    self.assertEqual(snippet["title"],EXPECTED)
                    self.assertIn("در برنامه "+BRAND+" درباره وضعیت تیم نمونه توضیح داده شد.",snippet["description"])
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
