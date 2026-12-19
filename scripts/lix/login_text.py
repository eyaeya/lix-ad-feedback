"""对话式登录：拿不出浏览器时的备选。AI 助手在对话里替用户传话——先申请短信，再把用户收到的验证码交上来。

人机验证只能由人在浏览器里完成，所以官方一旦要求人机验证就停在这里，请 AI 助手换一条路：
让用户在自己的电脑上运行 lix login，登录成功后在页面上点“复制”，把那段文本交给这里运行 lix import。

两次命令之间的进度保存在数据目录的 pending-login.json 里，十分钟内有效；登录完成、失败或过期时删除。
"""

import math
import re
import time

from . import config, identity, session
from .errors import EXIT_CAPTCHA_REQUIRED, EXIT_OK, LixError
from .identity import Identity
from .login import LoginClient, SmsLogin
from .login_page import already_logged_in
from .session import IDENTITY_FILE, PENDING_FILE

PENDING_LIFETIME = 600            # 秒。短信验证码本身也只有效几分钟
PENDING_VERSION = 1
PHONE = re.compile(r"(?:\+86)?1\d{10}")
CAPTCHA_MESSAGE = ("官方要求先完成人机验证（滑块或点选），这一步只能由人在浏览器里完成，对话里做不了。"
                   "请在你自己的电脑上运行 lix login，登录成功后在页面上点“复制”，"
                   "把复制到的文本交给这里的 AI 助手，让它运行 lix import。")
RESTART_MESSAGE = "没有进行中的登录，或者它已经超过十分钟。请重新运行 lix login --phone <手机号> 重新申请短信。"


def request_sms(home, transport, phone, *, clock=time.time):
    """第一步：替用户申请短信。返回 (给标准输出的 JSON, 退出码)。"""
    existing = already_logged_in(home, transport, clock=clock)
    if existing is not None:
        return existing, EXIT_OK
    _discard(home)
    if not isinstance(phone, str) or not PHONE.fullmatch(phone):
        raise LixError("usage", "请输入有效的中国大陆手机号。")
    try:
        signing = identity.ensure_identity(home, transport, clock=clock)
        flow = SmsLogin(LoginClient(signing.device_id, transport, clock=clock), clock=clock)
        result = flow.start(phone)
    except LixError:
        _discard(home)
        raise
    if result["status"] == "captcha_required":
        return _captcha_stopped(home)
    home.save_json(PENDING_FILE, {
        "version": PENDING_VERSION, "created_at": int(clock()), "device_id": signing.device_id, **flow.snapshot(),
    })
    payload = {"ok": True, "status": "sms_sent", "expires_in": PENDING_LIFETIME, "next": "lix login --code <六位验证码>"}
    if result.get("retry_after") is not None:
        payload["retry_after"] = result["retry_after"]
    return payload, EXIT_OK


def submit_code(home, transport, code, *, clock=time.time):
    """第二步：提交用户收到的验证码。返回 (给标准输出的 JSON, 退出码)。"""
    existing = already_logged_in(home, transport, clock=clock)
    if existing is not None:
        return existing, EXIT_OK
    pending = _pending(home, clock)
    try:
        signing = Identity.from_json(home.load_json(IDENTITY_FILE))
        if not signing.valid_at(clock() * 1000) or pending.get("device_id") != signing.device_id:
            raise ValueError
        client = LoginClient(signing.device_id, transport, clock=clock)
        flow = SmsLogin.resume(client, pending, clock=clock)
    except ValueError:
        # 进度和这台机器的签名身份对不上：从头再来，不在这里另申请身份。
        _discard(home)
        raise LixError("usage", RESTART_MESSAGE, **{"next": "lix login --phone <手机号>"}) from None
    try:
        result = flow.submit_code(code)
    except LixError as error:
        if error.status not in ("code_rejected", "usage") and not (error.status == "upstream" and flow.stage == "sms_sent"):
            _discard(home)
            raise
        # 验证码不对，或者官方这一次没有说清楚：进度留着，用户可以手动再试一次。不自动重发短信、不自动重试。
        error.payload["next"] = "lix login --code <六位验证码>"
        return error.to_dict(), error.exit_code
    if result["status"] == "captcha_required":
        return _captcha_stopped(home)
    if result["status"] == "sms_sent":
        error = LixError("code_rejected", "验证码验证未通过，请核对后手动提交。", **{"next": "lix login --code <六位验证码>"})
        return error.to_dict(), error.exit_code
    if result["status"] != "complete" or not flow.credentials:
        _discard(home)
        raise LixError("upstream", "理想账号接口返回了未预期的登录状态，未自动重试。")
    account = session.Account(home, transport, device_id=signing.device_id, identity=signing, clock=clock)
    account.sign_in(flow.credentials, client.cookies())
    _discard(home)
    return {"ok": True, "logged_in": True, **session.summary(account, clock()), "next": "lix feedback"}, EXIT_OK


def pending_status(home, *, clock=time.time):
    """进行中的对话式登录还剩多少秒；没有就返回 None。过期的进度顺手删掉。"""
    stored = home.load_json(PENDING_FILE)
    left = _seconds_left(stored, clock()) if stored is not None else None
    if left is None or not 0 <= left <= PENDING_LIFETIME:
        if stored is not None:
            home.delete(PENDING_FILE)
        return None
    return {"status": "sms_sent", "expires_in": int(left)}


def _seconds_left(stored, now):
    if not isinstance(stored, dict):
        return None
    created = stored.get("created_at")
    if stored.get("version") != PENDING_VERSION or type(created) not in (int, float) or not math.isfinite(created):
        return None
    return PENDING_LIFETIME - (now - created)


def _pending(home, clock):
    stored = home.load_json(PENDING_FILE)
    left = _seconds_left(stored, clock()) if stored is not None else None
    if left is not None and 0 <= left <= PENDING_LIFETIME:
        return stored
    _discard(home)                  # 过期的、坏的进度都不留着
    raise LixError("usage", RESTART_MESSAGE, **{"next": "lix login --phone <手机号>"})


def _captcha_stopped(home):
    _discard(home)
    return {"ok": False, "status": "captcha_required", "message": CAPTCHA_MESSAGE, "next": "lix import"}, EXIT_CAPTCHA_REQUIRED


def _discard(home):
    home.delete(PENDING_FILE)
