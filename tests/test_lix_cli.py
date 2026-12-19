"""命令行：每条命令的输出与退出码，以及从命令到接口的整条链路。全部走假传输。"""

import io
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import lix_test_support as support
from lix_test_support import FAKE_CODE, FAKE_PHONE, FAKE_VIN, FAKE_VIN_2, reply
from lix import cli, config, http
from lix.session import IDENTITY_FILE, PENDING_FILE, SESSION_FILE, Home
from test_lix_account import MAIN_TOKEN, NOW, make_identity, saved
from test_lix_api import BASIC_PAGE, CHARGE_TOKEN, FAKE_VIN_3, FAKE_VIN_4, LIST_TOKEN, PLATE_PAGE, messages
from test_lix_feedback import notice
from lix import transfer
from test_lix_login import oauth_callback, setup_replies, token_reply
from test_lix_login_page import SMS_SENT, Browser, login_replies
from test_lix_login_text import CAPTCHA, SSO

TZ = config.TZ
MESSAGE_TOKEN = reply({"access_token": "fake-message-token"})
CAR_1 = {"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车一", "key_role": "primary"}
CAR_2 = {"vin": FAKE_VIN_2, "plate": "", "nickname": "假车二", "key_role": "shared"}
CAR_3 = {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "假车三", "key_role": "shared"}
CAR_4_PRIMARY = {"vin": FAKE_VIN_4, "plate": "假C22222", "nickname": "假主车二", "key_role": "primary"}
THREE_CARS = [CAR_1, CAR_2, CAR_3]
TWO_PRIMARY_CARS = [CAR_1, CAR_4_PRIMARY, CAR_2]


