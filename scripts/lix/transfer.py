"""把一份登录从一台机器搬到另一台：在这里导出成一段文本，在另一处导入。两步都不联网。

用途：工具可能跑在拿不出浏览器的云端 Agent 里，人机验证做不了。那就让用户在自己的电脑上登录一次，
把这段文本交给另一处的 Agent 导入。

导出的文本就是这份登录的凭据本身（有效期内谁拿到都能用），所以只带必须的东西：登录位、设备标识、
主令牌、服务端下发的 Cookie、设备签名身份。车辆缓存不带：里面是车牌和车架号，另一处用到时再取。
"""

import base64
import binascii
import json
import re
import zlib

from . import config, login, session
from .errors import LixError
from .identity import Identity

FORMAT = 1
PREFIX = "LIX1"
LINE_WIDTH = 76                  # 每行的列数：对话窗口和终端都不会自动折行弄坏它
MAX_TEXT = 16 * 1024             # 导入文本的长度上限
MAX_PLAIN = 32 * 1024            # 解压之后的上限，免得一小段文本解压出一大堆东西
SESSION_FIELDS = ("version", "client_id", "device_id", "main", "cookies", "login_at")
DAMAGED_MESSAGE = ("这段登录文本不完整或被改动（校验和对不上），没有导入任何东西。"
                   "请回到登录成功的页面重新点“复制”，再整段粘贴；不要手工转述，也不要只粘贴一部分。")
NOT_EXPORT_MESSAGE = "这不是 lix 导出的登录文本。它以 LIX1. 开头，在登录成功的页面上可以复制。"
VERSION_MESSAGE = "这段登录文本来自另一个版本的 lix，格式对不上。请把两边的 lix 更新到同一版本后再导出一次。"
UNUSABLE_MESSAGE = "这段登录文本里的内容不完整，或者已经不能用了；没有写入任何东西。请在本机重新登录后再导出。"
OCCUPIED_MESSAGE = "这里已经保存着一份登录。要换成导入的这份，请加 --replace。"


class _Offline:
    """导入和导出都不联网：谁想发请求，在这里直接判失败。"""

    def __call__(self, *args, **kwargs):
        raise AssertionError("导入和导出不联网")


OFFLINE = _Offline()


def encode(session_data, identity_data):
    """把一份登录（会话与签名身份）编成一段可以复制的文本。"""
    return _pack({"format": FORMAT, "session": session_data, "identity": identity_data})


def _pack(data):
    compact = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    packed = zlib.compress(compact, 9)
    body = base64.urlsafe_b64encode(packed).rstrip(b"=").decode()
    text = "%s.%08x.%s" % (PREFIX, zlib.crc32(packed) & 0xFFFFFFFF, body)
    return "\n".join(text[index:index + LINE_WIDTH] for index in range(0, len(text), LINE_WIDTH))


def decode(text):
    """把导出的文本还原成 (会话, 签名身份)。空白无所谓；其余任何一点不同都拒绝，并说明是哪一类问题。"""
    compact = re.sub(r"\s+", "", text) if isinstance(text, str) else ""
    if len(compact) > MAX_TEXT:
        raise LixError("usage", DAMAGED_MESSAGE)
    parts = compact.split(".", 2)
    if len(parts) != 3 or parts[0] != PREFIX:
        raise LixError("usage", NOT_EXPORT_MESSAGE)
    checksum, body = parts[1], parts[2]
    if not re.fullmatch(r"[0-9a-f]{8}", checksum) or not re.fullmatch(r"[A-Za-z0-9_-]+", body):
        raise LixError("usage", DAMAGED_MESSAGE)
    try:
        packed = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (ValueError, binascii.Error):
        raise LixError("usage", DAMAGED_MESSAGE) from None
    # 校验和之外还要求写法唯一：末尾一个字符里用不到的低位若被改动，解出来的字节不变，光看校验和发现不了。
    if zlib.crc32(packed) & 0xFFFFFFFF != int(checksum, 16) or \
            base64.urlsafe_b64encode(packed).rstrip(b"=").decode() != body:
        raise LixError("usage", DAMAGED_MESSAGE)
    try:
        engine = zlib.decompressobj()
        plain = engine.decompress(packed, MAX_PLAIN + 1)
        if len(plain) > MAX_PLAIN or not engine.eof or engine.unused_data:
            raise ValueError
        data = json.loads(plain)
    except (ValueError, TypeError, zlib.error):
        raise LixError("usage", DAMAGED_MESSAGE) from None
    if not isinstance(data, dict) or type(data.get("format")) is not int or data["format"] != FORMAT:
        raise LixError("usage", VERSION_MESSAGE)
    return data.get("session"), data.get("identity")


def extract(home, transport, *, clock):
    """读出本机这份登录，得到可以导出的 (会话, 签名身份)。没有可用的登录就要求先登录。这一步不联网。"""
    account = session.Account.load(home, transport, clock=clock)
    if account.session.get("revoked"):
        raise LixError("login_required", "这份登录已经失效，请重新登录后再导出。", **{"next": "lix login"})
    stored = {name: account.session[name] for name in SESSION_FIELDS}
    stored["vehicles"] = {"items": [], "updated_at": None}
    return stored, account.identity.to_json()


def install(home, session_data, identity_data, *, clock, replace=False):
    """把别处导出的登录写进这台机器的数据目录。内容有任何一项不可用，就在写入之前拒绝；不联网。"""
    if not replace:
        try:
            session.Account.load(home, OFFLINE, clock=clock)
        except LixError:
            pass                        # 这里没有能用的登录，可以放进来
        else:
            raise LixError("usage", OCCUPIED_MESSAGE, **{"next": "lix import --replace"})
    try:
        stored = session.validated(session_data)
        if stored.get("revoked"):
            raise ValueError
        identity = Identity.from_json(identity_data)
        if identity.device_id != stored["device_id"] or not identity.valid_at(clock() * 1000):
            raise ValueError
        login.LoginClient(stored["device_id"], OFFLINE).set_cookies(stored["cookies"])
    except ValueError:
        raise LixError("usage", UNUSABLE_MESSAGE) from None
    stored = {name: stored[name] for name in SESSION_FIELDS}
    stored["vehicles"] = {"items": [], "updated_at": None}
    # 先写身份、后写会话：会话文件是“这份登录生效”的标志。中间断电只会留下一份对不上的组合，读取时会被判为没有登录。
    home.save_json(config.IDENTITY_FILE, identity.to_json())
    home.save_json(config.SESSION_FILE, stored)
    home.delete(config.PENDING_FILE)         # 之前对话式登录做到一半的进度随之作废
    return stored
