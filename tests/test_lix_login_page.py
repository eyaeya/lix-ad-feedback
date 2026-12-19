"""本机登录页：只在自己的随机路径上服务、只认本机来源和本页的会话，登录全程走假传输。

页面服务用真实的回环 HTTP（127.0.0.1 的临时端口）；浏览器用一个带 Cookie、不跟随跳转的客户端代替；
发往理想接口的请求全部由假传输应答。浏览器“打开”这个动作也是假的。
"""

from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import Cookie, CookieJar
import json
import pathlib
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

from lix_test_support import FAKE_CODE, FAKE_DEVICE_ID, FAKE_PHONE, Replies, reply
from lix import config, http, login_page, session, transfer
from lix.errors import EXIT_OK, EXIT_RATE_LIMITED, EXIT_UPSTREAM
from lix.session import IDENTITY_FILE, PENDING_FILE, SESSION_FILE, Home
from test_lix_account import MAIN_TOKEN, NOW, REFRESH_TOKEN, make_identity, saved
from test_lix_identity import DAY_MS, NOW_MS, BootstrapCase, key_suite_payload
from test_lix_login import setup_replies, token_reply

SMS_SENT = {"status": "sms_sent", "retry_after": 60}
CAPTCHA_REPLY = {"status": "captcha_required", "captcha": {"strategy": "DX", "app_id": "fake-app-id"}}
CAPTCHA = {"cid": "captcha-session", "requires": {"SLIDING": {"strategy": "DX", "t_connect": "fake-app-id"}}}
# 登录第一步的应答顺手下发一条 Cookie，用来看它有没有随会话保存。
SSO_REPLY = reply(status=300, headers=[("Set-Cookie", "sso_token=fake-page-sso; Path=/; Secure; HttpOnly")])
SECRETS = (FAKE_PHONE, FAKE_CODE, MAIN_TOKEN, REFRESH_TOKEN, "fake-oauth-code", "fake-sms-proof",
           "fake-page-sso", "fake-public-id", "fake-proof-text")


def form(body):
    return {key: values[0] for key, values in parse_qs(body.decode()).items()}


def paths(transport):
    return [urlsplit(url).path for _, url, _, _ in transport.calls]


