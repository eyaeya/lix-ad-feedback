"""运行时用到的登录会话：读取保存的会话、主令牌续期、按受众换票、带签名读接口。

期望值对照 provider/debug_auth.py 与 probe_account_services.py 的实测请求形态手写。
"""

import base64
import hashlib
import hmac
import json
import stat
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

import lix_test_support as support
from lix_test_support import FAKE_DEVICE_ID, FAKE_VIN, Replies, reply
from lix import config, http, session
from lix.errors import EXIT_LOGIN_REQUIRED, EXIT_RATE_LIMITED, EXIT_UPSTREAM, LixError
from lix.identity import Identity
from lix.session import IDENTITY_FILE, SESSION_FILE, Home

NOW = 1_800_000_000
MAIN_TOKEN = "fake-main-token"
REFRESH_TOKEN = "fake-refresh-token"
SSO_COOKIE = {"name": "sso_token", "value": "fake-sso", "domain": "id.lixiang.com", "domain_specified": False,
              "domain_initial_dot": False, "path": "/", "secure": True, "expires": None}
EXCHANGE_REPLY = reply(status=302, headers={"Location": config.APP_REDIRECT_URI + "#access_token=fake-audience-token&token_type=Bearer"})


def fake_jwt(audience, exp, scopes=("login",)):
    def encode(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return "h." + encode({"aud": audience, "scopes": list(scopes), "exp": exp, "iat": exp - 300, "cli": "fake-app-client"}) + ".s"


def saved(**changes):
    data = {"version": 1, "client_id": config.CLIENT_ID, "device_id": FAKE_DEVICE_ID,
            "main": {"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 86400},
            "cookies": [dict(SSO_COOKIE)], "login_at": NOW - 10, "vehicles": {"items": [], "updated_at": None}}
    data.update(changes)
    return data


def make_identity(**changes):
    fields = dict(device_id=FAKE_DEVICE_ID, key_id="fake-key-id-000001", hmac_key=b"\x11" * 32,
                  api_version="8.25.4-10463", valid_from=NOW * 1000 - 1000, valid_to=NOW * 1000 + 120 * 86400 * 1000)
    fields.update(changes)
    return Identity(**fields)


def form(body):
    return {key: values[0] for key, values in parse_qs(body.decode()).items()}


class AccountCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Home(temporary.name)
        self.now = NOW
        self.home.save_json(IDENTITY_FILE, make_identity().to_json())

    def clock(self):
        return self.now

    def store(self, **changes):
        self.home.save_json(SESSION_FILE, saved(**changes))

    def load(self, transport):
        return session.Account.load(self.home, transport, clock=self.clock)

    def stored(self):
        return self.home.load_json(SESSION_FILE)


class LoadTest(AccountCase):
    def test_without_a_saved_session_login_is_required_without_any_request(self):
        transport = Replies()
        with self.assertRaises(LixError) as caught:
            self.load(transport)
        self.assertEqual((caught.exception.status, caught.exception.exit_code), ("login_required", EXIT_LOGIN_REQUIRED))
        self.assertEqual(caught.exception.payload.get("next"), "lix login")
        self.assertEqual(transport.calls, [])

    def test_unusable_saved_session_is_treated_as_not_logged_in(self):
        broken = [saved(main={"access_token": "", "refresh_token": REFRESH_TOKEN, "expires_at": None}),
                  saved(main={"access_token": MAIN_TOKEN}), saved(device_id="short"), saved(cookies=[{"name": "sso_token"}]),
                  saved(cookies="nope"), saved(version=2), saved(client_id="another-client"), saved(vehicles=[]),
                  saved(revoked=True)]
        for data in broken:
            with self.subTest(data=json.dumps(data)[:70]):
                self.store(**data)
                with self.assertRaises(LixError) as caught:
                    self.load(Replies())
                self.assertEqual(caught.exception.status, "login_required")

    def test_session_needs_a_matching_usable_identity(self):
        self.store()
        for problem in ("missing", "other-device", "expired"):
            with self.subTest(problem=problem):
                if problem == "missing":
                    self.home.delete(IDENTITY_FILE)
                elif problem == "other-device":
                    self.home.save_json(IDENTITY_FILE, make_identity(device_id="f" * 32).to_json())
                else:
                    self.home.save_json(IDENTITY_FILE, make_identity(valid_to=NOW * 1000 - 1).to_json())
                with self.assertRaises(LixError) as caught:
                    self.load(Replies())
                self.assertEqual(caught.exception.status, "login_required")
        self.home.save_json(IDENTITY_FILE, make_identity().to_json())
        self.assertEqual(self.load(Replies()).device_id, FAKE_DEVICE_ID)


class TokenExchangeTest(AccountCase):
    def test_exchange_uses_the_main_app_client_with_the_saved_cookies(self):
        self.store()
        transport = Replies([EXCHANGE_REPLY])
        account = self.load(transport)
        self.assertEqual(account.token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE), "fake-audience-token")
        method, url, headers, body = transport.calls[0]
        self.assertEqual((method, url), ("POST", "https://id.lixiang.com/api/auth"))
        self.assertEqual(form(body), {"prompt": "none", "redirect_uri": config.APP_REDIRECT_URI, "scope": config.MESSAGE_SCOPE,
                                      "response_type": "token", "device_id": FAKE_DEVICE_ID,
                                      "audience": config.MESSAGE_AUDIENCE, "client_id": config.APP_CLIENT_ID})
        self.assertIn("client_id=" + config.APP_CLIENT_ID, headers["idaas-data"])
        self.assertIn("device_id=" + FAKE_DEVICE_ID, headers["idaas-data"])
        self.assertIn("sso_token=fake-sso", headers["Cookie"])
        self.assertNotIn("Authorization", headers)

    def test_token_is_taken_from_redirect_or_json_body(self):
        for outcome in (reply(status=302, headers={"Location": config.APP_REDIRECT_URI + "#access_token=fake-audience-token"}),
                        reply(status=300, headers={"Location": config.APP_REDIRECT_URI + "?access_token=fake-audience-token"}),
                        reply({"location": config.APP_REDIRECT_URI + "#access_token=fake-audience-token"}),
                        reply({"access_token": "fake-audience-token", "expires_in": 300})):
            with self.subTest(outcome=outcome):
                self.store()
                self.assertEqual(self.load(Replies([outcome])).token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE), "fake-audience-token")

    def test_token_is_reused_until_it_expires(self):
        self.store()
        token = fake_jwt(config.MESSAGE_AUDIENCE, NOW + 300, scopes=["ALL"])
        transport = Replies([reply({"access_token": token}), EXCHANGE_REPLY, EXCHANGE_REPLY])
        account = self.load(transport)
        for _ in range(3):
            account.token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        account.token(config.CHARGE_AUDIENCE, config.SCOPE_LOGIN)
        self.assertEqual(len(transport.calls), 2)
        self.now += 280          # 只剩 20 秒，低于保留量，重新换票
        account.token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        self.assertEqual(len(transport.calls), 3)

    def test_exchange_refusals_are_classified_and_never_retried(self):
        cases = [
            (reply(status=429, headers={"Retry-After": "90"}), "rate_limited", EXIT_RATE_LIMITED, 90),
            (reply(status=429, headers={"Retry-After": "later"}), "rate_limited", EXIT_RATE_LIMITED, None),
            (reply({"require": "private-proof"}), "login_required", EXIT_LOGIN_REQUIRED, None),
            (reply(status=302, headers={"Location": config.APP_REDIRECT_URI + "#requires=private-proof"}), "login_required", EXIT_LOGIN_REQUIRED, None),
            (reply({"error": "invalid_grant", "access_token": "private-token"}), "login_required", EXIT_LOGIN_REQUIRED, None),
            (reply({"error": "login_required"}), "login_required", EXIT_LOGIN_REQUIRED, None),
            (reply({"detail": "private-detail"}, status=401), "login_required", EXIT_LOGIN_REQUIRED, None),
            (reply(status=500), "upstream", EXIT_UPSTREAM, None),
            (reply({"detail": "private-detail"}, status=403), "upstream", EXIT_UPSTREAM, None),
            (reply({"detail": "private-detail"}), "upstream", EXIT_UPSTREAM, None),
            (reply({"access_token": ""}), "upstream", EXIT_UPSTREAM, None),
            (reply({"access_token": fake_jwt(config.CHARGE_AUDIENCE, NOW + 300)}), "upstream", EXIT_UPSTREAM, None),
        ]
        for outcome, status, exit_code, retry_after in cases:
            with self.subTest(outcome=outcome):
                self.store()
                transport = Replies([outcome, EXCHANGE_REPLY])
                with self.assertRaises(LixError) as caught:
                    self.load(transport).token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
                error = caught.exception
                self.assertEqual((error.status, error.exit_code, error.retry_after), (status, exit_code, retry_after))
                self.assertEqual(len(transport.calls), 1)
                self.assertNotIn("private", error.message + json.dumps(error.payload))

    def test_token_for_another_audience_or_scope_is_exchanged_separately(self):
        self.store()
        transport = Replies([reply({"access_token": fake_jwt(config.MESSAGE_AUDIENCE, NOW + 300, ["ALL"])}),
                             reply({"access_token": fake_jwt(config.MESSAGE_AUDIENCE, NOW + 300, ["login"])}),
                             reply({"access_token": fake_jwt(config.CHARGE_AUDIENCE, NOW + 86400)})])
        account = self.load(transport)
        first = account.token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        same_aud_other_scope = account.token(config.MESSAGE_AUDIENCE, config.SCOPE_LOGIN)
        second = account.token(config.CHARGE_AUDIENCE, config.SCOPE_LOGIN)
        self.assertNotEqual(first, same_aud_other_scope)
        self.assertNotEqual(first, second)
        self.assertEqual(form(transport.calls[2][3])["audience"], config.CHARGE_AUDIENCE)

    def test_http_401_evicts_cached_sub_token(self):
        self.store()
        transport = Replies([
            reply({"access_token": fake_jwt(config.MESSAGE_AUDIENCE, NOW + 300, ["ALL"])}),
            reply(status=401),
            reply({"access_token": fake_jwt(config.MESSAGE_AUDIENCE, NOW + 300, ["ALL"])}),
            reply({"code": 0}),
        ])
        account = self.load(transport)
        with self.assertRaises(LixError):
            account.get("/mms-api/v1-0/message", {}, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        self.assertEqual(account.get("/mms-api/v1-0/message", {}, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE), {"code": 0})
        self.assertEqual(len(transport.calls), 4)


class MainTokenTest(AccountCase):
    def test_valid_main_token_is_used_as_is_without_touching_the_token_endpoint(self):
        self.store()
        transport = Replies([reply({"access_token": "fake-audience-token"}), reply({"code": 0})])
        account = self.load(transport)
        self.assertEqual(account.access_token(), MAIN_TOKEN)
        self.assertEqual(transport.calls, [])
        account.get("/mms-api/v1-0/message", {}, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE, session_header=True)
        self.assertEqual([urlsplit(url).path for _, url, _, _ in transport.calls], ["/api/auth", "/mms-api/v1-0/message"])
        self.assertEqual(transport.calls[1][2]["X-CHJ-Token"], MAIN_TOKEN)

    def test_main_token_near_its_expiry_is_renewed_once_and_the_new_tokens_are_saved(self):
        self.store(main={"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 60})
        transport = Replies([reply({"access_token": "fake-new-main", "refresh_token": "fake-new-refresh", "expires_in": 7776000}), EXCHANGE_REPLY])
        account = self.load(transport)
        self.assertEqual(account.access_token(), "fake-new-main")
        self.assertEqual(account.access_token(), "fake-new-main")
        method, url, headers, body = transport.calls[0]
        self.assertEqual((method, url), ("POST", "https://id.lixiang.com/api/token"))
        self.assertEqual(form(body), {"client_id": config.CLIENT_ID, "grant_type": "refresh_token", "refresh_token": REFRESH_TOKEN})
        self.assertIn("client_id=" + config.CLIENT_ID, headers["idaas-data"])
        self.assertIn("sso_token=fake-sso", headers["Cookie"])
        self.assertNotIn("Authorization", headers)
        self.assertEqual(self.stored()["main"], {"access_token": "fake-new-main", "refresh_token": "fake-new-refresh", "expires_at": NOW + 7776000})
        self.assertEqual(len(transport.calls), 1)
        if hasattr(stat, "S_IMODE"):
            self.assertEqual(stat.S_IMODE(self.home.session_path().stat().st_mode), 0o600)

    def test_main_token_with_unknown_expiry_is_not_renewed_proactively(self):
        self.store(main={"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": None})
        self.assertEqual(self.load(Replies()).access_token(), MAIN_TOKEN)

    def test_expired_main_token_without_a_refresh_token_needs_a_new_login(self):
        self.store(main={"access_token": MAIN_TOKEN, "refresh_token": "", "expires_at": NOW - 1})
        with self.assertRaises(LixError) as caught:
            self.load(Replies()).access_token()
        self.assertEqual(caught.exception.status, "login_required")

    def test_rejected_renewal_marks_the_session_so_later_runs_do_not_ask_again(self):
        for outcome in (reply({"error": "invalid_grant"}), reply({"detail": "x"}, status=401), reply({"require": "private-proof"})):
            with self.subTest(outcome=outcome):
                self.store(main={"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 60})
                transport = Replies([outcome])
                with self.assertRaises(LixError) as caught:
                    self.load(transport).access_token()
                self.assertEqual(caught.exception.status, "login_required")
                self.assertTrue(self.stored()["revoked"])
                with self.assertRaises(LixError) as caught:
                    self.load(Replies()).access_token()
                self.assertEqual(caught.exception.status, "login_required")
                self.assertEqual(len(transport.calls), 1)

    def test_unfinished_renewal_keeps_the_old_refresh_token_for_the_next_run(self):
        for outcome in (http.NetworkError(), reply(status=502), reply(status=429, headers={"Retry-After": "30"})):
            with self.subTest(outcome=outcome):
                self.store(main={"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 60})
                with self.assertRaises(LixError) as caught:
                    self.load(Replies([outcome])).access_token()
                self.assertIn(caught.exception.status, ("upstream", "rate_limited"))
                self.assertNotIn("revoked", self.stored())
                self.assertEqual(self.stored()["main"]["refresh_token"], REFRESH_TOKEN)
                if isinstance(outcome, http.NetworkError):
                    # 续期会改令牌，结果不明时不在这里重发；报错里说清楚是哪一步，以及稍后重新运行是安全的。
                    self.assertEqual(caught.exception.payload, {"stage": "auth.renew", "reason": "connection", "retryable": True})
                # 下一次运行再用保存的刷新令牌试一次。
                transport = Replies([reply({"access_token": "fake-new-main", "refresh_token": "fake-new-refresh", "expires_in": 3600})])
                self.assertEqual(self.load(transport).access_token(), "fake-new-main")


class SignedGetTest(AccountCase):
    def test_get_is_signed_carries_the_audience_token_and_returns_the_payload(self):
        self.store()
        token = fake_jwt(config.MESSAGE_AUDIENCE, NOW + 300, ["ALL"])
        transport = Replies([reply({"access_token": token}),
                             reply({"success": True, "code": 0, "data": {"elements": [], "totalPages": 0}})])
        account = self.load(transport)
        payload = account.get("/mms-api/v1-0/message", {"pageNumber": 0, "pageSize": 50}, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        self.assertEqual(payload, {"success": True, "code": 0, "data": {"elements": [], "totalPages": 0}})
        method, url, headers, body = transport.calls[1]
        self.assertEqual((method, body), ("GET", b""))
        parts = urlsplit(url)
        self.assertEqual((parts.scheme, parts.netloc, parts.path), ("https", "api-app.lixiang.com", "/mms-api/v1-0/message"))
        self.assertEqual(parse_qs(parts.query), {"pageNumber": ["0"], "pageSize": ["50"]})
        self.assertEqual(headers["Authorization"], "Bearer " + token)
        self.assertEqual(headers["X-CHJ-Deviceid"], FAKE_DEVICE_ID)
        self.assertEqual(headers["X-CHJ-Key"], "fake-key-id-000001")
        # 签名用测试里手算的规范串核对：空请求体的 MD5、GET、时间戳与随机数。
        content_md5 = base64.b64encode(hashlib.md5(b"").digest()).decode()
        self.assertEqual(headers["Content-MD5"], content_md5)
        canonical = "\n".join(("prod", "8.25.4-10463", "fake-key-id-000001", FAKE_DEVICE_ID, "GET", "*/*", "zh-Hans-CN",
                               content_md5, "application/json", headers["X-CHJ-Timestamp"], headers["X-CHJ-Nonce"])) + "\n"
        self.assertEqual(headers["X-CHJ-Sign"],
                         base64.b64encode(hmac.new(b"\x11" * 32, canonical.encode(), hashlib.sha256).digest()).decode())
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("X-CHJ-Token", headers)
        self.assertNotIn("X-CHJ-VIN", headers)
        # 随机数用带连字符的 UUID：这是联网实测过的写法，网关接不接受别的格式没有验证过。
        self.assertRegex(headers["X-CHJ-Nonce"], r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")

    def test_session_header_is_added_only_when_the_endpoint_needs_it(self):
        self.store()
        transport = Replies([reply({"access_token": "fake-charge-token"}), reply({"code": None, "data": {"vehicleControlCarList": []}})])
        account = self.load(transport)
        account.get("/lcp-bff-app-api/plate-number/v1/list", {}, config.CHARGE_AUDIENCE, config.SCOPE_LOGIN, session_header=True)
        self.assertEqual(transport.calls[1][2]["X-CHJ-Token"], MAIN_TOKEN)
        self.assertEqual(transport.calls[1][2]["Authorization"], "Bearer fake-charge-token")

    def test_get_refusals_are_reported_without_retry_or_upstream_text(self):
        cases = [(reply(status=429, headers={"Retry-After": "7"}, payload={"private": 1}), "rate_limited", 7),
                 (reply(status=401, payload={"private": 1}), "upstream", None),
                 (reply(status=403, payload={"private": 1}), "upstream", None),
                 (reply(status=500), "upstream", None),
                 (reply(payload=b"<html>private</html>"), "upstream", None),
                 (reply({"success": False, "code": 160101, "msg": "private"}), "upstream", None),
                 (reply({"success": True, "code": 240118, "data": None}), "upstream", None),
                 (reply([1, 2]), "upstream", None)]
        for outcome, status, retry_after in cases:
            with self.subTest(outcome=outcome):
                self.store()
                transport = Replies([reply({"access_token": "fake-audience-token"}), outcome, reply({})])
                with self.assertRaises(LixError) as caught:
                    self.load(transport).get("/mms-api/v1-0/message", {}, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
                error = caught.exception
                self.assertEqual((error.status, error.retry_after), (status, retry_after))
                self.assertEqual(len(transport.calls), 2)
                self.assertNotIn("private", error.message + json.dumps(error.payload))

    def test_business_failure_code_is_passed_to_the_agent(self):
        self.store()
        transport = Replies([reply({"access_token": "fake-audience-token"}), reply({"success": False, "code": 160101, "msg": "private"})])
        with self.assertRaises(LixError) as caught:
            self.load(transport).get("/mms-api/v1-0/message", {}, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        self.assertEqual(caught.exception.payload.get("code"), 160101)

    def test_vehicle_cache_is_remembered_with_a_timestamp(self):
        self.store()
        account = self.load(Replies())
        account.remember_vehicles([{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车"}])
        self.assertEqual(self.stored()["vehicles"], {"items": [{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车"}], "updated_at": NOW})


class RetryTest(AccountCase):
    """只读请求遇到网络没完成时的有限重试。

    云主机上偶发的超时和断开很常见，一次就放弃会让一次查询半途而废。读接口和换票不改任何东西，重发是安全的；
    官方的拒绝和限流照旧不重发，登录各步、申请签名身份、续期主令牌也不在这里。
    """

    def setUp(self):
        super().setUp()
        self.store()
        self.pauses = []

    def account_with(self, *outcomes):
        transport = Replies([reply({"access_token": "fake-audience-token"})] + list(outcomes))
        account = self.load(transport)
        account.pause = self.pauses.append              # 不真的等待，只记下本来要等多久
        return account, transport

    def read(self, account, **options):
        return account.get("/mms-api/v1-0/message", {}, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE, **options)

    def test_a_read_the_network_dropped_is_sent_again_after_short_waits(self):
        account, transport = self.account_with(http.NetworkError("reset"), http.NetworkError("timeout"), reply({"code": 0}))
        self.assertEqual(self.read(account, stage="feedback.page", subject="通知列表第 3 页", page=3), {"code": 0})
        self.assertEqual(len(transport.calls), 1 + 3)   # 换票一次；读取发了三次
        self.assertEqual(self.pauses, list(session.RETRY_DELAYS))

    def test_when_the_retries_run_out_the_error_names_what_failed_and_says_it_is_safe_to_try_later(self):
        account, transport = self.account_with(*([http.NetworkError("timeout")] * 3))
        with self.assertRaises(LixError) as caught:
            self.read(account, stage="feedback.page", subject="通知列表第 3 页", page=3)
        error = caught.exception
        self.assertEqual((error.status, error.exit_code), ("upstream", EXIT_UPSTREAM))
        self.assertEqual(error.payload, {"stage": "feedback.page", "page": 3, "reason": "timeout", "retryable": True})
        self.assertEqual(error.message, "通知列表第 3 页没有完成：连接超时。已自动重试 2 次，仍未成功；稍后重新运行是安全的。")
        self.assertEqual(len(transport.calls), 1 + 3)

    def test_an_exchange_the_network_dropped_is_sent_again_too(self):
        transport = Replies([http.NetworkError("reset"), EXCHANGE_REPLY, reply({})])
        account = self.load(transport)
        account.pause = self.pauses.append
        self.assertEqual(account.token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE), "fake-audience-token")
        self.assertEqual((len(transport.calls), self.pauses), (2, [session.RETRY_DELAYS[0]]))

    def test_when_the_exchange_never_completes_the_error_names_it(self):
        transport = Replies([http.NetworkError("tls")] * 3)   # 换票一次都没完成
        account = self.load(transport)
        account.pause = self.pauses.append
        with self.assertRaises(LixError) as caught:
            account.token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        error = caught.exception
        self.assertEqual((error.status, len(transport.calls)), ("upstream", 3))
        self.assertEqual(error.payload, {"stage": "auth.token", "reason": "tls", "retryable": True})
        self.assertEqual(error.message, "换票请求没有完成：安全连接没有建立起来。已自动重试 2 次，仍未成功；稍后重新运行是安全的。")

    def test_retries_are_capped_for_the_whole_run(self):
        dropped, fine = http.NetworkError("reset"), reply({"code": 0})
        account, transport = self.account_with(dropped, dropped, fine, dropped, dropped, fine, dropped)
        self.read(account)
        self.read(account)
        with self.assertRaises(LixError) as caught:     # 这次运行里已经重发了四次，第五个请求不再重发，直接报告
            self.read(account)
        self.assertEqual((len(transport.calls), self.pauses), (1 + 3 + 3 + 1, list(session.RETRY_DELAYS) * 2))
        self.assertEqual(caught.exception.payload, {"stage": "read", "reason": "reset", "retryable": True})
        self.assertEqual(caught.exception.message, "接口没有完成：连接被断开。这次运行里的自动重试次数已经用完，没有再试；稍后重新运行是安全的。")


class SaveAndLogoutTest(AccountCase):
    def test_summary_gives_the_expiry_and_whole_days_left(self):
        for expires_at, expected in ((NOW + 86400, {"expires_at": "2027-01-16 16:00", "days_left": 1}),
                                     (NOW + 7776000, {"expires_at": "2027-04-15 16:00", "days_left": 90}),
                                     (NOW + 86400 - 1, {"expires_at": "2027-01-16 15:59", "days_left": 0}),
                                     (NOW - 5 * 86400, {"expires_at": "2027-01-10 16:00", "days_left": 0}),
                                     (None, {"expires_at": None, "days_left": None})):
            with self.subTest(expires_at=expires_at):
                self.store(main={"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": expires_at})
                self.assertEqual(session.summary(self.load(Replies()), NOW), expected)
    def test_saving_a_new_login_writes_the_session_the_loader_accepts(self):
        account = session.Account(self.home, Replies(), device_id=FAKE_DEVICE_ID, identity=make_identity(), clock=self.clock)
        account.sign_in({"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 7776000},
                        cookies=[dict(SSO_COOKIE)])
        stored = self.stored()
        self.assertEqual(stored["main"], {"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 7776000})
        self.assertEqual((stored["client_id"], stored["device_id"], stored["cookies"], stored["login_at"], stored["version"]),
                         (config.CLIENT_ID, FAKE_DEVICE_ID, [SSO_COOKIE], NOW, 1))
        self.assertEqual(session.Account.load(self.home, Replies(), clock=self.clock).access_token(), MAIN_TOKEN)

    def test_sign_in_replaces_an_older_session_and_clears_its_vehicle_cache(self):
        self.store(vehicles={"items": [{"vin": FAKE_VIN}], "updated_at": 1}, revoked=True)
        account = session.Account(self.home, Replies(), device_id=FAKE_DEVICE_ID, identity=make_identity(), clock=self.clock)
        account.sign_in({"access_token": "fake-new-main", "refresh_token": "fake-new-refresh", "expires_at": None}, cookies=[])
        stored = self.stored()
        self.assertEqual((stored["main"]["access_token"], stored["vehicles"], "revoked" in stored), ("fake-new-main", {"items": [], "updated_at": None}, False))

    def test_logout_removes_the_session_but_keeps_the_identity(self):
        self.store()
        session.logout(self.home)
        session.logout(self.home)
        self.assertIsNone(self.stored())
        self.assertIsNotNone(self.home.load_json(IDENTITY_FILE))


if __name__ == "__main__":
    unittest.main()
