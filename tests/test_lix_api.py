"""读接口：通知列表的一页、车辆列表（车牌、昵称、VIN）及其缓存与回退、选车规则。

响应结构照 2026-12-19 抓包到的字段名写，取值全是假的。
"""

import unittest
from urllib.parse import parse_qs, urlsplit

import lix_test_support as support
from lix_test_support import FAKE_VIN, FAKE_VIN_2
from lix_test_support import reply
from lix import api, config, feedback, http
from lix.errors import EXIT_VEHICLE_REQUIRED, LixError
from test_lix_account import NOW, AccountCase

FAKE_VIN_3 = "C" * 17
CHARGE_TOKEN = reply({"access_token": "fake-charge-token"})
LIST_TOKEN = reply({"access_token": "fake-vehicle-list-token"})


def car(vin, plate, nickname, **extra):
    return {"code": "fake-code", "plateNumber": plate, "isDefault": False, "isEdit": True, "vehicleNickname": nickname,
            "pictureUrl": None, "vin": vin, **extra}


PLATE_PAGE = {"code": None, "message": None, "traceId": "fake-trace", "errors": None, "pagination": None, "data": {
    "vehicleControlCarList": [car(FAKE_VIN, "假A00000", "假车一", isDefault=True), car(FAKE_VIN_2, None, None, vehicleNickname="")],
    "otherVehicleCarList": [car(FAKE_VIN_3, "假B11111", "假车二"), car(FAKE_VIN, "假A00000", "假车一")]}}


def basic(vin, **extra):
    item = {"vin": vin, "alias": None, "modelName": "假车型", "type": "VEHICLE", "vehicleType": "owned", "vehicleRoleId": 1,
            "modelId": "1", "materialCode": None, "plateNo": None, "statusName": None,
            "vehicleInfo": {"vehicleNickname": None, "vehicleStatus": 1, "materialNumber": None}}
    item.update(extra)
    return item


BASIC_PAGE = {"code": 0, "data": [basic(FAKE_VIN, alias="假别名"),
                                  {"type": "INTENTION", "vin": FAKE_VIN_2},
                                  basic(FAKE_VIN_3, vehicleType="inviting"),
                                  basic("SHORT", alias="不该出现"),
                                  basic(FAKE_VIN_2, vehicleInfo={"vehicleNickname": "假车二的名字", "vehicleStatus": 1})],
              "pagination": {"totalCount": 3}}


def messages(elements, total_pages=1):
    return {"success": True, "code": 0, "msg": None, "data": {"pageSize": 50, "pageNumber": 0, "numberOfElements": len(elements),
                                                              "totalPages": total_pages, "totalElements": len(elements), "elements": elements}}


def form(body):
    return {key: values[0] for key, values in parse_qs(body.decode()).items()}


class NoticePageTest(AccountCase):
    def test_one_page_is_requested_with_the_official_list_parameters(self):
        self.store()
        transport = support.Replies([CHARGE_TOKEN, reply(messages([{"messageId": "fake-m1"}], total_pages=7))])
        page = api.notice_page(self.load(transport), 2)
        self.assertEqual(page, feedback.Page([{"messageId": "fake-m1"}], 7))
        method, url, headers, body = transport.calls[1]
        parts = urlsplit(url)
        self.assertEqual((method, body, parts.path), ("GET", b"", "/mms-api/v1-0/message"))
        self.assertEqual(parse_qs(parts.query), {"status": ["3"], "channelType": ["1"], "appId": ["chj_app_m01"],
                                                 "pageNumber": ["2"], "pageSize": ["50"], "category": ["notice"]})
        self.assertEqual(headers["Authorization"], "Bearer fake-charge-token")
        self.assertNotIn("X-CHJ-Token", headers)
        self.assertEqual(parse_qs(urlsplit(transport.calls[0][1]).query), {})   # 换票只发一次
        self.assertEqual(form(transport.calls[0][3])["audience"], config.MESSAGE_AUDIENCE)

    def test_page_shape_that_does_not_match_is_reported_not_guessed(self):
        for payload in ({}, {"data": None}, {"data": {}}, {"data": {"elements": "nope"}}, {"data": []}):
            with self.subTest(payload=payload):
                self.store()
                with self.assertRaises(LixError) as caught:
                    api.notice_page(self.load(support.Replies([CHARGE_TOKEN, reply(payload)])), 0)
                self.assertEqual(caught.exception.status, "upstream")

    def test_unreadable_items_are_dropped_and_total_pages_may_be_missing(self):
        self.store()
        payload = messages([{"messageId": "fake-m1"}, 42, None])
        del payload["data"]["totalPages"]
        page = api.notice_page(self.load(support.Replies([CHARGE_TOKEN, reply(payload)])), 0)
        self.assertEqual(page, feedback.Page([{"messageId": "fake-m1"}], None))

    def test_a_page_the_network_keeps_dropping_is_reported_by_its_page_number(self):
        self.store()
        transport = support.Replies([CHARGE_TOKEN] + [http.NetworkError("reset")] * 3)
        account = self.load(transport)
        account.pause = lambda seconds: None
        with self.assertRaises(LixError) as caught:
            api.notice_page(account, 2)                 # 接口的页码从 0 数；报错里给人看的页号从 1 数
        error = caught.exception
        self.assertEqual(error.status, "upstream")
        self.assertEqual(error.payload, {"stage": "feedback.page", "page": 3, "reason": "reset", "retryable": True})
        self.assertIn("通知列表第 3 页", error.message)


