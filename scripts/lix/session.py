"""本机数据目录与登录会话：保存、读取、主令牌续期、按受众换票、带签名读接口。"""

import base64
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.parse
import uuid

from . import config, http, login
from .config import IDENTITY_FILE, PENDING_FILE, SESSION_FILE  # noqa: F401  这几个名字从这里取用
from .errors import LixError
from .identity import Identity
from .login import LoginClient

SESSION_VERSION = 1
# 主令牌距到期不足两分钟就续期；换来的短期令牌剩不到三十秒就不再使用。
RENEW_MARGIN = 120
TOKEN_MARGIN = 30

# 只读请求遇到网络没完成时的有限重试。云主机上偶发的超时和断开很常见，一次就放弃会让一次查询半途而废；
# 读接口和换票不改任何东西，重发是安全的。登录各步、申请签名身份、续期主令牌会改东西或说不清结果，不重发。
RETRIES_PER_REQUEST = 2              # 单个请求最多再发这么多次
RETRY_DELAYS = (1.0, 4.0)            # 每次重发之前等多少秒
RETRY_BUDGET = 4                     # 一次运行里所有请求加起来最多重发这么多次，免得一条命令拖得太久
REASONS = {"timeout": "连接超时", "reset": "连接被断开", "tls": "安全连接没有建立起来",
           "response": "响应不完整", "connection": "连不上服务器"}


