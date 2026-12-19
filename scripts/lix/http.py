"""传输层：只放行白名单里的接口，不跟随重定向，网络错误收敛成一种不带上游细节的异常。

工具只做三件需要联网的事：短信登录、申请设备签名身份、读车辆列表与通知列表。
白名单就是这三件事用到的全部端点；车控、唤醒、标记已读都不在其中。
"""

import http.client
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple

TIMEOUT = 20


class Response(NamedTuple):
    status: int
    headers: list  # [(名称, 值)]，保留重复的响应头，例如多条 Set-Cookie
    body: bytes


class Blocked(Exception):
    """白名单之外的请求。这是程序的错，不是用户的错。"""


class NetworkError(Exception):
    """请求没有完成，结果未知。

    reason 是自己归的类别，用来告诉用户是超时、被断开还是连不上：timeout、reset、tls、response、connection。
    不带上游细节：原始异常的文字可能带着主机名和内部信息，不往外传。
    """

    def __init__(self, reason="connection"):
        super().__init__(reason)
        self.reason = reason


def _kind(error):
    """把一次没有完成的请求归到 NetworkError 的几类里。urllib 在建立连接阶段出的错包在 URLError 里。"""
    cause = getattr(error, "reason", error)
    if isinstance(cause, str):
        return "connection"
    if isinstance(cause, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(cause, (ConnectionResetError, http.client.RemoteDisconnected)):
        return "reset"
    if isinstance(cause, ssl.SSLError):
        return "tls"
    if isinstance(cause, http.client.HTTPException):
        return "response"
    return "connection"


_NONE = frozenset()
_ROUTES = {
    ("id.lixiang.com", "POST"): frozenset({"/api/auth", "/api/token", "/api/challenge", "/api/devices", "/api/login"}),
    ("id.lixiang.com", "GET"): frozenset({"/api/session", "/api/idps"}),
    ("account.lixiang.com", "GET"): frozenset({"/login"}),
    ("api-app.lixiang.com", "POST"): frozenset({"/ddes/v1-1/app/key-suite"}),
    ("api-app.lixiang.com", "GET"): frozenset({
        "/mms-api/v1-0/message", "/lcp-bff-app-api/plate-number/v1/list", "/saos-vehicle-api/v2-0/vehicles/basics"}),
}
# 提交短信验证码与人机验证证明：路径末段是服务端给的挑战编号（排除 . 与 ..）。
_CHALLENGE_REPLY = re.compile(r"^/api/challenge/li_user%3Alivis%3Amfa_verify/(?!\.{1,2}$)[A-Za-z0-9_.~-]+$")


def ensure_allowed(method, url):
    """只放行 https、主机名完全相符、方法与路径都在白名单里的请求。"""
    parts = urllib.parse.urlsplit(url)
    host, route = parts.hostname, parts.path
    verb = method.upper()
    plain_host = parts.scheme == "https" and host is not None and parts.netloc == host
    known = route in _ROUTES.get((host, verb), _NONE)
    challenge = host == "id.lixiang.com" and verb == "POST" and _CHALLENGE_REPLY.match(route)
    if not plain_host or not (known or challenge):
        raise Blocked("拒绝发送白名单之外的请求：" + verb + " " + str(parts.hostname) + route.split("?")[0])


def header(headers, name):
    """第一个同名的响应头（不分大小写）；没有就返回 None。"""
    for key, value in _pairs(headers):
        if key.lower() == name.lower():
            return value
    return None


def header_values(headers, name):
    return [value for key, value in _pairs(headers) if key.lower() == name.lower()]


def _pairs(headers):
    return headers.items() if isinstance(headers, dict) else headers


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RealTransport:
    """(method, url, headers, body) -> Response。重定向原样交给调用方，不自动跟随。"""

    def __init__(self, timeout=TIMEOUT):
        self.timeout = timeout

    def __call__(self, method, url, headers, body=b""):
        ensure_allowed(method, url)
        request = urllib.request.Request(url, data=body if body else None, headers=dict(headers), method=method)
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=self.timeout) as response:
                return Response(response.status, list(response.headers.items()), response.read())
        except urllib.error.HTTPError as error:
            try:
                pairs = list(error.headers.items()) if error.headers else []
                return Response(error.code, pairs, error.read())
            except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as read_error:
                raise NetworkError(_kind(read_error)) from None
            finally:
                if getattr(error, "fp", None) is not None:
                    error.close()
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as error:
            raise NetworkError(_kind(error)) from None
