"""Offline regression for editorial long-review scheduling."""
import unittest

import footballi_uploader as uploader

NOW = 1_798_040_000


def item(title, age, due, *, delayed=False, attempted=0):
    return {"title": title, "source_published_at": NOW - age,
            "next_media_attempt": due, "slow_review_transfer": delayed,
            "long_review_attempt_at": attempted}


class FreshLongReviewOrderTests(unittest.TestCase):
    def order(self, *items):
        return sorted(items, key=lambda x: uploader.long_review_order(x, NOW))

    def test_two_recent_press_conferences_precede_old_failed_short(self):
        older = item("واکنش بازیکن به تعویض", 7200, NOW - 1800)
        first = item("نشست خبری سهراب بختیاری زاده پس از بازی", 1800, NOW - 900, delayed=True)
        second = item("نشست خبری افشین قطبی سرمربی ملوان پس از بازی", 1200, NOW - 300, delayed=True)
        self.assertEqual(self.order(older, second, first), [first, second, older])

    def test_other_recent_slow_transfer_ahead_of_ordinary_retry(self):
        older = item("گفت و گو با بازیکن", 9000, NOW - 1800)
        fresh = item("گزارش اختصاصی", 900, NOW - 400, delayed=True)
        self.assertEqual(self.order(older, fresh), [fresh, older])

    def test_repeated_press_attempt_does_not_jump_queue(self):
        pending = item("گفت و گو با بازیکن", 1800, NOW - 120)
        retried = item("نشست خبری مربی", 1000, NOW - 400, delayed=True, attempted=NOW - 600)
        self.assertEqual(self.order(retried, pending), [pending, retried])

    def test_old_or_future_candidates_do_not_receive_fresh_priority(self):
        ordinary = item("مصاحبه", 2000, NOW - 300)
        old = item("نشست خبری مربی", 5 * 3600, NOW - 100, delayed=True)
        future = item("نشست خبری مربی دیگر", -60, NOW - 120, delayed=True)
        self.assertEqual(self.order(old, ordinary, future), [ordinary, future, old])
