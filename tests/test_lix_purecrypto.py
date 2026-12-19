"""纯标准库的 AES-CTR 与 RSA PKCS#1 v1.5：对照公开的已知向量，有 cryptography 时再逐字节对照。

期望值全部来自标准文档里的字面量或测试里手算的结果，不用被测代码自己算。
"""

import hashlib
import os
import random
import unittest

import lix_test_support  # noqa: F401  把 scripts/ 加进导入路径
from lix import purecrypto

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    HAVE_CRYPTOGRAPHY = True
except ImportError:  # 没装也不影响已知向量的测试
    HAVE_CRYPTOGRAPHY = False

# NIST SP 800-38A F.5.1 的四块明文与密文。
NIST_PLAIN = bytes.fromhex(
    "6bc1bee22e409f96e93d7e117393172a" "ae2d8a571e03ac9c9eb76fac45af8e51"
    "30c81c46a35ce411e5fbc1191a0a52ef" "f69f2445df4f9b17ad2b417be66c3710"
)
NIST_COUNTER = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff")
NIST_CIPHER_128 = bytes.fromhex(
    "874d6191b620e3261bef6864990db6ce" "9806f66b7970fdff8617187bb9fffdff"
    "5ae4df3edbd5d35e5b4f09020db03eab" "1e031dda2fbe03d1792170a0f3009cee"
)
NIST_CIPHER_256 = bytes.fromhex(
    "601ec313775789a5b7a7f504bbf3d228" "f443e3ca4d62b59aca84e990cacaf5c5"
    "2b0930daa23de94ce87017ba2d84988d" "dfc9c58db67aada613c2dd08457941a6"
)

# FIPS-197 附录 C.3：AES-192 加密一个分组。
FIPS192_KEY = bytes.fromhex("000102030405060708090a0b0c0d0e0f1011121314151617")
FIPS192_BLOCK = bytes.fromhex("00112233445566778899aabbccddeeff")
FIPS192_CIPHER = bytes.fromhex("dda97ca4864cdfe06eaf70a0ec0d7191")

TEST_KEY_DER, TEST_KEY_N, TEST_KEY_E, TEST_KEY_D = (
    lix_test_support.TEST_KEY_DER, lix_test_support.TEST_KEY_N,
    lix_test_support.TEST_KEY_E, lix_test_support.TEST_KEY_D,
)
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def as_bytes(number, size):
    return number.to_bytes(size, "big")


class AesCtrTest(unittest.TestCase):
    def test_nist_ctr_vectors_for_three_key_sizes(self):
        key128 = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        key256 = bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4")
        self.assertEqual(purecrypto.aes_ctr(key128, NIST_COUNTER, NIST_PLAIN), NIST_CIPHER_128)
        self.assertEqual(purecrypto.aes_ctr(key256, NIST_COUNTER, NIST_PLAIN), NIST_CIPHER_256)
        # 192 位：CTR 就是把计数器块加密后与明文异或，所以这里用 FIPS-197 的分组结果手算第一块。
        first_block_cipher = bytes(a ^ b for a, b in zip(NIST_PLAIN[:16], FIPS192_CIPHER))
        self.assertEqual(purecrypto.aes_ctr(FIPS192_KEY, FIPS192_BLOCK, NIST_PLAIN[:16]), first_block_cipher)

    def test_partial_last_block_uses_only_the_needed_keystream_bytes(self):
        key256 = bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4")
        full = purecrypto.aes_ctr(key256, NIST_COUNTER, NIST_PLAIN)
        for size in (1, 15, 16, 17, 31, 47):
            self.assertEqual(purecrypto.aes_ctr(key256, NIST_COUNTER, NIST_PLAIN[:size]), full[:size], size)
        self.assertEqual(purecrypto.aes_ctr(key256, NIST_COUNTER, b""), b"")

    def test_counter_is_incremented_as_a_128_bit_big_endian_integer(self):
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        data = os.urandom(17)
        for start in (int.from_bytes(NIST_COUNTER, "big"), int.from_bytes(bytes(12) + b"\xff\xff\xff\xff", "big"),
                      (1 << 128) - 1, (1 << 128) - 2):
            block = as_bytes(start, 16)
            following = as_bytes((start + 1) % (1 << 128), 16)
            self.assertEqual(purecrypto.aes_ctr(key, block, data),
                             purecrypto.aes_ctr(key, block, data[:16]) + purecrypto.aes_ctr(key, following, data[16:]))

    def test_rejects_other_key_and_counter_sizes(self):
        for key, counter in ((b"\x01" * 8, NIST_COUNTER), (b"\x01" * 20, NIST_COUNTER), (b"\x01" * 32, b"\x02" * 15)):
            with self.assertRaises(ValueError):
                purecrypto.aes_ctr(key, counter, NIST_PLAIN)


