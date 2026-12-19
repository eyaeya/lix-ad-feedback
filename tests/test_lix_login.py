"""理想账号的短信登录：请求序列、各状态之间的流转、出错即停、Cookie 的收发。

期望值对照 provider/sms_login.py 的实测流程手写：每一步的路径、参数与请求头。
"""

import base64
import hashlib
import json
import unittest
from urllib.parse import parse_qs, urlsplit

import lix_test_support as support
from lix_test_support import FAKE_CODE, FAKE_DEVICE_ID, FAKE_PHONE, Replies, reply
from lix import config, http, login
from lix.errors import EXIT_RATE_LIMITED, EXIT_UPSTREAM, EXIT_USAGE, LixError

NOW = 1_800_000_000
MAIN_TOKEN = "fake-main-token"
REFRESH_TOKEN = "fake-refresh-token"
REDIRECT = config.REDIRECT_URI
SEEDED_COOKIES = {"X-LX-Deviceid", "authli_device_id", "isapp"}


def discovery():
    return {"idps": [{"connection": "LI_USER", "delegate": {"mfa": ["SMS_CODE"]}}], "mfa": [{"connection": "SMS_CODE"}]}


def form(body):
    return {key: values[0] for key, values in parse_qs(body.decode()).items()}


def oauth_callback(transport, *, in_body=False, bad_state=False, status=302):
    """登录成功后的跳转：授权码在 Location 里；state 要与第一步发出的相同。"""
    def respond(method, url, headers, body):
        state = "wrong-state" if bad_state else form(transport.calls[0][3])["state"]
        location = REDIRECT + "?code=fake-oauth-code&state=" + state
        return reply({"location": location}) if in_body else reply(status=status, headers={"Location": location})
    return respond


def token_reply(**changes):
    payload = {"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_in": 7776000, "token_type": "Bearer"}
    payload.update(changes)
    return reply(payload)


def setup_replies(challenge=None, *, discovered=None, first=None):
    sms_sent = {"cid": "challenge-session", "requires": {"verify_code": True}, "retry_after": "PT60S"}
    return [first or reply(status=300), reply(), reply(), reply({"client": {"id": config.CLIENT_ID}}),
            reply(discovery() if discovered is None else discovered), reply(challenge or sms_sent)]


def finish_replies(transport, *, in_body=False, bad_state=False, status=302, token=None):
    return [reply({"challenge_token": "fake-sms-proof"}), reply(),
            oauth_callback(transport, in_body=in_body, bad_state=bad_state, status=status), token or token_reply()]


def make(transport, now=NOW):
    return login.SmsLogin(login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: now), clock=lambda: now)