def at(day, clock):
    """2027 年 1 月某天的北京时间。NOW 对应 2027-01-15 16:00。"""
    return datetime.strptime("2027-01-%02d %s" % (day, clock), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def page(elements, total_pages=1):
    return reply(messages(elements, total_pages))


def path_of(call):
    return urlsplit(call[1]).path


class CliCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Home(temporary.name)
        self.home.save_json(IDENTITY_FILE, make_identity().to_json())

    def sign_in(self, **changes):
        self.home.save_json(SESSION_FILE, saved(**changes))

    def cached(self, items):
        return {"items": items, "updated_at": NOW}

    def run_cli(self, argv, replies=(), transport=None, open_browser=None, home=None, stdin=None, pause=None):
        transport = transport or support.Replies(list(replies))
        out, err, stdin = io.StringIO(), io.StringIO(), stdin if stdin is not None else io.StringIO()
        code = cli.main(argv, stdin=stdin, stdout=out, stderr=err, home=(home or self.home).path, transport=transport,
                        clock=lambda: NOW, open_browser=open_browser, pause=pause)
        return out.getvalue(), err.getvalue(), code, transport

    def run_json(self, argv, replies=(), **options):
        text, err, code, transport = self.run_cli(argv, replies, **options)
        return json.loads(text), code, transport

    def other_machine(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Home(temporary.name)


class StatusTest(CliCase):
    def test_without_login_reports_it_and_touches_nothing(self):
        data, code, transport = self.run_json(["status"])
        self.assertEqual((data, code, transport.calls), ({"ok": True, "logged_in": False}, 0, []))

    def test_unusable_or_revoked_session_counts_as_not_logged_in_and_says_why(self):
        for changes in ({"revoked": True}, {"main": {"access_token": "", "refresh_token": "x"}}, {"cookies": "broken"}):
            with self.subTest(changes=changes):
                self.sign_in(**changes)
                data, code, transport = self.run_json(["status"])
                self.assertEqual((data["ok"], data["logged_in"], code, transport.calls), (True, False, 0, []))
                self.assertTrue(data["reason"])

    def test_saved_login_is_summarised_without_touching_the_network(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        data, code, transport = self.run_json(["status"])
        self.assertEqual((data, code, transport.calls), ({
            "ok": True, "logged_in": True, "expires_at": "2027-01-16 16:00", "days_left": 1,
            "identity_valid_to": "2027-05-15 16:00", "vehicles": 1}, 0, []))

    def test_login_of_unknown_length_has_no_expiry_and_no_day_count(self):
        self.home.save_json(IDENTITY_FILE, make_identity(valid_to=None).to_json())
        self.sign_in(main={"access_token": "fake-main-token", "refresh_token": "x", "expires_at": None})
        data, code, _ = self.run_json(["status"])
        self.assertEqual((data["logged_in"], data["expires_at"], data["days_left"], data["identity_valid_to"], code),
                         (True, None, None, None, 0))

    def test_login_whose_signing_identity_is_gone_says_why(self):
        self.sign_in()
        self.home.delete(IDENTITY_FILE)
        data, code, transport = self.run_json(["status"])
        self.assertEqual((data["logged_in"], code, transport.calls), (False, 0, []))
        self.assertIn("重新登录", data["reason"])

    def test_check_makes_exactly_one_request_when_the_login_still_works(self):
        self.sign_in()
        data, code, transport = self.run_json(["status", "--check"], [MESSAGE_TOKEN])
        self.assertEqual((data["ok"], data["logged_in"], data["checked"], code), (True, True, True, 0))
        self.assertEqual([path_of(call) for call in transport.calls], ["/api/auth"])

    def test_check_reports_when_the_login_is_no_longer_accepted(self):
        for outcome, status, expected in ((reply({"error": "invalid_grant"}), "login_required", 3), (reply(status=500), "upstream", 6)):
            with self.subTest(status=status):
                self.sign_in()
                data, code, transport = self.run_json(["status", "--check"], [outcome])
                self.assertEqual((data["ok"], data["status"], code), (False, status, expected))
                if status == "login_required":
                    self.assertEqual(data["next"], "lix login")
                self.assertEqual(len(transport.calls), 1)

    def test_check_without_a_login_asks_for_one(self):
        data, code, transport = self.run_json(["status", "--check"])
        self.assertEqual((data["status"], code, data["next"], transport.calls), ("login_required", 3, "lix login", []))


class VehiclesTest(CliCase):
    def test_vehicles_lists_plate_nickname_vin_and_key_role(self):
        self.sign_in()
        data, code, transport = self.run_json(["vehicles"], [LIST_TOKEN, reply(BASIC_PAGE)])
        self.assertEqual((data, code), ({"ok": True, "count": 3, "vehicles": [
            {"index": 1, "plate": "假A00000", "nickname": "假车一", "vin": FAKE_VIN, "key_role": "primary"},
            {"index": 2, "plate": "未登记", "nickname": "假车二别名", "vin": FAKE_VIN_2, "key_role": "shared"},
            {"index": 3, "plate": "假B11111", "nickname": "假车三", "vin": FAKE_VIN_3, "key_role": "shared"}]}, 0))
        self.assertEqual(self.home.load_json(SESSION_FILE)["vehicles"]["items"][0], CAR_1)

    def test_vehicles_fallback_notes_missing_key_role(self):
        self.sign_in()
        data, code, _ = self.run_json(["vehicles"], [LIST_TOKEN, reply(status=500), CHARGE_TOKEN, reply(PLATE_PAGE)])
        self.assertEqual((code, data["count"]), (0, 3))
        self.assertTrue(all(item["key_role"] == "unknown" for item in data["vehicles"]))
        self.assertIn("角色", data["note"])

    def test_vehicles_uses_the_cache_unless_asked_to_refresh(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        data, code, transport = self.run_json(["vehicles"])
        self.assertEqual((data["count"], transport.calls), (1, []))
        data, code, transport = self.run_json(["vehicles", "--refresh"], [LIST_TOKEN, reply({"data": []})])
        self.assertEqual((data["count"], len(transport.calls)), (0, 2))

    def test_vehicles_needs_a_login(self):
        data, code, transport = self.run_json(["vehicles"])
        self.assertEqual((data["status"], code, data["next"], transport.calls), ("login_required", 3, "lix login", []))


class FeedbackTest(CliCase):
    def test_default_query_returns_today_with_the_cross_midnight_trip_for_one_car(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        trip = [notice(at(15, "08:30"), "早高峰的假反馈"), notice(at(15, "00:12"), "刚过午夜"), notice(at(14, "23:40"), "午夜前的假反馈")]
        data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN, page(trip)])
        self.assertEqual(code, 0)
        self.assertEqual(data, {
            "ok": True, "generated_at": "2027-01-15 16:00", "timezone": "Asia/Shanghai",
            "range": {"from": "2027-01-15 00:00", "to": "2027-01-15 16:00", "kind": "today", "merged": True},
            "complete": True, "count": 3, "vehicle": CAR_1,
            "vehicle_annotation": {"source": "default_primary", "from_notification": False},
            "records": [{"vin": FAKE_VIN, "time": "2027-01-15 08:30", "content": "早高峰的假反馈"},
                        {"vin": FAKE_VIN, "time": "2027-01-15 00:12", "content": "刚过午夜"},
                        {"vin": FAKE_VIN, "time": "2027-01-14 23:40", "content": "午夜前的假反馈"}],
            "note": cli.ANNOTATION_SINGLE_NOTE})
        # 缓存有效时只换一次票、取一页通知。
        self.assertEqual([(call[0], path_of(call)) for call in transport.calls], [("POST", "/api/auth"), ("GET", "/mms-api/v1-0/message")])

    def test_one_primary_and_multiple_shared_vehicles_auto_annotates_primary_without_blocking(self):
        self.sign_in(vehicles=self.cached(THREE_CARS))
        data, code, transport = self.run_json(["feedback", "--date", "2027-01-14"], [MESSAGE_TOKEN, page([notice(at(14, "10:00"), "假反馈内容")])])
        self.assertEqual(code, 0)
        self.assertEqual(data["vehicle"], CAR_1)
        self.assertEqual(data["vehicle_annotation"], {"source": "default_primary", "from_notification": False})
        self.assertEqual(data["records"], [{"vin": FAKE_VIN, "time": "2027-01-14 10:00", "content": "假反馈内容"}])
        self.assertNotIn("vehicle_choice", data)
        self.assertIn("主钥匙", data["note"])
        self.assertIn("不带车辆信息", data["note"])
        self.assertEqual([path_of(call) for call in transport.calls], ["/api/auth", "/mms-api/v1-0/message"])

    def test_multiple_primary_vehicles_returns_records_first_with_null_vin_and_pending_choice(self):
        self.sign_in(vehicles=self.cached(TWO_PRIMARY_CARS))
        argv = ["feedback", "--from", "2027-01-15 06:30", "--to", "2027-01-15 08:30", "--oldest-first"]
        data, code, transport = self.run_json(argv, [MESSAGE_TOKEN, page([notice(at(15, "08:00"), "主车待选时的反馈")])])
        self.assertEqual((data["ok"], code, data["count"]), (True, 0, 1))
        self.assertIsNone(data["vehicle"])
        self.assertEqual(data["records"], [{"vin": None, "time": "2027-01-15 08:00", "content": "主车待选时的反馈"}])
        self.assertEqual(data["vehicle_annotation"], {
            "source": "unresolved", "from_notification": False, "reason": "multiple_primary_vehicles"})
        self.assertEqual(data["vehicle_choice"]["status"], "vehicle_required")
        self.assertEqual(data["vehicle_choice"]["reason"], "multiple_primary_vehicles")
        self.assertEqual([item["key_role"] for item in data["vehicle_choice"]["vehicles"]], ["primary", "primary", "shared"])
        self.assertEqual(data["vehicle_choice"]["next"],
                         'lix feedback --from "2027-01-15 06:30" --to "2027-01-15 08:30" --oldest-first --plate <车牌>')
        self.assertIn("不带车辆信息", data["note"])
        self.assertEqual([path_of(call) for call in transport.calls], ["/api/auth", "/mms-api/v1-0/message"])

    def test_only_shared_vehicles_or_fallback_without_roles_returns_records_without_inferring_ownership(self):
        self.sign_in(vehicles=self.cached([CAR_2, CAR_3]))
        data, code, _ = self.run_json(["feedback"], [MESSAGE_TOKEN, page([notice(at(15, "08:00"))])])
        self.assertEqual((code, data["vehicle"], data["records"][0]["vin"], data["vehicle_choice"]["reason"]),
                         (0, None, None, "no_primary_vehicle"))

        # 退回到车牌接口时不含可靠角色字段：照常返回记录，明确暴露限制。
        self.sign_in()
        data, code, _ = self.run_json(["feedback"], [
            MESSAGE_TOKEN, page([notice(at(15, "08:00"))]), LIST_TOKEN, reply(status=500), CHARGE_TOKEN, reply(PLATE_PAGE)])
        self.assertEqual((code, data["vehicle"], data["records"][0]["vin"], data["vehicle_choice"]["reason"]),
                         (0, None, None, "role_unavailable"))
        self.assertIn("角色", data["note"])

    def test_several_cars_with_no_records_does_not_ask(self):
        self.sign_in(vehicles=self.cached(TWO_PRIMARY_CARS))
        data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN, page([notice(at(13, "10:00"))])])
        self.assertEqual((code, data["count"], data["vehicle"], data["records"]), (0, 0, None, []))
        self.assertEqual(data["vehicle_annotation"], {"source": "none", "from_notification": False})
        self.assertNotIn("vehicle_choice", data)
        self.assertEqual([path_of(call) for call in transport.calls], ["/api/auth", "/mms-api/v1-0/message"])

    def test_naming_the_plate_overrides_default_and_notes_query_annotation(self):
        self.sign_in()
        trip = [notice(at(15, "08:30"), "第三辆车的假反馈")]
        data, code, transport = self.run_json(["feedback", "--plate", "假b·11111"],
                                              [MESSAGE_TOKEN, page(trip), LIST_TOKEN, reply(BASIC_PAGE)])
        self.assertEqual((code, data["vehicle"], data["records"]),
                         (0, {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "假车三", "key_role": "shared"},
                          [{"vin": FAKE_VIN_3, "time": "2027-01-15 08:30", "content": "第三辆车的假反馈"}]))
        self.assertEqual(data["vehicle_annotation"], {"source": "explicit", "from_notification": False})
        self.assertIn("指定车辆标注", data["note"])
        self.assertEqual([path_of(call) for call in transport.calls],
                         ["/api/auth", "/mms-api/v1-0/message", "/api/auth", "/saos-vehicle-api/v2-0/vehicles/basics"])

    def test_naming_the_vin_skips_the_vehicle_list(self):
        self.sign_in()
        data, code, transport = self.run_json(["feedback", "--vin", FAKE_VIN_2.lower()], [MESSAGE_TOKEN, page([notice(at(15, "08:30"))])])
        self.assertEqual((code, data["vehicle"], data["records"][0]["vin"]),
                         (0, {"vin": FAKE_VIN_2, "plate": "", "nickname": "", "key_role": "unknown"}, FAKE_VIN_2))
        self.assertEqual(data["vehicle_annotation"], {"source": "explicit", "from_notification": False})
        self.assertEqual(len(transport.calls), 2)

    def test_malformed_vin_is_a_usage_error_before_network(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        for vin in ("SHORT", FAKE_VIN[:-1] + "I", FAKE_VIN + "0"):
            with self.subTest(vin=vin):
                data, code, transport = self.run_json(["feedback", "--vin", vin], [MESSAGE_TOKEN, page([notice(at(15, "08:30"))])])
                self.assertEqual((data["status"], code, len(transport.calls)), ("usage", 2, 0))
                self.assertIn("车架号", data["message"])

    def test_unknown_plate_is_reported_with_the_list(self):
        self.sign_in(vehicles=self.cached(THREE_CARS))
        data, code, transport = self.run_json(["feedback", "--plate", "假Z99999"], [MESSAGE_TOKEN, page([notice(at(15, "08:30"))])])
        self.assertEqual((data["status"], code, len(data["vehicles"]), data["count"]), ("vehicle_required", 4, 3, 1))
        self.assertEqual(data["next"], "lix feedback --plate <车牌>")
        # 即使这段时间没有记录，显式拼错的车牌也会报错，不会静默当成“没有记录”。
        data, code, _ = self.run_json(["feedback", "--plate", "假Z99999"], [MESSAGE_TOKEN, page([])])
        self.assertEqual((data["status"], code, data["count"]), ("vehicle_required", 4, 0))
        # 显式指定有效车牌且无记录时正常返回 0 条并带上标注车辆。
        data, code, _ = self.run_json(["feedback", "--plate", "假A00000"], [MESSAGE_TOKEN, page([])])
        self.assertEqual((code, data["count"], data["vehicle"], data["vehicle_annotation"]),
                         (0, 0, CAR_1, {"source": "explicit", "from_notification": False}))

    def test_range_and_order_options_are_passed_through(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        items = [notice(at(15, "08:00"), "新的"), notice(at(15, "07:00"), "旧的"), notice(at(14, "20:00"), "更早的")]
        data, code, _ = self.run_json(["feedback", "--from", "2027-01-15 06:30", "--to", "2027-01-15 08:30", "--oldest-first"], [MESSAGE_TOKEN, page(items)])
        self.assertEqual((data["range"], [record["content"] for record in data["records"]]),
                         ({"from": "2027-01-15 06:30", "to": "2027-01-15 08:30", "kind": "range", "merged": False}, ["旧的", "新的"]))
        data, code, _ = self.run_json(["feedback", "--no-merge"], [MESSAGE_TOKEN, page(items)])
        self.assertEqual((data["range"]["merged"], [record["content"] for record in data["records"]]), (False, ["新的", "旧的"]))

    def test_plain_text_output_lists_entries_without_markdown_tables(self):
        self.sign_in(vehicles=self.cached(TWO_PRIMARY_CARS))
        items = [notice(at(15, "08:30"), "第一行\n第二行"), notice(at(15, "07:00"), "第二条")]
        text, err, code, _ = self.run_cli(["feedback", "--format", "text"], [MESSAGE_TOKEN, page(items)])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("理想 AD 反馈记录", text)
        self.assertIn("车辆：未标注", text)
        self.assertIn("1. 2027-01-15 08:30\n   第一行\n   第二行", text)
        self.assertIn("2. 2027-01-15 07:00\n   第二条", text)
        self.assertNotIn("| --- |", text)
        self.assertIn("候选车辆", text)
        self.assertIn("后续命令：lix feedback --format text --plate <车牌>", text)
        self.assertIn("注：", text)

    def test_markdown_output_is_ready_to_show(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        items = [notice(at(15, "08:30"), "带竖线|和\n换行的假反馈"), notice(at(15, "07:00"), "第二条"),
                 notice(at(15, "06:00"), "本来就写着\\|的假反馈")]
        text, err, code, _ = self.run_cli(["feedback", "--format", "markdown"], [MESSAGE_TOKEN, page(items)])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("# 理想 AD 反馈记录", text)
        self.assertEqual(text.splitlines()[2], "车辆：假A00000（假车一）· VIN " + FAKE_VIN + "（主钥匙，默认标注）")
        self.assertIn("2027-01-15 00:00 至 2027-01-15 16:00", text)
        self.assertIn("| 2027-01-15 08:30 | 带竖线\\|和<br>换行的假反馈 |", text)
        self.assertIn("| 2027-01-15 07:00 | 第二条 |", text)
        self.assertIn("| 2027-01-15 06:00 | 本来就写着\\\\\\|的假反馈 |", text)
        self.assertIn("共 3 条，最新在前。", text)
        self.assertIn("注：" + cli.ANNOTATION_SINGLE_NOTE, text)
        with self.assertRaises(ValueError):
            json.loads(text)

    def test_markdown_without_a_nickname_or_with_the_oldest_first_option(self):
        self.sign_in(vehicles=self.cached([{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "", "key_role": "primary"}]))
        items = [notice(at(15, "08:30"), "新的"), notice(at(15, "07:00"), "旧的")]
        text, _, code, _ = self.run_cli(["feedback", "--format", "markdown", "--oldest-first"], [MESSAGE_TOKEN, page(items)])
        self.assertEqual(code, 0)
        self.assertEqual(text.splitlines()[2], "车辆：假A00000 · VIN " + FAKE_VIN + "（主钥匙，默认标注）")
        self.assertIn("共 2 条，最早在前。", text)
        self.assertLess(text.index("| 2027-01-15 07:00 | 旧的 |"), text.index("| 2027-01-15 08:30 | 新的 |"))

    def test_markdown_for_nothing_found_or_no_vehicle_says_so(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        text, _, code, _ = self.run_cli(["feedback", "--format", "markdown"], [MESSAGE_TOKEN, page([])])
        self.assertEqual(code, 0)
        self.assertIn("没有 AD 反馈记录", text)
        self.sign_in()
        text, _, code, _ = self.run_cli(["feedback", "--format", "markdown"],
                                        [MESSAGE_TOKEN, page([notice(at(15, "08:30"))]), LIST_TOKEN, reply(status=500), CHARGE_TOKEN, reply(status=500)])
        self.assertEqual(code, 0)
        self.assertIn("车辆：未标注", text)
        self.assertIn("| 2027-01-15 08:30 | 假反馈正文 |", text)
        self.assertIn("注：" + cli.VEHICLES_NOTE, text)

    def test_unavailable_vehicle_list_does_not_hide_the_records(self):
        self.sign_in()
        data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN, page([notice(at(15, "08:30"))]),
                                                             LIST_TOKEN, reply(status=500), CHARGE_TOKEN, reply(status=500)])
        self.assertEqual(code, 0)
        self.assertEqual((data["vehicle"], data["records"][0]["vin"], data["count"]), (None, None, 1))
        self.assertEqual(data["vehicle_annotation"], {"source": "unresolved", "from_notification": False, "reason": "vehicles_unavailable"})
        self.assertIn("--vin", data["note"])

    def test_account_without_vehicles_still_lists_the_records(self):
        self.sign_in()
        data, code, _ = self.run_json(["feedback"], [MESSAGE_TOKEN, page([notice(at(15, "08:30"))]), LIST_TOKEN, reply({"data": []})])
        self.assertEqual((code, data["vehicle"], data["count"]), (0, None, 1))
        self.assertIn("没有车辆", data["note"])

    def test_page_limit_is_told_to_the_caller(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        pages = [page([notice(at(15, "15:00") - timedelta(minutes=5 * (50 * number + row)), "连续的第 %d 条" % row) for row in range(50)], 99)
                 for number in range(config.MAX_PAGES)]
        data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN] + pages)
        self.assertEqual((code, data["complete"], data["count"], len(transport.calls)), (0, False, config.MAX_PAGES * 50, config.MAX_PAGES + 1))
        self.assertIn("可能不全", data["note"])

    def test_rate_limit_stops_with_the_wait_time(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN, reply(status=429, headers={"Retry-After": "45"})])
        self.assertEqual((data["status"], code, data["retry_after"], len(transport.calls)), ("rate_limited", 5, 45, 2))

    def test_feedback_needs_a_login(self):
        data, code, transport = self.run_json(["feedback"])
        self.assertEqual((data["status"], code, transport.calls), ("login_required", 3, []))

    def test_feedback_only_ever_reads(self):
        self.sign_in()
        _, _, _, transport = self.run_cli(["feedback", "--plate", "假A00000"], [MESSAGE_TOKEN, page([notice(at(15, "08:30"))]), LIST_TOKEN, reply(BASIC_PAGE)])
        business = [call for call in transport.calls if "api-app.lixiang.com" in call[1]]
        self.assertEqual([call[0] for call in business], ["GET", "GET"])

    def test_bad_arguments_are_usage_errors(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        for argv in (["feedback", "--date", "2027-01-14", "--from", "2027-01-15"], ["feedback", "--to", "2027-01-15 08:00"],
                     ["feedback", "--from", "昨天"], ["feedback", "--date", "2027-01-14 10:00"], ["feedback", "--to", "2027-01-14"],
                     ["feedback", "--plate", "假A00000", "--vin", FAKE_VIN], ["feedback", "--format", "csv"],
                     ["no-such-command"], []):
            with self.subTest(argv=argv):
                data, code, transport = self.run_json(argv, [MESSAGE_TOKEN, page([])])
                self.assertEqual((data["ok"], data["status"], code, transport.calls), (False, "usage", 2, []))


class NetworkHiccupsTest(CliCase):
    """云主机上网络会偶发断开：查询要能扛过去；扛不过去时要说清楚卡在哪一步、接下来能不能重新运行。"""

    def setUp(self):
        super().setUp()
        self.sign_in(vehicles=self.cached([CAR_1]))
        self.pauses = []                       # 重发之前的等待：测试里不真的等，只记下本来要等多久

    def run_cli(self, argv, replies=(), **options):
        return super().run_cli(argv, replies, pause=self.pauses.append, **options)

    def test_feedback_survives_a_dropped_request_without_making_a_fuss(self):
        data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN, http.NetworkError("reset"), page([notice(at(15, "08:30"))])])
        self.assertEqual((data["ok"], data["count"], code), (True, 1, 0))
        self.assertEqual([path_of(call) for call in transport.calls],
                         ["/api/auth", "/mms-api/v1-0/message", "/mms-api/v1-0/message"])
        self.assertEqual(self.pauses, [1.0])

    def test_when_the_network_stays_down_the_error_names_the_step_and_says_it_is_safe_to_run_again(self):
        dropped = http.NetworkError("timeout")
        data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN] + [dropped] * 3)   # 换票成功，通知这一页三次都没取到
        self.assertEqual(data, {"ok": False, "status": "upstream", "retryable": True, "stage": "feedback.page", "page": 1, "reason": "timeout",
                                "message": "通知列表第 1 页没有完成：连接超时。已自动重试 2 次，仍未成功；稍后重新运行是安全的。"})
        self.assertEqual((code, len(transport.calls), self.pauses), (6, 4, [1.0, 4.0]))

    def test_check_names_the_exchange_when_it_never_completes(self):
        data, code, transport = self.run_json(["status", "--check"], [http.NetworkError("tls")] * 3)
        self.assertEqual((data, code), ({"ok": False, "status": "upstream", "retryable": True, "stage": "auth.token", "reason": "tls",
                                         "message": "换票请求没有完成：安全连接没有建立起来。已自动重试 2 次，仍未成功；稍后重新运行是安全的。"}, 6))
        self.assertEqual(len(transport.calls), 3)

    def test_official_refusals_still_stop_at_once(self):
        for outcome in (reply(status=429, headers={"Retry-After": "30"}), reply(status=500), reply(status=403)):
            with self.subTest(outcome=outcome[:1]):
                data, code, transport = self.run_json(["feedback"], [MESSAGE_TOKEN, outcome])
                self.assertEqual((data["status"], code), ("rate_limited" if outcome[0] == 429 else "upstream", 5 if outcome[0] == 429 else 6))
                self.assertNotIn("retryable", data)
                self.assertEqual(len(transport.calls), 2)
        self.assertEqual(self.pauses, [])

    def test_verbose_log_lists_every_attempt(self):
        _, err, code, _ = self.run_cli(["feedback", "--verbose"], [MESSAGE_TOKEN, http.NetworkError("reset"), page([])])
        self.assertEqual(code, 0)
        self.assertEqual([line.split(" ", 1)[1] for line in err.strip().splitlines()], [
            "id.lixiang.com/api/auth 200",
            "api-app.lixiang.com/mms-api/v1-0/message 网络没有完成（reset）",
            "api-app.lixiang.com/mms-api/v1-0/message 200"])


