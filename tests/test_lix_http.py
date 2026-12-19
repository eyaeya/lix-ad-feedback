"""传输层：只放行白名单里的接口，不跟随重定向，网络错误不带上游细节。"""

import socket
import ssl
import unittest
from http.client import BadStatusLine, IncompleteRead, RemoteDisconnected
from unittest import mock
import urllib.error

import lix_test_support  # noqa: F401  把 scripts/ 加进导入路径
from lix_test_support import reply
from lix import http

ALLOWED = [
    ("POST", "https://id.lixiang.com/api/auth"),
    ("POST", "https://id.lixiang.com/api/token"),
    ("GET", "https://id.lixiang.com/api/session"),
    ("GET", "https://id.lixiang.com/api/idps?client_id=x"),
    ("POST", "https://id.lixiang.com/api/challenge"),
    ("POST", "https://id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/challenge-session"),
    ("POST", "https://id.lixiang.com/api/devices"),
    ("POST", "https://id.lixiang.com/api/login"),
    ("GET", "https://account.lixiang.com/login?client_id=x&redirect_uri=x"),
    ("POST", "https://api-app.lixiang.com/ddes/v1-1/app/key-suite"),
    ("GET", "https://api-app.lixiang.com/mms-api/v1-0/message?status=3&channelType=1&appId=chj_app_m01&pageNumber=0&pageSize=50&category=notice"),
    ("GET", "https://api-app.lixiang.com/lcp-bff-app-api/plate-number/v1/list"),
    ("GET", "https://api-app.lixiang.com/saos-vehicle-api/v2-0/vehicles/basics?types=owned"),
]

REFUSED = [
    ("POST", "https://api-app.lixiang.com/ssp-vehicle-control-service/ssp-vehicle-control/cmd/send"),
    ("GET", "https://api-app.lixiang.com/ssp-vehicle-control-service/ssp-vehicle-control/cmd-result"),
    ("POST", "https://api-app.lixiang.com/iot-connect-manager-service/v2/wakeup"),
    ("POST", "https://api-app.lixiang.com/ssp-cloud-vss-service/mobile/vss/get-batch"),
    ("PUT", "https://api-app.lixiang.com/mms-api/v1-0/message/status"),
    ("GET", "https://api-app.lixiang.com/mms-api/v1-0/message/status"),
    ("POST", "https://api-app.lixiang.com/mms-api/v1-0/message"),
    ("GET", "https://api-app.lixiang.com/aisp-community-api/v1-0/group/channel/feedback?groupId=1"),
    ("DELETE", "https://api-app.lixiang.com/lcp-bff-app-api/plate-number/v1/list"),
    ("POST", "https://id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/../login"),
    ("POST", "https://id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/.."),
    ("POST", "https://id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/."),
    ("POST", "https://id.lixiang.com/api/challenge/other-type/challenge-session"),
    ("GET", "https://id.lixiang.com/api/logout"),
    ("GET", "http://api-app.lixiang.com/mms-api/v1-0/message"),
    ("GET", "https://api-app.lixiang.com:444/mms-api/v1-0/message"),
    ("GET", "https://user@api-app.lixiang.com/mms-api/v1-0/message"),
    ("GET", "https://api-app.lixiang.com.evil.invalid/mms-api/v1-0/message"),
    ("GET", "https://evil.invalid/mms-api/v1-0/message"),
    ("GET", "https://api-app.lixiang.com/mms-api/v1-0/message/extra"),
]


class WhitelistTest(unittest.TestCase):
    def test_allows_exactly_the_endpoints_the_tool_needs(self):
        for method, url in ALLOWED:
            with self.subTest(url=url):
                http.ensure_allowed(method, url)

    def test_refuses_control_and_everything_else_before_sending(self):
        for method, url in REFUSED:
            with self.subTest(url=url), self.assertRaises(http.Blocked):
                http.ensure_allowed(method, url)


class _Opener:
    def __init__(self, outcome):
        self.outcome, self.request, self.timeout = outcome, None, None

    def open(self, request, timeout):
        self.request, self.timeout = request, timeout
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return _Reply(self.outcome)


class _Headers(list):
    """urllib 的响应头对象除了按列表访问，还提供 items()。"""

    def items(self):
        return list(self)


class _Reply:
    def __init__(self, result):
        self.status, self.headers, self.body = result[0], _Headers(result[1]), result[2]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self):
        return self.body


