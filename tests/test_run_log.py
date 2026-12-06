import unittest

from growth_report import build_report
from run_log import comment_lines, reason_text, VIDEO_REASONS


class RunLogTests(unittest.TestCase):
    def test_ai_wait_is_visible_without_claiming_replies_or_errors(self):
        lines = "\n".join(comment_lines({
            "discovered": 8, "reviewed": 0, "remaining": 61, "ai_retries": 8,
            "errors": 0, "deferred": ["ai_unavailable"],
        }))
        self.assertIn("8 queued for AI retry in this run; 0 processing errors", lines)
        self.assertIn("The AI did not return usable decisions", lines)
        self.assertIn("Sent 0 replies", lines)

    def test_current_summary_does_not_reuse_counts_from_non_running_stages(self):
        report = build_report({
            "last_run": {"uploads": {"main": 42}},
            "comment_manager": {"last_run": {"replied": 42}},
        }, {"video": "skipped", "comments": "failure"})
        self.assertNotIn("Published 42", report)
        self.assertNotIn("Sent 42", report)
        self.assertIn("Process video queue:** Not run", report)
        self.assertIn("Failed. Open the Review YouTube comments step log", report)

    def test_video_reasons_and_counts_include_large_video_upload_result(self):
        report = build_report({"last_run": {
            "uploads": {"main": 1, "priority_editorial": 1},
            "telegram_proposals": {"sent": 1, "waiting_by_reason": {"editorial_approval_missing": 2}},
            "media_retries": {"download_failed": 1},
        }}, {"video": "success", "large": "success"})
        self.assertIn("Published 2 videos", report)
        self.assertIn("Waiting for editorial approval", report)
        self.assertIn("stayed queued for retry", report)
        self.assertIn("approved large-video retry:** Finished", report)

    def test_unknown_free_form_reason_is_not_reprinted(self):
        self.assertEqual(reason_text("private free-form output", VIDEO_REASONS, "See log."), "See log.")