class LoginTest(CliCase):
    def login_command(self, replies=(), argv=("login", "--port", "0")):
        """在后台线程里运行 lix login，等它“打开浏览器”。页面地址和后台结果都记在返回的对象上。"""
        transport = support.Replies(list(replies))
        launch = SimpleNamespace(transport=transport, url=None, result=None, error=None)
        opened = threading.Event()

        def run():
            out = io.StringIO()
            try:
                code = cli.main(list(argv), stdout=out, stderr=io.StringIO(), home=self.home.path, transport=transport,
                                clock=lambda: NOW, open_browser=lambda url: setattr(launch, "url", url) or opened.set() or True)
                launch.result = (json.loads(out.getvalue()), code)
            except BaseException as error:
                launch.error = error
        launch.thread = threading.Thread(target=run, daemon=True)
        launch.thread.start()
        self.assertTrue(opened.wait(5), "lix login 没有打开浏览器" + ("" if launch.error is None else "：" + repr(launch.error)))
        return launch

    def test_login_without_a_browser_says_so_without_waiting(self):
        data, code, transport = self.run_json(["login"], open_browser=lambda url: False)
        self.assertEqual((data["status"], code, transport.calls), ("browser_unavailable", 6, []))
        # 指的是“本机登录、页面上复制、这里导入”这条路。对话式登录只是备选，不出现在 next 里：
        # 没有浏览器的新环境里它多半一上来就要求人机验证。
        self.assertEqual(data["next"], "lix import")
        self.assertIn("复制", data["message"])
        self.assertIn("lix import", data["message"])
        self.assertIsNone(self.home.load_json(SESSION_FILE))

    def test_login_when_already_logged_in_does_not_start_a_second_one(self):
        self.sign_in()
        opened = []
        data, code, transport = self.run_json(["login"], open_browser=lambda url: opened.append(url) or True)
        self.assertEqual((data, code, opened, transport.calls), (
            {"ok": True, "logged_in": True, "already_logged_in": True, "expires_at": "2027-01-16 16:00", "days_left": 1,
             "note": "这台机器上已经保存着登录，所以没有重新登录。要换账号，请先运行 lix logout。"}, 0, [], []))

    def test_login_through_the_command_line_saves_the_session(self):
        launch = self.login_command()
        launch.transport.items.extend(login_replies(launch.transport))
        browser = Browser()
        browser.call(launch.url)
        self.assertEqual(browser.json(launch.url + "/start", {"phone": FAKE_PHONE}), (200, SMS_SENT))
        # 页面拿到的结果是登录完成，命令行的输出里不带那段可以复制的登录文本（它只出现在页面上，或 lix export 的输出里）。
        self.assertEqual(browser.json(launch.url + "/code", {"code": FAKE_CODE})[1]["status"], "complete")
        launch.thread.join(5)
        if launch.error is not None:
            raise launch.error
        self.assertEqual(launch.result, ({"ok": True, "logged_in": True, "expires_at": "2027-04-15 16:00", "days_left": 90,
                                          "next": "lix feedback"}, 0))
        self.assertEqual(self.home.load_json(SESSION_FILE)["main"]["access_token"], MAIN_TOKEN)
        # 登录之后，status 不联网就能读出这份登录。
        data, code, transport = self.run_json(["status"])
        self.assertEqual((data["logged_in"], data["expires_at"], transport.calls), (True, "2027-04-15 16:00", []))

    def test_login_refuses_a_port_that_cannot_be_used(self):
        for port in ("70000", "abc", "-1"):
            with self.subTest(port=port):
                data, code, transport = self.run_json(["login", "--port", port], open_browser=lambda url: False)
                self.assertEqual((data["status"], code, transport.calls), ("usage", 2, []))


