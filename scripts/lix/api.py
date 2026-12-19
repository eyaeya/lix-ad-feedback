"""读接口：通知列表的一页、车辆列表（车牌、昵称、VIN、钥匙角色）、默认与指定车辆标注。

这里只读两个业务接口，都是 GET。接口形态来自 2026-12-19 的抓包与只读实测，见
research/li-auto/devtool-2026-12-19/account-services.md。
"""

import re
from typing import NamedTuple, Optional

from . import config, feedback
from .errors import LixError

MESSAGE_PATH = "/mms-api/v1-0/message"
PLATE_LIST_PATH = "/lcp-bff-app-api/plate-number/v1/list"
VEHICLE_BASICS_PATH = "/saos-vehicle-api/v2-0/vehicles/basics"
VEHICLE_CACHE_SECONDS = 86400
VIN_PATTERN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
ROLE_ID_PATTERN = re.compile(r"(?:0|[1-9][0-9]{0,2})")
VEHICLE_PAGE_SIZE = 10
VEHICLE_MAX_PAGES = 20

# 官方 /saos-vehicle-api/v2-0/vehicles/basics 的角色编号：
# 1/10/11/13 对应 owned（主钥匙），15 对应 authorized（家庭钥匙）；官方 9.2.0 同时查询角色 16。
VEHICLE_ROLE_IDS_QUERY = "1,10,11,13,15,16"
PRIMARY_ROLE_IDS = frozenset({1, 10, 11, 13})
SHARED_ROLE_IDS = frozenset({15, 16})
ACTIVE_VEHICLE_STATUSES = frozenset({1, 3})


class VehicleResolution(NamedTuple):
    """车辆标注解析结果。通知本身不带车辆信息，选车只决定本次查询的默认或指定标注。"""

    vehicle: Optional[dict]
    source: str                      # explicit / default_primary / default_single / unresolved / none
    reason: Optional[str] = None     # no_vehicles / multiple_primary_vehicles / no_primary_vehicle / role_unavailable
    message: Optional[str] = None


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


def _cache_usable(items, updated, now, max_age):
    return (isinstance(items, list) and bool(items)
            and all(isinstance(item, dict) and "key_role" in item for item in items)
            and updated is not None and 0 <= now - updated < max_age)


def vehicles(account, *, refresh=False, max_age=VEHICLE_CACHE_SECONDS):
    """账号下的车辆：VIN、车牌、昵称、钥匙角色。先问车辆列表接口（带主钥匙/共享角色和车牌），不行再退到车牌接口；缓存一天。"""
    cached = account.session.get("vehicles") or {}
    items, updated = cached.get("items"), cached.get("updated_at")
    if not refresh and _cache_usable(items, updated, account.clock(), max_age):
        return items
    try:
        items = _vehicle_basics(account)
    except LixError as first:
        if first.status != "upstream":
            raise
        try:
            items = _plate_list(account)
        except LixError as second:
            if second.status != "upstream":
                raise
            # 两个接口都没成功：说清楚没取到，并把第一个错误的细节（是哪一步、为什么）带上。
            raise LixError("upstream", "没有取到车辆列表：车辆列表接口和车牌接口都没有成功。", **first.payload) from None
    account.remember_vehicles(items)
    return items


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _item(vin, plate, nickname, key_role="unknown"):
    return {"vin": vin.upper(), "plate": plate, "nickname": nickname, "key_role": key_role}


def _role_id(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and ROLE_ID_PATTERN.fullmatch(value):
        return int(value)
    return None


def _key_role(row):
    """按官方字段区分主钥匙与家庭/共享钥匙；存在无法识别的角色值时一律标 unknown，不靠顺序或昵称猜测。"""
    relationship = row.get("vehicleType")
    raw_role = row.get("vehicleRoleId")
    role = _role_id(raw_role)
    if raw_role is not None and role is None:
        return "unknown"
    if relationship == "owned" and (role is None or role in PRIMARY_ROLE_IDS):
        return "primary"
    if relationship == "authorized" and (role is None or role in SHARED_ROLE_IDS):
        return "shared"
    return "unknown"


def _vehicle_basics(account):
    """主路径：车辆列表接口。同时提供车牌（vehicleInfo.plateNumber）、昵称、VIN 与主钥匙/共享角色。"""
    items, seen, offset, previous = [], set(), 0, None
    for _ in range(VEHICLE_MAX_PAGES):
        data = account.get(VEHICLE_BASICS_PATH, {
            "types": "owned,transferring,authorized,inviting", "roleIds": VEHICLE_ROLE_IDS_QUERY,
            "vehicleInfo": "true", "offset": offset, "locked": 0, "limit": VEHICLE_PAGE_SIZE,
        }, config.VEHICLE_LIST_AUDIENCE, config.SCOPE_LOGIN, session_header=True,
            stage="vehicles.basics", subject="车辆列表")
        page = data.get("data")
        if not isinstance(page, list):
            raise LixError("upstream", "车辆列表接口返回的结构和已知的不一样；未继续。", stage="vehicles.basics")
        if not page or page == previous:
            return items
        for row in page:
            if not _is_vehicle(row) or not isinstance(row.get("vin"), str):
                continue
            vin = row["vin"].strip().upper()
            if not VIN_PATTERN.fullmatch(vin) or vin in seen:
                continue
            seen.add(vin)
            info = row.get("vehicleInfo") if isinstance(row.get("vehicleInfo"), dict) else {}
            plate = _text(info.get("plateNumber")) or _text(row.get("plateNo"))
            nickname = _text(info.get("vehicleNickname")) or _text(row.get("alias")) or _text(row.get("modelName"))
            items.append(_item(vin, plate, nickname, _key_role(row)))
        offset += len(page)
        pagination = data.get("pagination")
        total = pagination.get("totalCount") if isinstance(pagination, dict) else None
        if (type(total) is int and offset >= total) or len(page) < VEHICLE_PAGE_SIZE:
            return items
        previous = page
    return items


def _plate_list(account):
    """退路：车牌接口。没有可靠的主钥匙/共享角色字段，所有车辆一律标为 unknown。"""
    data = account.get(PLATE_LIST_PATH, {}, config.CHARGE_AUDIENCE, config.SCOPE_LOGIN, session_header=True,
                       stage="vehicles.plate_list", subject="车牌列表")
    body = data.get("data")
    if not isinstance(body, dict):
        raise LixError("upstream", "车牌接口返回的结构和已知的不一样；未继续。", stage="vehicles.plate_list")
    rows = []
    for name in ("vehicleControlCarList", "otherVehicleCarList"):
        group = body.get(name)
        if group is None:
            continue
        if not isinstance(group, list):
            raise LixError("upstream", "车牌接口返回的结构和已知的不一样；未继续。", stage="vehicles.plate_list")
        rows += group
    items, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("vin"), str):
            continue
        vin = row["vin"].strip().upper()
        if not VIN_PATTERN.fullmatch(vin) or vin in seen:
            continue
        seen.add(vin)
        items.append(_item(vin, _text(row.get("plateNumber")), _text(row.get("vehicleNickname")), "unknown"))
    return items


