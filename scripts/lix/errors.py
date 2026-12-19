"""错误：每个错误带一个类别名和对应的退出码。

说明文字面向用户，只写工具自己定义的内容，不拼接上游响应原文，也不含任何凭据。
"""

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_LOGIN_REQUIRED = 3
EXIT_VEHICLE_REQUIRED = 4
EXIT_RATE_LIMITED = 5
EXIT_UPSTREAM = 6
EXIT_CAPTCHA_REQUIRED = 7
EXIT_CANCELLED = 130          # 用户按了 Ctrl+C。只有 login 会等用户，所以只有它可能被取消

# 只出现在输出里、不由 LixError 抛出的两个类别，退出码同“上游或环境问题”：browser_unavailable（这台机器打不开浏览器）、
# timeout（登录页等了十分钟没有人完成）。见 login_page.py。

EXIT_BY_STATUS = {
    "usage": EXIT_USAGE,
    "code_rejected": EXIT_USAGE,
    "login_required": EXIT_LOGIN_REQUIRED,
    "vehicle_required": EXIT_VEHICLE_REQUIRED,
    "rate_limited": EXIT_RATE_LIMITED,
    "upstream": EXIT_UPSTREAM,
    "captcha_required": EXIT_CAPTCHA_REQUIRED,
    "cancelled": EXIT_CANCELLED,
}


class LixError(Exception):
    """status 是类别名，exit_code 是对应的退出码；payload 是给 Agent 的附加信息。"""

    def __init__(self, status, message, *, retry_after=None, **payload):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.payload = payload

    @property
    def exit_code(self):
        return EXIT_BY_STATUS[self.status]

    def to_dict(self):
        result = {"ok": False, "status": self.status, "message": self.message}
        if self.retry_after is not None:
            result["retry_after"] = self.retry_after
        result.update(self.payload)
        return result
