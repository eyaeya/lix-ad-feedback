"""对话式登录：拿不出浏览器时的备选。先替用户申请短信，再提交用户收到的验证码。

进行到一半的流程要跨两次命令保存；人机验证在对话里做不了，遇到就停并指向另一条路。
"""

import json
import tempfile
import unittest

from lix_test_support import FAKE_CODE, FAKE_DEVICE_ID, FAKE_PHONE, Replies, reply
from lix import config, login_text
from lix.errors import EXIT_CAPTCHA_REQUIRED, EXIT_OK, EXIT_RATE_LIMITED, EXIT_UPSTREAM, EXIT_USAGE, LixError
from lix.session import IDENTITY_FILE, PENDING_FILE, SESSION_FILE, Home
from test_lix_account import MAIN_TOKEN, NOW, make_identity, saved
from test_lix_login import oauth_callback, setup_replies, token_reply

CAPTCHA = {"cid": "captcha-session", "requires": {"SLIDING": {"strategy": "DX", "t_connect": "fake-app-id"}}}
SSO = reply(status=300, headers=[("Set-Cookie", "sso_token=fake-chat-sso; Path=/; Secure; HttpOnly")])
ASKED = {"ok": True, "status": "sms_sent", "retry_after": 60, "expires_in": 600, "next": "lix login --code <六位验证码>"}
LOGGED_IN = {"ok": True, "logged_in": True, "expires_at": "2027-04-15 16:00", "days_left": 90, "next": "lix feedback"}
CAPTCHA_STOP = {"ok": False, "status": "captcha_required", "message": login_text.CAPTCHA_MESSAGE, "next": "lix import"}
PENDING_KEYS = ["cid", "code_submitted", "cookies", "created_at", "device_id", "phone", "stage", "state", "verifier", "version"]


class PendingCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Home(temporary.name)
        self.home.save_json(IDENTITY_FILE, make_identity().to_json())
        self.now = NOW

    def clock(self):
        return self.now

    def ask(self, transport, phone=FAKE_PHONE):
        return login_text.request_sms(self.home, transport, phone, clock=self.clock)

    def give(self, transport, code=FAKE_CODE):
        return login_text.submit_code(self.home, transport, code, clock=self.clock)

    def finish_replies(self, asked):
        """提交验证码那一步之后的应答。授权码跳转里的 state 取自申请短信时实际发出的值。"""
        return [reply({"challenge_token": "fake-sms-proof"}), reply(), oauth_callback(asked), token_reply()]

    def pending(self):
        return self.home.load_json(PENDING_FILE)

    def begun(self):
        """已经申请过短信：返回那时的传输记录，提交验证码那一步的应答要用到它。"""
        asked = Replies(setup_replies(first=SSO))
        self.ask(asked)
        return asked