def _is_vehicle(row):
    """只列名下或家人共享且已交付/已激活的车；意向单、转让中、还在邀请中的不算。"""
    if not isinstance(row, dict):
        return False
    if "type" in row and row["type"] != "VEHICLE":
        return False
    if "vehicleType" in row and row["vehicleType"] not in ("owned", "authorized"):
        return False
    info = row.get("vehicleInfo") if isinstance(row.get("vehicleInfo"), dict) else {}
    status = info.get("vehicleStatus") if info.get("vehicleStatus") is not None else row.get("vehicleStatus")
    if status is not None and (type(status) is not int or status not in ACTIVE_VEHICLE_STATUSES):
        return False
    return True


def normalize_plate(plate):
    return re.sub(r"[\s·\-—.]", "", plate or "").upper()


def listed(items):
    """给人和 Agent 看的车辆清单：序号、车牌（没有就写“未登记”）、昵称、VIN、钥匙角色。"""
    return [{"index": index, "plate": item["plate"] or "未登记", "nickname": item["nickname"], "vin": item["vin"],
             "key_role": item.get("key_role") or "unknown"}
            for index, item in enumerate(items, 1)]


def resolve_vehicle(items, *, vin=None, plate=None, nickname=None):
    """解析本次查询要标注哪辆车。

    - 显式给了 vin/plate/nickname：精确匹配，没找到或有重名时抛 vehicle_required。
    - 没指定车辆：绝不阻断返回记录。只有一辆车，或多辆车中恰好只有一辆主钥匙车且其余都是共享车，自动用作默认标注；
      其余多车情况返回 unresolved，由调用方先返回记录（vin 为空）并附上候选车辆清单。
    """
    if vin is not None or plate is not None or nickname is not None:
        wanted_vin = (vin or "").strip().upper()
        wanted_plate, wanted_name = normalize_plate(plate), (nickname or "").strip()
        hits = [item for item in items
                if (wanted_vin and item["vin"] == wanted_vin)
                or (wanted_plate and normalize_plate(item["plate"]) == wanted_plate)
                or (wanted_name and item["nickname"] == wanted_name)]
        if len(hits) == 1:
            return VehicleResolution(hits[0], "explicit")
        message = "没有找到对应的车辆。" if not hits else "这个名字对应不止一辆车，请换车牌或 VIN 再指定。"
        raise LixError("vehicle_required", message, vehicles=listed(items), **{"next": "lix feedback --plate <车牌>"})

    if not items:
        return VehicleResolution(None, "none", reason="no_vehicles")
    if len(items) == 1:
        role = items[0].get("key_role") or "unknown"
        if role == "primary":
            return VehicleResolution(items[0], "default_primary")
        return VehicleResolution(items[0], "default_single", reason="role_unavailable" if role == "unknown" else None)

    roles = [item.get("key_role") or "unknown" for item in items]
    if any(role not in ("primary", "shared") for role in roles):
        return VehicleResolution(
            None, "unresolved", reason="role_unavailable",
            message="当前车辆接口没有提供可靠的主钥匙/共享车辆角色字段，未按列表顺序或昵称推断归属。官方通知本身不带车辆信息，已先返回记录（vin 为空）；如需为这次查询标注车架号，请指定车辆。",
        )
    primaries = [item for item in items if item.get("key_role") == "primary"]
    if len(primaries) == 1:
        return VehicleResolution(primaries[0], "default_primary")
    if len(primaries) > 1:
        return VehicleResolution(
            None, "unresolved", reason="multiple_primary_vehicles",
            message="这个账号下不止一辆主钥匙车辆，无法自动确定默认标注车辆。官方通知本身不带车辆信息，已先返回记录（vin 为空）；如需为这次查询标注车架号，请确认是哪一辆。",
        )
    return VehicleResolution(
        None, "unresolved", reason="no_primary_vehicle",
        message="这个账号下只有多辆共享车辆、没有主钥匙车辆，无法自动确定默认标注车辆。官方通知本身不带车辆信息，已先返回记录（vin 为空）；如需为这次查询标注车架号，请确认是哪一辆。",
    )