class LoginFlowTest(unittest.TestCase):
    def test_sms_login_runs_the_official_flow_and_returns_the_main_tokens(self):
        transport = Replies(setup_replies())
        flow = make(transport)
        self.assertEqual(flow.start(FAKE_PHONE), {"status": "sms_sent", "retry_after": 60})
        transport.items.extend(finish_replies(transport))
        self.assertEqual(flow.submit_code(FAKE_CODE), {"status": "complete"})
        self.assertEqual(flow.stage, "complete")
        self.assertEqual(flow.credentials, {"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 7776000})
        self.assertEqual(len(transport.calls), 10)
        calls = [(urlsplit(url).netloc, urlsplit(url).path, form(body) if body and not body.startswith(b"{") else json.loads(body or b"null"),
                 headers, body) for _, url, headers, body in transport.calls]
        # 1 授权初始化（PKCE） 2 账号页 3 设备注册 4 会话 5 登录方式 6 申请短信
        self.assertEqual([c[1] for c in calls[:6]],
                         ["/api/auth", "/login", "/api/devices", "/api/session", "/api/idps", "/api/challenge"])
        self.assertEqual(calls[1][0], "account.lixiang.com")
        self.assertEqual(parse_qs(urlsplit(transport.calls[1][1]).query), {"client_id": [config.CLIENT_ID], "redirect_uri": [REDIRECT]})
        self.assertEqual(parse_qs(urlsplit(transport.calls[4][1]).query), {"client_id": [config.CLIENT_ID]})
        self.assertEqual(calls[5][2], {"channel_type": "mobile", "channel": "+86" + FAKE_PHONE, "audience": config.SMS_AUDIENCE,
                                   "client_id": config.CLIENT_ID, "type": config.SMS_TYPE})
        self.assertEqual(calls[0][2]["audience"], config.LOGIN_AUDIENCE)
        self.assertEqual((calls[0][2]["response_type"], calls[0][2]["code_challenge_method"], calls[0][2]["offline_access"]), ("code", "S256", "true"))
        # 7 提交验证码 8 短信证明登录 9 账号登录 10 换主令牌
        self.assertEqual(calls[6][1], "/api/challenge/li_user%3Alivis%3Amfa_verify/challenge-session")
        self.assertEqual(calls[6][2], {"verify_code": FAKE_CODE})
        self.assertEqual(calls[7][2], {"client_id": config.CLIENT_ID, "proof": "fake-sms-proof", "connection": "SMS_CODE"})
        self.assertEqual(calls[8][2], {"client_id": config.CLIENT_ID, "connection": "LI_USER", "user_tip": "+86" + FAKE_PHONE})
        exchange = calls[9][2]
        self.assertEqual((exchange["grant_type"], exchange["code"], exchange["client_id"]), ("authorization_code", "fake-oauth-code", config.CLIENT_ID))
        # PKCE：第一步登记的 challenge 必须是最后一步 verifier 的 SHA-256。
        challenge = base64.urlsafe_b64encode(hashlib.sha256(exchange["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(calls[0][2]["code_challenge"], challenge)
        self.assertGreaterEqual(len(exchange["code_verifier"]), 43)
        # 全程只做登录：没有密码，没有读取，没有控车，也没有在登录请求里夹带令牌。
        for _, _, payload, headers, _ in calls:
            self.assertNotIn("PASSWORD", json.dumps(payload))
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("X-CHJ-Token", headers)

    def test_every_login_request_carries_the_client_and_device_headers(self):
        transport = Replies(setup_replies())
        make(transport).start(FAKE_PHONE)
        for method, url, headers, _ in transport.calls:
            with self.subTest(url=url):
                self.assertEqual(headers["User-Agent"], config.USER_AGENT)
                self.assertEqual(headers["origin"], config.ACCOUNT_ORIGIN)
                self.assertEqual(headers["referer"], config.ACCOUNT_ORIGIN + "/")
                self.assertEqual(headers["x-requested-with"], "XMLHttpRequest")
                self.assertIn("client_id=" + config.CLIENT_ID, headers["idaas-data"])
                self.assertIn("device_id=" + FAKE_DEVICE_ID, headers["idaas-data"])
                self.assertIn("app_version=" + config.APP_VERSION, headers["idaas-data"])
                self.assertEqual(headers["idaas-data-x"], "source_url=registerAction=&pageUrl=&eventID=")

    def test_captcha_required_before_sms_and_object_proof_is_serialized(self):
        for strategy in ("DX", "JY", "ALI"):
            with self.subTest(strategy=strategy):
                challenge = {"cid": "captcha-session", "requires": {"SLIDING": {"strategy": strategy, "t_connect": "fake-app-id"}}}
                transport = Replies(setup_replies(challenge) + [reply({"requires": {"verify_code": True}, "retry_after": 60000})])
                flow = make(transport)
                self.assertEqual(flow.start("+" + "86" + FAKE_PHONE),
                                 {"status": "captcha_required", "captcha": {"strategy": strategy, "app_id": "fake-app-id"}})
                with self.assertRaises(LixError):
                    flow.submit_code(FAKE_CODE)
                self.assertEqual(len(transport.calls), 6)
                proof = {"captcha_id": "fake-public-id", "lot_number": "fake-proof"}
                self.assertEqual(flow.submit_captcha(proof), {"status": "sms_sent", "retry_after": 60})
                method, url, headers, body = transport.calls[-1]
                self.assertEqual(urlsplit(url).path, "/api/challenge/li_user%3Alivis%3Amfa_verify/captcha-session")
                self.assertEqual(json.loads(form(body)["sliding_proof"]), proof)

    def test_multiple_captcha_rounds_keep_the_same_challenge_session(self):
        first = {"cid": "one", "requires": {"sliding": {"t_connect": "fake-app"}}}
        second = {"requires": {"CLICKING": {"strategy": "JY", "t_connect": "fake-second-app"}}}
        transport = Replies(setup_replies(first) + [reply(second), reply({"requires": {"verify_code": True}})])
        flow = make(transport)
        flow.start(FAKE_PHONE)
        self.assertEqual(flow.submit_captcha("fake-proof"), {"status": "captcha_required", "captcha": {"strategy": "JY", "app_id": "fake-second-app"}})
        self.assertEqual(flow.submit_captcha("fake-proof-two"), {"status": "sms_sent", "retry_after": None})
        self.assertTrue(all(url.endswith("/one") for _, url, _, _ in transport.calls[-2:]))

    def test_captcha_after_sms_code_continues_the_same_challenge_then_logs_in(self):
        transport = Replies(setup_replies() + [reply({"requires": {"SLIDING": {"strategy": "DX", "t_connect": "fake-app-id"}}})])
        flow = make(transport)
        flow.start(FAKE_PHONE)
        self.assertEqual(flow.submit_code(FAKE_CODE), {"status": "captcha_required", "captcha": {"strategy": "DX", "app_id": "fake-app-id"}})
        self.assertEqual(len(transport.calls), 7)
        transport.items.extend(finish_replies(transport))
        self.assertEqual(flow.submit_captcha("fake-sliding-proof"), {"status": "complete"})
        self.assertEqual(transport.calls[6][1], transport.calls[7][1])
        self.assertEqual(flow.credentials["access_token"], MAIN_TOKEN)

    def test_challenge_we_do_not_understand_is_never_reported_as_sms_sent(self):
        for challenge in ({"cid": "one", "requires": {"SLIDING": {"strategy": "UNKNOWN", "t_connect": "fake-app"}}},
                          {"cid": "one", "requires": {"FACE": True}},
                          {"requires": {"verify_code": True}},
                          {"cid": "one", "challenge_token": "fake-unexpected-proof"}):
            with self.subTest(challenge=challenge):
                transport = Replies(setup_replies(challenge))
                flow = make(transport)
                with self.assertRaises(LixError) as caught:
                    flow.start(FAKE_PHONE)
                self.assertEqual(caught.exception.status, "upstream")
                self.assertEqual((flow.stage, len(transport.calls)), ("stopped", 6))

    def test_sms_login_must_be_offered_by_both_discovery_and_delegation(self):
        for discovered in ({"idps": [{"connection": "LI_USER"}], "mfa": [{"connection": "SMS_CODE"}]},
                           {"idps": [{"connection": "LI_USER", "delegate": {"mfa": ["SMS_CODE"]}}], "mfa": []}):
            with self.subTest(discovered=discovered):
                transport = Replies(setup_replies(discovered=discovered))
                flow = make(transport)
                with self.assertRaises(LixError):
                    flow.start(FAKE_PHONE)
                self.assertEqual(len(transport.calls), 5)

    def test_account_session_must_belong_to_the_livis_client(self):
        transport = Replies(setup_replies()[:3] + [reply({"client": {"id": "another-client"}})])
        flow = make(transport)
        with self.assertRaises(LixError):
            flow.start(FAKE_PHONE)
        self.assertEqual((flow.stage, len(transport.calls)), ("stopped", 4))

    def test_rate_limit_stops_everything_and_keeps_the_server_wait_hint(self):
        for retry, expected in (("120", 120), ("Thu, 01 Jan 1970 00:02:00 GMT", 120), ("unknown", None)):
            with self.subTest(retry=retry):
                transport = Replies([reply({"phone": "must-not-leak"}, status=429, headers={"Retry-After": retry})])
                flow = make(transport, now=0)
                with self.assertRaises(LixError) as caught:
                    flow.start(FAKE_PHONE)
                error = caught.exception
                self.assertEqual((error.status, error.exit_code, error.retry_after), ("rate_limited", EXIT_RATE_LIMITED, expected))
                self.assertNotIn("must-not-leak", error.message)
                with self.assertRaises(LixError):
                    flow.start(FAKE_PHONE)
                self.assertEqual((flow.stage, len(transport.calls)), ("stopped", 1))

    def test_interrupted_request_stops_without_resending_or_leaking_details(self):
        for failure in (http.NetworkError(),):
            transport = Replies(setup_replies()[:-1] + [failure, reply({"requires": {"verify_code": True}})])
            flow = make(transport)
            with self.assertRaises(LixError) as caught:
                flow.start(FAKE_PHONE)
            self.assertEqual((caught.exception.status, caught.exception.exit_code), ("upstream", EXIT_UPSTREAM))
            with self.assertRaises(LixError):
                flow.start(FAKE_PHONE)
            self.assertEqual((flow.stage, len(transport.calls)), ("stopped", 6))

    def test_wrong_code_can_be_corrected_by_hand_but_is_never_resent_automatically(self):
        transport = Replies(setup_replies() + [reply(status=400)])
        flow = make(transport)
        flow.start(FAKE_PHONE)
        with self.assertRaises(LixError) as caught:
            flow.submit_code("111111")
        self.assertEqual((caught.exception.status, caught.exception.exit_code), ("code_rejected", EXIT_USAGE))
        self.assertEqual((flow.stage, len(transport.calls)), ("sms_sent", 7))
        transport.items.extend(finish_replies(transport))
        self.assertEqual(flow.submit_code(FAKE_CODE), {"status": "complete"})

    def test_other_refusal_on_the_code_step_reports_it_and_leaves_the_choice_to_the_user(self):
        # 400/401 是验证码不对；别的拒绝（例如 403、5xx）无法判断验证码是否还有效，所以不替用户下结论，
        # 停在 sms_sent，由用户决定是否手动再试，绝不自动重发。
        for status in (403, 500):
            with self.subTest(status=status):
                transport = Replies(setup_replies() + [reply(status=status)])
                flow = make(transport)
                flow.start(FAKE_PHONE)
                with self.assertRaises(LixError) as caught:
                    flow.submit_code(FAKE_CODE)
                self.assertEqual((caught.exception.status, flow.stage, len(transport.calls)), ("upstream", "sms_sent", 7))
                transport.items.extend(finish_replies(transport))
                self.assertEqual(flow.submit_code(FAKE_CODE), {"status": "complete"})

    def test_oauth_state_mismatch_stops_before_the_token_exchange(self):
        transport = Replies(setup_replies() + [reply({"challenge_token": "fake-proof"})])
        flow = make(transport)
        flow.start(FAKE_PHONE)
        transport.items.extend(finish_replies(transport, bad_state=True))
        with self.assertRaises(LixError):
            flow.submit_code(FAKE_CODE)
        self.assertEqual((flow.stage, len(transport.calls)), ("stopped", 9))
        self.assertIsNone(flow.credentials)

    def test_redirect_in_header_or_body_and_json_token_body_are_both_accepted(self):
        for options in ({"in_body": False, "status": 302}, {"in_body": False, "status": 300}, {"in_body": True}):
            with self.subTest(**options):
                transport = Replies(setup_replies())
                flow = make(transport)
                flow.start(FAKE_PHONE)
                transport.items.extend(finish_replies(transport, **options))
                self.assertEqual(flow.submit_code(FAKE_CODE), {"status": "complete"})
                self.assertEqual(flow.credentials["access_token"], MAIN_TOKEN)

    def test_extra_requirement_after_the_code_does_not_log_in(self):
        transport = Replies(setup_replies() + [reply({"requires": {"verify_code": True}, "challenge_token": "fake-not-enough"})])
        flow = make(transport)
        flow.start(FAKE_PHONE)
        self.assertEqual(flow.submit_code(FAKE_CODE), {"status": "sms_sent", "retry_after": None})
        self.assertEqual((flow.stage, len(transport.calls)), ("sms_sent", 7))

    def test_proof_arriving_before_the_sms_code_never_logs_in(self):
        transport = Replies(setup_replies({"cid": "one", "requires": {"SLIDING": {"t_connect": "fake-app-id"}}})
                            + [reply({"challenge_token": "fake-unexpected-proof"})])
        flow = make(transport)
        flow.start(FAKE_PHONE)
        with self.assertRaises(LixError):
            flow.submit_captcha("fake-sliding-proof")
        self.assertEqual((flow.stage, len(transport.calls)), ("stopped", 7))

    def test_login_that_still_asks_for_more_verification_is_refused(self):
        answers = ({"error": "private-detail"}, {"require": "private-proof"}, {"requires": {"PIN": "private-proof"}},
                   {"location": REDIRECT + "#require=private-proof&code=private-code&state=fake"},
                   reply(status=302, headers={"Location": REDIRECT + "?error=private-detail"}))
        for step in (1, 2):   # 1 是短信证明登录，2 是账号登录
            for answer in answers:
                with self.subTest(step=step, answer=answer):
                    transport = Replies(setup_replies())
                    flow = make(transport)
                    flow.start(FAKE_PHONE)
                    transport.items.extend(finish_replies(transport))
                    transport.items[step] = answer if isinstance(answer, tuple) else reply(answer)
                    with self.assertRaises(LixError) as caught:
                        flow.submit_code(FAKE_CODE)
                    error = caught.exception
                    self.assertEqual(error.status, "upstream")
                    self.assertNotIn("private", error.message + json.dumps(error.payload))
                    self.assertEqual((flow.stage, flow.credentials), ("stopped", None))
                    self.assertTrue(urlsplit(transport.calls[-1][1]).path != "/api/token")

    def test_bad_input_never_sends_a_request(self):
        transport = Replies()
        flow = make(transport)
        for phone in ("not-a-phone", "", "12345", "+86123"):
            with self.subTest(phone=phone), self.assertRaises(LixError) as caught:
                flow.start(phone)
            self.assertEqual(caught.exception.status, "usage")
        with self.assertRaises(LixError):
            flow.submit_code("12ab56")
        with self.assertRaises(LixError):
            flow.submit_captcha("")
        self.assertEqual((flow.stage, transport.calls), ("new", []))

    def test_steps_in_the_wrong_order_never_send_a_request(self):
        transport = Replies()
        flow = make(transport)
        with self.assertRaises(LixError) as caught:
            flow.submit_code(FAKE_CODE)
        self.assertEqual((caught.exception.status, caught.exception.exit_code, transport.calls), ("usage", EXIT_USAGE, []))

    def test_finished_flow_rejects_further_submissions(self):
        transport = Replies(setup_replies())
        flow = make(transport)
        flow.start(FAKE_PHONE)
        transport.items.extend(finish_replies(transport))
        flow.submit_code(FAKE_CODE)
        with self.assertRaises(LixError):
            flow.submit_code(FAKE_CODE)
        self.assertEqual(len(transport.calls), 10)
        # 挑战编号、PKCE verifier、手机号在登录完成后从内存里清掉。
        self.assertEqual((flow._phone, flow._cid, flow._verifier, flow._state), ("", "", "", ""))

    def test_token_lifetime_is_read_from_expires_in_in_seconds(self):
        for expires_in, expected in ((7776000, NOW + 7776000), ("P90D", NOW + 7776000), (3600.5, NOW + 3600.5), (None, None), ("odd", None)):
            with self.subTest(expires_in=expires_in):
                transport = Replies(setup_replies())
                flow = make(transport)
                flow.start(FAKE_PHONE)
                transport.items.extend(finish_replies(transport, token=token_reply(expires_in=expires_in)))
                flow.submit_code(FAKE_CODE)
                self.assertEqual(flow.credentials["expires_at"], expected)

    def test_missing_main_token_stops_before_saving_anything(self):
        transport = Replies(setup_replies())
        flow = make(transport)
        flow.start(FAKE_PHONE)
        transport.items.extend(finish_replies(transport, token=token_reply(access_token="")))
        with self.assertRaises(LixError):
            flow.submit_code(FAKE_CODE)
        self.assertEqual((flow.stage, flow.credentials), ("stopped", None))


class ResumeTest(unittest.TestCase):
    """对话式登录分两次命令完成：第一次申请短信，第二次提交验证码。中间要把进行到一半的流程存盘再续上。"""

    def start(self, first=reply(status=300)):
        transport = Replies(setup_replies(first=first))
        flow = make(transport)
        self.assertEqual(flow.start(FAKE_PHONE), {"status": "sms_sent", "retry_after": 60})
        return flow, transport

    def test_login_started_in_one_run_can_be_finished_in_another(self):
        sso = reply(status=300, headers=[("Set-Cookie", "sso_token=fake-sso; Path=/; Secure; HttpOnly")])
        flow, first = self.start(sso)
        saved = json.loads(json.dumps(flow.snapshot()))          # 存盘再读回
        self.assertEqual(sorted(saved), ["cid", "code_submitted", "cookies", "phone", "stage", "state", "verifier"])
        second = Replies([reply({"challenge_token": "fake-sms-proof"}), reply(), oauth_callback(first), token_reply()])
        resumed = login.SmsLogin.resume(login.LoginClient(FAKE_DEVICE_ID, second, clock=lambda: NOW), saved, clock=lambda: NOW)
        self.assertEqual((resumed.stage, resumed.submit_code(FAKE_CODE)), ("sms_sent", {"status": "complete"}))
        self.assertEqual(resumed.credentials["access_token"], MAIN_TOKEN)
        # 续上之后用的是同一个验证会话、同一个 PKCE verifier，也带着第一步存下的 Cookie。
        self.assertEqual(second.calls[0][:2], ("POST", "https://id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/challenge-session"))
        exchange = form(second.calls[-1][3])
        challenge = base64.urlsafe_b64encode(hashlib.sha256(exchange["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual((exchange["grant_type"], challenge), ("authorization_code", form(first.calls[0][3])["code_challenge"]))
        self.assertIn("sso_token=fake-sso", second.calls[0][2]["Cookie"])
        self.assertEqual([urlsplit(url).path for _, url, _, _ in second.calls][-1], "/api/token")

    def test_incomplete_saved_progress_is_refused_before_any_request(self):
        flow, _ = self.start()
        complete = flow.snapshot()
        broken = [None, [], {**complete, "stage": "new"}, {**complete, "stage": "complete"}, {k: v for k, v in complete.items() if k != "cid"},
                  {**complete, "verifier": 5}, {**complete, "cookies": [{"name": "sso_token"}]}]
        for saved in broken:
            with self.subTest(saved=str(saved)[:60]):
                transport = Replies()
                with self.assertRaises(ValueError):
                    login.SmsLogin.resume(login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW), saved, clock=lambda: NOW)
                self.assertEqual(transport.calls, [])


class CookieTest(unittest.TestCase):
    SSO = {"name": "sso_token", "value": "fake-sso", "domain": "id.lixiang.com", "domain_specified": False,
           "domain_initial_dot": False, "path": "/", "secure": True, "expires": None}

    def cookie_header(self, call):
        return dict(part.strip().split("=", 1) for part in call[2]["Cookie"].split(";"))

    def test_device_cookies_are_sent_from_the_start_and_server_cookies_are_kept(self):
        first = reply(status=300, headers=[("Set-Cookie", "sso_token=fake-sso; Path=/; Secure; HttpOnly")])
        transport = Replies(setup_replies(first=first))
        make(transport).start(FAKE_PHONE)
        account_page, devices = transport.calls[1], transport.calls[2]
        self.assertEqual(self.cookie_header(account_page),
                         {"X-LX-Deviceid": FAKE_DEVICE_ID, "authli_device_id": FAKE_DEVICE_ID, "isapp": "1"})
        self.assertEqual(self.cookie_header(devices),
                         {"X-LX-Deviceid": FAKE_DEVICE_ID, "authli_device_id": FAKE_DEVICE_ID, "sso_token": "fake-sso"})

    def test_only_server_cookies_are_exported(self):
        first = reply(status=300, headers=[("Set-Cookie", "sso_token=fake-sso; Path=/; Secure; HttpOnly")])
        transport = Replies(setup_replies(first=first))
        client = login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW)
        client.request("/api/session")
        exported = client.cookies()
        self.assertEqual([(item["name"], item["value"], item["domain"], item["path"], item["secure"]) for item in exported],
                         [("sso_token", "fake-sso", "id.lixiang.com", "/", True)])
        self.assertFalse(SEEDED_COOKIES & {item["name"] for item in exported})
        self.assertNotIn("fake-sso", repr(client))

    def test_restored_cookies_are_sent_on_the_next_request_and_round_trip_again(self):
        transport = Replies([reply()])
        client = login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW)
        client.set_cookies([self.SSO])
        client.request("/api/session")
        self.assertEqual(self.cookie_header(transport.calls[0])["sso_token"], "fake-sso")
        self.assertEqual(client.cookies(), [self.SSO])

    def test_restored_cookies_replace_the_ones_already_held(self):
        transport = Replies([reply()])
        client = login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW)
        client.set_cookies([self.SSO])
        client.set_cookies([{**self.SSO, "value": "fake-sso-new"}])
        client.request("/api/session")
        self.assertEqual([item["value"] for item in client.cookies()], ["fake-sso-new"])
        self.assertEqual(self.cookie_header(transport.calls[0])["sso_token"], "fake-sso-new")

    def test_incomplete_cookie_is_rejected_before_any_request(self):
        transport = Replies()
        client = login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW)
        for broken in ({}, {**self.SSO, "domain": 1}, {**self.SSO, "name": ""}, {k: v for k, v in self.SSO.items() if k != "path"}):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                client.set_cookies([broken])
        self.assertEqual(client.cookies(), [])
        self.assertEqual(transport.calls, [])

    def test_cookie_from_another_host_is_not_sent(self):
        transport = Replies([reply()])
        client = login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW)
        client.set_cookies([self.SSO])
        client.request(config.ACCOUNT_ORIGIN + "/login?client_id=x")
        self.assertNotIn("sso_token", transport.calls[0][2]["Cookie"])

    def test_request_encodes_form_and_json_bodies_with_matching_content_types(self):
        transport = Replies([reply(), reply()])
        client = login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW)
        client.request("/api/challenge", data={"a": "1", "b": "中文"})
        client.request("/api/login", json_body={"x": [1, 2]})
        method, url, headers, body = transport.calls[0]
        self.assertEqual((method, url, headers["content-type"], body), ("POST", config.ID_ORIGIN + "/api/challenge",
                         "application/x-www-form-urlencoded", "a=1&b=%E4%B8%AD%E6%96%87".encode()))
        method, url, headers, body = transport.calls[1]
        self.assertEqual((method, headers["content-type"], json.loads(body)), ("POST", "application/json", {"x": [1, 2]}))

    def test_network_failure_is_reported_as_unknown_result(self):
        transport = Replies([http.NetworkError()])
        client = login.LoginClient(FAKE_DEVICE_ID, transport, clock=lambda: NOW)
        with self.assertRaises(http.NetworkError):
            client.request("/api/session")


if __name__ == "__main__":
    unittest.main()