class RsaTest(unittest.TestCase):
    def test_pkcs8_private_key_is_parsed_into_modulus_and_exponents(self):
        self.assertEqual(purecrypto.rsa_private_key(TEST_KEY_DER), (TEST_KEY_N, TEST_KEY_E, TEST_KEY_D))

    def test_rejects_der_that_is_not_one_complete_pkcs8_sequence(self):
        for broken in (b"", TEST_KEY_DER[:-5], TEST_KEY_DER + b"\x00", b"\x04\x02\x00\x01"):
            with self.assertRaises(ValueError):
                purecrypto.rsa_private_key(broken)

    def test_signature_carries_sha256_digest_info_under_pkcs1_padding(self):
        message = b"request:device:key:nonce:1000000000000"
        signature = purecrypto.rsa_sign_pkcs1_sha256(TEST_KEY_N, TEST_KEY_D, message)
        size = (TEST_KEY_N.bit_length() + 7) // 8
        recovered = as_bytes(pow(int.from_bytes(signature, "big"), TEST_KEY_E, TEST_KEY_N), size)
        digest = hashlib.sha256(message).digest()
        expected = b"\x00\x01" + b"\xff" * (size - len(SHA256_DIGEST_INFO) - len(digest) - 3) + b"\x00" + SHA256_DIGEST_INFO + digest
        self.assertEqual(recovered, expected)

    def test_decrypt_returns_message_from_type_two_padding(self):
        size = (TEST_KEY_N.bit_length() + 7) // 8
        for message in (b"\x01" * 16, b"\x02" * 32, b"m", b""):
            padding_bytes = bytes(1 + (index * 7) % 255 for index in range(size - len(message) - 3))
            self.assertGreaterEqual(len(padding_bytes), 8)
            encoded = b"\x00\x02" + padding_bytes + b"\x00" + message
            ciphertext = as_bytes(pow(int.from_bytes(encoded, "big"), TEST_KEY_E, TEST_KEY_N), size)
            self.assertEqual(purecrypto.rsa_decrypt_pkcs1(TEST_KEY_N, TEST_KEY_D, ciphertext), message)

    def test_decrypt_rejects_wrong_padding_or_wrong_size(self):
        size = (TEST_KEY_N.bit_length() + 7) // 8
        too_short = as_bytes(pow(int.from_bytes(b"\x00\x02\x01\x02\x03\x04\x05\x06\x07\x08\x00" + b"m", "big"), TEST_KEY_E, TEST_KEY_N), size)
        block_type_one = as_bytes(pow(int.from_bytes(b"\x00\x01" + b"\xff" * 100 + b"\x00" + b"m", "big"), TEST_KEY_E, TEST_KEY_N), size)
        for ciphertext in (too_short, block_type_one, b"\x00" * (size - 1), b"", b"\x00" * size):
            with self.assertRaises(ValueError):
                purecrypto.rsa_decrypt_pkcs1(TEST_KEY_N, TEST_KEY_D, ciphertext)


@unittest.skipUnless(HAVE_CRYPTOGRAPHY, "没有安装 cryptography，跳过逐字节对照")
class CrossCheckTest(unittest.TestCase):
    def test_aes_ctr_and_rsa_match_cryptography_on_random_inputs(self):
        generator = random.Random(20261219)
        for _ in range(6):
            key = bytes(generator.randrange(256) for _ in range(generator.choice((16, 24, 32))))
            counter = bytes(generator.randrange(256) for _ in range(16))
            data = bytes(generator.randrange(256) for _ in range(generator.randrange(0, 80)))
            encryptor = Cipher(algorithms.AES(key), modes.CTR(counter)).encryptor()
            self.assertEqual(purecrypto.aes_ctr(key, counter, data), encryptor.update(data) + encryptor.finalize())

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        modulus, exponent, private = purecrypto.rsa_private_key(der)
        numbers = key.private_numbers()
        self.assertEqual((modulus, exponent, private), (numbers.public_numbers.n, numbers.public_numbers.e, numbers.d))
        message = os.urandom(40)
        key.public_key().verify(purecrypto.rsa_sign_pkcs1_sha256(modulus, private, message), message, padding.PKCS1v15(), hashes.SHA256())
        aes_key = os.urandom(32)
        self.assertEqual(purecrypto.rsa_decrypt_pkcs1(modulus, private, key.public_key().encrypt(aes_key, padding.PKCS1v15())), aes_key)


if __name__ == "__main__":
    unittest.main()