def login_replies(transport, *, challenge=None):
    """从申请短信到换到主令牌的全部假应答。授权码跳转里的 state 取自第一步实际发出的值。"""
    def callback(method, url, headers, body):
        state = next(form(call[3])["state"] for call in transport.calls
                     if urlsplit(call[1]).path == "/api/auth" and b"code_challenge=" in call[3])
        return reply(status=302, headers={"Location": config.REDIRECT_URI + "?code=fake-oauth-code&state=" + state})
    return setup_replies(challenge, first=SSO_REPLY) + [reply({"challenge_token": "fake-sms-proof"}), reply(), callback, token_reply()]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Browser:
    """像浏览器一样访问登录页：记 Cookie，不跟随跳转，POST 带上来源。"""

    def __init__(self):
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPCookieProcessor(self.jar))
        self.received = []

    def call(self, url, body=None, *, origin=True, headers=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        extra = {"Content-Type": "application/json"}
        if origin and data is not None:
            extra["Origin"] = "http://" + urlsplit(url).netloc
        extra.update(headers or {})
        request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET", headers=extra)
        try:
            with self.opener.open(request, timeout=5) as response:
                status, head, text = response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            status, head, text = error.code, error.headers, error.read()
        self.received.append(text)
        return status, head, text

    def json(self, url, body=None, **options):
        status, _, text = self.call(url, body, **options)
        return status, json.loads(text)


class PageCase(BootstrapCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Home(temporary.name)
        self.home.save_json(IDENTITY_FILE, make_identity().to_json())

    def launch(self, replies=(), open_browser=None, **options):
        """在后台线程里启动登录页，等它“打开浏览器”。浏览器拿到的地址记在 launch.url 里。"""
        launch = SimpleNamespace(transport=Replies(list(replies)), opened=threading.Event(), result=None, error=None)

        def open_it(url):
            launch.url = url
            launch.opened.set()
            return True if open_browser is None else open_browser(url)

        def run():
            try:
                launch.result = login_page.login(self.home, launch.transport, clock=lambda: NOW,
                                                 open_browser=open_it, port=options.pop("port", 0), **options)
            except BaseException as error:      # 让测试线程看到后台线程里的任何失败
                launch.error = error
        launch.thread = threading.Thread(target=run, daemon=True)
        launch.thread.start()
        self.assertTrue(launch.opened.wait(5), "登录页没有调用浏览器" + ("" if launch.error is None else "：" + repr(launch.error)))
        parts = urlsplit(launch.url)
        self.assertEqual((parts.scheme, parts.hostname, parts.query, parts.fragment), ("http", "127.0.0.1", "", ""))
        # 地址的路径就是一次性令牌：够长，取自不可猜测的字符集。
        self.assertRegex(parts.path, r"^/[A-Za-z0-9_-]{30,}$")
        launch.token, launch.origin = parts.path, "http://" + parts.netloc
        return launch

    def finish(self, launch):
        """等后台的 login() 返回，得到 (给标准输出的 JSON, 退出码)。"""
        launch.thread.join(5)
        if launch.thread.is_alive():
            self.fail("登录页没有按预期退出")
        if launch.error is not None:
            raise launch.error
        return launch.result

    def complete_view(self, status, payload):
        """登录成功时页面收到的内容：状态、到期时间，以及一段能原样还原成刚保存的登录的文本。"""
        self.assertEqual((status, payload["status"], payload["expires_at"]), (200, "complete", "2027-04-15 16:00"))
        self.assertEqual(transfer.decode(payload["export"]), transfer.extract(self.home, Replies(), clock=lambda: NOW))

    def walkthrough(self, launch, browser):
        """最顺的一条路：打开页面、申请短信、提交验证码。"""
        browser.call(launch.url)
        self.assertEqual(browser.json(launch.url + "/start", {"phone": FAKE_PHONE}), (200, SMS_SENT))
        self.complete_view(*browser.json(launch.url + "/code", {"code": FAKE_CODE}))


class AccessTest(PageCase):
    def test_page_is_served_only_at_its_secret_path_with_a_private_session_cookie(self):
        launch = self.launch()
        browser = Browser()
        status, headers, raw = browser.call(launch.url)
        self.assertEqual((status, headers["Content-Type"]), (200, "text/html; charset=utf-8"))
        self.assertEqual((headers["Cache-Control"], headers["Referrer-Policy"], headers["X-Frame-Options"]),
                         ("no-store", "no-referrer", "DENY"))
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("samesite=strict", headers["Set-Cookie"].lower())
        self.assertIn("Path=" + launch.token, headers["Set-Cookie"])
        page = raw.decode()
        for text in ('<meta name="referrer" content="no-referrer">', '<link rel="icon" href="data:,">',
                     "发送验证码", "短信验证码"):
            self.assertIn(text, page)
        self.assertRegex(page, r'<input id="phone"[^>]*pattern="1\[0-9\]\{10\}"[^>]*maxlength="11"')
        self.assertRegex(page, r'<input id="code"[^>]*pattern="\[0-9\]\{6\}"[^>]*minlength="6" maxlength="6"')
        self.assertNotIn('type="password"', page)
        # 打开页面不加载任何外部脚本；验证服务由脚本在需要时才加载。令牌不写进页面。
        self.assertNotIn("<script src=", page)
        self.assertNotIn(launch.token[1:], page)
        self.assertEqual(browser.json(launch.url + "/status"), (200, {"status": "idle"}))
        # GET /status 不应提前触发服务退出（避免与正在写回 export 的 POST 响应竞争）。
        with mock.patch.object(login_page, "TERMINAL", ("idle", "complete", "stopped")):
            self.assertEqual(browser.json(launch.url + "/status"), (200, {"status": "idle"}))
            self.assertTrue(launch.thread.is_alive())
        for path in ("/", "/status", launch.token + "x", launch.token + "/unknown", "/start"):
            with self.subTest(path=path):
                self.assertEqual(browser.call(launch.origin + path)[0], 404)
        self.assertEqual((launch.result, launch.transport.calls), (None, []))

    def test_requests_that_do_not_come_from_this_page_are_refused(self):
        launch = self.launch()
        browser = Browser()
        browser.call(launch.url)
        self.assertEqual(browser.call(launch.url, headers={"Host": "example.com"})[0], 403)
        self.assertEqual(browser.json(launch.url + "/start", {"phone": FAKE_PHONE}, origin=False)[0], 403)
        self.assertEqual(browser.json(launch.url + "/start", {"phone": FAKE_PHONE}, headers={"Origin": "https://example.com"})[0], 403)
        self.assertEqual(launch.transport.calls, [])

    def test_api_calls_need_the_cookie_the_page_sets(self):
        launch = self.launch()
        stranger = Browser()
        self.assertEqual(stranger.call(launch.url + "/status")[0], 401)
        self.assertEqual(stranger.call(launch.url + "/start", {"phone": FAKE_PHONE})[0], 401)
        forged = Browser()
        forged.jar.set_cookie(Cookie(0, login_page.COOKIE, "not-this-session", None, False, "127.0.0.1", False, False, "/", False, False,
                                     None, False, None, None, {}))
        self.assertEqual(forged.call(launch.url + "/start", {"phone": FAKE_PHONE})[0], 401)
        self.assertEqual(launch.transport.calls, [])


class FlowTest(PageCase):
    def test_full_login_saves_the_session_and_the_page_server_exits(self):
        launch = self.launch()
        launch.transport.items.extend(login_replies(launch.transport))
        browser = Browser()
        # 之前对话式登录做到一半留下的进度，随这次页面登录成功一并作废。
        self.home.save_json(PENDING_FILE, {"version": 1, "created_at": NOW, "stage": "sms_sent", "phone": "+8610000000000"})
        self.walkthrough(launch, browser)
        self.assertIsNone(self.home.load_json(PENDING_FILE))
        self.assertEqual(self.finish(launch), ({"ok": True, "logged_in": True, "expires_at": "2027-04-15 16:00", "days_left": 90,
                                                "next": "lix feedback"}, EXIT_OK))
        stored = self.home.load_json(SESSION_FILE)
        self.assertEqual(stored["main"], {"access_token": MAIN_TOKEN, "refresh_token": REFRESH_TOKEN, "expires_at": NOW + 7776000})
        self.assertEqual((stored["device_id"], stored["login_at"], stored["client_id"]), (FAKE_DEVICE_ID, NOW, config.CLIENT_ID))
        self.assertEqual([(item["name"], item["value"]) for item in stored["cookies"]], [("sso_token", "fake-page-sso")])
        # 保存下来的登录原样读得回来，这一步不联网。
        self.assertEqual(session.Account.load(self.home, Replies(), clock=lambda: NOW).access_token(), MAIN_TOKEN)
        self.assertEqual(paths(launch.transport)[:6], ["/api/auth", "/login", "/api/devices", "/api/session", "/api/idps", "/api/challenge"])
        self.assertEqual(len(launch.transport.calls), 10)
        # 手机号、验证码和换到的凭据不以原样出现在页面收到的任何内容里，也不在最终输出里。
        # 页面拿到的只是压缩编码之后的可复制文本（见 complete_view）。
        outputs = b"".join(browser.received).decode() + json.dumps(launch.result[0], ensure_ascii=False)
        for secret in SECRETS:
            self.assertNotIn(secret, outputs)
        # 登录完成后页面服务随之退出。
        with self.assertRaises(OSError):
            browser.call(launch.url)

    def test_wrong_code_can_be_corrected_in_the_same_page(self):
        launch = self.launch()
        launch.transport.items.extend(setup_replies(first=SSO_REPLY) + [reply(status=400)])
        browser = Browser()
        browser.call(launch.url)
        browser.json(launch.url + "/start", {"phone": FAKE_PHONE})
        status, payload = browser.json(launch.url + "/code", {"code": "111111"})
        self.assertEqual((status, payload["status"]), (400, "sms_sent"))
        self.assertIn("验证码", payload["detail"])
        self.assertNotIn("111111", json.dumps(payload))
        self.assertEqual(browser.json(launch.url + "/status"), (200, {"status": "sms_sent", "retry_after": 60,
                                                                    "detail": "验证码验证未通过，请核对后手动提交。"}))
        launch.transport.items.extend(login_replies(launch.transport)[6:])
        self.complete_view(*browser.json(launch.url + "/code", {"code": FAKE_CODE}))
        self.assertEqual(self.finish(launch)[1], EXIT_OK)
        # 验证码错了不会自动再发一条短信：申请短信只发了一次，提交验证码发了两次。
        self.assertEqual((paths(launch.transport).count("/api/challenge"), len(launch.transport.calls)), (1, 11))

    def test_captcha_done_in_the_page_continues_the_login(self):
        launch = self.launch()
        launch.transport.items.extend(setup_replies(CAPTCHA, first=SSO_REPLY) + login_replies(launch.transport)[5:])
        browser = Browser()
        browser.call(launch.url)
        self.assertEqual(browser.json(launch.url + "/start", {"phone": FAKE_PHONE}), (200, CAPTCHA_REPLY))
        self.assertEqual(browser.json(launch.url + "/status"), (200, CAPTCHA_REPLY))
        # 没完成人机验证之前不能提交验证码。
        self.assertEqual(browser.json(launch.url + "/code", {"code": FAKE_CODE})[0], 409)
        proof = {"captcha_id": "fake-public-id", "lot_number": "fake-proof-text"}
        self.assertEqual(browser.json(launch.url + "/captcha", {"proof": proof}), (200, SMS_SENT))
        sent = launch.transport.calls[-1]
        self.assertEqual((urlsplit(sent[1]).path, json.loads(form(sent[3])["sliding_proof"])),
                         ("/api/challenge/li_user%3Alivis%3Amfa_verify/captcha-session", proof))
        self.complete_view(*browser.json(launch.url + "/code", {"code": FAKE_CODE}))
        self.assertEqual(self.finish(launch)[1], EXIT_OK)

    def test_captcha_asked_after_the_code_step_is_handled_too(self):
        launch = self.launch()
        launch.transport.items.extend(setup_replies(first=SSO_REPLY) + [reply(CAPTCHA), reply({"challenge_token": "fake-sms-proof"})]
                                      + login_replies(launch.transport)[7:])
        browser = Browser()
        browser.call(launch.url)
        browser.json(launch.url + "/start", {"phone": FAKE_PHONE})
        self.assertEqual(browser.json(launch.url + "/code", {"code": FAKE_CODE}), (200, CAPTCHA_REPLY))
        self.complete_view(*browser.json(launch.url + "/captcha", {"proof": "fake-sliding-proof"}))
        self.assertEqual(self.finish(launch)[1], EXIT_OK)

    def test_rate_limit_ends_the_login_and_keeps_the_wait_time(self):
        launch = self.launch(setup_replies(first=SSO_REPLY)[:-1]
                            + [reply({"detail": "must-not-leak"}, status=429, headers={"Retry-After": "120"})])
        browser = Browser()
        browser.call(launch.url)
        status, payload = browser.json(launch.url + "/start", {"phone": FAKE_PHONE})
        self.assertEqual((status, payload["status"], payload["retry_after"]), (429, "stopped", 120))
        result = self.finish(launch)
        self.assertEqual((result[0]["status"], result[0]["retry_after"], result[1]), ("rate_limited", 120, EXIT_RATE_LIMITED))
        self.assertNotIn("must-not-leak", json.dumps(payload) + json.dumps(result[0], ensure_ascii=False))
        self.assertIsNone(self.home.load_json(SESSION_FILE))

    def test_other_refusals_stop_the_login_without_upstream_text(self):
        for failure in (http.NetworkError(), reply({"detail": "must-not-leak"}, status=500), reply({"requires": {"FACE": True}})):
            with self.subTest(failure=type(failure).__name__):
                launch = self.launch(setup_replies(first=SSO_REPLY)[:-1] + [failure])
                browser = Browser()
                browser.call(launch.url)
                status, payload = browser.json(launch.url + "/start", {"phone": FAKE_PHONE})
                self.assertEqual((status, payload["status"]), (502, "stopped"))
                result = self.finish(launch)
                self.assertEqual((result[0]["status"], result[1]), ("upstream", EXIT_UPSTREAM))
                self.assertNotIn("must-not-leak", json.dumps(payload) + json.dumps(result[0], ensure_ascii=False))

    def test_unexpected_failure_stops_the_page_without_its_details(self):
        def explode(method, url, headers, body):
            raise RuntimeError("private-detail")
        launch = self.launch(setup_replies(first=SSO_REPLY) + [explode])
        browser = Browser()
        browser.call(launch.url)
        browser.json(launch.url + "/start", {"phone": FAKE_PHONE})
        status, payload = browser.json(launch.url + "/code", {"code": FAKE_CODE})
        self.assertEqual((status, payload["status"]), (500, "stopped"))
        result = self.finish(launch)
        self.assertEqual((result[0]["status"], result[1]), ("error", EXIT_UPSTREAM))
        self.assertNotIn("private-detail", json.dumps(payload) + json.dumps(result[0], ensure_ascii=False))

    def test_invalid_input_is_refused_without_being_echoed_or_forwarded(self):
        launch = self.launch()
        browser = Browser()
        browser.call(launch.url)
        cases = [("start", {"phone": "private-invalid-phone"}), ("start", {"phone": 13800000000}), ("start", ["private-list"]),
                 ("start", {}), ("code", {"code": "12ab56"}), ("captcha", {"proof": ""}), ("captcha", {"proof": 5})]
        for path, body in cases:
            with self.subTest(body=str(body)[:40]):
                status, payload = browser.json(launch.url + "/" + path, body)
                self.assertEqual(status, 422)
                self.assertIn("格式", payload["detail"])
                self.assertNotIn("private", json.dumps(payload))
        self.assertEqual(browser.json(launch.url + "/start", raw=b"not json private-text")[0], 422)
        self.assertEqual(launch.transport.calls, [])
        self.assertEqual(browser.json(launch.url + "/status"), (200, {"status": "idle"}))

    def test_wrong_step_and_repeated_submission_make_no_extra_requests(self):
        launch = self.launch(setup_replies(first=SSO_REPLY))
        browser = Browser()
        browser.call(launch.url)
        self.assertEqual(browser.json(launch.url + "/code", {"code": FAKE_CODE})[0], 409)       # 还没申请短信
        browser.json(launch.url + "/start", {"phone": FAKE_PHONE})
        self.assertEqual(browser.json(launch.url + "/start", {"phone": FAKE_PHONE})[0], 409)    # 不自动重发
        self.assertEqual(browser.json(launch.url + "/captcha", {"proof": "x"})[0], 409)
        self.assertEqual(len(launch.transport.calls), 6)

    def test_submission_while_another_is_running_is_rejected(self):
        entered, release = threading.Event(), threading.Event()

        def slow(method, url, headers, body):
            entered.set()
            release.wait(5)
            return SSO_REPLY
        launch = self.launch([slow] + setup_replies(first=SSO_REPLY)[1:])
        browser = Browser()
        browser.call(launch.url)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(browser.json, launch.url + "/start", {"phone": FAKE_PHONE})
            self.assertTrue(entered.wait(5))
            try:
                self.assertEqual(browser.json(launch.url + "/start", {"phone": FAKE_PHONE})[0], 409)
            finally:
                release.set()
            self.assertEqual(pending.result(5), (200, SMS_SENT))
        self.assertEqual(paths(launch.transport).count("/api/challenge"), 1)

    def test_oversized_body_is_refused(self):
        launch = self.launch()
        browser = Browser()
        browser.call(launch.url)
        oversized = b'{"phone": "' + b"1" * login_page.BODY_LIMIT + b'"}'
        status, _, raw = browser.call(launch.url + "/start", raw=oversized)
        self.assertEqual((status, json.loads(raw)["detail"]), (413, login_page.TOO_LARGE_DETAIL))
        self.assertEqual(launch.transport.calls, [])

    def test_first_login_on_a_machine_applies_for_the_signing_identity(self):
        self.home.delete(IDENTITY_FILE)
        launch = self.launch()
        launch.transport.items.append(reply(key_suite_payload(valid_to=NOW_MS + 120 * DAY_MS)))
        launch.transport.items.extend(login_replies(launch.transport))
        browser = Browser()
        self.walkthrough(launch, browser)
        self.assertEqual(self.finish(launch)[1], EXIT_OK)
        self.assertEqual(paths(launch.transport)[0], config.KEY_SUITE_PATH)
        saved_identity = self.home.load_json(IDENTITY_FILE)
        self.assertEqual(saved_identity["device_id"], self.home.load_json(SESSION_FILE)["device_id"])
        self.assertNotEqual(saved_identity["device_id"], FAKE_DEVICE_ID)
        self.assertEqual(len(launch.transport.calls), 11)


class PageScriptTest(unittest.TestCase):
    def test_page_script_follows_the_login_steps(self):
        """页面脚本的每一步由 Node 在假的 DOM 和假的 fetch 上走一遍；没装 Node 时跳过。"""
        node = shutil.which("node")
        if node is None:
            self.skipTest("没有安装 Node，页面脚本的行为没有验证")
        driver = pathlib.Path(__file__).with_name("login_page_driver.cjs")
        done = subprocess.run([node, str(driver)], input=login_page.PAGE.encode("utf-8"), capture_output=True, timeout=120)
        output = (done.stdout + done.stderr).decode("utf-8", "replace")
        self.assertEqual(done.returncode, 0, output)
        self.assertIn("PASS", output)


class LifecycleTest(PageCase):
    def test_login_times_out_when_the_page_is_open_but_nobody_completes_it(self):
        launch = self.launch(timeout=0.3, open_grace=0.2)
        Browser().call(launch.url)            # 页面确实打开了，只是没有人去完成登录
        started = time.monotonic()
        payload, code = self.finish(launch)
        self.assertEqual((payload["ok"], payload["status"], payload["next"], code), (False, "timeout", "lix login", EXIT_UPSTREAM))
        self.assertLess(time.monotonic() - started, 3)
        self.assertIsNone(self.home.load_json(SESSION_FILE))
        # 退出后端口已经放开。
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", urlsplit(launch.url).port))

    def test_client_disconnect_on_terminal_post_still_finishes_login_without_hanging(self):
        launch = self.launch(timeout=5)
        launch.transport.items.extend(login_replies(launch.transport))
        browser = Browser()
        browser.call(launch.url)
        browser.json(launch.url + "/start", {"phone": FAKE_PHONE})
        with mock.patch.object(login_page._Handler, "_json", side_effect=BrokenPipeError("gone")):
            try:
                browser.call(launch.url + "/code", {"code": FAKE_CODE})
            except OSError:
                pass
        payload, code = self.finish(launch)
        self.assertEqual((payload["ok"], payload["logged_in"], code), (True, True, EXIT_OK))

    def test_wrong_step_409_never_signals_terminal_completion(self):
        flow = login_page._Flow(self.home, Replies(), lambda: NOW)
        flow.view = {"status": "complete"}
        status, payload, finished = flow.perform("start", {"phone": FAKE_PHONE})
        self.assertEqual((status, payload["status"], finished), (409, "complete", False))

    def test_opener_that_reports_success_without_loading_the_page_does_not_keep_the_login_waiting(self):
        # Linux 上的 xdg-open 这类打开器：命令启动了就算成功，页面有没有真的打开它不管。
        # 没有图形桌面的云主机上就是这样，不能让命令白等到十分钟。
        launch = self.launch(open_browser=lambda url: True, open_grace=0.3)
        payload, code = self.finish(launch)
        self.assertEqual((payload["ok"], payload["status"], payload["next"], code),
                         (False, "browser_unavailable", "lix import", EXIT_UPSTREAM))
        self.assertIsNone(self.home.load_json(SESSION_FILE))
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", urlsplit(launch.url).port))

    def test_once_the_page_is_loaded_the_login_keeps_waiting_for_the_user(self):
        launch = self.launch(open_grace=0.2, timeout=0.9)
        Browser().call(launch.url)
        time.sleep(0.6)                       # 已经过了宽限，命令仍在等：页面开着，就是在等人操作
        self.assertTrue(launch.thread.is_alive())
        self.assertEqual(self.finish(launch)[0]["status"], "timeout")

    def test_machine_without_a_display_is_told_at_once_without_starting_the_page(self):
        # 没有图形会话的机器：不占端口、不启动打开器、不等。
        for platform, environment in (("linux", {}), ("linux", {"TERM": "xterm", "DISPLAY": ""}), ("freebsd13", {})):
            with self.subTest(platform=platform, environment=environment):
                transport, opened = Replies(), []
                payload, code = login_page.login(self.home, transport, clock=lambda: NOW, port=0,
                                                 open_browser=lambda url: opened.append(url) or True,
                                                 platform=platform, environment=environment)
                self.assertEqual((payload["ok"], payload["status"], payload["next"], code),
                                 (False, "browser_unavailable", "lix import", EXIT_UPSTREAM))
                self.assertEqual((opened, transport.calls), ([], []))
                self.assertIsNone(self.home.load_json(SESSION_FILE))

    def test_which_machines_count_as_having_a_display(self):
        yes = [("darwin", {}), ("win32", {}), ("linux", {"DISPLAY": ":0"}), ("linux", {"WAYLAND_DISPLAY": "wayland-0"}),
               ("linux", {"DISPLAY": "", "WAYLAND_DISPLAY": "wayland-0"}), ("cygwin", {"DISPLAY": ":1"})]
        no = [("linux", {}), ("linux", {"DISPLAY": ""}), ("linux", {"DISPLAY": "", "WAYLAND_DISPLAY": ""}), ("freebsd13", {"TERM": "xterm"})]
        for platform, environment in yes:
            with self.subTest(platform=platform, environment=environment):
                self.assertTrue(login_page.display_available(platform, environment))
        for platform, environment in no:
            with self.subTest(platform=platform, environment=environment):
                self.assertFalse(login_page.display_available(platform, environment))

    def test_machine_without_a_browser_is_told_at_once(self):
        def no_display(url):
            raise OSError("no display")
        for opener in (lambda url: False, no_display):
            with self.subTest(opener=opener):
                started = time.monotonic()
                payload, code = login_page.login(self.home, Replies(), clock=lambda: NOW, open_browser=opener, port=0)
                self.assertEqual((payload["ok"], payload["status"], code), (False, "browser_unavailable", EXIT_UPSTREAM))
                self.assertIn("lix login", payload["message"])
                self.assertEqual(payload["next"], "lix import")     # 指向“页面复制 → 导入”，不是备选的对话式登录
                self.assertLess(time.monotonic() - started, 2)      # 默认要等 10 分钟，这里不空等

    def test_busy_port_means_another_port_is_used_and_the_user_is_told(self):
        with socket.socket() as blocker:
            blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy = blocker.getsockname()[1]
            launch = self.launch(port=busy)
            self.assertNotEqual(urlsplit(launch.url).port, busy)
            launch.transport.items.extend(login_replies(launch.transport))
            browser = Browser()
            self.walkthrough(launch, browser)
            payload, code = self.finish(launch)
        self.assertEqual((payload["ok"], payload["logged_in"], code), (True, True, EXIT_OK))
        self.assertEqual(payload["note"], login_page.OTHER_PORT_NOTE % (busy, busy))

    def test_existing_login_means_no_second_login_is_started(self):
        self.home.save_json(SESSION_FILE, saved())
        transport, opened = Replies(), []
        payload, code = login_page.login(self.home, transport, clock=lambda: NOW, open_browser=lambda url: opened.append(url) or True, port=0)
        self.assertEqual((payload, code), ({"ok": True, "logged_in": True, "already_logged_in": True, "expires_at": "2027-01-16 16:00",
                                            "days_left": 1, "note": login_page.ALREADY_NOTE}, EXIT_OK))
        self.assertEqual((opened, transport.calls), ([], []))

    def test_unusable_existing_login_does_not_block_a_new_one(self):
        for changes in ({"revoked": True}, {"main": {"access_token": "", "refresh_token": ""}}):
            with self.subTest(changes=changes):
                self.home.save_json(SESSION_FILE, saved(**changes))
                self.assertEqual(self.finish(self.launch(open_browser=lambda url: False))[0]["status"], "browser_unavailable")


if __name__ == "__main__":
    unittest.main()
