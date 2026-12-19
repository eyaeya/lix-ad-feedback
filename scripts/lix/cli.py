"""命令行：解析参数、调用各模块、把结果作为一个 JSON 对象输出。

每个命令在标准输出打印一个 JSON 对象；只有 export、feedback --format text、feedback --format markdown 例外。
出错时的退出码见 errors.py。说明文字只写工具自己定义的内容，不含令牌、Cookie、手机号，也不拼接上游响应原文。
"""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import time
import traceback
from typing import NamedTuple
from urllib.parse import urlsplit

from . import api, config, feedback, http, login_page, login_text, session, transfer
from .errors import EXIT_CANCELLED, EXIT_OK, EXIT_UPSTREAM, LixError
from .session import Home

VERSION = config.VERSION
PLAIN_ARGUMENT = re.compile(r"[A-Za-z0-9_./:%+,=-]+")
LOGOUT_NOTE = "只删除了这台机器上保存的登录，没有向官方服务器注销。"
INCOMPLETE_NOTE = "通知列表取到了页数上限，还没有取全，跨午夜的记录可能不全。"
VEHICLES_NOTE = "官方通知本身不带车辆信息，且这次没有取到车辆列表，所以记录里的车架号为空。确定要标注哪辆车的话，可以加 --vin <车架号> 重新查询。"
NO_VEHICLE_NOTE = "官方通知本身不带车辆信息，且这个账号下没有车辆，所以记录里的车架号为空。"
ANNOTATION_EXPLICIT_NOTE = "官方通知本身不带车辆信息；本次结果中的车架号是按指定车辆标注的，并非从通知中解析。"
ANNOTATION_PRIMARY_WITH_SHARED_NOTE = (
    "官方通知本身不带车辆信息；本次结果中的车架号按账号下唯一主钥匙车辆默认标注，并非从通知中解析。"
    "如需标注为其他车辆，可加 --plate、--nickname 或 --vin 指定。"
)
ANNOTATION_SINGLE_NOTE = "官方通知本身不带车辆信息；本次结果中的车架号按账号下的车辆默认标注，并非从通知中解析。"
ROLE_UNAVAILABLE_NOTE = "当前车辆接口未能提供可靠的主钥匙/共享车辆角色信息，未按列表顺序或昵称推断归属。"
EXPORT_NOTE = "上面这段文本就是这份登录的凭据（有效至 %s）。只交给本人，或本人信任的另一处 AI 助手去运行 lix import；不要写进日志或仓库。\n"
NO_TEXT_MESSAGE = "没有收到要导入的登录文本。请用 --text 给出它，或者把它通过管道送到标准输入。"
ROLE_LABELS = {"primary": "主钥匙", "shared": "共享/家庭钥匙", "unknown": "角色未知"}


class _Parser(argparse.ArgumentParser):
    """参数写错时不直接退出，而是抛出 usage 错误，让调用方照常输出 JSON。"""

    def error(self, message):
        raise LixError("usage", "参数不正确。" + message)


class Run(NamedTuple):
    """一次命令运行里共用的东西：解析好的参数、数据目录、传输层、时钟、输入输出流、打开浏览器的方法、重发前的等待。"""

    args: object
    home: Home
    transport: object
    clock: object
    stdin: object
    stdout: object
    stderr: object
    open_browser: object
    pause: object


def _port(text):
    if not text.isdigit() or len(text) > 5 or int(text) > 65535:
        raise argparse.ArgumentTypeError("端口应是 0 到 65535 之间的整数")
    return int(text)


def _emit(stream, payload, code=EXIT_OK):
    stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    stream.flush()
    return code


def resolve_home(override, args_home):
    """数据目录：调用方指定 > --home 参数 > 环境变量 LIX_HOME > ~/.lix。"""
    return Home(override or args_home or os.environ.get("LIX_HOME") or Path.home() / config.DEFAULT_HOME_NAME)


