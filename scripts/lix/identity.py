"""设备签名身份：向理想申请一组设备密钥，并给业务接口的请求签名。

调用理想的业务接口时，网关校验每个请求的签名。签名用一组“设备签名身份”：设备标识、密钥编号、
HMAC 密钥。身份要向理想申请（key-suite 引导），有效期约 120 天，和登录会话共用同一个设备标识。

引导协议与 App 通用材料来自 C3H3-AI/ha-lixiang（MIT），见 THIRD_PARTY_NOTICES.md。
下面的两段常量是 App 通用的配套材料，不是任何用户的设备密钥。
"""

import base64
import binascii
import hashlib
import hmac
import json
import math
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from . import config, purecrypto
from .config import IDENTITY_FILE
from .errors import LixError
from .http import NetworkError

MAIN_DEVICE_KEY_ID = '020026d02bf87a0a153144000075c05e'
MAIN_RSA_PRIVATE_DER_B64 = (
    'MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQCMRBXH3xiTKCLvjxvSgnaGdDWN1QgS/OR6C4sl'
    'AuYfVUuvEyUZUnQS7PPRr5K8/Vs8DFvMrL13huAAFrlioDeB9j7PMLUwtw5LZxx4FUBiTYMQgUWrxB19kdd1MbgJ'
    'vACymTBuumFjBHiOHCRofDZ//VNrrSWezoqnWHNW4SINvbT2bO1qeXHp+UasgaKL6uRL/aufb4wsSiZiE7sRwQWl'
    'PWAMGncTPMjeiriNvfYRNbXhvE+qghucPmuSlg04cB7ZX7kSbwj32C9tllCEILAKK0RT3QKB+C86o4xYbU6dU098'
    '+fi04t9Tg6SIkuOwDOhHXhZKlFZNtI2SZqMbTIJJAgMBAAECggEAGMwIlbcpHwrfcj54irSpw4dT2Gkq7kBrG/Bi'
    'fv6ONEfeA2t9CYb8IkRlrlI9vM+Fi44bxIldTX44p4tc5sSwS3d/Dx3rSltyWX43GDuZkEdnvkk8Set30zUvQ/aw'
    'NHhaHzjZyRmGEf0+WtE61oXvFJ1yW/zWQ8b72C3Y5ikS3h7Cgp1y0XJE1GRgTWvguFftz/QVwDpJR6CwOXDoJNoB'
    '7tyJH9DwIF4Ta00VzB21DTd0n1Gc1sfz8iG5GC8amWfNsql1Q/wOr+o5sBnVrErj6otnHEiUGJEcYXV7icztTGK5'
    '2U3t0lzd4ALM/9sz9XsiEt6UgKIL4pW3xAN4NRoaCQKBgQDHbhORlFzsGCgALSGNWsCptDCHqim8g8PEGAMprCyJ'
    'WH5B5xBWMoZslPbPIlx0MsnbS9C6wD/7bFqV2jhUUbHrHHEcQl/Mrzvppa15AReoEKOXfThg5pjGgG7lM4MH+snP'
    'LpI7qowPAN03aIFYInVGJ1vohKJCB//je1LADY7+0wKBgQC0DbgeCYap/2Vu7+HekRcAkot6kOncKpSd5oVf6G1Q'
    'k09FHRVxUjw4dknHXZqqPT6bBX98g0ZwvvHFrkk+kZPXrWU5N8qXc2lffjWEyHKC1sQ5jOUNwwef0j+tvpoiA/py'
    '6mfB+72kPqkk0FfQNhHJrRjGQB9R0Rf/pn7H3Qjg8wKBgQCh6/sReW+U9ewMcJhMaAIEB9xbWkr219ksLv7qZ/Pl'
    'NCeXJJ+8DNvd73kRJuoAIniIiF8aMhwA7LID96FCvO4DYh1of2+/BgxUIYPeuodVmuToi/AppTEoAoGHsTJTWUlf'
    '4YUz0r5TNDVo1n4mbBvh8PULrhz8Ffiq36eJbbjLpwKBgF2yJfW7j1A3j1lDi45+gjHSELMfZhMkNWJV62IVWY1s'
    'mvukPtxRpvTa2Vnd4/ZjGIkjO0xYI/fX5YixQXxF1WGO4fX8inh1nogK7V7D0JM1n7czEp8utnD8wBZx8VNyLopO'
    'YOAZWH53/R0jLg8zk94XLaU9CQ9Sd+KZibAH3e7xAoGBAJ5EPf87Vbs5gC8DpVo0dOn1obATw1vEJ9Lii3uAn1gJ'
    'GWpyhk4zX154GLTYvI/md8z8Cos2UlMtUjzBqWroQ3VPcCufCmA2/5zj3Of0vgy418F3nLbsG+0kOvZeWbV2g/zu'
    'ofVHD1Yt/Bp1Kwxd2yBR7sljRuhZlV1CrwwG6CFb'
)

