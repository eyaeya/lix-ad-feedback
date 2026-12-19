"""设备签名身份：key-suite 引导的请求与响应校验、签名请求头、按机器保存与复用。

服务端下发的内容在测试里手算：RSA 部分用测试密钥做公钥运算，AES-CTR 部分用 purecrypto 生成密文
（它的正确性由 test_lix_purecrypto 的已知向量单独保证）。
"""

import base64
import hashlib
import hmac
import json
import os
import stat
import tempfile
import unittest
from unittest import mock

import lix_test_support
from lix_test_support import FAKE_DEVICE_ID, Replies, TEST_KEY_DER, public_operation, reply, rsa_encrypt_fake
from lix import http, identity, purecrypto
from lix.errors import LixError
from lix.session import IDENTITY_FILE, Home

NOW = 1_800_000_000            # 秒
NOW_MS = NOW * 1000
DAY_MS = 86400 * 1000
FAKE_AES_KEY = b"\xaa" * 32
FAKE_HMAC_KEY = b"\x11" * 32
FAKE_IV = b"\x03" * 16
FAKE_KEY_ID = "fake-device-key-id-000001"
BOOTSTRAP_KEY = "ab" * 32
NONCE = "cd" * 16
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
KEY_SIZE = (lix_test_support.TEST_KEY_N.bit_length() + 7) // 8


def encode(value):
    return base64.b64encode(value).decode().rstrip("=")


def key_suite_payload(*, aes_key=FAKE_AES_KEY, hmac_key=FAKE_HMAC_KEY, key_id=FAKE_KEY_ID,
                      valid_from=NOW_MS - 10_000, valid_to=NOW_MS + 3_600_000):
    return {"code": 0, "data": {
        "tempAesKey": encode(rsa_encrypt_fake(aes_key)),
        "tempIv": encode(FAKE_IV),
        "keySuite": {"keyId": key_id, "keySecret": {"hmacKey": encode(purecrypto.aes_ctr(aes_key, FAKE_IV, hmac_key))},
                     "validFrom": valid_from, "validTo": valid_to}}}


def make_identity(**changes):
    fields = dict(device_id=FAKE_DEVICE_ID, key_id=FAKE_KEY_ID, hmac_key=FAKE_HMAC_KEY,
                  api_version="8.25.4-10463", valid_from=NOW_MS - 10_000, valid_to=NOW_MS + 120 * DAY_MS)
    fields.update(changes)
    return identity.Identity(**fields)


class BootstrapCase(unittest.TestCase):
    """把内嵌的引导密钥换成测试密钥。"""

    def setUp(self):
        patcher = mock.patch.object(identity, "MAIN_RSA_PRIVATE_DER_B64", base64.b64encode(TEST_KEY_DER).decode())
        patcher.start()
        self.addCleanup(patcher.stop)