class LoginByTextTest(CliCase):
    def begun(self):
        data, code, asked = self.run_json(["login", "--phone", FAKE_PHONE], transport=support.Replies(setup_replies(first=SSO)))
        self.assertEqual((data, code), ({"ok": True, "status": "sms_sent", "retry_after": 60, "expires_in": 600,
                                         "next": "lix login --code <六位验证码>"}, 0))
        return asked

    def test_asking_for_a_sms_and_then_giving_the_code_logs_in(self):
        asked = self.begun()
        later = support.Replies([reply({"challenge_token": "fake-sms-proof"}), reply(), oauth_callback(asked), token_reply()])
        data, code, _ = self.run_json(["login", "--code", FAKE_CODE], transport=later)
        self.assertEqual((data, code), ({"ok": True, "logged_in": True, "expires_at": "2027-04-15 16:00", "days_left": 90,
                                         "next": "lix feedback"}, 0))
        self.assertEqual(self.home.load_json(SESSION_FILE)["main"]["access_token"], MAIN_TOKEN)
        self.assertIsNone(self.home.load_json(PENDING_FILE))

    def test_wrong_code_is_asked_again_and_a_captcha_stops_with_the_other_way(self):
        asked = self.begun()
        data, code, _ = self.run_json(["login", "--code", "111111"], transport=support.Replies([reply(status=400)]))
        self.assertEqual((data["status"], code, data["next"]), ("code_rejected", 2, "lix login --code <六位验证码>"))
        self.assertNotIn("111111", json.dumps(data))
        data, code, _ = self.run_json(["login", "--code", FAKE_CODE], transport=support.Replies([reply(CAPTCHA)]))
        self.assertEqual((data["status"], code, data["next"]), ("captcha_required", 7, "lix import"))
        self.assertIn("复制", data["message"])
        self.assertEqual((self.home.load_json(PENDING_FILE), self.home.load_json(SESSION_FILE)), (None, None))

    def test_code_without_an_ongoing_login_or_a_bad_phone_is_a_usage_error(self):
        for argv in (["login", "--code", FAKE_CODE], ["login", "--phone", "not-a-phone"], ["login", "--phone", FAKE_PHONE, "--code", FAKE_CODE],
                     ["login", "--phone", FAKE_PHONE, "--port", "9000"], ["login", "--code", "12ab56"]):
            with self.subTest(argv=argv):
                data, code, transport = self.run_json(argv)
                self.assertEqual((data["status"], code, transport.calls), ("usage", 2, []))

    def test_status_shows_an_ongoing_login(self):
        self.begun()
        data, code, _ = self.run_json(["status"])
        self.assertEqual((data["logged_in"], data["pending_login"], code), (False, {"status": "sms_sent", "expires_in": 600}, 0))


