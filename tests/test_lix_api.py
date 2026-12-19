"""读接口：通知列表的一页、车辆列表（车牌、昵称、VIN、钥匙角色）及其缓存与回退、车辆标注规则。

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
FAKE_VIN_4 = "D" * 17
CHARGE_TOKEN = reply({"access_token": "fake-charge-token"})
LIST_TOKEN = reply({"access_token": "fake-vehicle-list-token"})


def car(vin, plate, nickname, **extra):
    return {"code": "fake-code", "plateNumber": plate, "isDefault": False, "isEdit": True, "vehicleNickname": nickname,
            "pictureUrl": None, "vin": vin, **extra}


PLATE_PAGE = {"code": None, "message": None, "traceId": "fake-trace", "errors": None, "pagination": None, "data": {
    "vehicleControlCarList": [car(FAKE_VIN, "假A00000", "假车一", isDefault=True), car(FAKE_VIN_2, None, None, vehicleNickname="")],
    "otherVehicleCarList": [car(FAKE_VIN_3, "假B11111", "假车二"), car(FAKE_VIN, "假A00000", "假车一")]}}


def basic(vin, plate="", nickname=None, **extra):
    info = {"vehicleNickname": nickname, "plateNumber": plate or None, "vehicleStatus": 1, "materialNumber": None}
    if "vehicleInfo" in extra:
        info = extra.pop("vehicleInfo")
    item = {"vin": vin, "alias": None, "modelName": "假车型", "type": "VEHICLE", "vehicleType": "owned", "vehicleRoleId": "11",
            "modelId": "1", "materialCode": None, "plateNo": None, "statusName": None, "vehicleInfo": info}
    item.update(extra)
    return item


BASIC_PAGE = {"data": [
    basic(FAKE_VIN, plate="假A00000", nickname="假车一", vehicleType="owned", vehicleRoleId="11"),
    {"type": "INTENTION", "vin": FAKE_VIN_4},
    basic(FAKE_VIN_4, vehicleType="inviting", vehicleRoleId="15"),
    basic(FAKE_VIN_4, vehicleInfo={"vehicleNickname": "未交付", "vehicleStatus": 0}),
    basic("SHORT", alias="不该出现"),
    basic(FAKE_VIN_2, plate="", nickname=None, alias="假车二别名", vehicleType="authorized", vehicleRoleId="15"),
    basic(FAKE_VIN_3, plate="假B11111", nickname="假车三", vehicleType="authorized", vehicleRoleId=15),
    basic(FAKE_VIN, plate="假A00000", nickname="假车一"),
], "errors": None, "pagination": {"totalCount": 8}}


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
    def test_vehicle_basics_gives_plate_nickname_vin_and_key_role_deduplicated(self):
        self.store()
        transport = support.Replies([LIST_TOKEN, reply(BASIC_PAGE)])
        items = api.vehicles(self.load(transport))
        # 意向单、还在邀请中、未交付、VIN 不合规的条目都不列；从 vehicleInfo.plateNumber 取车牌，按角色区分主钥匙与共享车。
        self.assertEqual(items, [
            {"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车一", "key_role": "primary"},
            {"vin": FAKE_VIN_2, "plate": "", "nickname": "假车二别名", "key_role": "shared"},
            {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "假车三", "key_role": "shared"},
        ])
        method, url, headers, body = transport.calls[1]
        self.assertEqual((method, urlsplit(url).path, body), ("GET", "/saos-vehicle-api/v2-0/vehicles/basics", b""))
        self.assertEqual(parse_qs(urlsplit(url).query), {
            "types": ["owned,transferring,authorized,inviting"], "roleIds": ["1,10,11,13,15,16"],
            "vehicleInfo": ["true"], "offset": ["0"], "locked": ["0"], "limit": ["10"]})
        self.assertEqual(headers["Authorization"], "Bearer fake-vehicle-list-token")
        self.assertEqual(headers["X-CHJ-Token"], "fake-main-token")
        self.assertEqual(form(transport.calls[0][3])["audience"], config.VEHICLE_LIST_AUDIENCE)

    def test_vehicle_basics_classifies_unrecognized_role_combinations_as_unknown(self):
        self.store()
        page = {"data": [
            basic(FAKE_VIN, plate="假A00000", nickname="主车", vehicleType="owned", vehicleRoleId=1),
            basic(FAKE_VIN_2, plate="假B11111", nickname="角色异常", vehicleType="owned", vehicleRoleId="99"),
            basic(FAKE_VIN_3, plate="假C22222", nickname="共享16", vehicleType="authorized", vehicleRoleId="16"),
            # 非空但无法解析的 vehicleRoleId（如 4 位、含空格、非数字、布尔）必须标 unknown，绝不提升为 primary。
            basic("E" * 17, plate="假D33333", nickname="角色格式异常", vehicleType="owned", vehicleRoleId="1000"),
            basic("F" * 17, plate="假E44444", nickname="角色布尔异常", vehicleType="owned", vehicleRoleId=True),
            # vehicleInfo.vehicleStatus 为 None 时回退到顶层 vehicleStatus（0 表示未交付，应当过滤）。
            basic(FAKE_VIN_4, vehicleStatus=0, vehicleInfo={"vehicleNickname": "顶层未交付", "vehicleStatus": None}),
        ]}
        items = api.vehicles(self.load(support.Replies([LIST_TOKEN, reply(page)])))
        self.assertEqual([(item["vin"], item["key_role"]) for item in items], [
            (FAKE_VIN, "primary"), (FAKE_VIN_2, "unknown"), (FAKE_VIN_3, "shared"),
            ("E" * 17, "unknown"), ("F" * 17, "unknown")])

    def test_fresh_cache_is_used_and_expires_after_a_day(self):
        self.store(main={"access_token": "fake-main-token", "refresh_token": "fake-refresh-token", "expires_at": NOW + 10 * 86400})
        api.vehicles(self.load(support.Replies([LIST_TOKEN, reply(BASIC_PAGE)])))
        self.assertEqual(api.vehicles(self.load(support.Replies())), api.vehicles(self.load(support.Replies())))
        self.now += 86400 - 1
        api.vehicles(self.load(support.Replies()))
        self.now += 2
        transport = support.Replies([LIST_TOKEN, reply(BASIC_PAGE)])
        api.vehicles(self.load(transport))
        self.assertEqual(len(transport.calls), 2)

    def test_legacy_cache_without_key_role_is_refreshed_automatically(self):
        self.store(vehicles={"items": [{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "旧缓存"}], "updated_at": NOW})
        transport = support.Replies([LIST_TOKEN, reply({"data": [basic(FAKE_VIN, plate="假A00000", nickname="新名字")]})])
        items = api.vehicles(self.load(transport))
        self.assertEqual(items, [{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "新名字", "key_role": "primary"}])
        self.assertEqual(len(transport.calls), 2)

    def test_refresh_asks_the_server_even_when_the_cache_is_fresh(self):
        self.store()
        api.vehicles(self.load(support.Replies([LIST_TOKEN, reply(BASIC_PAGE)])))
        transport = support.Replies([LIST_TOKEN, reply({"data": [basic(FAKE_VIN, plate="假A00000", nickname="新名字")]})])
        self.assertEqual(api.vehicles(self.load(transport), refresh=True),
                         [{"vin": FAKE_VIN, "plate": "假A00000", "nickname": "新名字", "key_role": "primary"}])
        self.assertEqual(self.stored()["vehicles"]["items"][0]["nickname"], "新名字")

    def test_falls_back_to_plate_list_when_vehicle_basics_fails_and_marks_roles_unknown(self):
        for failure in (reply(status=500), reply({"code": 500, "errors": [{"message": "private"}]}),
                        reply({"code": None, "data": [], "errors": [{"message": "private"}]}), reply({"data": "nope"})):
            with self.subTest(failure=failure):
                self.store()
                transport = support.Replies([LIST_TOKEN, failure, CHARGE_TOKEN, reply(PLATE_PAGE)])
                items = api.vehicles(self.load(transport))
                # 车牌接口不提供可靠的主钥匙/共享角色字段，所有条目一律标 unknown。
                self.assertEqual(items, [
                    {"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车一", "key_role": "unknown"},
                    {"vin": FAKE_VIN_2, "plate": "", "nickname": "", "key_role": "unknown"},
                    {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "假车二", "key_role": "unknown"},
                ])
                method, url, headers, _ = transport.calls[3]
                self.assertEqual((method, urlsplit(url).path), ("GET", "/lcp-bff-app-api/plate-number/v1/list"))
                self.assertEqual(headers["Authorization"], "Bearer fake-charge-token")
                self.assertEqual(self.stored()["vehicles"]["items"], items)

    def test_vehicle_list_follows_pagination_and_stops_on_repeated_page(self):
        self.store()
        first = [basic("A" * 16 + str(digit), alias="假车%d" % digit) for digit in range(10)]
        second = [basic("A" * 16 + "a", alias="假车a"), basic("A" * 16 + "b", alias="假车b")]
        transport = support.Replies([LIST_TOKEN,
                                     reply({"code": 0, "data": first, "pagination": {"totalCount": 12}}),
                                     reply({"code": 0, "data": second, "pagination": {"totalCount": 12}})])
        items = api.vehicles(self.load(transport))
        self.assertEqual(len(items), 12)
        self.assertEqual(parse_qs(urlsplit(transport.calls[2][1]).query)["offset"], ["10"])

        # 服务端异常重复返回同一页时及时停止，不会死循环。
        self.store()
        stuck = support.Replies([LIST_TOKEN,
                                 reply({"code": 0, "data": first, "pagination": {"totalCount": 99}}),
                                 reply({"code": 0, "data": first, "pagination": {"totalCount": 99}})])
        self.assertEqual(len(api.vehicles(self.load(stuck))), 10)
        self.assertEqual(len(stuck.calls), 3)

    def test_rate_limit_on_the_first_endpoint_stops_there(self):
        self.store()
        transport = support.Replies([LIST_TOKEN, reply(status=429, headers={"Retry-After": "20"})])
        with self.assertRaises(LixError) as caught:
            api.vehicles(self.load(transport))
        self.assertEqual((caught.exception.status, caught.exception.retry_after, len(transport.calls)), ("rate_limited", 20, 2))

    def test_both_endpoints_failing_is_one_clear_error_without_upstream_text(self):
        self.store()
        transport = support.Replies([LIST_TOKEN, reply(status=503, payload={"private": 1}), CHARGE_TOKEN, reply({"code": 401, "msg": "private"})])
        with self.assertRaises(LixError) as caught:
            api.vehicles(self.load(transport))
        error = caught.exception
        self.assertEqual(error.status, "upstream")
        self.assertIn("车辆", error.message)
        self.assertNotIn("private", error.message + str(error.payload))
        self.assertEqual(error.payload, {"stage": "vehicles.basics", "http_status": 503})
        # 结构异常（含非列表的 plate group）也按 upstream 报告并保留 stage，不抛 TypeError。
        self.store()
        bad = support.Replies([LIST_TOKEN, reply({"data": "nope"}), CHARGE_TOKEN, reply({"data": {"vehicleControlCarList": 123}})])
        with self.assertRaises(LixError) as caught:
            api.vehicles(self.load(bad))
        self.assertEqual((caught.exception.status, caught.exception.payload.get("stage")), ("upstream", "vehicles.basics"))

    def test_when_the_network_drops_both_vehicle_endpoints_the_error_keeps_what_is_known(self):
        self.store()
        dropped = http.NetworkError("timeout")
        transport = support.Replies([LIST_TOKEN] + [dropped] * 3 + [CHARGE_TOKEN] + [dropped] * 3)
        account = self.load(transport)
        account.pause = lambda seconds: None
        with self.assertRaises(LixError) as caught:
            api.vehicles(account)
        error = caught.exception
        self.assertEqual((error.status, len(transport.calls)), ("upstream", 8))
        self.assertEqual((error.payload["stage"], error.payload["reason"], error.payload["retryable"]),
                         ("vehicles.basics", "timeout", True))
        self.assertIn("车辆", error.message)
        self.assertNotIn("自动重试", error.message)

    def test_login_rejection_from_the_exchange_is_not_masked_by_the_fallback(self):
        self.store()
        transport = support.Replies([reply({"error": "invalid_grant"})])
        with self.assertRaises(LixError) as caught:
            api.vehicles(self.load(transport))
        self.assertEqual((caught.exception.status, len(transport.calls)), ("login_required", 1))


class ResolveVehicleTest(unittest.TestCase):
    PRIMARY_1 = {"vin": FAKE_VIN, "plate": "假A00000", "nickname": "理想假L9", "key_role": "primary"}
    SHARED_1 = {"vin": FAKE_VIN_2, "plate": "", "nickname": "小假", "key_role": "shared"}
    SHARED_2 = {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "理想假L9", "key_role": "shared"}
    PRIMARY_2 = {"vin": FAKE_VIN_4, "plate": "假C22222", "nickname": "第二主车", "key_role": "primary"}
    UNKNOWN_1 = {"vin": FAKE_VIN, "plate": "假A00000", "nickname": "理想假L9", "key_role": "unknown"}
    UNKNOWN_2 = {"vin": FAKE_VIN_3, "plate": "假B11111", "nickname": "假车二", "key_role": "unknown"}
    ONE_PRIMARY_TWO_SHARED = [PRIMARY_1, SHARED_1, SHARED_2]

    def test_single_vehicle_or_empty_list(self):
        self.assertEqual(api.resolve_vehicle([self.PRIMARY_1]), api.VehicleResolution(self.PRIMARY_1, "default_primary"))
        self.assertEqual(api.resolve_vehicle([self.SHARED_1]), api.VehicleResolution(self.SHARED_1, "default_single"))
        self.assertEqual(api.resolve_vehicle([self.UNKNOWN_1]),
                         api.VehicleResolution(self.UNKNOWN_1, "default_single", reason="role_unavailable"))
        self.assertEqual(api.resolve_vehicle([]), api.VehicleResolution(None, "none", reason="no_vehicles"))

    def test_one_primary_with_shared_vehicles_auto_selects_the_primary(self):
        resolved = api.resolve_vehicle([self.SHARED_1, self.PRIMARY_1, self.SHARED_2])
        self.assertEqual(resolved, api.VehicleResolution(self.PRIMARY_1, "default_primary"))

    def test_multiple_primary_vehicles_returns_unresolved_instead_of_raising(self):
        resolved = api.resolve_vehicle([self.PRIMARY_1, self.PRIMARY_2, self.SHARED_1])
        self.assertEqual((resolved.vehicle, resolved.source, resolved.reason), (None, "unresolved", "multiple_primary_vehicles"))
        self.assertIn("主钥匙", resolved.message)

    def test_only_multiple_shared_vehicles_returns_unresolved(self):
        resolved = api.resolve_vehicle([self.SHARED_1, self.SHARED_2])
        self.assertEqual((resolved.vehicle, resolved.source, resolved.reason), (None, "unresolved", "no_primary_vehicle"))
        self.assertIn("共享车辆", resolved.message)

    def test_multiple_vehicles_with_unknown_role_never_infers_ownership(self):
        for items in ([self.UNKNOWN_1, self.UNKNOWN_2], [self.PRIMARY_1, self.UNKNOWN_2]):
            with self.subTest(roles=[item["key_role"] for item in items]):
                resolved = api.resolve_vehicle(items)
                self.assertEqual((resolved.vehicle, resolved.source, resolved.reason), (None, "unresolved", "role_unavailable"))
                self.assertIn("角色", resolved.message)

    def test_explicit_selector_overrides_default_and_matches_shared_vehicles_too(self):
        self.assertEqual(api.resolve_vehicle(self.ONE_PRIMARY_TWO_SHARED, vin=FAKE_VIN_2),
                         api.VehicleResolution(self.SHARED_1, "explicit"))
        self.assertEqual(api.resolve_vehicle(self.ONE_PRIMARY_TWO_SHARED, vin=FAKE_VIN.lower()).vehicle["vin"], FAKE_VIN)
        for plate in ("假B11111", "假b11111", "假B·11111", "假B 11111", "假B-11111"):
            with self.subTest(plate=plate):
                resolved = api.resolve_vehicle(self.ONE_PRIMARY_TWO_SHARED, plate=plate)
                self.assertEqual((resolved.vehicle["vin"], resolved.source), (FAKE_VIN_3, "explicit"))
        self.assertEqual(api.resolve_vehicle(self.ONE_PRIMARY_TWO_SHARED, nickname="小假").vehicle["vin"], FAKE_VIN_2)

    def test_unknown_or_ambiguous_explicit_choice_raises_vehicle_required_with_list(self):
        cases = [dict(vin="E" * 17), dict(plate="假Z99999"), dict(nickname="没有这辆车"), dict(nickname="理想假L9"), dict(plate="")]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(LixError) as caught:
                    api.resolve_vehicle(self.ONE_PRIMARY_TWO_SHARED, **case)
                error = caught.exception
                self.assertEqual((error.status, error.exit_code), ("vehicle_required", EXIT_VEHICLE_REQUIRED))
                self.assertEqual(error.payload["vehicles"], [
                    {"index": 1, "plate": "假A00000", "nickname": "理想假L9", "vin": FAKE_VIN, "key_role": "primary"},
                    {"index": 2, "plate": "未登记", "nickname": "小假", "vin": FAKE_VIN_2, "key_role": "shared"},
                    {"index": 3, "plate": "假B11111", "nickname": "理想假L9", "vin": FAKE_VIN_3, "key_role": "shared"}])
                self.assertEqual(error.payload["next"], "lix feedback --plate <车牌>")


if __name__ == "__main__":
    unittest.main()