class BootstrapTest(BootstrapCase):
    def bootstrap(self, transport):
        return identity.bootstrap(FAKE_DEVICE_ID, transport, clock=lambda: NOW)

    def test_request_is_signed_with_pkcs1_sha256_and_a_fresh_bootstrap_key(self):
        transport = Replies([reply(key_suite_payload())])
        fixed_uuid = lambda: type("Fixed", (), {"hex": NONCE})()
        with mock.patch.object(identity.secrets, "token_hex", lambda size: "ab" * size), \
                mock.patch.object(identity.uuid, "uuid4", fixed_uuid):
            self.bootstrap(transport)
        method, url, headers, body = transport.calls[0]
        self.assertEqual((method, url), ("POST", "https://api-app.lixiang.com/ddes/v1-1/app/key-suite"))
        data = json.loads(body)
        self.assertEqual((data["deviceId"], data["deviceKeyId"], data["nonce"], data["timestamp"]),
                         (FAKE_DEVICE_ID, identity.MAIN_DEVICE_KEY_ID, NONCE, str(NOW_MS)))
        signed = ":".join(data[name] for name in ("requestId", "deviceId", "deviceKeyId", "nonce", "timestamp")).encode()
        digest = hashlib.sha256(signed).digest()
        self.assertEqual(public_operation(base64.b64decode(data["sign"]), KEY_SIZE),
                         b"\x00\x01" + b"\xff" * (KEY_SIZE - len(SHA256_PREFIX) - len(digest) - 3) + b"\x00" + SHA256_PREFIX + digest)
        content_md5 = base64.b64encode(hashlib.md5(body).digest()).decode()
        # 请求头里的引导密钥是随机密钥的前 32 个字符；签名的 HMAC 密钥是完整的 64 个十六进制字符。
        canonical = "\n".join(("prod", "8.25.4-10463", BOOTSTRAP_KEY[:32], FAKE_DEVICE_ID, "POST", "*/*", "zh-Hans-CN",
                               content_md5, "application/json", str(NOW_MS), NONCE.upper() + str(NOW_MS))) + "\n"
        self.assertEqual(headers["X-CHJ-Sign"],
                         hmac.new(bytes.fromhex(BOOTSTRAP_KEY), canonical.encode(), hashlib.sha256).hexdigest())
        self.assertEqual(headers["X-CHJ-Key"], BOOTSTRAP_KEY[:32])
        self.assertEqual(headers["X-CHJ-Nonce"], NONCE.upper())
        self.assertEqual(headers["X-CHJ-Timestamp"], str(NOW_MS))
        self.assertEqual(headers["X-CHJ-Deviceid"], FAKE_DEVICE_ID)
        self.assertEqual(headers["Content-MD5"], content_md5)
        self.assertNotIn("Authorization", headers)

    def test_valid_response_becomes_an_identity_whose_repr_hides_the_key(self):
        created = self.bootstrap(Replies([reply(key_suite_payload())]))
        self.assertEqual(created, make_identity(valid_to=NOW_MS + 3_600_000))
        for secret in (FAKE_HMAC_KEY.hex(), encode(FAKE_HMAC_KEY), BOOTSTRAP_KEY, FAKE_KEY_ID):
            self.assertNotIn(secret, repr(created))

    def test_missing_expiration_is_kept_unknown(self):
        payload = key_suite_payload()
        del payload["data"]["keySuite"]["validFrom"]
        del payload["data"]["keySuite"]["validTo"]
        created = self.bootstrap(Replies([reply(payload)]))
        self.assertEqual((created.valid_from, created.valid_to, created.hmac_key), (None, None, FAKE_HMAC_KEY))

    def test_identity_issued_while_the_request_was_in_flight_counts_as_valid(self):
        # 服务器是收到请求时才签发的，validFrom 比本机发请求的时刻晚一个往返。
        # 按发请求前的时间去判断，会把自己刚申请到的身份当成“还没生效”（2026-12-19 联网实测踩到）。
        moments = iter([NOW, NOW + 0.3])
        transport = Replies([reply(key_suite_payload(valid_from=NOW_MS + 300, valid_to=NOW_MS + 300 + 3_600_000))])
        created = identity.bootstrap(FAKE_DEVICE_ID, transport, clock=lambda: next(moments))
        self.assertEqual(created, make_identity(valid_from=NOW_MS + 300, valid_to=NOW_MS + 300 + 3_600_000))
        # 请求里的时间戳仍是发请求那一刻的。
        self.assertEqual(json.loads(transport.calls[0][3])["timestamp"], str(NOW_MS))

    def test_invalid_response_stops_without_retry_and_without_secret_output(self):
        problems = {
            "rejected": lambda payload: payload.update(code=403),
            "not-an-object": lambda payload: payload.update(data=[1, 2, 3]),
            "missing-key": lambda payload: payload["data"]["keySuite"].pop("keyId"),
            "bootstrap-key": lambda payload: payload["data"]["keySuite"].update(keyId=identity.MAIN_DEVICE_KEY_ID),
            "missing-secret": lambda payload: payload["data"]["keySuite"].update(keySecret={}),
            "bad-iv": lambda payload: payload["data"].update(tempIv=encode(FAKE_IV[:8])),
            "bad-aes": lambda payload: payload.update(key_suite_payload(aes_key=b"\xaa" * 16)),
            "bad-hmac": lambda payload: payload.update(key_suite_payload(hmac_key=b"x")),
            "expired": lambda payload: payload["data"]["keySuite"].update(validTo=NOW_MS),
            "future": lambda payload: payload["data"]["keySuite"].update(validFrom=NOW_MS + 1000),
            "bad-time": lambda payload: payload["data"]["keySuite"].update(validTo="private-invalid-expiration"),
            "string-time": lambda payload: payload["data"]["keySuite"].update(validTo=str(NOW_MS + 3_600_000)),
            "bool-time": lambda payload: payload["data"]["keySuite"].update(validTo=True),
        }
        for name, break_it in problems.items():
            with self.subTest(problem=name):
                payload = key_suite_payload()
                break_it(payload)
                payload["private"] = "private-upstream-detail"
                transport = Replies([reply(payload), reply(key_suite_payload())])
                with self.assertRaises(LixError) as caught:
                    self.bootstrap(transport)
                error = caught.exception
                self.assertEqual((error.status, error.exit_code), ("upstream", 6))
                self.assertEqual(len(transport.calls), 1)
                shown = error.message + json.dumps(error.payload)
                for secret in ("private", FAKE_HMAC_KEY.hex(), encode(FAKE_HMAC_KEY), BOOTSTRAP_KEY):
                    self.assertNotIn(secret, shown)

    def test_http_error_or_network_failure_stops_without_retry(self):
        for outcome in (reply(status=500, payload={"detail": "private-detail"}), reply(status=403), reply(payload=b"not json"),
                        http.NetworkError()):
            with self.subTest(outcome=outcome):
                transport = Replies([outcome, reply(key_suite_payload())])
                with self.assertRaises(LixError) as caught:
                    self.bootstrap(transport)
                self.assertEqual(caught.exception.status, "upstream")
                self.assertNotIn("private-detail", str(caught.exception))
                self.assertEqual(len(transport.calls), 1)