def build_parser():
    parser = _Parser(prog="lix", description="查理想汽车的 AD 智驾反馈记录。这是非官方工具。")
    parser.add_argument("--version", action="store_true", help="输出版本号")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", help="数据目录，默认 ~/.lix（也可以用环境变量 LIX_HOME 指定）")
    common.add_argument("--verbose", action="store_true", help="在标准错误里列出每个请求的方法与路径；出错时附调用栈")
    sub = parser.add_subparsers(dest="command", metavar="<命令>")

    page = sub.add_parser("login", parents=[common], help="登录理想账号。默认打开本机页面（会打开浏览器）")
    how = page.add_mutually_exclusive_group()
    how.add_argument("--phone", help="拿不出浏览器时用：替用户申请短信（对话式登录的第一步）")
    how.add_argument("--code", help="对话式登录的第二步：提交用户收到的六位短信验证码")
    page.add_argument("--port", type=_port, default=config.PAGE_PORT,
                      help="登录页用的本机端口，默认 %d；被别的程序占用时自动换一个" % config.PAGE_PORT)

    sub.add_parser("export", parents=[common], help="打印这份登录的文本，供另一处运行 lix import。不联网")

    imported = sub.add_parser("import", parents=[common], help="把别处导出的登录文本导入这里。不联网")
    imported.add_argument("--text", help="要导入的登录文本；不写就从标准输入读")
    imported.add_argument("--replace", action="store_true", help="这里已经有一份登录时，用导入的这份替换它")

    status = sub.add_parser("status", parents=[common], help="是否已登录、登录到期时间、车辆数")
    status.add_argument("--check", action="store_true", help="向官方确认这份登录还能用（联网一次）")

    vehicles = sub.add_parser("vehicles", parents=[common], help="账号下的车辆：车牌、昵称、VIN、钥匙角色")
    vehicles.add_argument("--refresh", action="store_true", help="不用缓存，重新向官方取一次")

    query = sub.add_parser("feedback", parents=[common], help="查 AD 反馈记录。不带参数就是今天")
    times = query.add_mutually_exclusive_group()
    times.add_argument("--date", help="查某一天，如 2027-01-15")
    times.add_argument("--from", dest="start", help='起点，如 "2027-01-15 22:00"')
    query.add_argument("--to", dest="end", help='终点，要和 --from 一起用，如 "2027-01-16 02:00"；不写就是到现在')
    choice = query.add_mutually_exclusive_group()
    choice.add_argument("--plate", help="标注哪辆车的车架号：车牌号")
    choice.add_argument("--vin", help="标注哪辆车的车架号：车架号")
    choice.add_argument("--nickname", help="标注哪辆车的车架号：车辆昵称")
    query.add_argument("--no-merge", action="store_true", help="不把跨午夜的同一趟行程一起带出来")
    query.add_argument("--oldest-first", action="store_true", help="最早的记录排在前面（默认最新在前）")
    query.add_argument("--format", choices=("json", "text", "markdown"), default="json",
                       help="输出格式：json（默认）、text（纯文本逐条列出）、markdown（表格）")

    sub.add_parser("logout", parents=[common], help="删除这台机器上保存的登录（不联网）")
    return parser


class _Logging:
    """--verbose 时包在传输层外面：把每个请求的方法、主机与路径、结果写到标准错误。

    不写查询串、请求头、请求体和响应内容，所以令牌和 Cookie 不会出现在这里。
    """

    def __init__(self, inner, stream):
        self.inner, self.stream = inner, stream

    def __call__(self, method, url, headers, body=b""):
        target = urlsplit(url)
        path = target.path
        if path.startswith("/api/challenge/"):
            path = path.rsplit("/", 1)[0] + "/…"      # 末段是这一次验证的编号，不写出来
        label = "%s %s%s" % (method.upper(), target.hostname, path)
        try:
            response = self.inner(method, url, headers, body)
        except http.NetworkError as error:
            self._write(label + " 网络没有完成（%s）" % error.reason)
            raise
        self._write(label + " " + str(response[0]))
        return response

    def _write(self, line):
        self.stream.write(line + "\n")
        self.stream.flush()


