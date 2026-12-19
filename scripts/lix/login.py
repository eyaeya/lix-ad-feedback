"""理想账号的短信登录：请求层（Cookie、请求头）与登录流程的状态机。

流程与请求形态移植自 webapp/backend/provider 的 idaas.py 与 sms_login.py，那是实测可用的版本：
同一会话里完成 PKCE 授权初始化、设备注册、短信挑战、短信验证码、账号登录，最后换到主令牌。
登录位是“理想同学”。不做密码登录，不申请任何车控范围。
"""

import base64
import hashlib
from http.cookiejar import Cookie, CookieJar
import json
import math
import re
import secrets
import time
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import timezone
from email.utils import parsedate_to_datetime

from . import config, http
from .errors import LixError

# 本机播种的 Cookie 只是设备标识的另一种带法，不随会话导出。
SEEDED_COOKIES = frozenset({"X-LX-Deviceid", "authli_device_id", "isapp"})
_SEED_DOMAINS = ("account.lixiang.com", "id.lixiang.com", ".lixiang.com")
_COOKIE_FIELDS = ("name", "value", "domain", "domain_specified", "domain_initial_dot", "path", "secure", "expires")


class _CookieResponse:
    """把响应头列表包装成 CookieJar 认得的响应对象。"""

    def __init__(self, headers):
        self._headers = headers

    def info(self):
        return self

    def get_all(self, name, default=None):
        values = http.header_values(self._headers, name)
        return default if not values and default is not None else values


class LoginClient:
    """理想 IDaaS 的请求层：保管 Cookie，带齐请求头。凭据只在内存和 Cookie 里。"""

    def __init__(self, device_id, transport, *, clock=time.time):
        self.device_id, self.transport, self.clock = device_id, transport, clock
        self.jar = CookieJar()
        for domain in _SEED_DOMAINS:
            for name in ("X-LX-Deviceid", "authli_device_id"):
                self.jar.set_cookie(_cookie(name, device_id, domain))
        self.jar.set_cookie(_cookie("isapp", "1", "account.lixiang.com"))

    def headers(self, extra=None):
        headers = {
            "User-Agent": config.USER_AGENT,
            "x-requested-with": "XMLHttpRequest",
            "idaas-data": ("model_name=Pixel 6;device_model=;device_id=" + self.device_id
                           + ";app_version=" + config.APP_VERSION + ";client_id=" + config.CLIENT_ID
                           + ";sdk_version=" + config.SDK_VERSION + ";timestamp=" + str(int(self.clock() * 1000))),
            "idaas-data-x": "source_url=registerAction=&pageUrl=&eventID=",
            "origin": config.ACCOUNT_ORIGIN,
            "referer": config.ACCOUNT_ORIGIN + "/",
        }
        headers.update(extra or {})
        return headers

    def request(self, target, *, data=None, json_body=None, headers=None):
        """发一个请求。data 是表单，json_body 是 JSON 体；两者都没有就是 GET。返回 (状态码, 响应头, 文本)。"""
        url = target if target.startswith("https://") else config.ID_ORIGIN + target
        extra = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode()
            extra["content-type"] = "application/json"
        elif isinstance(data, Mapping):
            body = urllib.parse.urlencode(dict(data)).encode()
            extra["content-type"] = "application/x-www-form-urlencoded"
        else:
            body = data or b""
        method = "POST" if body else "GET"
        outgoing = self.headers(extra)
        carrier = urllib.request.Request(url)
        self.jar.add_cookie_header(carrier)
        cookie = carrier.get_header("Cookie")
        if cookie:
            outgoing["Cookie"] = cookie
        status, response_headers, raw = self.transport(method, url, outgoing, body)
        self.jar.extract_cookies(_CookieResponse(response_headers), carrier)
        return status, response_headers, raw.decode("utf-8", "replace")

    def cookies(self):
        """服务端下发的 Cookie，用来保存和恢复会话。本机播种的不在其中。"""
        return [{name: getattr(cookie, name) for name in _COOKIE_FIELDS}
                for cookie in self.jar if cookie.name not in SEEDED_COOKIES]

    def set_cookies(self, items):
        """用保存过的 Cookie 替换当前的服务端 Cookie。任何一条不完整都整体拒绝，不动已有的 Cookie。"""
        validated = []
        for item in items:
            try:
                fields = {name: item[name] for name in _COOKIE_FIELDS}
                complete = (isinstance(fields["name"], str) and fields["name"]
                            and isinstance(fields["value"], str)
                            and isinstance(fields["domain"], str) and fields["domain"]
                            and isinstance(fields["path"], str) and fields["path"].startswith("/")
                            and (fields["expires"] is None or (isinstance(fields["expires"], (int, float))
                                                               and not isinstance(fields["expires"], bool)
                                                               and math.isfinite(fields["expires"]))))
            except (KeyError, TypeError):
                complete = False
            if not complete:
                raise ValueError("保存的 Cookie 不完整")
            validated.append(fields)
        for cookie in list(self.jar):
            if cookie.name not in SEEDED_COOKIES:
                self.jar.clear(cookie.domain, cookie.path, cookie.name)
        for fields in validated:
            self.jar.set_cookie(Cookie(
                0, fields["name"], fields["value"], None, False, fields["domain"], bool(fields["domain_specified"]),
                bool(fields["domain_initial_dot"]), fields["path"], True, bool(fields["secure"]), fields["expires"],
                fields["expires"] is None, None, None, {}))


