"""导出与导入：把一份登录编成一段文本，在另一处原样还原。全程不联网。"""

import json
import os
import stat
import tempfile
import unittest

from lix_test_support import FAKE_DEVICE_ID, Replies
from lix import config, session, transfer
from lix.errors import EXIT_LOGIN_REQUIRED, EXIT_USAGE, LixError
from lix.identity import Identity
from lix.session import IDENTITY_FILE, PENDING_FILE, SESSION_FILE, Home
from test_lix_account import NOW, make_identity, saved

DAMAGED = "不完整"
FAKE_TEXT = "LIX1.00000000." + "A" * 200


class TransferCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Home(temporary.name)
        self.home.save_json(IDENTITY_FILE, make_identity().to_json())

    def sign_in(self, **changes):
        self.home.save_json(SESSION_FILE, saved(**changes))


class EncodeDecodeTest(unittest.TestCase):
    def pair(self):
        return saved(vehicles={"items": [{"vin": "A" * 17, "plate": "假A00000", "nickname": "假车"}], "updated_at": NOW}), make_identity().to_json()

    def test_round_trip_restores_exactly_what_was_packed_whatever_the_whitespace(self):
        session_data, identity = self.pair()
        text = transfer.encode(session_data, identity)
        self.assertEqual(transfer.decode(text), (session_data, identity))
        self.assertEqual(transfer.decode("\n\n  " + text.replace("\n", " \n") + "\t\n"), (session_data, identity))

    def test_text_is_short_lines_of_characters_that_survive_copying(self):
        text = transfer.encode(*self.pair())
        self.assertRegex(text.split("\n")[0], r"^LIX1\.[0-9a-f]{8}\.[A-Za-z0-9_-]+$")
        self.assertRegex(text, r"^[A-Za-z0-9_.\n-]+$")         # 没有空格、加号、斜杠这些复制时容易变的字符
        lines = text.split("\n")
        self.assertEqual([len(line) for line in lines[:-1]], [transfer.LINE_WIDTH] * (len(lines) - 1))
        self.assertLessEqual(len(lines[-1]), transfer.LINE_WIDTH)
        for secret in ("fake-main-token", "fake-refresh-token", "fake-sso"):
            self.assertNotIn(secret, text)

    def test_every_single_character_change_is_caught_by_the_checksum(self):
        text = transfer.encode(*self.pair())
        for index in range(len(text)):
            if text[index] == "\n":
                continue
            changed = text[:index] + ("B" if text[index] != "B" else "C") + text[index + 1:]
            with self.subTest(index=index), self.assertRaises(LixError) as caught:
                transfer.decode(changed)
            self.assertEqual((caught.exception.status, caught.exception.exit_code), ("usage", EXIT_USAGE))
            # 标志和两个分隔点被改了是“不是导出的文本”；校验和与正文被改了是“不完整或被改动”。
            # 连正文最后一个字符里用不到的低位也不例外。
            if 5 <= index <= 12 or index >= 14:
                self.assertIn(DAMAGED, caught.exception.message)

    def test_truncation_and_reordering_are_caught(self):
        text = transfer.encode(*self.pair())
        lines = text.split("\n")
        self.assertGreater(len(lines), 3)
        for damaged, expected in (("\n".join(lines[:-1]), DAMAGED), (lines[0], DAMAGED),
                                  ("\n".join(lines[1:]), "不是 lix 导出"),       # 第一行丢了：开头不再是标志
                                  ("\n".join([lines[0]] + lines[2:] + [lines[1]]), DAMAGED)):
            with self.subTest(damaged=damaged[:40]), self.assertRaises(LixError) as caught:
                transfer.decode(damaged)
            self.assertIn(expected, caught.exception.message)

    def test_text_that_is_not_an_export_is_refused(self):
        for foreign in ("", "   ", None, "hello", "LIX1.abcdefgh.AAA", "LIX1.0000000.AAA", "LIX2.00000000.AAAA",
                        "LIX1.00000000.!!!!", "LIX1.00000000", FAKE_TEXT, "LIX1.00000000." + "A" * transfer.MAX_TEXT):
            with self.subTest(text=str(foreign)[:30]), self.assertRaises(LixError):
                transfer.decode(foreign)

    def test_another_format_version_is_refused_by_name(self):
        packed = transfer._pack({"format": 99, "session": {}, "identity": {}})
        with self.assertRaises(LixError) as caught:
            transfer.decode(packed)
        self.assertIn("版本", caught.exception.message)

    def test_payload_that_inflates_too_much_is_refused(self):
        packed = transfer._pack({"format": 1, "session": {}, "identity": {}, "padding": "假" * 40000})
        with self.assertRaises(LixError):
            transfer.decode(packed)


