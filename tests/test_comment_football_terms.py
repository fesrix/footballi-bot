"""Hand-labelled synthetic pairs, independent of provider output quality."""
import unittest

import comment_manager as cm
import test_comment_admin as admin
from test_comment_recovery import decision


# Viewer text, proposed reply, provider anchor, tone. No real viewer data.
USEFUL = (
    ("پرس از جلو چه نتیجه‌ای داره؟", "اگه پرس هماهنگ باشه، حریف وقت کمتری برای پاس داره.", "پرس", "LITERAL"),
    ("گلر چرا این‌قدر جلو میاد؟", "دروازه‌بان می‌تونه فضای پشت دفاع رو پوشش بده.", "گلر", "LITERAL"),
    ("چطوری ضدحمله رو مهار کنیم؟", "اگه هافبک عقب بمونه، مسیر ضد حمله بسته‌تر می‌شه.", "ضدحمله", "LITERAL"),
    ("چرا پاس تو عمق جواب می‌ده؟", "پاس عمقی می‌تونه مهاجم رو پشت دفاع صاحب توپ کنه.", "پاس تو عمق", "LITERAL"),
    ("بازپخش برخورد خیلی کوتاهه", "تکرار صحنه از قبل برخورد می‌تونه شروع تماس رو روشن کنه.", "بازپخش", "LITERAL"),
    ("کاش تصویر آهسته هم داشتین", "نمای آهسته می‌تونه لحظه تماس رو واضح‌تر نشون بده.", "تصویر آهسته", "LITERAL"),
    ("چه داوری عالی، فقط پنالتیها رو ندید!", "برای بررسی پنالتی، یه زاویه دیگه می‌تونه شدت تماس رو روشن‌تر کنه.", "پنالتیها", "SARCASM"),
    ("کاش صدای ورزشگاه بیشتر بود", "صدای ورزشگاه می‌تونه حس سکوها رو بهتر منتقل کنه.", "ورزشگاه", "LITERAL"),
    ("چرا هافبک‌ها عقب می‌مونن؟", "اگه هافبک عقب بمونه، می‌تونه جلوی ضدحمله رو بگیره.", "هافبک", "LITERAL"),
)

ABSTAIN = (
    ("گلر رو بیار واسه کل‌کل", "دروازه‌بان می‌تونه فضای پشت دفاع رو پوشش بده.", "گلر", "LITERAL"),
    ("گلر کدوم تیم بهتره؟", "دروازه‌بان می‌تونه فضای پشت دفاع رو پوشش بده.", "گلر", "BANTER"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان مصدومه ولی می‌تونه فضای دفاع رو پوشش بده.", "گلر", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان می‌تونه فضا رو ببنده. گل هم سالمه.", "گلر", "LITERAL"),
    ("چطور ضدحمله رو بگیریم؟", "ضد حمله می‌تونه دفاع رو به هم بریزه.", "ضد حمله", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان استقلال می‌تونه بهتر باشه.", "گلر", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان دقیقه ۷۰ اخراج شد.", "گلر", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان می‌تونه بهتر باشه.", "گلر", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان می‌تونه پشت دفاع رو پوشش بده.", "داور", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان می‌تونه پشت دفاع رو پوشش بده.", "", "LITERAL"),
    ("گلر رشوه گرفته؟", "دروازه‌بان می‌تونه فضا رو ببنده.", "گلر", "LITERAL"),
    ("چه داوری عالی، فقط پنالتیها رو ندید!", "آره، پنالتی می‌تونه بازی رو عوض کنه.", "پنالتی", "SARCASM"),
    ("چه داوری عالی، فقط پنالتیها رو ندید!", "پنالتی می‌تونه بازی رو عوض کنه.", "پنالتی", "LITERAL"),
    ("بازپخش برخورد خیلی کوتاهه", "تکرار صحنه می‌تونه گل رو نشون بده.", "تدوین", "LITERAL"),
    ("پاس گلر خوب بود", "دروازه‌بان می‌تونه فضا رو ببنده.", "پاس گلر", "LITERAL"),
    ("اهل کل‌کل هستی؟", "کیسه‌کش‌ها می‌تونن برن خونه.", "کل", "BANTER"),
    ("نتیجه بازی پرس چند شد؟", "پرس می‌تونه باعث برد بشه.", "پرس", "LITERAL"),
    ("بازپخش گل رو کی زد؟", "تکرار صحنه می‌تونه گلزن رو نشون بده.", "بازپخش", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان می‌تونه جلو بیاد چون مربی دستور داد.", "گلر", "LITERAL"),
    ("گلر چرا جلو میاد؟", "دروازه‌بان می‌تونه به تیم کمک کنه.", "گلر", "LITERAL"),
)


class FootballTerms(unittest.TestCase):
    def test_labelled_pairs_through_runner(self):
        for expected, pairs in ((True, USEFUL), (False, ABSTAIN)):
            for i, (text, reply, anchor, tone) in enumerate(pairs):
                with self.subTest(expected=expected, index=i):
                    counts = admin.AdminTests().replay(
                        text, decision("REPLY", reply, anchor, tone),
                        expected=reply if expected else "", fallback=bool(i % 2))
                    self.assertEqual(any(k.endswith(".draft_equivalent_anchor") for k in counts),
                                     expected and 1 <= i <= 6)

    def test_no_override_of_valid_ignore_or_bait(self):
        for text in ("گلر چرا جلو میاد؟", "کاش بازپخش بیشتر بود", "واسه کل‌کل اومدی؟"):
            counts = admin.AdminTests().replay(text, decision())
            self.assertFalse(any(k.endswith(".ready") for k in counts))

    def test_factual_questions_still_require_evidence(self):
        for text in ("نتیجه بازی چی شد؟", "نتیجه پرس از جلو تو بازی امروز چند شد؟",
                     "بازی تیم ملی چه نتیجه‌ای داشت؟"):
            self.assertEqual(cm.context.intent_of(text), "result")
        self.assertEqual(cm.context.intent_of(USEFUL[0][0]), "tactics")
