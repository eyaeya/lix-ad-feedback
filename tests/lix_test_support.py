"""测试公用工具：把 scripts/ 加进导入路径，并提供可脚本化的假传输。

测试数据一律用明显的假值，不要从日志、抓包或真实账号里抄。
"""

import base64
import json
import pathlib
import sys

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# 明显的假值。账号类标识用 0 或“假”字打头，一眼能看出不是真实数据。
FAKE_DEVICE_ID = "0" * 32
FAKE_PHONE = "10000000000"
FAKE_CODE = "000000"
FAKE_VIN = "A" * 17
FAKE_VIN_2 = "B" * 17
FAKE_PLATE = "假A00000"
FAKE_PLATE_2 = "假B11111"
FAKE_ACCOUNT_ID = "0" * 19

# 一次性生成的测试 RSA 密钥，不是任何真实系统的密钥。整数是生成时打印出来的值。
TEST_KEY_DER = base64.b64decode(
    "MIICdgIBADANBgkqhkiG9w0BAQEFAASCAmAwggJcAgEAAoGBAL/if7cE22AWMnuzXYtH1QbrA/2pW83jfJeorpZGwm2OKNPm"
    "QEHZBaiuVPQUat2HrfJOwohMVAeKINkgsdaL2oVir5VW7fZ5C2vrK1tXLTyvtfiBq0KLzj9Hq4xMxLUfYRdWHRlLgH03FOtKreN"
    "9azs7JUHhncJNv7iPgZmxntOnAgMBAAECgYBaVkIWYfz94bVms20I04qhNSet1nvYFI9lvw5ixXFnrpPeHvqFhay6W0i3mJ0vK"
    "l9kQlwnWvf8jLUmQ9Q106XOcH1Nn8QYGJVhm9ZNW1ESMfsXLea9p+Y84/AVZbmW5zD3M4AdNIg82hN4pEbZ2kRz0CvRwmBuwyo"
    "5MKXf7ZHZAQJBAPV/yJulj1eeMryj7OzS863ENKtYCK/etPOGFmsXbdnk7R7WtFms430Skewae5qmt5TsHr/ECKmvIeFgHX0xU"
    "EECQQDIF6M0LKzJqfC0VFgdqr0Cbnpdt/C9SXVNYmZzURNKqdy/+/8M5X6Gpa5AVCF3jKhASZ2t69Yvts+CJamDBSnnAkBa27s"
    "kF8cQV2VRuZ2THJPBCO+xRniYlmUEB+k+I0KttPMpSa8fzUO4Y2oMJtT+LJufCzBqKqRGIKH6ZncjgV/BAkAmqWKQdz1freVjgp"
    "SQDuh8aspcB2mNuX7f1+6Bw52dpJqRwegzHrjG3YaAyYC578Smv1KnQ1VcXM9Vj19kgH/rAkEA3CZ9iW4WJYPAGVZ+x6yjeV+"
    "4FEoFXrHLua5FmUbN/iTLbkxyRp+F8JPvZ74B9J085GwA6VlMBegI8h20Pbvrcw=="
)
TEST_KEY_N = 134746061729979328650705815565028800128026335300884929837926366526628906295667126822022788827836623124266158592653401342475067766657907191931376451445771052056641992365867401998728936037367823104429819463995082378732729224540987092560240003974593860034062413481194410089306115953468692090303045488517148758951
TEST_KEY_E = 65537
TEST_KEY_D = 63436760739990878529515803796990991335430742166615860128162413793927220880518081861645957649786703234449365354192716252204491216754857080730742771761109286664018686761045351045232418396115949912157163398683170635051266922995423852825515755183802117713925392899948368292367160873315792083248430474808658090241


def public_operation(data, size):
    """测试里手算的 RSA 公钥运算：pow(data, e, n)，输出定长字节串。"""
    return pow(int.from_bytes(data, "big"), TEST_KEY_E, TEST_KEY_N).to_bytes(size, "big")


def rsa_encrypt_fake(message):
    """按 PKCS#1 v1.5 第二种填充手算一次“公钥加密”，用来冒充服务端下发的密文。"""
    size = (TEST_KEY_N.bit_length() + 7) // 8
    filler = bytes(1 + (index * 7) % 255 for index in range(size - len(message) - 3))
    return public_operation(b"\x00\x02" + filler + b"\x00" + message, size)


def reply(payload=None, *, status=200, headers=None):
    """一条假响应：(状态码, 响应头列表, 响应体字节)。payload 是字典时编码成 JSON。"""
    if isinstance(payload, (dict, list)):
        body = json.dumps(payload, ensure_ascii=False).encode()
    elif isinstance(payload, str):
        body = payload.encode()
    else:
        body = payload or b""
    pairs = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
    return status, pairs, body


class Replies:
    """按顺序吐出假响应的传输。每条回复是 reply(...) 的三元组，或一个接收请求参数的可调用对象。

    每个请求都先过真实的白名单检查：测试因此能证明工具只发白名单内的请求。
    回复用完后还有请求，直接判失败，并指出是哪一个请求。
    """

    def __init__(self, items=()):
        self.items = list(items)
        self.calls = []

    def __call__(self, method, url, headers, body=b""):
        from lix import http

        http.ensure_allowed(method, url)
        self.calls.append((method, url, dict(headers), body))
        if not self.items:
            raise AssertionError("没有准备这个请求的假响应，工具多发了一个请求：" + method + " " + url)
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(method, url, headers, body)
        return item

    def paths(self):
        return [url.split("://", 1)[1] for _, url, _, _ in self.calls]