class ExportTest(TransferCase):
    def test_export_carries_the_login_and_the_signing_identity_but_not_the_vehicle_cache(self):
        self.sign_in(vehicles={"items": [{"vin": "A" * 17, "plate": "假A00000", "nickname": "假车"}], "updated_at": NOW})
        session_data, identity = transfer.extract(self.home, Replies([]), clock=lambda: NOW)
        self.assertEqual(identity, make_identity().to_json())
        self.assertEqual(session_data, {**saved(), "vehicles": {"items": [], "updated_at": None}})
        for secret in ("revoked",):
            self.assertNotIn(secret, session_data)

    def test_export_needs_a_usable_login(self):
        for situation in ("none", "revoked", "no-identity"):
            with self.subTest(situation=situation):
                self.sign_in(revoked=situation == "revoked")
                if situation == "none":
                    self.home.delete(SESSION_FILE)
                elif situation == "no-identity":
                    self.home.delete(IDENTITY_FILE)
                with self.assertRaises(LixError) as caught:
                    transfer.extract(self.home, Replies([]), clock=lambda: NOW)
                self.assertEqual((caught.exception.status, caught.exception.exit_code), ("login_required", EXIT_LOGIN_REQUIRED))


class ImportTest(TransferCase):
    def other_machine(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Home(temporary.name)

    def export(self, **changes):
        self.sign_in(**changes)
        return transfer.encode(*transfer.extract(self.home, Replies([]), clock=lambda: NOW))

    def test_import_makes_the_login_usable_elsewhere_without_any_request(self):
        text = self.export(vehicles={"items": [{"vin": "A" * 17, "plate": "假A00000", "nickname": "假车"}], "updated_at": NOW})
        target, transport = self.other_machine(), Replies([])
        target.save_json(PENDING_FILE, {"version": 1, "created_at": NOW, "stage": "sms_sent"})
        transfer.install(target, *transfer.decode(text), clock=lambda: NOW)
        self.assertIsNone(target.load_json(PENDING_FILE))
        account = session.Account.load(target, transport, clock=lambda: NOW)
        self.assertEqual(account.access_token(), "fake-main-token")
        self.assertEqual((account.device_id, account.identity), (FAKE_DEVICE_ID, make_identity()))
        # 车辆缓存不跟着走：另一处用到时再取。
        self.assertEqual(account.session["vehicles"], {"items": [], "updated_at": None})
        self.assertEqual(transport.calls, [])
        if os.name == "posix":
            for name in (SESSION_FILE, IDENTITY_FILE):
                self.assertEqual(stat.S_IMODE((target.path / name).stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(target.path.stat().st_mode), 0o700)

    def test_import_refuses_to_replace_an_existing_login_unless_told_to(self):
        text = self.export()
        self.sign_in(main={"access_token": "fake-previous-login", "refresh_token": "x", "expires_at": None})
        with self.assertRaises(LixError) as caught:
            transfer.install(self.home, *transfer.decode(text), clock=lambda: NOW)
        self.assertEqual((caught.exception.status, caught.exception.payload["next"]), ("usage", "lix import --replace"))
        self.assertEqual(self.home.load_json(SESSION_FILE)["main"]["access_token"], "fake-previous-login")
        transfer.install(self.home, *transfer.decode(text), clock=lambda: NOW, replace=True)
        self.assertEqual(self.home.load_json(SESSION_FILE)["main"]["access_token"], "fake-main-token")

    def test_unusable_existing_login_can_be_replaced_without_being_asked(self):
        text = self.export()
        self.sign_in(revoked=True)
        transfer.install(self.home, *transfer.decode(text), clock=lambda: NOW)
        self.assertNotIn("revoked", self.home.load_json(SESSION_FILE))

    def test_unusable_content_is_refused_before_anything_is_written(self):
        session_data, identity = transfer.decode(self.export())
        broken = [
            ("empty-token", {**session_data, "main": {"access_token": "", "refresh_token": "x", "expires_at": None}}, identity),
            ("revoked", {**session_data, "revoked": True}, identity),
            ("revoked-later", session_data, {**identity, "valid_to": NOW * 1000 - 1}),
            ("not-yet-valid", session_data, {**identity, "valid_from": NOW * 1000 + 5000}),
            ("other-device", session_data, {**identity, "device_id": "f" * 32}),
            ("bad-key", session_data, {**identity, "hmac_key": "not base64!"}),
            ("short-key", session_data, {**identity, "hmac_key": "AAAAAAAAAAAAAAAAAAAAAA=="}),
            ("incomplete-cookie", {**session_data, "cookies": [{"name": "sso_token"}]}, identity),
            ("no-session", None, identity),
            ("no-identity", session_data, None),
            ("broken-json", [], identity),
        ]
        for name, session_part, identity_part in broken:
            with self.subTest(problem=name):
                target = self.other_machine()
                with self.assertRaises(LixError) as caught:
                    transfer.install(target, session_part, identity_part, clock=lambda: NOW)
                self.assertEqual((caught.exception.status, caught.exception.exit_code), ("usage", EXIT_USAGE))
                self.assertEqual((target.load_json(SESSION_FILE), target.load_json(IDENTITY_FILE)), (None, None))


if __name__ == "__main__":
    unittest.main()