class ExportImportTest(CliCase):
    def export(self):
        self.sign_in()
        text, err, code, transport = self.run_cli(["export"])
        self.assertEqual((code, transport.calls), (0, []))
        self.assertIn("凭据", err)
        return text

    def test_export_prints_the_text_itself_so_it_can_be_copied(self):
        text = self.export()
        self.assertTrue(text.startswith("LIX1."))
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn('"ok"', text)                        # 不是 JSON，整段就是要复制的内容
        session_data, identity = transfer.decode(text)
        self.assertEqual((session_data["main"]["access_token"], identity["device_id"]), (MAIN_TOKEN, "0" * 32))
        # 文本里是压缩编码之后的内容，令牌、Cookie 和手机号都不以原样出现。
        for secret in (MAIN_TOKEN, "fake-refresh-token", "fake-sso", FAKE_PHONE):
            self.assertNotIn(secret, text)

    def test_export_needs_a_login(self):
        data, code, transport = self.run_json(["export"])
        self.assertEqual((data["status"], code, transport.calls), ("login_required", 3, []))

    def test_import_takes_pasted_text_or_stdin_and_never_touches_the_network(self):
        text = self.export()
        target = self.other_machine()
        data, code, transport = self.run_json(["import", "--text", text], home=target)
        self.assertEqual((data, code, transport.calls), ({"ok": True, "logged_in": True, "imported": True, "expires_at": "2027-01-16 16:00",
                                                          "days_left": 1, "next": "lix feedback"}, 0, []))
        self.assertEqual(target.load_json(SESSION_FILE)["main"]["access_token"], MAIN_TOKEN)
        second = self.other_machine()
        data, code, transport = self.run_json(["import"], home=second, stdin=io.StringIO("  " + text + "\n"))
        self.assertEqual((data["imported"], code, transport.calls), (True, 0, []))

    def test_import_refuses_to_replace_a_login_unless_told_to(self):
        text = self.export()
        data, code, _ = self.run_json(["import", "--text", text])
        self.assertEqual((data["status"], code, data["next"]), ("usage", 2, "lix import --replace"))
        self.assertEqual(self.home.load_json(SESSION_FILE)["main"]["access_token"], MAIN_TOKEN)
        self.sign_in(main={"access_token": "fake-older", "refresh_token": "x", "expires_at": None})
        data, code, _ = self.run_json(["import", "--text", text, "--replace"])
        self.assertEqual((data["imported"], code), (True, 0))
        self.assertEqual(self.home.load_json(SESSION_FILE)["main"]["access_token"], MAIN_TOKEN)

    def test_import_of_damaged_or_foreign_text_explains_and_writes_nothing(self):
        text = self.export()
        target = self.other_machine()
        head = text[:-20].rstrip()
        changed = head[:-1] + ("B" if head[-1] != "B" else "C") + text[-20:]
        for damaged, word in ((text[:-20], "不完整"), (changed, "不完整"), ("hello", "不是 lix 导出")):
            with self.subTest(word=word, length=len(damaged)):
                data, code, _ = self.run_json(["import", "--text", damaged], home=target)
                self.assertEqual((data["ok"], data["status"], code), (False, "usage", 2))
                self.assertIn(word, data["message"])
                self.assertEqual((target.load_json(SESSION_FILE), target.load_json(IDENTITY_FILE)), (None, None))

    def test_import_without_any_text_says_how_to_give_it(self):
        data, code, _ = self.run_json(["import"])
        self.assertEqual((data["status"], code), ("usage", 2))
        self.assertIn("--text", data["message"])