class IdentityTest(unittest.TestCase):
    def test_signed_headers_follow_the_gateway_signature_format(self):
        key = bytes(range(32))
        me = make_identity(key_id="fake-key-id-0000000000000001", hmac_key=key)
        headers = me.headers("get", b"", timestamp_ms=1800000000000, nonce="NONCE-FAKE")
        content_md5 = base64.b64encode(hashlib.md5(b"").digest()).decode()
        canonical = "\n".join(("prod", "8.25.4-10463", "fake-key-id-0000000000000001", FAKE_DEVICE_ID, "GET", "*/*", "zh-Hans-CN",
                               content_md5, "application/json", "1800000000000", "NONCE-FAKE")) + "\n"
        expected = base64.b64encode(hmac.new(key, canonical.encode(), hashlib.sha256).digest()).decode()
        self.assertEqual(headers["X-CHJ-Sign"], expected)
        self.assertEqual(headers["Content-MD5"], content_md5)
        self.assertEqual(headers["X-CHJ-Key"], "fake-key-id-0000000000000001")
        self.assertEqual(headers["X-CHJ-Deviceid"], FAKE_DEVICE_ID)
        self.assertEqual(headers["X-CHJ-Timestamp"], "1800000000000")
        self.assertEqual(headers["X-CHJ-Nonce"], "NONCE-FAKE")
        self.assertEqual(headers["User-Agent"], "LIOS/8.25.4-10463 (Android 13; Pixel 6)")
        # 签名头里不混入任何令牌：令牌由调用方按接口另外加。
        for name in ("Authorization", "X-CHJ-Token", "X-CHJ-VIN", "Cookie"):
            self.assertNotIn(name, headers)

    def test_body_digest_covers_the_exact_bytes_sent(self):
        me = make_identity(hmac_key=b"\x5a" * 32)
        body = '{"vin":"AAAAAAAAAAAAAAAAA"}'.encode()
        headers = me.headers("POST", body, timestamp_ms=1, nonce="n")
        self.assertEqual(headers["Content-MD5"], base64.b64encode(hashlib.md5(body).digest()).decode())
        canonical = ("prod\n8.25.4-10463\nfake-device-key-id-000001\n" + FAKE_DEVICE_ID + "\nPOST\n*/*\nzh-Hans-CN\n"
                     + headers["Content-MD5"] + "\napplication/json\n1\nn\n")
        self.assertEqual(headers["X-CHJ-Sign"],
                         base64.b64encode(hmac.new(b"\x5a" * 32, canonical.encode(), hashlib.sha256).digest()).decode())

    def test_json_round_trip_keeps_every_field(self):
        me = make_identity()
        self.assertEqual(identity.Identity.from_json(me.to_json()), me)
        self.assertEqual(me.to_json()["hmac_key"], base64.b64encode(FAKE_HMAC_KEY).decode())

    def test_malformed_saved_identity_is_rejected(self):
        good = make_identity().to_json()
        broken = [None, [], {}, {**good, "version": 2}, {**good, "device_id": "short"}, {**good, "key_id": ""},
                  {**good, "hmac_key": encode(b"\x01" * 16)}, {**good, "hmac_key": "not base64!!"},
                  {**good, "valid_to": "soon"}, {**good, "valid_to": str(NOW_MS + 1000)}, {**good, "valid_from": str(NOW_MS - 1000)},
                  {**good, "valid_to": True}, {**good, "api_version": 9}]
        for data in broken:
            with self.subTest(data=data), self.assertRaises(ValueError):
                identity.Identity.from_json(data)

    def test_expiry_is_only_claimed_when_the_server_gave_one(self):
        self.assertTrue(make_identity().valid_at(NOW_MS + 119 * DAY_MS))
        self.assertFalse(make_identity().valid_at(NOW_MS + 121 * DAY_MS))
        self.assertTrue(make_identity(valid_to=None).valid_at(NOW_MS + 100000 * DAY_MS))
        self.assertFalse(make_identity(valid_from=NOW_MS + 5000).valid_at(NOW_MS))