class AskForSmsTest(PendingCase):
    def test_asking_for_a_sms_saves_the_progress_for_ten_minutes(self):
        transport = Replies(setup_replies(first=SSO))
        self.assertEqual(self.ask(transport), (ASKED, EXIT_OK))
        stored = self.pending()
        self.assertEqual(sorted(stored), PENDING_KEYS)
        self.assertEqual((stored["version"], stored["created_at"], stored["device_id"], stored["stage"], stored["phone"]),
                         (1, NOW, FAKE_DEVICE_ID, "sms_sent", "+86" + FAKE_PHONE))
        self.assertEqual([cookie["value"] for cookie in stored["cookies"]], ["fake-chat-sso"])
        self.assertIsNone(self.home.load_json(SESSION_FILE))

    def test_retry_after_is_omitted_when_server_does_not_provide_one(self):
        transport = Replies(setup_replies({"cid": "challenge-session", "requires": {"verify_code": True}}, first=SSO))
        payload, code = self.ask(transport)
        self.assertEqual(code, EXIT_OK)
        self.assertNotIn("retry_after", payload)

    def test_captcha_cannot_be_done_in_a_conversation_so_it_stops_and_points_to_the_other_way(self):
        transport = Replies(setup_replies(CAPTCHA, first=SSO))
        self.assertEqual(self.ask(transport), (CAPTCHA_STOP, EXIT_CAPTCHA_REQUIRED))
        self.assertEqual((self.pending(), self.home.load_json(SESSION_FILE)), (None, None))
        for word in ("lix login", "复制", "lix import"):
            self.assertIn(word, CAPTCHA_STOP["message"])

    def test_failures_leave_no_progress_behind(self):
        for failure, status, code in ((reply(status=429, headers={"Retry-After": "90"}), "rate_limited", EXIT_RATE_LIMITED),
                                      (reply({"requires": {"FACE": True}}), "upstream", EXIT_UPSTREAM)):
            with self.subTest(status=status):
                with self.assertRaises(LixError) as caught:
                    self.ask(Replies(setup_replies(first=SSO)[:-1] + [failure]))
                self.assertEqual((caught.exception.status, caught.exception.exit_code), (status, code))
                self.assertIsNone(self.pending())

    def test_bad_phone_number_is_refused_before_any_request(self):
        transport = Replies()
        with self.assertRaises(LixError) as caught:
            self.ask(transport, "not-a-phone")
        self.assertEqual((caught.exception.status, transport.calls, self.pending()), ("usage", [], None))

    def test_existing_login_means_no_second_login_is_started(self):
        self.home.save_json(SESSION_FILE, saved())
        transport = Replies()
        payload, code = self.ask(transport)
        self.assertEqual((payload["logged_in"], payload["already_logged_in"], code, transport.calls), (True, True, EXIT_OK, []))

    def test_starting_over_replaces_an_earlier_attempt(self):
        self.ask(Replies(setup_replies(first=SSO)))
        earlier = self.pending()
        second = Replies(setup_replies(first=SSO))
        self.ask(second)
        self.assertEqual((sorted(self.pending()), len(second.calls)), (PENDING_KEYS, 6))
        self.assertNotEqual(self.pending()["state"], earlier["state"])
        # 后一次申请的进度是有效的：拿它完成登录。
        self.assertEqual(self.give(Replies(self.finish_replies(second)))[1], EXIT_OK)