class PortabilityTest(CliCase):
    def test_output_is_utf8_even_when_the_console_defaults_to_another_encoding(self):
        # Windows 中文系统的控制台和管道默认是 GBK：反馈正文里的一个表情符号就会让输出报错。统一按 UTF-8 输出。
        self.sign_in(vehicles=self.cached([{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车\U0001F697", "key_role": "primary"}]))
        raw, errors = io.BytesIO(), io.BytesIO()
        console, log = io.TextIOWrapper(raw, encoding="cp936"), io.TextIOWrapper(errors, encoding="cp936")
        code = cli.main(["vehicles"], stdout=console, stderr=log, home=self.home.path, transport=support.Replies(), clock=lambda: NOW)
        console.flush()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(raw.getvalue().decode("utf-8"))["vehicles"][0]["nickname"], "假车\U0001F697")
        log.flush()
        self.assertEqual(errors.getvalue(), b"")

    def test_old_python_gets_a_plain_message(self):
        scripts = pathlib.Path(__file__).resolve().parents[1] / "scripts"
        fake = ("import collections, sys; sys.version_info = collections.namedtuple('V', 'major minor micro releaselevel serial')"
                "(3, 8, 10, 'final', 0); sys.path.insert(0, %r); import lix" % str(scripts))
        done = subprocess.run([sys.executable, "-c", fake], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertIn("Python 3.9", done.stderr)
        self.assertIn("3.8.10", done.stderr)


class LogoutTest(CliCase):
    def test_logout_removes_the_saved_login_and_pending_login(self):
        self.sign_in()
        self.home.save_json(PENDING_FILE, {"x": 1})
        data, code, transport = self.run_json(["logout"])
        self.assertEqual((data, code, transport.calls), ({"ok": True, "logged_out": True,
                                                          "note": "只删除了这台机器上保存的登录，没有向官方服务器注销。"}, 0, []))
        self.assertEqual((self.home.load_json(SESSION_FILE), self.home.load_json(PENDING_FILE)), (None, None))
        self.assertIsNotNone(self.home.load_json(IDENTITY_FILE))
        data, code, _ = self.run_json(["logout"])
        self.assertEqual((data["logged_out"], code), (True, 0))


class RobustnessTest(CliCase):
    def test_unexpected_error_is_reported_without_its_details(self):
        def explode(method, url, headers, body):
            raise RuntimeError("private-upstream-detail")
        self.sign_in(vehicles=self.cached([CAR_1]))
        text, err, code, _ = self.run_cli(["feedback"], transport=explode)
        data = json.loads(text)
        self.assertEqual((data["ok"], data["status"], code), (False, "error", 6))
        self.assertIn("RuntimeError", data["message"])
        self.assertNotIn("private-upstream-detail", text + err)
        text, err, code, _ = self.run_cli(["feedback", "--verbose"], transport=explode)
        self.assertEqual(code, 6)
        self.assertIn("private-upstream-detail", err)      # 排错时才给调用方看调用栈

    def test_verbose_lists_each_request_without_its_secrets(self):
        self.sign_in(vehicles=self.cached([CAR_1]))
        first = reply({"access_token": "fake-message-token"}, status=300, headers={"Set-Cookie": "private-cookie-detail=1; Secure"})
        text, err, code, transport = self.run_cli(["feedback", "--verbose"], [first, page([notice(at(15, "08:30"))])])
        self.assertEqual(code, 0)
        self.assertEqual(err.splitlines(), ["POST id.lixiang.com/api/auth 300", "GET api-app.lixiang.com/mms-api/v1-0/message 200"])
        for secret in ("private-cookie-detail", "fake-main-token", "fake-sso", "fake-message-token"):
            self.assertNotIn(secret, err)
        text, err, code, _ = self.run_cli(["feedback"], [first, page([notice(at(15, "08:30"))])])
        self.assertEqual((code, err), (0, ""))

    def test_verbose_hides_the_login_challenge_id(self):
        out = io.StringIO()
        transport = cli._Logging(lambda method, url, headers, body: reply(), out)
        transport("POST", "https://id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/private-challenge-id", {}, b"a=b")
        transport("POST", "https://id.lixiang.com/api/challenge", {}, b"a=b")
        transport("GET", "https://id.lixiang.com/api/session", {}, b"")
        self.assertEqual(out.getvalue().splitlines(), [
            "POST id.lixiang.com/api/challenge/li_user%3Alivis%3Amfa_verify/… 200",
            "POST id.lixiang.com/api/challenge 200",
            "GET id.lixiang.com/api/session 200"])

    def test_version(self):
        data, code, _ = self.run_json(["--version"])
        self.assertEqual((data, code), ({"ok": True, "version": cli.VERSION}, 0))

    def test_ctrl_c_is_reported_as_cancelled(self):
        def interrupt(method, url, headers, body):
            raise KeyboardInterrupt
        self.sign_in(vehicles=self.cached([CAR_1]))
        text, err, code, _ = self.run_cli(["feedback"], transport=interrupt)
        self.assertEqual((json.loads(text), code, err), ({"ok": False, "status": "cancelled", "message": "已取消。"}, 130, ""))


if __name__ == "__main__":
    unittest.main()
