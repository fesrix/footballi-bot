import unittest
from unittest.mock import Mock, MagicMock, patch

import telegram_review as telegram


class InstagramShareTests(unittest.TestCase):
    def response(self, status, location=None):
        result=Mock(status_code=status,headers={"Location":location} if location else {})
        result.__enter__=Mock(return_value=result)
        result.__exit__=Mock(return_value=False)
        return result

    def test_owner_poll_two_public_share_redirects_deduplicates_canonical_review(self):
        state={"telegram_review":{"items":{},"offset":0}}
        reviewer=telegram.TelegramReview("fixture",12)
        def message(n,text,owner=12):
            return {"update_id":n,"message":{"message_id":n,"from":{"id":owner},
                    "chat":{"id":owner,"type":"private"},"text":text}}
        updates=[message(1,"https://www.instagram.com/share/ExampleShareOne"),
                 message(2,"/upload https://www.instagram.com/share/ExampleShareTwo"),
                 message(3,"https://www.instagram.com/reel/ExampleReelOne/"),
                 message(4,"https://www.instagram.com/share/Untrusted",owner=99)]
        session=MagicMock()
        http=Mock()
        session.__enter__.return_value=http
        http.get.side_effect=[self.response(302,"/reel/ExampleReelOne/"),self.response(301,"https://instagram.com/reel/ExampleReelTwo/?tracking=1")]
        with patch.dict("os.environ",{"FOOTBALLI_TELEGRAM_PREVIEW_ONLY":"false"}), \
             patch.object(reviewer,"call",return_value=updates),patch.object(telegram.requests,"Session",return_value=session):
            reviewer.poll(state,Mock())
        req=state["telegram_review"]["link_requests"]
        self.assertEqual(set(req),{"instagram:ExampleReelOne","instagram:ExampleReelTwo"})
        self.assertTrue(all(x["instagram_review"] for x in req.values()))
        self.assertEqual(http.get.call_count,2)
        self.assertFalse(http.get.call_args.kwargs["allow_redirects"])
        self.assertFalse(http.trust_env)
        self.assertIn("از قبل",state["telegram_review"]["receipts"]["3"])

    def test_force_multiple_and_invalid_targets_never_follow(self):
        reviewer=telegram.TelegramReview("fixture",12)
        state={}
        with patch.object(telegram.requests,"Session") as session:
            self.assertIn("/force",reviewer.register_link(state,"https://instagram.com/share/abc",1,force=True))
            self.assertIn("یک لینک",reviewer.register_link(state,"https://instagram.com/share/a https://instagram.com/share/b",2))
            session.assert_not_called()
        for target in ("https://evil.invalid/reel/ABC","http://instagram.com/reel/ABC",
                       "https://instagram.com.evil.invalid/reel/ABC","https://instagram.com/accounts/login/",
                       "https://user@instagram.com/reel/ABC"):
            session=MagicMock()
            http=session.__enter__.return_value
            http.get.return_value=self.response(302,target)
            with patch.object(telegram.requests,"Session",return_value=session):
                self.assertIn("لینک مستقیم",reviewer.register_link(state,"https://instagram.com/share/abc",3))
            http.get.assert_called_once()
        self.assertFalse(state.get("telegram_review",{}).get("link_requests"))

    def test_redirect_loop_and_nonredirect_page_fail_without_parsing_html(self):
        for target,status,count in (("/share/abc",302,1),(None,200,1),("/share/def",302,2)):
            http=MagicMock()
            http.__enter__.return_value.get.return_value=self.response(status,target)
            with patch.object(telegram.requests,"Session",return_value=http):
                self.assertEqual(telegram.resolve_instagram_share("https://instagram.com/share/abc"),"")
            self.assertEqual(http.__enter__.return_value.get.call_count,count)
