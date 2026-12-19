"""读接口：通知列表的一页、车辆列表（车牌、昵称、VIN）、选车。

这里只读两个业务接口，都是 GET。接口形态来自 2026-12-19 的抓包与只读实测，见
research/li-auto/devtool-2026-12-19/account-services.md。
"""

import re

from . import config, feedback
from .errors import LixError

MESSAGE_PATH = "/mms-api/v1-0/message"
PLATE_LIST_PATH = "/lcp-bff-app-api/plate-number/v1/list"
VEHICLE_BASICS_PATH = "/saos-vehicle-api/v2-0/vehicles/basics"
VEHICLE_CACHE_SECONDS = 86400
VIN_PATTERN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
VEHICLE_PAGE_SIZE = 10


def notice_page(account, page_number):
    """通知列表的一页：category=notice、status=3、每页 50 条。接口的页码从 0 数；报错里给人看的页号从 1 数。"""
    data = account.get(MESSAGE_PATH, {
        "status": 3, "channelType": 1, "appId": "chj_app_m01",
        "pageNumber": page_number, "pageSize": config.MESSAGE_PAGE_SIZE, "category": "notice",
    }, config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE,
        stage="feedback.page", subject="通知列表第 %d 页" % (page_number + 1), page=page_number + 1)
    body = data.get("data")
    elements = body.get("elements") if isinstance(body, dict) else None
    if not isinstance(elements, list):
        # 结构和已知的不一样时报错，不当作“没有记录”。
        raise LixError("upstream", "消息列表的结构和已知的不一样；未继续。")
    total = body.get("totalPages")
    return feedback.Page([item for item in elements if isinstance(item, dict)], total if type(total) is int else None)


def vehicles(account, *, refresh=False, max_age=VEHICLE_CACHE_SECONDS):
    """账号下的车辆：VIN、车牌、昵称。先问车牌接口，不行再退到车辆列表接口；结果缓存一天。"""
    cached = account.session.get("vehicles") or {}
    items, updated = cached.get("items"), cached.get("updated_at")
    if not refresh and items and updated is not None and account.clock() - updated < max_age:
        return items
    try:
        items = _plate_list(account)
    except LixError as first:
        if first.status != "upstream":
            raise
        try:
            items = _vehicle_basics(account)
        except LixError as second:
            if second.status != "upstream":
                raise
            # 两个接口都没成功：说清楚没取到，并把第一个错误的细节（是哪一步、为什么）带上。
            raise LixError("upstream", "没有取到车辆列表：车牌接口和车辆列表接口都没有成功。", **first.payload) from None
    account.remember_vehicles(items)
    return items


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _item(vin, plate, nickname):
    return {"vin": vin.upper(), "plate": plate, "nickname": nickname}


def _plate_list(account):
    data = account.get(PLATE_LIST_PATH, {}, config.CHARGE_AUDIENCE, config.SCOPE_LOGIN, session_header=True,
                       stage="vehicles.plate_list", subject="车牌列表")
    body = data.get("data")
    if not isinstance(body, dict):
        raise LixError("upstream", "车牌接口返回的结构和已知的不一样；未继续。")
    rows = []
    for name in ("vehicleControlCarList", "otherVehicleCarList"):
        rows += body.get(name) or []
    items, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("vin"), str):
            continue
        vin = row["vin"].strip().upper()
        if not VIN_PATTERN.fullmatch(vin) or vin in seen:
            continue
        seen.add(vin)
        items.append(_item(vin, _text(row.get("plateNumber")), _text(row.get("vehicleNickname"))))
    return items


def _vehicle_basics(account):
    """退路：车辆列表接口。没有车牌，只有 VIN 与昵称（车辆昵称，没有就用别名）。"""
    items, seen, offset = [], set(), 0
    while True:
        data = account.get(VEHICLE_BASICS_PATH, {
            "types": "owned,transferring,authorized,inviting", "roleIds": "1,10,11,13,15",
            "vehicleInfo": "true", "offset": offset, "locked": 0, "limit": VEHICLE_PAGE_SIZE,
        }, config.VEHICLE_LIST_AUDIENCE, config.SCOPE_LOGIN, session_header=True,
            stage="vehicles.basics", subject="车辆列表")
        page = data.get("data")
        if not isinstance(page, list):
            raise LixError("upstream", "车辆列表接口返回的结构和已知的不一样；未继续。")
        for row in page:
            if not _is_vehicle(row) or not isinstance(row.get("vin"), str):
                continue
            vin = row["vin"].strip().upper()
            if not VIN_PATTERN.fullmatch(vin) or vin in seen:
                continue
            seen.add(vin)
            info = row.get("vehicleInfo") if isinstance(row.get("vehicleInfo"), dict) else {}
            items.append(_item(vin, _text(row.get("plateNo")), _text(info.get("vehicleNickname")) or _text(row.get("alias")) or _text(row.get("modelName"))))
        offset += len(page)
        pagination = data.get("pagination")
        total = pagination.get("totalCount") if isinstance(pagination, dict) else None
        if (type(total) is int and offset >= total) or len(page) < VEHICLE_PAGE_SIZE:
            return items


def _is_vehicle(row):
    """只列名下或家人共享的车；意向单、还在邀请中的不算。"""
    if not isinstance(row, dict):
        return False
    if "type" in row and row["type"] != "VEHICLE":
        return False
    return "vehicleType" not in row or row["vehicleType"] in ("owned", "authorized")


def normalize_plate(plate):
    return re.sub(r"[\s·\-—.]", "", plate or "").upper()


def listed(items):
    """给人和 Agent 看的车辆清单：序号、车牌（没有就写“未登记”）、昵称、VIN。"""
    return [{"index": index, "plate": item["plate"] or "未登记", "nickname": item["nickname"], "vin": item["vin"]}
            for index, item in enumerate(items, 1)]


def choose_vehicle(items, *, vin=None, plate=None, nickname=None):
    """定下是哪一辆。只有一辆就直接用；说了车牌、VIN 或昵称就照着找；定不下来就抛 vehicle_required，附上清单。"""
    def ask(message):
        raise LixError("vehicle_required", message, vehicles=listed(items), **{"next": "lix feedback --plate <车牌>"})

    if vin is not None or plate is not None or nickname is not None:
        wanted_vin = (vin or "").strip().upper()
        wanted_plate, wanted_name = normalize_plate(plate), (nickname or "").strip()
        hits = [item for item in items
                if (wanted_vin and item["vin"] == wanted_vin)
                or (wanted_plate and normalize_plate(item["plate"]) == wanted_plate)
                or (wanted_name and item["nickname"] == wanted_name)]
        if len(hits) == 1:
            return hits[0]
        ask("没有找到对应的车辆。" if not hits else "这个名字对应不止一辆车，请换车牌或 VIN 再指定。")
    if len(items) == 1:
        return items[0]
    if not items:
        return None
    ask("这个账号下不止一辆车，请先确认要查哪一辆。")