class EnsureIdentityTest(BootstrapCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Home(temporary.name)

    def ensure(self, transport, now=NOW):
        return identity.ensure_identity(self.home, transport, clock=lambda: now)

    def test_first_use_bootstraps_a_fresh_device_and_saves_it(self):
        transport = Replies([reply(key_suite_payload())])
        created = self.ensure(transport)
        self.assertEqual(len(transport.calls), 1)
        device_id = json.loads(transport.calls[0][3])["deviceId"]
        self.assertRegex(device_id, r"^[0-9a-f]{32}$")
        self.assertEqual(created.device_id, device_id)
        self.assertEqual(self.home.load_json(IDENTITY_FILE), created.to_json())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.home.identity_path().stat().st_mode), 0o600)

    def test_saved_identity_is_reused_without_any_request(self):
        first = self.ensure(Replies([reply(key_suite_payload(valid_to=NOW_MS + 120 * DAY_MS))]))
        again = self.ensure(Replies(), now=NOW + 10 * 86400)
        self.assertEqual(again, first)

    def test_identity_without_known_expiry_is_reused(self):
        me = make_identity(valid_from=None, valid_to=None)
        self.home.save_json(IDENTITY_FILE, me.to_json())
        self.assertEqual(self.ensure(Replies()), me)

    def test_identity_that_cannot_outlive_a_new_login_is_replaced(self):
        old = make_identity(device_id="f" * 32, valid_to=NOW_MS + 30 * DAY_MS)
        self.home.save_json(IDENTITY_FILE, old.to_json())
        transport = Replies([reply(key_suite_payload())])
        created = self.ensure(transport)
        self.assertNotEqual(created.device_id, old.device_id)
        self.assertEqual(json.loads(transport.calls[0][3])["deviceId"], created.device_id)
        self.assertEqual(self.home.load_json(IDENTITY_FILE), created.to_json())

    def test_identity_with_enough_life_left_is_kept_even_if_not_brand_new(self):
        old = make_identity(device_id="f" * 32, valid_to=NOW_MS + 95 * DAY_MS)
        self.home.save_json(IDENTITY_FILE, old.to_json())
        self.assertEqual(self.ensure(Replies()), old)

    def test_expired_identity_is_replaced(self):
        self.home.save_json(IDENTITY_FILE, make_identity(valid_to=NOW_MS - 1000).to_json())
        self.assertEqual(self.ensure(Replies([reply(key_suite_payload())])).hmac_key, FAKE_HMAC_KEY)

    def test_unusable_identity_file_is_replaced(self):
        for content in (b"{oops", json.dumps(make_identity(key_id="").to_json()).encode(), b"[]"):
            with self.subTest(content=content):
                self.home.identity_path().write_bytes(content)
                created = self.ensure(Replies([reply(key_suite_payload())]))
                self.assertEqual(self.home.load_json(IDENTITY_FILE), created.to_json())

    def test_failed_bootstrap_leaves_the_previous_identity_file_untouched(self):
        old = make_identity(device_id="f" * 32, valid_to=NOW_MS + 30 * DAY_MS)
        self.home.save_json(IDENTITY_FILE, old.to_json())
        with self.assertRaises(LixError):
            self.ensure(Replies([reply(status=500)]))
        self.assertEqual(self.home.load_json(IDENTITY_FILE), old.to_json())


if __name__ == "__main__":
    unittest.main()