def main(argv=None, *, stdin=None, stdout=None, stderr=None, home=None, transport=None, clock=time.time, open_browser=None,
         pause=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    stdin, stdout, stderr = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr
    for stream in (stdin, stdout, stderr):
        # Windows 中文系统的控制台和管道默认不是 UTF-8（是 GBK）。统一成 UTF-8：Agent 读管道时按 UTF-8 解码，
        # 不会因为反馈正文里一个表情符号就报错。控制台里看着乱码时，先执行 chcp 65001。
        if hasattr(stream, "reconfigure") and (getattr(stream, "encoding", None) or "").replace("-", "").lower() not in ("utf8", ""):
            stream.reconfigure(encoding="utf-8")
    verbose = False
    try:
        args = build_parser().parse_args(argv)
        if args.version:
            return _emit(stdout, {"ok": True, "version": VERSION})
        if not args.command:
            raise LixError("usage", "没有指定命令。运行 lix --help 查看用法。")
        verbose = args.verbose
        wire = _Logging(transport or http.RealTransport(), stderr) if verbose else (transport or http.RealTransport())
        return COMMANDS[args.command](Run(args, resolve_home(home, args.home), wire, clock, stdin, stdout, stderr, open_browser, pause))
    except LixError as error:
        return _emit(stdout, error.to_dict(), error.exit_code)
    except KeyboardInterrupt:
        # 用户按了 Ctrl+C。登录页的本机服务此时已经随之关闭。
        return _emit(stdout, {"ok": False, "status": "cancelled", "message": "已取消。"}, EXIT_CANCELLED)
    except Exception as error:
        # 走到这里说明是工具自己的缺陷。默认只报类别，细节写给本机的标准错误。
        if verbose:
            traceback.print_exc(file=stderr)
        return _emit(stdout, {"ok": False, "status": "error", "message": (
            "工具遇到了没有预料到的错误（%s）。可以加 --verbose 重新运行一次，把标准错误里的内容反馈给维护者。" % type(error).__name__)},
            EXIT_UPSTREAM)


def _now(clock):
    return datetime.fromtimestamp(clock(), config.TZ)


def _account(run):
    account = session.Account.load(run.home, run.transport, clock=run.clock)
    if run.pause is not None:              # 测试里换成一个只做记录的等待
        account.pause = run.pause
    return account


# ---- login ----

def _login(run):
    if run.args.port != config.PAGE_PORT and (run.args.phone is not None or run.args.code is not None):
        raise LixError("usage", "“--port”只用于本机页面登录，不能和“--phone”或“--code”一起用。")
    if run.args.phone is not None:
        payload, code = login_text.request_sms(run.home, run.transport, run.args.phone, clock=run.clock)
    elif run.args.code is not None:
        payload, code = login_text.submit_code(run.home, run.transport, run.args.code, clock=run.clock)
    else:
        payload, code = login_page.login(run.home, run.transport, clock=run.clock, port=run.args.port,
                                         open_browser=run.open_browser)
    return _emit(run.stdout, payload, code)


# ---- export / import ----

def _export(run):
    """把这份登录印成一段文本。标准输出只有这段文本，方便整段复制；提醒写在标准错误里。"""
    session_data, identity = transfer.extract(run.home, run.transport, clock=run.clock)
    run.stdout.write(transfer.encode(session_data, identity) + "\n")
    run.stdout.flush()
    expires = session_data["main"]["expires_at"]
    run.stderr.write(EXPORT_NOTE % (feedback.format(datetime.fromtimestamp(expires, config.TZ)) if expires is not None else "未知时间"))
    run.stderr.flush()
    return EXIT_OK


def _import(run):
    text = run.args.text if run.args.text is not None else None
    if text is None:
        if run.stdin.isatty():
            raise LixError("usage", NO_TEXT_MESSAGE)
        text = run.stdin.read()
    if not text.strip():
        raise LixError("usage", NO_TEXT_MESSAGE)
    transfer.install(run.home, *transfer.decode(text), clock=run.clock, replace=run.args.replace)
    account = session.Account.load(run.home, transfer.OFFLINE, clock=run.clock)
    return _emit(run.stdout, {"ok": True, "logged_in": True, "imported": True, **session.summary(account, run.clock()),
                              "next": "lix feedback"})


# ---- status ----

def _status(run):
    try:
        account = _account(run)
    except LixError as error:
        if error.status != "login_required" or run.args.check:
            # 没带 --check 时只报告“没有登录”；带了就要给出需要登录的完整提示。
            raise
        data = {"ok": True, "logged_in": False}
        if run.home.load_json(config.SESSION_FILE) is not None:
            data["reason"] = error.message
        ongoing = login_text.pending_status(run.home, clock=run.clock)
        if ongoing is not None:
            data["pending_login"] = ongoing
        return _emit(run.stdout, data)
    data = {
        "ok": True, "logged_in": True, **session.summary(account, run.clock()),
        "identity_valid_to": (
            feedback.format(datetime.fromtimestamp(account.identity.valid_to / 1000, config.TZ))
            if account.identity.valid_to is not None else None
        ),
        "vehicles": len(account.session["vehicles"]["items"]),
    }
    ongoing = login_text.pending_status(run.home, clock=run.clock)
    if ongoing is not None:
        data["pending_login"] = ongoing
    if run.args.check:
        account.token(config.MESSAGE_AUDIENCE, config.MESSAGE_SCOPE)
        data["checked"] = True
    return _emit(run.stdout, data)


# ---- vehicles ----

def _vehicles(run):
    items = api.vehicles(_account(run), refresh=run.args.refresh)
    payload = {"ok": True, "count": len(items), "vehicles": api.listed(items)}
    if items and any((item.get("key_role") or "unknown") == "unknown" for item in items):
        payload["note"] = ROLE_UNAVAILABLE_NOTE
    return _emit(run.stdout, payload)


# ---- feedback ----

def _validated_vin(raw):
    if raw is None:
        return None
    vin = raw.strip().upper()
    if not api.VIN_PATTERN.fullmatch(vin):
        raise LixError("usage", "车架号应该是 17 位，由数字和不带 I、O、Q 的大写字母组成。")
    return vin


def _quoted(value):
    return value if PLAIN_ARGUMENT.fullmatch(value) else '"' + value.replace('"', '\\"') + '"'


def _continue(args):
    """要用户选车标注时给 Agent 的下一条命令：保留原来的时间范围和输出选项，再加上选车参数。"""
    parts = ["lix", "feedback"]
    for flag, value in (("--date", args.date), ("--from", args.start), ("--to", args.end)):
        if value is not None:
            parts += [flag, _quoted(value)]
    if args.no_merge:
        parts.append("--no-merge")
    if args.oldest_first:
        parts.append("--oldest-first")
    if args.format != "json":
        parts += ["--format", args.format]
    parts.append("--plate <车牌>")
    return " ".join(parts)


def _resolve_annotation(account, args, explicit_vin, records_count):
    """在取回反馈记录后，解析本次查询的车辆标注；除非显式指定了无法匹配的车辆，否则绝不阻断返回记录。"""
    if explicit_vin is not None:
        vehicle = {"vin": explicit_vin, "plate": "", "nickname": "", "key_role": "unknown"}
        return vehicle, {"source": "explicit", "from_notification": False}, None, [ANNOTATION_EXPLICIT_NOTE]
    try:
        items = api.vehicles(account)
    except LixError as error:
        if error.status != "upstream":
            raise
        annotation = {"source": "unresolved", "from_notification": False, "reason": "vehicles_unavailable"}
        return None, annotation, None, [VEHICLES_NOTE]
    try:
        resolution = api.resolve_vehicle(items, plate=args.plate, nickname=args.nickname)
    except LixError as error:
        if error.status == "vehicle_required":
            error.payload.update(count=records_count, **{"next": _continue(args)})
        raise
    annotation = {"source": resolution.source, "from_notification": False}
    if resolution.reason is not None:
        annotation["reason"] = resolution.reason
    if resolution.source == "explicit":
        return resolution.vehicle, annotation, None, [ANNOTATION_EXPLICIT_NOTE]
    if resolution.source == "default_primary":
        note = ANNOTATION_PRIMARY_WITH_SHARED_NOTE if len(items) > 1 else ANNOTATION_SINGLE_NOTE
        return resolution.vehicle, annotation, None, [note]
    if resolution.source == "default_single":
        notes = [ANNOTATION_SINGLE_NOTE]
        if resolution.reason == "role_unavailable":
            notes.append(ROLE_UNAVAILABLE_NOTE)
        return resolution.vehicle, annotation, None, notes
    if resolution.source == "unresolved":
        choice = {
            "status": "vehicle_required",
            "reason": resolution.reason,
            "message": resolution.message,
            "vehicles": api.listed(items),
            "next": _continue(args),
        }
        return None, annotation, choice, [resolution.message]
    return None, annotation, None, [NO_VEHICLE_NOTE]


def _feedback(run):
    args = run.args
    if args.end is not None and args.start is None:
        raise LixError("usage", "“--to”要和“--from”一起用。")
    explicit_vin = _validated_vin(args.vin)
    now = _now(run.clock)
    window = feedback.resolve_window(now=now, date=args.date, start=args.start, end=args.end, merge=not args.no_merge)
    account = _account(run)
    records, complete = feedback.collect(lambda number: api.notice_page(account, number), window)
    notes = [] if complete else [INCOMPLETE_NOTE]
    vehicle, vehicle_choice = None, None
    vehicle_annotation = {"source": "none", "from_notification": False}
    explicit_selector = explicit_vin is not None or args.plate is not None or args.nickname is not None
    if records or explicit_selector:
        vehicle, vehicle_annotation, vehicle_choice, extra_notes = _resolve_annotation(
            account, args, explicit_vin, len(records))
        if records or vehicle is None:
            notes.extend(extra_notes)
    data = feedback.result(
        records, window, vehicle, complete=complete, now=now, oldest_first=args.oldest_first,
        vehicle_annotation=vehicle_annotation, vehicle_choice=vehicle_choice,
    )
    if notes:
        data["note"] = "".join(notes)
    if args.format == "text":
        run.stdout.write(_plain_text(data, notes, oldest_first=args.oldest_first))
        run.stdout.flush()
        return EXIT_OK
    if args.format == "markdown":
        run.stdout.write(_markdown(data, notes, oldest_first=args.oldest_first))
        run.stdout.flush()
        return EXIT_OK
    return _emit(run.stdout, data)


def _cell(text):
    """表格单元格里的竖线会切断单元格，要转义；换行写成 <br>。正文里原本写在竖线前的反斜杠也一并转义。"""
    flat = text.replace("\r\n", "\n").replace("\n", "<br>")
    return re.sub(r"(\\*)\|", lambda match: "\\" * (2 * len(match.group(1)) + 1) + "|", flat)


def _vehicle_label(data):
    vehicle = data["vehicle"]
    if vehicle is None:
        return "未标注"
    name = vehicle["plate"] or "未登记"
    name += "（%s）· VIN " % vehicle["nickname"] if vehicle["nickname"] else " · VIN "
    name += vehicle["vin"]
    tags = []
    role = ROLE_LABELS.get(vehicle.get("key_role"))
    if role and vehicle.get("key_role") in ("primary", "shared"):
        tags.append(role)
    source = (data.get("vehicle_annotation") or {}).get("source")
    if source == "explicit":
        tags.append("指定标注")
    elif source in ("default_primary", "default_single"):
        tags.append("默认标注")
    if tags:
        name += "（%s）" % "，".join(tags)
    return name


def _choice_lines(choice):
    lines = ["", "候选车辆（如需为以上记录标注车架号，可选定一辆重跑）："]
    for item in choice["vehicles"]:
        role = ROLE_LABELS.get(item.get("key_role"), "角色未知")
        label = "%d. %s" % (item["index"], item["plate"])
        if item["nickname"]:
            label += "（%s）" % item["nickname"]
        label += " · %s · VIN %s" % (role, item["vin"])
        lines.append(label)
    lines.append("后续命令：" + choice["next"])
    return lines


def _plain_text(data, notes, *, oldest_first):
    lines = [
        "理想 AD 反馈记录",
        "车辆：" + _vehicle_label(data),
        "时间：%s 至 %s%s" % (data["range"]["from"], data["range"]["to"],
                             "（含跨午夜同一趟行程里的记录）" if data["range"]["merged"] else ""),
    ]
    if not data["count"]:
        lines += ["", "这段时间没有 AD 反馈记录。"]
    else:
        lines += ["", "共 %d 条，%s。" % (data["count"], "最早在前" if oldest_first else "最新在前")]
        for index, record in enumerate(data["records"], 1):
            lines.append("")
            lines.append("%d. %s" % (index, record["time"]))
            content_lines = record["content"].replace("\r\n", "\n").split("\n")
            lines += ["   " + line for line in content_lines]
    if data.get("vehicle_choice"):
        lines += _choice_lines(data["vehicle_choice"])
    for note in notes:
        lines += ["", "注：" + note]
    return "\n".join(lines) + "\n"


def _markdown(data, notes, *, oldest_first):
    lines = ["# 理想 AD 反馈记录", "", "车辆：" + _vehicle_label(data),
             "时间：%s 至 %s%s" % (data["range"]["from"], data["range"]["to"],
                                 "（含跨午夜同一趟行程里的记录）" if data["range"]["merged"] else ""), ""]
    if not data["count"]:
        lines.append("这段时间没有 AD 反馈记录。")
    else:
        lines += ["共 %d 条，%s。" % (data["count"], "最早在前" if oldest_first else "最新在前"), "",
                  "| 反馈时间 | 反馈内容 |", "| --- | --- |"]
        lines += ["| %s | %s |" % (record["time"], _cell(record["content"])) for record in data["records"]]
    if data.get("vehicle_choice"):
        lines += _choice_lines(data["vehicle_choice"])
    for note in notes:
        lines += ["", "注：" + note]
    return "\n".join(lines) + "\n"


# ---- logout ----

def _logout(run):
    session.logout(run.home)
    return _emit(run.stdout, {"ok": True, "logged_out": True, "note": LOGOUT_NOTE})


COMMANDS = {"login": _login, "status": _status, "vehicles": _vehicles, "feedback": _feedback, "logout": _logout,
            "export": _export, "import": _import}


if __name__ == "__main__":
    sys.exit(main())