KEY_SUITE_URL = config.API_ORIGIN + config.KEY_SUITE_PATH
# 一份新登录能用 90 天。已有的签名身份如果撑不了这么久，登录时就换一份新的。
LOGIN_LIFETIME_MS = 90 * 86400 * 1000
RENEW_MARGIN_MS = 86400 * 1000


@dataclass(frozen=True)
class Identity:
    device_id: str = field(repr=False)
    key_id: str = field(repr=False)
    hmac_key: bytes = field(repr=False)
    api_version: str = config.KEY_SUITE_VERSION
    valid_from: Optional[int] = None   # 毫秒时间戳；服务端没给就是 None，不编造
    valid_to: Optional[int] = None

    def headers(self, method, body, *, timestamp_ms, nonce):
        """业务接口的签名请求头。令牌由调用方按接口另外加，这里只管签名。"""
        digest = base64.b64encode(hashlib.md5(body).digest()).decode()
        canonical = ("\n".join((
            "prod", self.api_version, self.key_id, self.device_id, method.upper(), "*/*", "zh-Hans-CN",
            digest, "application/json", str(timestamp_ms), nonce,
        )) + "\n").encode()
        signature = base64.b64encode(hmac.new(self.hmac_key, canonical, hashlib.sha256).digest()).decode()
        return {
            "Accept": "*/*", "Content-Type": "application/json",
            "Content-Language": "zh-Hans-CN", "Content-MD5": digest,
            "X-CHJ-Env": "prod", "X-CHJ-Version": self.api_version,
            "X-CHJ-APP-Version": self.api_version, "X-CHJ-Key": self.key_id,
            "X-CHJ-Deviceid": self.device_id, "X-CHJ-DeviceType": "2",
            "X-CHJ-ModelName": "ANDROID", "X-CHJ-DeviceModel": "Pixel 6",
            "X-CHJ-Tag": "1", "X-CHJ-Timestamp": str(timestamp_ms),
            "X-CHJ-Nonce": nonce, "X-CHJ-Sign": signature,
            "User-Agent": "LIOS/" + self.api_version + " (Android 13; Pixel 6)",
        }

    def valid_at(self, now_ms):
        if self.valid_from is not None and now_ms < self.valid_from:
            return False
        return self.valid_to is None or now_ms < self.valid_to

    def to_json(self):
        return {"version": 1, "device_id": self.device_id, "key_id": self.key_id,
                "hmac_key": base64.b64encode(self.hmac_key).decode(), "api_version": self.api_version,
                "valid_from": self.valid_from, "valid_to": self.valid_to}

    @classmethod
    def from_json(cls, data):
        """严格检查保存下来的身份；任何一项不对都抛 ValueError，由调用方当作没有身份处理。"""
        try:
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError
            device_id, key_id, version = data["device_id"], data["key_id"], data["api_version"]
            if not isinstance(device_id, str) or not re.fullmatch(r"[0-9a-f]{32}", device_id):
                raise ValueError
            if not isinstance(key_id, str) or not 0 < len(key_id) <= 64:
                raise ValueError
            if not isinstance(version, str) or not version:
                raise ValueError
            key = base64.b64decode(data["hmac_key"], validate=True)
            if len(key) != 32:
                raise ValueError
            valid_from, valid_to = data.get("valid_from"), data.get("valid_to")
            for value in (valid_from, valid_to):
                if value is not None and _number(value) is None:
                    raise ValueError
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise ValueError("保存的签名身份无效") from None
        return cls(device_id=device_id, key_id=key_id, hmac_key=key, api_version=version,
                   valid_from=valid_from, valid_to=valid_to)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def build_key_suite_request(modulus, private, device_id, now_ms):
    """key-suite 引导请求：请求体与签名请求头。引导请求用一次性随机密钥签名，与业务接口的签名不同。"""
    request_id, nonce = uuid.uuid4().hex, uuid.uuid4().hex
    timestamp = str(now_ms)
    signed = ":".join((request_id, device_id, MAIN_DEVICE_KEY_ID, nonce, timestamp))
    signature = purecrypto.rsa_sign_pkcs1_sha256(modulus, private, signed.encode())
    body = json.dumps({
        "deviceId": device_id, "deviceKeyId": MAIN_DEVICE_KEY_ID, "nonce": nonce,
        "requestId": request_id, "sign": base64.b64encode(signature).decode(), "timestamp": timestamp,
    }, separators=(",", ":")).encode()
    content_md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
    bootstrap_key = secrets.token_hex(32)
    canonical = "\n".join((
        "prod", config.KEY_SUITE_VERSION, bootstrap_key[:32], device_id, "POST", "*/*", "zh-Hans-CN",
        content_md5, "application/json", timestamp, nonce.upper() + timestamp,
    )) + "\n"
    return body, {
        "Content-Type": "application/json", "Accept": "*/*", "Content-MD5": content_md5,
        "Content-Language": "zh-Hans-CN", "X-CHJ-Env": "prod",
        "X-CHJ-Version": config.KEY_SUITE_VERSION, "X-CHJ-APP-Version": config.KEY_SUITE_VERSION,
        "X-CHJ-Key": bootstrap_key[:32], "X-CHJ-Deviceid": device_id,
        "X-CHJ-Timestamp": timestamp, "X-CHJ-Nonce": nonce.upper(),
        # 引导请求的签名用十六进制，规范串里的随机数是大写的，与业务接口不同。
        "X-CHJ-Sign": hmac.new(bytes.fromhex(bootstrap_key), canonical.encode(), hashlib.sha256).hexdigest(),
        "User-Agent": "LIOS/" + config.APP_VERSION + " (Android 13; Pixel 6)",
    }