def _cookie(name, value, domain):
    return Cookie(0, name, value, None, False, domain, True, False, "/", True, False, None, False, None, None, {})


class SmsLogin:
    """短信登录的流程：new → sms_sent 或 captcha_required → sms_sent → complete。

    任何一步出错都进入 stopped，之后拒绝继续；不自动重试，也不自动重发短信。
    凭据只返回给调用方，这里不落盘。
    """

    def __init__(self, client, *, clock=time.time):
        self.client, self.clock = client, clock
        self.stage = "new"
        self.credentials = None
        self._phone = self._cid = self._verifier = self._state = ""
        self._retry_after = None
        self._code_submitted = False

    def _request(self, step, target, *, allowed=(200,), headers=None, **kwargs):
        try:
            status, response_headers, body = self.client.request(target, headers=headers, **kwargs)
        except http.NetworkError:
            self.stage = "stopped"
            raise LixError("upstream", "网络请求未完成，结果未知；已停止，未自动重试或重发短信。") from None
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        if status == 429:
            self.stage = "stopped"
            self._retry_after = retry_after(response_headers, self.clock())
            hint = "；服务端建议至少等待 %d 秒" % self._retry_after if self._retry_after is not None else "；服务端未提供重试时间"
            raise LixError("rate_limited", "服务端限制请求，已停止，未自动重试" + hint, retry_after=self._retry_after)
        if status not in allowed:
            if step == "短信验证码" and status in (400, 401):
                raise LixError("code_rejected", "验证码验证未通过，请核对后手动提交。")
            raise LixError("upstream", "理想账号接口拒绝了本次请求，未自动重试。")
        return response_headers, payload

    def _expect(self, stage):
        if self.stage != stage:
            if self.stage == "stopped" and self._retry_after is not None:
                raise LixError("rate_limited", "本次验证已停止，请按服务端提示等待后重新开始。", retry_after=self._retry_after)
            raise LixError("usage", "当前验证步骤不匹配，请重新开始验证。")

    def start(self, phone):
        """第一步：初始化会话并申请短信。可能直接发出短信，也可能先要求人机验证。"""
        self._expect("new")
        if not isinstance(phone, str) or not re.fullmatch(r"(?:\+86)?1\d{10}", phone):
            raise LixError("usage", "请输入有效的中国大陆手机号。")
        self._phone = phone if phone.startswith("+86") else "+86" + phone
        self.stage = "stopped"
        self._verifier = secrets.token_urlsafe(32)
        self._state = secrets.token_urlsafe(21)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self._verifier.encode()).digest()).rstrip(b"=").decode()
        self._request("授权初始化", "/api/auth", allowed=range(200, 400), data={
            "client_id": config.CLIENT_ID, "device_id": self.client.device_id,
            "response_type": "code", "redirect_uri": config.REDIRECT_URI,
            "offline_access": "true", "state": self._state, "audience": config.LOGIN_AUDIENCE,
            "scope": config.LOGIN_SCOPE, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        self._request("账号页", config.ACCOUNT_ORIGIN + "/login?" + urllib.parse.urlencode({
            "client_id": config.CLIENT_ID, "redirect_uri": config.REDIRECT_URI,
        }), headers={"accept": "text/html"})
        self._request("设备注册", "/api/devices", json_body={
            "client_id": config.CLIENT_ID, "device_id": self.client.device_id,
            "user_agent": config.USER_AGENT, **config.DEVICE_PROFILE, "app_version": config.APP_VERSION,
        })
        _, session = self._request("账号会话", "/api/session")
        if not isinstance(session.get("client"), Mapping) or session["client"].get("id") != config.CLIENT_ID:
            raise LixError("upstream", "官方账号会话没有对应的理想同学客户端，已停止。")
        _, found = self._request("登录方式", "/api/idps?" + urllib.parse.urlencode({"client_id": config.CLIENT_ID}))
        source = next((item for item in (found.get("idps") or []) if isinstance(item, Mapping) and item.get("connection") == "LI_USER"), {})
        delegate = source.get("delegate") or {}
        mfas = found.get("mfa") or []
        if (not isinstance(delegate, Mapping) or "SMS_CODE" not in (delegate.get("mfa") or [])
                or not any(isinstance(item, Mapping) and item.get("connection") == "SMS_CODE" for item in mfas)):
            raise LixError("upstream", "当前官方会话没有开放短信免密码登录，已停止。")
        _, payload = self._request("请求短信挑战", "/api/challenge", data={
            "channel_type": "mobile", "channel": self._phone, "audience": config.SMS_AUDIENCE,
            "client_id": config.CLIENT_ID, "type": config.SMS_TYPE,
        })
        return self._challenge_status(payload)

    def submit_captcha(self, proof):
        """用户在浏览器里完成人机验证后，提交验证证明。"""
        self._expect("captcha_required")
        if not isinstance(proof, (str, dict)) or not proof:
            raise LixError("usage", "人机验证没有返回有效证明。")
        value = json.dumps(proof, separators=(",", ":"), ensure_ascii=False) if isinstance(proof, dict) else proof
        return self._challenge_status(self._verify_challenge("人机验证", {"sliding_proof": value}))

    def submit_code(self, code):
        """第二步：提交六位短信验证码。验证码不对时停在 sms_sent，可以手动再输一次。"""
        self._expect("sms_sent")
        if not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
            raise LixError("usage", "请输入 6 位短信验证码。")
        payload = self._verify_challenge("短信验证码", {"verify_code": code})
        self._code_submitted = True
        return self._challenge_status(payload)

    def snapshot(self):
        """把进行到一半的流程存成可以落盘的字典。对话式登录要在两次命令之间续上，靠的就是它。"""
        return {"stage": self.stage, "phone": self._phone, "cid": self._cid, "verifier": self._verifier,
                "state": self._state, "code_submitted": self._code_submitted, "cookies": self.client.cookies()}

    @classmethod
    def resume(cls, client, saved, *, clock=time.time):
        """用 snapshot() 存下的状态接着登录。只续得上“短信已发出、等验证码”这一步；存得不完整就在发任何请求之前拒绝。"""
        fields = ("phone", "cid", "verifier", "state")
        if (not isinstance(saved, Mapping) or saved.get("stage") != "sms_sent"
                or any(not isinstance(saved.get(name), str) or not saved[name] for name in fields)
                or not isinstance(saved.get("cookies"), list)):
            raise ValueError("保存的登录进度不完整")
        resumed = cls(client, clock=clock)
        client.set_cookies(saved["cookies"])            # Cookie 不完整时在这里抛 ValueError
        for name in fields:
            setattr(resumed, "_" + name, saved[name])
        resumed._code_submitted = saved.get("code_submitted") is True
        resumed.stage = "sms_sent"
        return resumed

    def _verify_challenge(self, step, data):
        return self._request(step, "/api/challenge/" + urllib.parse.quote(config.SMS_TYPE, safe="") + "/"
                             + urllib.parse.quote(self._cid, safe=""), data=data)[1]

    def _challenge_status(self, payload):
        cid = payload.get("cid")
        if isinstance(cid, str) and cid:
            self._cid = cid
        if not self._cid:
            self.stage = "stopped"
            raise LixError("upstream", "短信挑战响应缺少会话标识，尚未支持。")
        requires = payload.get("requires")
        if isinstance(requires, Mapping):
            if requires.get("verify_code"):
                self.stage = "sms_sent"
                return {"status": "sms_sent", "retry_after": _duration(payload.get("retry_after"))}
            captcha = next((requires[key] for key in ("SLIDING", "CLICKING", "sliding", "clicking") if requires.get(key)), None)
            if isinstance(captcha, Mapping):
                strategy, app_id = captcha.get("strategy") or "DX", captcha.get("t_connect")
                if strategy in ("DX", "JY", "ALI") and isinstance(app_id, str) and app_id:
                    self.stage = "captcha_required"
                    return {"status": "captcha_required", "captcha": {"strategy": strategy, "app_id": app_id}}
        proof = payload.get("challenge_token")
        if not requires and self._code_submitted and isinstance(proof, str) and proof:
            return self._finish_login(proof)
        self.stage = "stopped"
        raise LixError("upstream", "官方返回了尚未支持的短信挑战，不能确认短信已发送。")

    def _finish_login(self, proof):
        self.stage = "stopped"
        headers, result = self._request("短信登录证明", "/api/login", allowed=range(200, 400), json_body={
            "client_id": config.CLIENT_ID, "proof": proof, "connection": "SMS_CODE",
        })
        if _refused(headers, result):
            raise LixError("upstream", "短信登录证明仍需额外验证，尚未支持。")
        headers, result = self._request("理想账号登录", "/api/login", allowed=range(200, 400), json_body={
            "client_id": config.CLIENT_ID, "connection": "LI_USER", "user_tip": self._phone,
        })
        parameters = redirect_parameters(headers, result)
        if _refused(headers, result):
            raise LixError("upstream", "理想账号登录仍需额外验证或未获授权，已停止。")
        if parameters.get("state") != self._state or not parameters.get("code"):
            raise LixError("upstream", "登录响应缺少匹配的授权码或会话状态，已停止。")
        _, tokens = self._request("主令牌", "/api/token", data={
            "client_id": config.CLIENT_ID, "grant_type": "authorization_code",
            "code": parameters["code"], "code_verifier": self._verifier,
        })
        access = tokens.get("access_token")
        if not isinstance(access, str) or not access:
            raise LixError("upstream", "登录换票未返回主令牌，已停止。")
        refresh = tokens.get("refresh_token")
        self.credentials = {"access_token": access, "refresh_token": refresh if isinstance(refresh, str) and refresh else "",
                            "expires_at": token_expiry(tokens, self.clock())}
        self._phone = self._cid = self._verifier = self._state = ""
        self.stage = "complete"
        return {"status": "complete"}


def redirect_parameters(headers, payload):
    """授权端点把结果放在跳转地址里：查询串或片段里的参数。"""
    location = http.header(headers, "location") or (payload.get("location") if isinstance(payload, Mapping) else None)
    if not isinstance(location, str):
        return {}
    try:
        parsed = urllib.parse.urlsplit(location)
        return {key: values[0] for key, values in
                {**urllib.parse.parse_qs(parsed.query), **urllib.parse.parse_qs(parsed.fragment)}.items()}
    except ValueError:
        return {}


def _refused(headers, payload):
    """登录端点说“还要别的验证”或直接报错：可能写在跳转地址里，也可能写在响应体里。"""
    parameters = redirect_parameters(headers, payload)
    body = payload if isinstance(payload, Mapping) else {}
    return bool(parameters.get("error") or parameters.get("require")
                 or any(body.get(key) for key in ("error", "require", "requires")))


def retry_after(headers, now):
    """服务端建议的等待秒数：Retry-After 是秒数或 HTTP 日期。没有可用的就返回 None。"""
    value = http.header(headers, "retry-after")
    if not isinstance(value, str):
        return None
    if value.strip().isdigit():
        return max(0, int(value.strip()))
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is not None:
            return max(0, math.ceil(when.astimezone(timezone.utc).timestamp() - now))
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _duration(value):
    """官方 SDK 的时长写法：数字按毫秒算，字符串是 ISO 8601 时长（如 PT60S）。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, math.ceil(value / 1000)) if math.isfinite(value) else None
    if isinstance(value, str):
        match = re.fullmatch(r"P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?", value)
        if match and any(match.groups()):
            return math.ceil(sum(float(part or 0) * unit for part, unit in zip(match.groups(), (86400, 3600, 60, 1))))
    return None


def token_expiry(tokens, now):
    """主令牌的到期时间。expires_in 是秒；认不出来就返回 None，不编造。"""
    value = tokens.get("expires_in")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return now + value if math.isfinite(value) and value >= 0 else None
    if isinstance(value, str):
        seconds = _duration(value) if value.startswith("P") else None
        return now + seconds if seconds is not None else None
    return None