class GiveCodeTest(PendingCase):
    def test_the_code_finishes_the_login_started_earlier_and_clears_the_progress(self):
        asked = self.begun()
        later = Replies(self.finish_replies(asked))
        self.assertEqual(self.give(later), (LOGGED_IN, EXIT_OK))
        self.assertIsNone(self.pending())
        stored = self.home.load_json(SESSION_FILE)
        self.assertEqual((stored["main"]["access_token"], stored["main"]["refresh_token"], stored["device_id"], stored["login_at"]),
                         (MAIN_TOKEN, "fake-refresh-token", FAKE_DEVICE_ID, NOW))
        self.assertEqual([cookie["value"] for cookie in stored["cookies"]], ["fake-chat-sso"])
        # 提交验证码用的是申请短信时保存下来的那个验证会话，带着那时存下的 Cookie。
        self.assertEqual((later.calls[0][0], later.calls[0][1]), ("POST", "https://id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/challenge-session"))
        self.assertIn("sso_token=fake-chat-sso", later.calls[0][2]["Cookie"])

    def test_wrong_code_can_be_given_again(self):
        asked = self.begun()
        transport = Replies([reply(status=400)] + self.finish_replies(asked))
        payload, code = self.give(transport, "111111")
        self.assertEqual((payload["ok"], payload["status"], code, payload["next"]),
                         (False, "code_rejected", EXIT_USAGE, "lix login --code <六位验证码>"))
        self.assertEqual(self.pending()["stage"], "sms_sent")
        self.now += 30
        self.assertEqual(self.give(transport), (LOGGED_IN, EXIT_OK))

    def test_http_200_requiring_verify_code_again_is_treated_as_code_rejected(self):
        asked = self.begun()
        transport = Replies([reply({"cid": "challenge-session", "requires": {"verify_code": True}})] + self.finish_replies(asked))
        payload, code = self.give(transport, "111111")
        self.assertEqual((payload["ok"], payload["status"], code, payload["next"]),
                         (False, "code_rejected", EXIT_USAGE, "lix login --code <六位验证码>"))
        self.assertEqual(self.pending()["stage"], "sms_sent")
        self.assertEqual(self.give(transport), (LOGGED_IN, EXIT_OK))

    def test_captcha_after_the_code_stops_and_clears_the_progress(self):
        self.begun()
        self.assertEqual(self.give(Replies([reply(CAPTCHA)])), (CAPTCHA_STOP, EXIT_CAPTCHA_REQUIRED))
        self.assertEqual((self.pending(), self.home.load_json(SESSION_FILE)), (None, None))

    def test_missing_expired_or_broken_progress_asks_to_start_over(self):
        transport = Replies()
        for situation in ("missing", "expired", "broken"):
            with self.subTest(situation=situation):
                self.home.delete(PENDING_FILE)
                if situation == "expired":
                    self.begun()
                    self.now += login_text.PENDING_LIFETIME + 1
                elif situation == "broken":
                    self.home.save_json(PENDING_FILE, {"version": 1, "stage": "sms_sent"})
                with self.assertRaises(LixError) as caught:
                    self.give(transport)
                error = caught.exception
                self.assertEqual((error.status, error.exit_code), ("usage", EXIT_USAGE))
                self.assertIn("lix login --phone", error.message + json.dumps(error.payload, ensure_ascii=False))
                self.assertIsNone(self.pending())          # 过期的、坏的进度都不留着
        self.assertEqual(transport.calls, [])

    def test_progress_is_good_for_exactly_ten_minutes(self):
        asked = self.begun()
        self.now += login_text.PENDING_LIFETIME
        self.assertEqual(self.give(Replies(self.finish_replies(asked)))[1], EXIT_OK)

    def test_progress_needs_the_signing_identity_it_was_started_with(self):
        self.begun()
        self.home.delete(IDENTITY_FILE)
        transport = Replies()
        with self.assertRaises(LixError) as caught:
            self.give(transport)
        self.assertEqual((caught.exception.status, transport.calls), ("usage", []))
        self.assertIsNone(self.home.load_json(IDENTITY_FILE))       # 不会在这里另申请一个身份
        # 签名身份被换成了另一台设备时也要拒绝继续。
        self.home.save_json(IDENTITY_FILE, make_identity().to_json())
        self.begun()
        self.home.save_json(IDENTITY_FILE, make_identity(device_id="f" * 32).to_json())
        with self.assertRaises(LixError) as caught:
            self.give(Replies())
        self.assertEqual((caught.exception.status, self.pending()), ("usage", None))

    def test_rate_limit_clears_the_progress_and_keeps_the_wait_time(self):
        self.begun()
        with self.assertRaises(LixError) as caught:
            self.give(Replies([reply(status=429, headers={"Retry-After": "120"})]))
        self.assertEqual((caught.exception.status, caught.exception.retry_after, self.pending()), ("rate_limited", 120, None))

    def test_unclear_refusal_keeps_the_progress_so_the_user_can_try_again_by_hand(self):
        asked = self.begun()
        transport = Replies([reply(status=503)] + self.finish_replies(asked))
        payload, code = self.give(transport)
        self.assertEqual((payload["status"], code, self.pending()["stage"]), ("upstream", EXIT_UPSTREAM, "sms_sent"))
        self.assertEqual(self.give(transport), (LOGGED_IN, EXIT_OK))


class PendingStatusTest(PendingCase):
    def test_status_of_an_ongoing_login(self):
        self.assertIsNone(login_text.pending_status(self.home, clock=self.clock))
        self.begun()
        self.now += 40
        self.assertEqual(login_text.pending_status(self.home, clock=self.clock), {"status": "sms_sent", "expires_in": 560})
        self.now += 561
        self.assertEqual(login_text.pending_status(self.home, clock=self.clock), None)
        self.assertIsNone(self.pending())
        # 系统时钟倒退导致 created_at 在未来时同样视为无效并清理。
        self.begun()
        self.now -= 10
        self.assertIsNone(login_text.pending_status(self.home, clock=self.clock))
        self.assertIsNone(self.pending())


if __name__ == "__main__":
    unittest.main()