def _chmod(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        # Windows 等系统不支持这些权限位，交给系统自己的目录权限。
        pass


class Home:
    """lix 的数据目录，默认 ~/.lix。里面的文件只有本人可读写。"""

    def __init__(self, path):
        self.path = Path(path).expanduser()

    def session_path(self):
        return self.path / SESSION_FILE

    def identity_path(self):
        return self.path / IDENTITY_FILE

    def pending_path(self):
        return self.path / PENDING_FILE

    def load_json(self, name):
        """读一个 JSON 对象。文件不存在、读不了、内容不是对象，都当作没有。"""
        try:
            data = json.loads((self.path / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def save_json(self, name, data):
        """先写临时文件，写完再整体替换，所以不会留下写了一半的文件。"""
        try:
            text = json.dumps(data, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise LixError("upstream", "本机数据无法保存；未继续。") from None
        target = self.path / name
        try:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            _chmod(self.path, 0o700)
            descriptor, temporary = tempfile.mkstemp(prefix="." + name + ".", dir=self.path)
        except OSError:
            raise LixError("upstream", "无法写入本机数据目录；未继续。") from None
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            _chmod(temporary, 0o600)
            os.replace(temporary, target)
        except OSError:
            self._discard(temporary)
            raise LixError("upstream", "无法写入本机数据目录；未继续。") from None
        except BaseException:
            self._discard(temporary)
            raise

    def delete(self, name):
        try:
            (self.path / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            raise LixError("upstream", "无法删除本机数据文件；未继续。") from None

    @staticmethod
    def _discard(temporary):
        try:
            os.unlink(temporary)
        except OSError:
            pass


def _login_required(message):
    return LixError("login_required", message, **{"next": "lix login"})


def _time_or_none(value):
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value))


def validated(data):
    """检查一份会话是否完整可用；不完整就抛 ValueError。读取本机文件和导入别处导出的文本时都用它。"""
    try:
        if not isinstance(data, dict) or data.get("version") != SESSION_VERSION or data.get("client_id") != config.CLIENT_ID:
            raise ValueError
        if not isinstance(data["device_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", data["device_id"]):
            raise ValueError
        main = data["main"]
        if (not isinstance(main, dict) or not isinstance(main["access_token"], str) or not main["access_token"]
                or not isinstance(main["refresh_token"], str) or not _time_or_none(main["expires_at"])):
            raise ValueError
        if not isinstance(data["cookies"], list) or not all(isinstance(cookie, dict) for cookie in data["cookies"]):
            raise ValueError
        if not _time_or_none(data["login_at"]) or data["login_at"] is None:
            raise ValueError
        vehicles = data["vehicles"]
        if (not isinstance(vehicles, dict) or not isinstance(vehicles["items"], list)
                or not _time_or_none(vehicles["updated_at"])):
            raise ValueError
        if "revoked" in data and not isinstance(data["revoked"], bool):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("保存的登录无效") from None
    return data


def _claims(token):
    """只解码不验签地读出 JWT 里的声明，用来安排续期。接口是否接受这个令牌由服务端决定。"""
    try:
        encoded = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (IndexError, ValueError, TypeError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


class Account:
    """一次运行里用到的登录会话：主令牌、Cookie、签名身份，以及按受众换到的短期令牌。

    令牌只在内存里用；会话文件在续期成功后更新。这里不登录，登录由 login 模块完成后交给 sign_in。
    """

    def __init__(self, home, transport, *, device_id, identity, clock=time.time, pause=time.sleep):
        self.home, self.transport, self.clock = home, transport, clock
        self.device_id, self.identity = device_id, identity
        self.pause = pause                 # 重发之前的等待；测试里换成只做记录的
        self.retries_left = RETRY_BUDGET
        self.session = None
        self.client = None
        self._tokens = {}

    @classmethod
    def load(cls, home, transport, *, clock=time.time):
        """从本机恢复登录会话。任何一项缺失或不可用都要求重新登录，这一步不联网。"""
        account = cls(home, transport, device_id="", identity=None, clock=clock)
        try:
            saved = validated(home.load_json(SESSION_FILE))
        except ValueError:
            raise _login_required("这台机器上还没有登录。") from None
        try:
            identity = Identity.from_json(home.load_json(IDENTITY_FILE))
        except ValueError:
            raise _login_required("缺少可用的设备签名身份，请重新登录。") from None
        if identity.device_id != saved["device_id"]:
            raise _login_required("保存的登录与这台机器的签名身份对不上，请重新登录。")
        if not identity.valid_at(clock() * 1000):
            raise _login_required("设备签名身份已过期，请重新登录。")
        if saved.get("revoked"):
            raise _login_required("登录已失效，请重新登录。")
        account.device_id, account.identity, account.session = saved["device_id"], identity, saved
        account.client = LoginClient(saved["device_id"], transport, clock=clock)
        try:
            account.client.set_cookies(saved["cookies"])
        except ValueError:
            raise _login_required("保存的登录不完整，请重新登录。") from None
        return account

    def sign_in(self, credentials, cookies):
        """登录成功后保存会话：主令牌、服务端 Cookie。之前保存的车辆缓存一并清掉。"""
        self.session = {
            "version": SESSION_VERSION, "client_id": config.CLIENT_ID, "device_id": self.device_id,
            "main": {"access_token": credentials["access_token"], "refresh_token": credentials.get("refresh_token") or "",
                     "expires_at": credentials.get("expires_at")},
            "cookies": cookies, "login_at": int(self.clock()),
            "vehicles": {"items": [], "updated_at": None},
        }
        self.client = LoginClient(self.device_id, self.transport, clock=self.clock)
        self.client.set_cookies(cookies)
        self._tokens = {}
        self.home.save_json(SESSION_FILE, self.session)

    def sign_out(self):
        self.home.delete(SESSION_FILE)
        self.home.delete(PENDING_FILE)

    # ---- 主令牌 ----

    def access_token(self):
        """主令牌；快到期时用刷新令牌换新，换到后立刻保存。"""
        main = self.session["main"]
        if main["expires_at"] is not None and main["expires_at"] - self.clock() <= RENEW_MARGIN:
            if not main["refresh_token"]:
                raise _login_required("登录已到期，且没有可用的续期凭据。")
            try:
                self._renew()
            except LixError as error:
                if error.status == "login_required":
                    # 服务端明确说这份登录作废了：记下来，之后的命令不再白跑一趟。
                    self._revoke()
                raise
        return self.session["main"]["access_token"]

    def _renew(self):
        main = self.session["main"]
        result = self._auth_request("主授权续期", "/api/token", {
            "client_id": config.CLIENT_ID, "grant_type": "refresh_token", "refresh_token": main["refresh_token"],
        })
        access = result.get("access_token")
        if not isinstance(access, str) or not access:
            raise LixError("upstream", "续期响应缺少有效令牌，自动续期已暂停。")
        refresh = result.get("refresh_token")
        main["access_token"] = access
        # 服务端轮换了刷新令牌就保存新的；没给新的就沿用原来的。
        if isinstance(refresh, str) and refresh:
            main["refresh_token"] = refresh
        main["expires_at"] = login.token_expiry(result, self.clock())
        self._tokens = {}
        self.home.save_json(SESSION_FILE, self.session)

    def _revoke(self):
        self.session["revoked"] = True
        self.home.save_json(SESSION_FILE, self.session)

    # ---- 换票 ----

    def token(self, audience, scope):
        """为某个受众换一个短期令牌。同一受众与范围在进程里复用，到期前不再申请。"""
        cache_key = (audience, scope)
        cached = self._tokens.get(cache_key)
        if cached and (cached[1] is None or cached[1] - self.clock() > TOKEN_MARGIN):
            return cached[0]
        result = self._auth_request("换票", "/api/auth", {
            "prompt": "none", "redirect_uri": config.APP_REDIRECT_URI, "scope": scope, "response_type": "token",
            "device_id": self.device_id, "audience": audience, "client_id": config.APP_CLIENT_ID,
        }, borrowed_client=True, retry=True)
        access = result.get("access_token")
        if not isinstance(access, str) or not access:
            raise LixError("upstream", "授权响应缺少有效令牌，未继续。")
        claims = _claims(access)
        if claims is not None and claims.get("aud") not in (audience, [audience]):
            raise LixError("upstream", "换到的令牌不属于请求的受众，未继续。")
        # 到期时间先看响应里的 expires_in；没有的话，JWT 里的 exp 只用来安排何时再换，不代表验过签。
        expires = login.token_expiry(result, self.clock())
        if expires is None and claims is not None and _time_or_none(claims.get("exp")):
            expires = claims["exp"]
        self._tokens[cache_key] = (access, expires)
        return access

    def _send(self, what, request, stage, **details):
        """发一个只读请求。网络没完成时有限次重发；最终没有完成，就报告是哪一步、为什么，并说明稍后重新运行是安全的。

        request 每次都重新构造请求，所以重发时带着新的时间戳、随机数和签名。
        """
        tries = 0
        while True:
            try:
                return request()
            except http.NetworkError as error:
                if tries >= RETRIES_PER_REQUEST or self.retries_left <= 0:
                    how = ("已自动重试 %d 次，仍未成功" % tries if tries >= RETRIES_PER_REQUEST else
                           "已自动重试 %d 次，这次运行里的重试次数已经用完" % tries if tries else
                           "这次运行里的自动重试次数已经用完，没有再试")
                    raise LixError("upstream", "%s没有完成：%s。%s；稍后重新运行是安全的。" % (
                        what, REASONS.get(error.reason, REASONS["connection"]), how),
                        stage=stage, reason=error.reason, retryable=True, **details) from None
                self.pause(RETRY_DELAYS[tries])
                tries += 1
                self.retries_left -= 1

    def _auth_request(self, step, path, data, *, borrowed_client=False, retry=False):
        """向授权端点发一个请求，并把结果归类。

        换票（retry）不改任何东西，网络没完成时会有限次重发。续期主令牌会改令牌，结果说不清的时候不重发，
        留给下一次运行再用保存的刷新令牌试。限流、被拒绝、要求重新登录，这两种情况都照旧不重发。
        """
        stage = "auth.token" if retry else "auth.renew"

        def send():
            headers = None
            if borrowed_client:
                # 车辆列表、消息等受众的令牌要用主 App 的登录位换，靠保存的 Cookie 证明已登录。
                headers = {"idaas-data": ("model_name=Pixel 6;device_model=;device_id=" + self.device_id
                                          + ";app_version=" + config.APP_VERSION + ";client_id=" + config.APP_CLIENT_ID
                                          + ";sdk_version=" + config.SDK_VERSION
                                          + ";timestamp=" + str(int(self.clock() * 1000)))}
            return self.client.request(path, data=data, headers=headers)

        if retry:
            status, response_headers, body = self._send(step + "请求", send, stage)
        else:
            try:
                status, response_headers, body = send()
            except http.NetworkError as error:
                raise LixError("upstream", "%s请求没有完成：%s。没有自动重发；稍后重新运行是安全的。" % (
                    step, REASONS.get(error.reason, REASONS["connection"])),
                    stage=stage, reason=error.reason, retryable=True) from None
        try:
            payload = json.loads(body)
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        result = {**payload, **login.redirect_parameters(response_headers, payload)}
        if status == 429:
            wait = login.retry_after(response_headers, self.clock())
            raise LixError("rate_limited", "授权请求被限流，请按服务端给的等待时间再试。" if wait is not None
                           else "授权请求被限流，且服务端没有给出等待时间；已停止。", retry_after=wait, stage=stage)
        if any(result.get(key) for key in ("require", "requires")):
            raise _login_required("官方要求额外验证，需要重新登录。")
        if result.get("error") in ("invalid_grant", "login_required", "invalid_token") or status == 401:
            raise _login_required("官方授权已失效，需要重新登录。")
        if status >= 500:
            raise LixError("upstream", step + "结果未知，未自动重发。", stage=stage)
        if not 200 <= status < 400 or result.get("error"):
            raise LixError("upstream", step + "被拒绝，未自动重复申请。", stage=stage)
        return result

    # ---- 读接口 ----

    def get(self, path, query, audience, scope, *, session_header=False, stage="read", subject="接口", page=None):
        """带签名读一个业务接口，返回解析后的 JSON 对象。

        出错时用 stage（给程序看的标识）、subject 和 page（给人看的：哪一步、第几页，页号从 1 数）说明是哪一次读取出了问题。
        """
        token = self.token(audience, scope)
        main_token = self.access_token() if session_header else None
        url = config.API_ORIGIN + path + ("?" + urllib.parse.urlencode(query) if query else "")
        details = {"page": page} if page is not None else {}

        def send():
            now = self.clock()
            # 随机数用带连字符的 UUID，与联网实测过的请求一致。
            headers = self.identity.headers("GET", b"", timestamp_ms=int(now * 1000), nonce=str(uuid.uuid4()))
            headers["Authorization"] = "Bearer " + token
            if main_token is not None:
                headers["X-CHJ-Token"] = main_token
            return self.transport("GET", url, headers, b"")

        def refuse(status, message, **extra):
            raise LixError(status, message, stage=stage, **details, **extra)

        status, response_headers, raw = self._send(subject, send, stage, **details)
        if status == 429:
            wait = login.retry_after(response_headers, self.clock())
            refuse("rate_limited", "读取请求被限流，请按服务端给的等待时间再试。" if wait is not None
                   else "读取请求被限流，且服务端没有给出等待时间；已停止。", retry_after=wait)
        if status in (401, 403):
            self._tokens.pop((audience, scope), None)
            refuse("upstream", "服务端拒绝了这次读取（HTTP %d）。刚换到的令牌被拒，多半是登录已失效；反复出现时请重新登录。" % status,
                   http_status=status)
        if status != 200:
            refuse("upstream", "读取失败：服务端返回 HTTP %d；未自动重试。" % status, http_status=status)
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            refuse("upstream", "接口返回的内容无法识别；未自动重试。")
        code = data.get("code")
        number = code if isinstance(code, int) and not isinstance(code, bool) else None
        if data.get("success") is False or code not in (None, 0, "0", "success") or data.get("errors"):
            refuse("upstream", "接口报告这次读取没有成功。" if number is None
                   else "接口返回了业务码 %d，这次读取没有成功。" % number, code=number)
        return data

    # ---- 车辆缓存 ----

    def remember_vehicles(self, items):
        self.session["vehicles"] = {"items": items, "updated_at": int(self.clock())}
        self.home.save_json(SESSION_FILE, self.session)


def logout(home):
    home.delete(SESSION_FILE)
    home.delete(PENDING_FILE)


def summary(account, now):
    """一份登录的概况：到期时间与剩余天数。status 命令和登录成功时共用。"""
    expires = account.session["main"]["expires_at"]
    if expires is None:
        return {"expires_at": None, "days_left": None}
    moment = datetime.fromtimestamp(expires, config.TZ).strftime("%Y-%m-%d %H:%M")
    return {"expires_at": moment, "days_left": max(0, int((expires - now) // 86400))}