class VehiclesTest(AccountCase):
    def test_plate_list_gives_plate_nickname_and_vin_deduplicated(self):
        self.store()
        transport = support.Replies([CHARGE_TOKEN, reply(PLATE_PAGE)])
        items = api.vehicles(self.load(transport))
        self.assertEqual(items, [{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车一"},
                                 {"vin": FAKE_VIN_2, "plate": "", "nickname": ""},
                                 {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "假车二"}])
        method, url, headers, body = transport.calls[1]
        self.assertEqual((method, urlsplit(url).path, urlsplit(url).query, body),
                         ("GET", "/lcp-bff-app-api/plate-number/v1/list", "", b""))
        self.assertEqual(headers["Authorization"], "Bearer fake-charge-token")
        self.assertEqual(headers["X-CHJ-Token"], "fake-main-token")
        self.assertEqual(form(transport.calls[0][3])["audience"], config.CHARGE_AUDIENCE)

    def test_fresh_cache_is_used_and_expires_after_a_day(self):
        self.store(main={"access_token": "fake-main-token", "refresh_token": "fake-refresh-token", "expires_at": NOW + 10 * 86400})
        api.vehicles(self.load(support.Replies([CHARGE_TOKEN, reply(PLATE_PAGE)])))
        self.assertEqual(api.vehicles(self.load(support.Replies())), api.vehicles(self.load(support.Replies())))
        self.now += 86400 - 1
        api.vehicles(self.load(support.Replies()))
        self.now += 2
        transport = support.Replies([CHARGE_TOKEN, reply(PLATE_PAGE)])
        api.vehicles(self.load(transport))
        self.assertEqual(len(transport.calls), 2)

    def test_refresh_asks_the_server_even_when_the_cache_is_fresh(self):
        self.store()
        api.vehicles(self.load(support.Replies([CHARGE_TOKEN, reply(PLATE_PAGE)])))
        transport = support.Replies([CHARGE_TOKEN, reply({"data": {"vehicleControlCarList": [car(FAKE_VIN, "假A00000", "新名字")]}})])
        self.assertEqual(api.vehicles(self.load(transport), refresh=True), [{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "新名字"}])
        self.assertEqual(self.stored()["vehicles"]["items"][0]["nickname"], "新名字")

    def test_falls_back_to_the_vehicle_list_when_the_plate_endpoint_fails(self):
        for failure in (reply(status=500), reply({"code": 500, "errors": [{"message": "private"}]}), reply({"data": "nope"})):
            with self.subTest(failure=failure):
                self.store()
                transport = support.Replies([CHARGE_TOKEN, failure, LIST_TOKEN, reply(BASIC_PAGE)])
                items = api.vehicles(self.load(transport))
                # 意向单、还在邀请中的车、VIN 不合规的条目都不列；昵称优先取车辆昵称，没有就取别名。
                self.assertEqual(items, [{"vin": FAKE_VIN, "plate": "", "nickname": "假别名"},
                                         {"vin": FAKE_VIN_2, "plate": "", "nickname": "假车二的名字"}])
                method, url, headers, _ = transport.calls[3]
                self.assertEqual(urlsplit(url).path, "/saos-vehicle-api/v2-0/vehicles/basics")
                self.assertEqual(parse_qs(urlsplit(url).query),
                                 {"types": ["owned,transferring,authorized,inviting"], "roleIds": ["1,10,11,13,15"],
                                  "vehicleInfo": ["true"], "offset": ["0"], "locked": ["0"], "limit": ["10"]})
                self.assertEqual(headers["Authorization"], "Bearer fake-vehicle-list-token")
                self.assertEqual(self.stored()["vehicles"]["items"], items)

    def test_vehicle_list_follows_pagination_until_the_reported_total(self):
        self.store()
        first = [basic("A" * 16 + str(digit), alias="假车%d" % digit) for digit in range(10)]
        second = [basic("A" * 16 + "a", alias="假车a"), basic("A" * 16 + "b", alias="假车b")]
        transport = support.Replies([CHARGE_TOKEN, reply(status=500), LIST_TOKEN,
                                     reply({"code": 0, "data": first, "pagination": {"totalCount": 12}}),
                                     reply({"code": 0, "data": second, "pagination": {"totalCount": 12}})])
        items = api.vehicles(self.load(transport))
        self.assertEqual(len(items), 12)
        self.assertEqual(parse_qs(urlsplit(transport.calls[4][1]).query)["offset"], ["10"])

    def test_rate_limit_on_the_first_endpoint_stops_there(self):
        self.store()
        transport = support.Replies([CHARGE_TOKEN, reply(status=429, headers={"Retry-After": "20"})])
        with self.assertRaises(LixError) as caught:
            api.vehicles(self.load(transport))
        self.assertEqual((caught.exception.status, caught.exception.retry_after, len(transport.calls)), ("rate_limited", 20, 2))

    def test_both_endpoints_failing_is_one_clear_error_without_upstream_text(self):
        self.store()
        transport = support.Replies([CHARGE_TOKEN, reply(status=503, payload={"private": 1}), LIST_TOKEN, reply({"code": 401, "msg": "private"})])
        with self.assertRaises(LixError) as caught:
            api.vehicles(self.load(transport))
        error = caught.exception
        self.assertEqual(error.status, "upstream")
        self.assertIn("车辆", error.message)
        self.assertNotIn("private", error.message + str(error.payload))
        self.assertEqual(error.payload, {"stage": "vehicles.plate_list", "http_status": 503})

    def test_when_the_network_drops_both_vehicle_endpoints_the_error_keeps_what_is_known(self):
        self.store()
        dropped = http.NetworkError("timeout")
        transport = support.Replies([CHARGE_TOKEN] + [dropped] * 3 + [LIST_TOKEN] + [dropped] * 3)
        account = self.load(transport)
        account.pause = lambda seconds: None
        with self.assertRaises(LixError) as caught:
            api.vehicles(account)
        error = caught.exception
        self.assertEqual((error.status, len(transport.calls)), ("upstream", 8))
        self.assertEqual((error.payload["stage"], error.payload["reason"], error.payload["retryable"]),
                         ("vehicles.plate_list", "timeout", True))
        self.assertIn("车辆", error.message)
        self.assertNotIn("自动重试", error.message)

    def test_login_rejection_from_the_exchange_is_not_masked_by_the_fallback(self):
        self.store()
        transport = support.Replies([reply({"error": "invalid_grant"})])
        with self.assertRaises(LixError) as caught:
            api.vehicles(self.load(transport))
        self.assertEqual((caught.exception.status, len(transport.calls)), ("login_required", 1))


class ChooseVehicleTest(unittest.TestCase):
    ITEMS = [{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "理想假L9"},
             {"vin": FAKE_VIN_2, "plate": "", "nickname": "小假"},
             {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "理想假L9"}]

    def test_one_vehicle_is_used_without_asking(self):
        self.assertEqual(api.choose_vehicle(self.ITEMS[:1]), self.ITEMS[0])
        self.assertIsNone(api.choose_vehicle([]))

    def test_vehicle_can_be_named_by_vin_plate_or_nickname_in_one_go(self):
        self.assertEqual(api.choose_vehicle(self.ITEMS, vin=FAKE_VIN_2)["vin"], FAKE_VIN_2)
        self.assertEqual(api.choose_vehicle(self.ITEMS, vin=FAKE_VIN.lower())["vin"], FAKE_VIN)
        for plate in ("假A00000", "假a00000", "假A·00000", "假A 00000", "假A-00000"):
            with self.subTest(plate=plate):
                self.assertEqual(api.choose_vehicle(self.ITEMS, plate=plate)["vin"], FAKE_VIN)
        self.assertEqual(api.choose_vehicle(self.ITEMS, nickname="小假")["vin"], FAKE_VIN_2)

    def test_unknown_or_ambiguous_choice_asks_again_with_the_list(self):
        cases = [dict(vin="D" * 17), dict(plate="假Z99999"), dict(nickname="没有这辆车"), dict(nickname="理想假L9"), dict(plate="")]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(LixError) as caught:
                    api.choose_vehicle(self.ITEMS, **case)
                error = caught.exception
                self.assertEqual((error.status, error.exit_code), ("vehicle_required", EXIT_VEHICLE_REQUIRED))
                self.assertEqual(error.payload["vehicles"], [
                    {"index": 1, "plate": "假A00000", "nickname": "理想假L9", "vin": FAKE_VIN},
                    {"index": 2, "plate": "未登记", "nickname": "小假", "vin": FAKE_VIN_2},
                    {"index": 3, "plate": "假B11111", "nickname": "理想假L9", "vin": FAKE_VIN_3}])
                self.assertEqual(error.payload["next"], "lix feedback --plate <车牌>")

    def test_several_vehicles_without_a_choice_asks_with_the_list(self):
        with self.assertRaises(LixError) as caught:
            api.choose_vehicle(self.ITEMS)
        error = caught.exception
        self.assertEqual(error.status, "vehicle_required")
        self.assertEqual([item["plate"] for item in error.payload["vehicles"]], ["假A00000", "未登记", "假B11111"])


if __name__ == "__main__":
    unittest.main()