class RealTransportTest(unittest.TestCase):
    def transport(self, outcome):
        opener, seen = _Opener(outcome), {}

        def factory(handler):
            seen["handler_refuses_redirects"] = handler.redirect_request(None, None, 302, None, None, None) is None
            return opener

        patch = mock.patch.object(http.urllib.request, "build_opener", factory)
        return http.RealTransport(timeout=7), opener, seen, patch

    def test_sends_the_request_as_given_and_hands_redirects_to_the_caller(self):
        transport, opener, seen, patch = self.transport(reply(status=302, headers={"Location": "https://example.invalid/next"}, payload=b""))
        with patch:
            status, headers, body = transport("POST", "https://id.lixiang.com/api/auth", {"X-Test": "1"}, b"a=1")
        self.assertEqual((status, body), (302, b""))
        self.assertEqual(http.header(headers, "location"), "https://example.invalid/next")
        request = opener.request
        self.assertEqual((request.full_url, request.get_method(), request.data), ("https://id.lixiang.com/api/auth", "POST", b"a=1"))
        self.assertEqual(request.get_header("X-test"), "1")
        self.assertEqual(opener.timeout, 7)
        self.assertTrue(seen["handler_refuses_redirects"])

    def test_empty_body_is_sent_as_a_get_without_data(self):
        transport, opener, _, patch = self.transport(reply(payload={"ok": True}))
        with patch:
            status, _, body = transport("GET", "https://api-app.lixiang.com/lcp-bff-app-api/plate-number/v1/list", {}, b"")
        self.assertEqual((status, body), (200, b'{"ok": true}'))
        self.assertEqual((opener.request.get_method(), opener.request.data), ("GET", None))

    def test_network_failure_becomes_network_error_without_upstream_details(self):
        for failure in (urllib.error.URLError("private-upstream-detail"), ConnectionResetError("private-upstream-detail"), TimeoutError()):
            with self.subTest(failure=type(failure).__name__):
                transport, _, _, patch = self.transport(failure)
                with patch, self.assertRaises(http.NetworkError) as caught:
                    transport("GET", "https://id.lixiang.com/api/session", {}, b"")
                self.assertNotIn("private-upstream-detail", str(caught.exception))

    def test_network_failures_are_sorted_into_kinds_without_upstream_details(self):
        # 排错时要能分清是超时、被断开还是连不上；类别名是自己起的，原始异常的文字不带出来。
        detail = "private-upstream-detail"
        cases = [(TimeoutError(detail), "timeout"),
                 (socket.timeout(detail), "timeout"),
                 (urllib.error.URLError(TimeoutError(detail)), "timeout"),
                 (ConnectionResetError(detail), "reset"),
                 (RemoteDisconnected(detail), "reset"),
                 (ssl.SSLError(detail), "tls"),
                 (IncompleteRead(b"private"), "response"),
                 (BadStatusLine("private"), "response"),
                 (ConnectionRefusedError(detail), "connection"),
                 (socket.gaierror(detail), "connection"),
                 (urllib.error.URLError(socket.gaierror(detail)), "connection"),
                 (urllib.error.URLError(detail), "connection")]
        for failure, kind in cases:
            with self.subTest(failure=type(failure).__name__, wrapped=isinstance(failure, urllib.error.URLError)):
                transport, _, _, patch = self.transport(failure)
                with patch, self.assertRaises(http.NetworkError) as caught:
                    transport("GET", "https://id.lixiang.com/api/session", {}, b"")
                error = caught.exception
                self.assertEqual(error.reason, kind)
                self.assertNotIn("private", str(error) + repr(error))

    def test_http_error_whose_body_read_drops_becomes_network_error(self):
        class BrokenError(urllib.error.HTTPError):
            def read(self, *args, **kwargs):
                raise IncompleteRead(b"partial")

        failure = BrokenError("https://id.lixiang.com/api/session", 502, "Bad Gateway", _Headers([("X-A", "1")]), None)
        transport, _, _, patch = self.transport(failure)
        with patch, self.assertRaises(http.NetworkError) as caught:
            transport("GET", "https://id.lixiang.com/api/session", {}, b"")
        self.assertEqual(caught.exception.reason, "response")

    def test_never_opens_a_socket_for_refused_requests(self):
        transport, opener, _, patch = self.transport(AssertionError("不应联网"))
        with patch, self.assertRaises(http.Blocked):
            transport("POST", "https://api-app.lixiang.com/iot-connect-manager-service/v2/wakeup", {}, b"{}")
        self.assertIsNone(opener.request)


class HeadersTest(unittest.TestCase):
    def test_header_lookup_is_case_insensitive_and_keeps_duplicates(self):
        headers = [("Set-Cookie", "a=1"), ("set-cookie", "b=2"), ("Content-Type", "text/plain")]
        self.assertEqual(http.header(headers, "CONTENT-TYPE"), "text/plain")
        self.assertEqual(http.header(headers, "set-cookie"), "a=1")
        self.assertEqual(http.header_values(headers, "Set-Cookie"), ["a=1", "b=2"])
        self.assertIsNone(http.header(headers, "missing"))


if __name__ == "__main__":
    unittest.main()