def decode_key_suite(payload, modulus, private, device_id, now_ms):
    """校验 key-suite 响应并解出 HMAC 密钥。任何一项不对都抛错，不透露响应内容。"""
    failed = LixError("upstream", "申请设备签名身份失败：服务端的响应不完整或无效；未自动重试。")
    try:
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise ValueError
        data = payload["data"]
        suite = data["keySuite"]
        key_id = suite["keyId"]
        if not isinstance(key_id, str) or not key_id.strip() or key_id == MAIN_DEVICE_KEY_ID:
            raise ValueError
        valid_from, valid_to = suite.get("validFrom"), suite.get("validTo")
        for value in (valid_from, valid_to):
            if value is not None and _number(value) is None:
                raise ValueError
        if valid_from is not None and valid_from > now_ms:
            raise ValueError
        if valid_to is not None and valid_to <= now_ms:
            raise ValueError
        encrypted_key, iv, encrypted_hmac = (
            base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
            for value in (data["tempAesKey"], data["tempIv"], suite["keySecret"]["hmacKey"]))
        if len(iv) != 16:
            raise ValueError
        aes_key = purecrypto.rsa_decrypt_pkcs1(modulus, private, encrypted_key)
        if len(aes_key) != 32:
            raise ValueError
        hmac_key = purecrypto.aes_ctr(aes_key, iv, encrypted_hmac)
        if len(hmac_key) != 32:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, binascii.Error):
        raise failed from None
    return {"key_id": key_id, "hmac_key": hmac_key, "valid_from": valid_from, "valid_to": valid_to}


def bootstrap(device_id, transport, *, clock=time.time):
    """为一台新设备申请签名身份。只发一个请求，失败不重试。"""
    modulus, _, private = purecrypto.rsa_private_key(base64.b64decode(MAIN_RSA_PRIVATE_DER_B64))
    now_ms = int(clock() * 1000)       # 请求里的时间戳：发请求这一刻
    body, headers = build_key_suite_request(modulus, private, device_id, now_ms)
    try:
        status, _, raw = transport("POST", KEY_SUITE_URL, headers, body)
    except NetworkError:
        raise LixError("upstream", "申请设备签名身份时网络请求未完成；未自动重试。") from None
    if status != 200:
        raise LixError("upstream", "申请设备签名身份失败：服务端返回 HTTP " + str(status) + "；未自动重试。")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise LixError("upstream", "申请设备签名身份失败：响应无法识别；未自动重试。") from None
    # 身份是服务器收到请求时签发的，validFrom 比发请求的时刻晚一个往返。
    # 所以按收到响应之后的时间判断它是否已经生效，不能用上面那个时间戳。
    issued = decode_key_suite(payload, modulus, private, device_id, int(clock() * 1000))
    return Identity(device_id=device_id, **issued)


def ensure_identity(home, transport, *, clock=time.time):
    """取这台机器的签名身份；没有、已过期，或撑不过一份新登录（90 天）时重新申请。"""
    now_ms = int(clock() * 1000)
    saved = home.load_json(config.IDENTITY_FILE)
    if saved is not None:
        try:
            current = Identity.from_json(saved)
        except ValueError:
            current = None
        if current is not None and current.valid_at(now_ms) and current.valid_at(now_ms + LOGIN_LIFETIME_MS + RENEW_MARGIN_MS):
            return current
    created = bootstrap(secrets.token_hex(16), transport, clock=clock)
    home.save_json(IDENTITY_FILE, created.to_json())
    return created
