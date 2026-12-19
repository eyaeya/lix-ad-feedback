"""只为申请设备签名身份服务的两个密码原语：AES-CTR 与 RSA PKCS#1 v1.5。

这不是通用加密库。理想在引导设备签名身份时，要求用 RSA PKCS#1 v1.5 给请求签名，
并用 AES-CTR 加密下发密钥。为了不依赖第三方包，这里用标准库的整数运算实现刚好够用的部分。
正确性靠已知向量测试保证（tests/test_lix_purecrypto.py）。
"""

import hashlib

_SBOX = None
_RCON = [0x01]
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _xtime(a):
    """GF(2^8) 里乘 2，不可约多项式 x^8 + x^4 + x^3 + x + 1。"""
    high = a & 0x80
    a = (a << 1) & 0xFF
    return a ^ (0x1B if high else 0)


def _gmul(a, b):
    result = 0
    for _ in range(8):
        if b & 1:
            result ^= a
        a = _xtime(a)
        b >>= 1
    return result


def _sbox():
    """AES 的 S 盒：先在 GF(2^8) 里求逆，再做仿射变换。第一次用到时生成。"""
    global _SBOX
    if _SBOX is None:
        table = []
        for value in range(256):
            inverse, base, exponent = 0 if value == 0 else 1, value, 254
            for _ in range(8):
                if exponent & 1:
                    inverse = _gmul(inverse, base)
                base = _gmul(base, base)
                exponent >>= 1
            mixed = inverse ^ 0x63
            for rotation in (1, 2, 3, 4):
                mixed ^= ((inverse << rotation) | (inverse >> (8 - rotation))) & 0xFF
            table.append(mixed)
        _SBOX = table
    return _SBOX


def _expand(key):
    words = [list(key[4 * index:4 * index + 4]) for index in range(len(key) // 4)]
    count = len(words)
    sbox = _sbox()
    while len(_RCON) < len(key) // 4 + 6:
        _RCON.append(_xtime(_RCON[-1]))
    for index in range(count, 4 * (count + 7)):
        temp = list(words[index - 1])
        if index % count == 0:
            temp = temp[1:] + temp[:1]
            temp = [sbox[byte] for byte in temp]
            temp[0] ^= _RCON[index // count - 1]
        elif count > 6 and index % count == 4:
            temp = [sbox[byte] for byte in temp]
        words.append([words[index - count][position] ^ temp[position] for position in range(4)])
    return words


def _encrypt_block(schedule, block):
    sbox = _sbox()
    rounds = len(schedule) // 4 - 1
    state = [[block[row + 4 * column] ^ schedule[column][row] for column in range(4)] for row in range(4)]
    for rnd in range(1, rounds + 1):
        state = [[sbox[byte] for byte in state_row] for state_row in state]
        state = [state[row][row:] + state[row][:row] for row in range(4)]
        if rnd != rounds:
            state = [[_gmul(state[row][column], 2) ^ _gmul(state[(row + 1) % 4][column], 3)
                      ^ state[(row + 2) % 4][column] ^ state[(row + 3) % 4][column]
                      for column in range(4)] for row in range(4)]
        state = [[state[row][column] ^ schedule[rnd * 4 + column][row] for column in range(4)] for row in range(4)]
    return bytes(state[row][column] for column in range(4) for row in range(4))


def aes_ctr(key, counter, data):
    """AES-CTR：key 是 16、24 或 32 字节，counter 是 16 字节的初始计数器，按 128 位大端递增。"""
    if len(key) not in (16, 24, 32):
        raise ValueError("AES 密钥必须是 16、24 或 32 字节")
    if len(counter) != 16:
        raise ValueError("计数器必须是 16 字节")
    schedule = _expand(key)
    value = int.from_bytes(counter, "big")
    out = bytearray()
    for offset in range(0, len(data), 16):
        stream = _encrypt_block(schedule, value.to_bytes(16, "big"))
        out.extend(byte ^ mask for byte, mask in zip(data[offset:offset + 16], stream))
        value = (value + 1) % (1 << 128)
    return bytes(out)


def _der_items(data):
    """把一个 DER 结构的子项逐个读出来；读不完或多出字节都算错误。"""
    position, items = 0, []
    while position < len(data):
        if position + 2 > len(data):
            raise ValueError("DER 头部不完整")
        tag = data[position]
        length = data[position + 1]
        position += 2
        if length & 0x80:
            width = length & 0x7F
            if width == 0 or width > 4 or position + width > len(data):
                raise ValueError("DER 长度字段无效")
            length = int.from_bytes(data[position:position + width], "big")
            position += width
        if position + length > len(data):
            raise ValueError("DER 内容不完整")
        items.append((tag, data[position:position + length]))
        position += length
    return items


def rsa_private_key(der):
    """从 PKCS#8 私钥里取出模数 n、公钥指数 e、私钥指数 d。"""
    top = _der_items(der)
    if len(top) != 1 or top[0][0] != 0x30:
        raise ValueError("不是 PKCS#8 私钥")
    items = _der_items(top[0][1])
    if len(items) != 3 or items[0][0] != 0x02 or items[2][0] != 0x04:
        raise ValueError("PKCS#8 结构不对")
    inner = _der_items(items[2][1])
    if len(inner) != 1 or inner[0][0] != 0x30:
        raise ValueError("RSAPrivateKey 结构不对")
    fields = _der_items(inner[0][1])
    if len(fields) < 4 or any(tag != 0x02 for tag, _ in fields[:4]):
        raise ValueError("RSAPrivateKey 缺少 n、e、d")
    modulus, exponent, private = (int.from_bytes(value, "big") for _, value in fields[1:4])
    return modulus, exponent, private


def _size(modulus):
    return (modulus.bit_length() + 7) // 8


def _private_operation(modulus, private, value):
    if value >= modulus:
        raise ValueError("待运算的数不小于模数")
    return pow(value, private, modulus).to_bytes(_size(modulus), "big")


def rsa_sign_pkcs1_sha256(modulus, private, message):
    """RSASSA-PKCS1-v1_5 签名（SHA-256），返回与模数等长的签名字节串。"""
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    size = _size(modulus)
    if size < len(digest_info) + 11:
        raise ValueError("模数太短，放不下签名结构")
    encoded = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    return _private_operation(modulus, private, int.from_bytes(encoded, "big"))


def rsa_decrypt_pkcs1(modulus, private, ciphertext):
    """RSAES-PKCS1-v1_5 解密。填充不对时抛 ValueError，不透露任何细节。"""
    if len(ciphertext) != _size(modulus):
        raise ValueError("密文长度与模数不符")
    encoded = _private_operation(modulus, private, int.from_bytes(ciphertext, "big"))
    if encoded[:2] != b"\x00\x02" or 0 in encoded[2:10]:
        raise ValueError("填充无效")
    separator = encoded.find(b"\x00", 10)
    if separator < 0:
        raise ValueError("填充无效")
    return encoded[separator + 1:]
