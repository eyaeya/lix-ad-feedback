"""常量：登录位、受众、接口路径、时区。

取值来自对理想 App 登录与读取流程的实测。设备签名身份（key-suite）的引导协议与 App 通用材料来自
C3H3-AI/ha-lixiang（MIT），许可见 THIRD_PARTY_NOTICES.md。
"""

from datetime import timedelta, timezone

VERSION = "0.2.1"

# 理想的接口都在国内，时间一律按北京时间算，不看运行机器的时区。
TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

ID_ORIGIN = "https://id.lixiang.com"
ACCOUNT_ORIGIN = "https://account.lixiang.com"
API_ORIGIN = "https://api-app.lixiang.com"

# 登录位是“理想同学”。它与手机 App 的主登录位互为独立，实测互不挤占。
CLIENT_ID = "40amUDKOdqQTaGDONZC1oY"
LOGIN_SCOPE = "iam:client:type:lisa"
REDIRECT_URI = ACCOUNT_ORIGIN + "/app-auth/livis"
LOGIN_AUDIENCE = "5iIapSfVJlln0vU0OzUCH9"
SMS_AUDIENCE = "1GDY9heeywMdHEEwDneHfx"
SMS_TYPE = "li_user:livis:mfa_verify"
APP_VERSION = "9.0.0.1"
SDK_VERSION = "0.0.0-snapshot-20240614055722"
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 6) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Version/4.0 Chrome/132.0.0.0 Mobile Safari/537.36 m01/" + APP_VERSION
)
DEVICE_PROFILE = {
    "model": "Pixel 6", "manufacturer": "Google", "os": "Android", "os_version": "13",
    "screen_height": 2400, "screen_width": 1080,
}

# 换票时借用的主 App 登录位。用理想同学的登录会话为主 App 的受众换短期令牌。
APP_CLIENT_ID = "2AQClOaegaA7XecMSFx1p"
APP_REDIRECT_URI = ACCOUNT_ORIGIN + "/app-auth"

MESSAGE_AUDIENCE = "5a1X5rZcWZNeEOYlyRigUs"
MESSAGE_SCOPE = "ALL"
CHARGE_AUDIENCE = "3N1l45XSeMOaid2RgDLiLA"
VEHICLE_LIST_AUDIENCE = "7gbeHMwBPMZA5SU1b2awIo"
SCOPE_LOGIN = "login"

MESSAGE_PAGE_SIZE = 50
MAX_PAGES = 40

# 设备签名身份（key-suite 引导）。
KEY_SUITE_PATH = "/ddes/v1-1/app/key-suite"
KEY_SUITE_VERSION = "8.25.4-10463"

DEFAULT_HOME_NAME = ".lix"

# 数据目录里的三个文件：登录会话、设备签名身份、进行中的对话式登录。
SESSION_FILE = "session.json"
IDENTITY_FILE = "identity.json"
PENDING_FILE = "pending-login.json"
PAGE_PORT = 8767
