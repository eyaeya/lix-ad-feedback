# lix 命令参考

全部命令、参数、输出字段与退出码。先读 `SKILL.md`，这里只在需要核对细节时查。

- [运行方式](#运行方式)
- [退出码与类别](#退出码与类别)
- [lix status](#lix-status)
- [lix login](#lix-login)
- [lix vehicles](#lix-vehicles)
- [lix feedback](#lix-feedback)
- [lix export](#lix-export)
- [lix import](#lix-import)
- [lix logout](#lix-logout)

## 运行方式

```bash
python3 <skill 目录>/scripts/lix.py <命令> [参数]
```

- 只依赖 Python 标准库，3.9 及以上。Windows 上 `python3` 可能不存在，改用 `py -3` 或 `python`。
- 输出一律是 UTF-8。Windows 控制台里看到乱码时先执行 `chcp 65001`。
- 每条命令在标准输出打印一个 JSON 对象。例外：`export` 打印一段文本；`feedback --format text` 打印纯文本逐条列表；`feedback --format markdown` 打印 Markdown 表格；`--help` 打印帮助文字（退出码 0）。
- 出错时同样是 JSON：`{"ok": false, "status": "<类别>", "message": "<说明>", …}`。`message` 可以直接转给用户。

所有子命令都接受下面两个参数，写在子命令**后面**（`lix status --verbose`）：

| 参数 | 作用 |
|---|---|
| `--home 目录` | 数据目录。默认 `~/.lix`，也可以用环境变量 `LIX_HOME` 指定 |
| `--verbose` | 在标准错误里列出每个请求的方法、主机、路径和状态码，网络没完成的也列出并注明类别。不含查询串、请求头和内容，所以不会带出凭据。出现没有预料的错误时附调用栈 |

## 退出码与类别

| 退出码 | `status` | 含义 |
|---|---|---|
| 0 | — | 成功 |
| 2 | `usage` | 参数不对；导入的文本不是 lix 导出的、不完整或被改动；这里已有登录（未加 `--replace`） |
| 2 | `code_rejected` | 对话式登录：验证码不对 |
| 3 | `login_required` | 没有登录，或保存的登录已经不可用。`message` 说明是哪一种（没登录、已失效、签名身份过期……） |
| 4 | `vehicle_required` | 显式指定的车牌/昵称没找到，或昵称对应不止一辆车。带 `vehicles` 清单和 `next` |
| 5 | `rate_limited` | 被官方限流。带 `retry_after`（秒；官方没给时没有这个字段） |
| 6 | `upstream` | 官方接口拒绝、返回异常，或本机数据目录读写不了。读取接口出错时可能带 `http_status` 或 `code`。**网络没完成**也是这一类，带 `stage`、`reason` 和 `"retryable": true`，见下面“网络没完成时” |
| 6 | `browser_unavailable` | 这台机器上看不到浏览器窗口，`lix login` 没法在这里完成。`next` 是 `lix import` |
| 6 | `timeout` | 登录页等了 10 分钟没有人完成 |
| 6 | `error` | 工具自身出了没有预料到的错误。`message` 里有异常的类型名；加 `--verbose` 重跑，标准错误里有调用栈 |
| 7 | `captcha_required` | 对话式登录遇到人机验证。对话里做不了，改走“页面复制 → 导入” |
| 130 | `cancelled` | 用户按了 Ctrl+C |

**网络没完成时**（超时、连接被断开、连不上、响应不完整）。云端机器上这很常见，所以工具对只读请求会有限次重发：

- **会自动重发的**：读通知列表、读车辆列表、换票。它们不改任何东西，重发是安全的。
  单个请求最多再发两次（先等 1 秒、再等 4 秒）；一次运行里所有请求加起来最多重发四次。
  所以网络不好时，一条命令可能要一两分钟。
- **不会自动重发的**：登录的每一步（申请短信、验证码、人机验证）、申请签名身份、续期主令牌。这些会改东西，或者结果说不清。
- 官方明确拒绝、限流（429）、要求重新登录：照旧立刻停下，不重发。

重发之后仍没完成时，输出形如：

```json
{"ok": false, "status": "upstream", "retryable": true, "stage": "feedback.page", "page": 1, "reason": "timeout",
 "message": "通知列表第 1 页没有完成：连接超时。已自动重试 2 次，仍未成功；稍后重新运行是安全的。"}
```

| 字段 | 说明 |
|---|---|
| `retryable` | `true` 表示这次没完成的请求只读、没改任何东西，过一会儿重新运行是安全的。登录步骤出错时没有这个字段 |
| `stage` | 哪一步：`feedback.page` 取通知列表、`vehicles.plate_list` 或 `vehicles.basics` 取车辆列表、`auth.token` 换票、`auth.renew` 续期 |
| `page` | 通知列表的第几页，从 1 数。只有取通知时出现 |
| `reason` | `timeout` 超时、`reset` 连接被断开、`tls` 安全连接没建立起来、`response` 响应不完整、`connection` 连不上 |

没有保存任何取到一半的结果：失败就是什么都没有，重新运行会从头取。续期主令牌时网络没完成不重发，但同样带
`"retryable": true`：下一次运行会用保存着的刷新令牌再试。

## lix status

不联网（除非加 `--check`）。

```json
{"ok": true, "logged_in": false}
```

```json
{
  "ok": true,
  "logged_in": true,
  "expires_at": "2027-03-19 22:06",
  "days_left": 89,
  "identity_valid_to": "2027-04-18 22:05",
  "vehicles": 3
}
```

| 字段 | 说明 |
|---|---|
| `reason` | 没登录、但这台机器上存过一份登录时出现，说明它为什么不可用 |
| `expires_at` / `days_left` | 登录的到期时间与剩余的整天数。官方没给到期时间时两者都是 `null` |
| `identity_valid_to` | 设备签名身份的到期时间。官方没给时为 `null` |
| `vehicles` | 上次取到的车辆数。`0` 可能只是还没取过（登录之后、第一次查车辆之前），不代表账号下没有车 |
| `pending_login` | 有一轮对话式登录进行到“等验证码”时出现：`{"status": "sms_sent", "expires_in": 剩余秒数}` |
| `checked` | 加了 `--check` 且通过时为 `true`：向官方确认过这份登录还能用 |

`--check` 会联网一次（做一次换票）。没通过时按对应的类别报错，通常是 `login_required`（退出码 3）。

## lix login

三种用法，互斥。已经登录时三种都不重新登录，而是返回（退出码 0）：

```json
{"ok": true, "logged_in": true, "already_logged_in": true, "expires_at": "…", "days_left": 89,
 "note": "这台机器上已经保存着登录，所以没有重新登录。要换账号，请先运行 lix logout。"}
```

### `lix login [--port 端口]`：本机页面

在 `127.0.0.1` 上起一个只服务这一次登录的页面，并打开浏览器。手机号、人机验证、短信验证码都在页面里完成，不经过调用工具的 AI。

- 成功：`{"ok": true, "logged_in": true, "expires_at": …, "days_left": …, "next": "lix feedback"}`，退出码 0。
- 这条命令会一直运行到登录完成或超时。命令的输出里**没有**那段可复制的登录文本——它在浏览器的成功页上。
- 默认端口 8767。被别的程序占用时自动换一个，并附 `note` 说明；人机验证只在 8767 上验证过。`--port 0` 表示用随机端口。
- 这台机器上看不到浏览器窗口时返回 `browser_unavailable`（退出码 6），`next` 是 `lix import`，不会空等：
  - 没有图形会话的机器（Linux 等既没有 `DISPLAY` 也没有 `WAYLAND_DISPLAY`，例如云主机、容器）立刻返回，不占端口；
  - 打开器报告了成功、但 20 秒内页面没有被加载，20 秒后返回。系统自带的打开器只要启动就算成功，页面有没有真的打开它不管；
  - 打开器自己报告失败时立刻返回。

  三种情况都没有发短信。macOS 和 Windows 不做第一种判断。
- 10 分钟没完成：`timeout`（退出码 6），`next` 是 `lix login`。
- 用户关掉页面或说“先不登了”：命令不会自己结束，会等到 10 分钟超时。这时把这条命令停掉就行，登录页随之关闭；停掉之后不会有登录被保存。
- 页面里失败（例如被限流、官方接口拒绝）：按对应类别报错（`rate_limited` 退出码 5，`upstream` 退出码 6），命令随即结束。
- 验证码输错不算失败：页面会提示，用户可以再输。

### `lix login --phone <手机号>`：对话式登录第一步

替用户向官方申请短信。手机号接受 `1` 开头的 11 位，可带 `+86`。

| 输出 | 退出码 |
|---|---|
| `{"ok": true, "status": "sms_sent", "retry_after": 60, "expires_in": 600, "next": "lix login --code <六位验证码>"}`。`retry_after` 是官方给的“多久之后才能再申请一条”，没给时没有这个字段 | 0 |
| `{"ok": false, "status": "captcha_required", "message": …, "next": "lix import"}`：官方先要求人机验证。没有发短信 | 7 |
| `rate_limited`、`upstream` | 5 / 6 |
| `usage`：手机号格式不对 | 2 |

成功后，进行中的登录保存 10 分钟。重新运行会覆盖上一轮。

### `lix login --code <六位验证码>`：对话式登录第二步

| 输出 | 退出码 | 进度 |
|---|---|---|
| 登录成功，同页面登录的成功输出 | 0 | — |
| `code_rejected`：验证码不对。带 `next` | 2 | 保留，可以再提交一次 |
| `usage`：验证码不是六位数字 | 2 | 保留 |
| `usage`：没有进行中的登录，或已超过 10 分钟。`message` 里说明重新开始 | 2 | 已丢弃 |
| `upstream`，`message` 是“理想账号接口拒绝了本次请求”：官方这一次没说清楚原因 | 6 | 保留，由用户决定是否再试一次 |
| `captcha_required`：验证码之后官方又要求人机验证 | 7 | 丢弃 |
| `rate_limited` | 5 | 丢弃 |

## lix vehicles

```json
{"ok": true, "count": 2, "vehicles": [
  {"index": 1, "plate": "浙A12345", "nickname": "豆豆", "vin": "…", "key_role": "primary"},
  {"index": 2, "plate": "未登记", "nickname": "", "vin": "…", "key_role": "shared"}
]}
```

- 只列名下（`owned`）和家人共享（`authorized`）且已交付/已激活的车；意向单、转让中、还在邀请中的不算。
- `key_role` 表示钥匙角色：`primary`（主钥匙）、`shared`（共享/家庭钥匙）、`unknown`（接口未提供可靠角色字段，例如退回到车牌接口时；此时另附 `note` 说明）。
- 车辆列表缓存一天，`--refresh` 不用缓存。
- 先读“车辆列表”接口（同时返回车牌、昵称、VIN 与主钥匙/共享角色）；它不可用时退到“车牌”接口（不含可靠钥匙角色字段）。两个接口都取不到时是 `upstream`。

## lix feedback

| 参数 | 说明 |
|---|---|
| （不带） | 今天 00:00 到现在 |
| `--date 2027-01-15` | 这一天 00:00 到次日 00:00。也接受 `2027年1月15日`、`2027/01/15` |
| `--from "2027-01-15 22:00"` | 从这一刻到现在。只写日期就是当天 0 点 |
| `--to "2027-01-16 02:00"` | 到这一刻为止。必须和 `--from` 一起用，不能单独给 |
| `--plate` / `--vin` / `--nickname` | 显式指定要标注哪辆车的车架号，三者互斥。车牌不分大小写，忽略空格和 `·`、`-`；昵称要和 App 里的完全一样；给了 `--vin` 会先校验格式且不去取车辆列表 |
| `--no-merge` | 不把跨午夜的同一趟行程带出来，严格按时间范围取 |
| `--oldest-first` | 最早的排在前面。默认最新在前 |
| `--format` | `json`（默认）、`text`（纯文本逐条列出，无表格）、`markdown`（Markdown 表格，仅在需要表格时使用）。出错时仍然是 JSON |

`--date` 不能和 `--from` / `--to` 同时给。时间一律按北京时间。

```json
{
  "ok": true,
  "generated_at": "2026-12-19 10:30",
  "timezone": "Asia/Shanghai",
  "range": {"from": "2026-12-19 00:00", "to": "2026-12-19 10:30", "kind": "today", "merged": true},
  "complete": true,
  "count": 3,
  "vehicle": {"vin": "…", "plate": "浙A12345", "nickname": "豆豆", "key_role": "primary"},
  "vehicle_annotation": {"source": "default_primary", "from_notification": false},
  "records": [
    {"vin": "…", "time": "2026-12-19 08:30", "content": "反馈正文"},
    {"vin": "…", "time": "2026-12-19 00:12", "content": "反馈正文"},
    {"vin": "…", "time": "2026-12-18 23:40", "content": "反馈正文"}
  ],
  "note": "官方通知本身不带车辆信息；本次结果中的车架号按账号下的车辆默认标注，并非从通知中解析。"
}
```

上面例子里 `range.from` 是今天 0 点，记录里却有昨天 23:40 的那一条：它和今天 00:12 的那条隔了不到两小时，属于同一趟行程。

| 字段 | 说明 |
|---|---|
| `range` | 用户要的时间范围。`kind` 是 `today`、`date` 或 `range`；`merged` 表示会把跨午夜的记录带出来（用 `--from`/`--to` 或 `--no-merge` 时为 `false`） |
| `records[].time` | 反馈时间，北京时间，到分钟。年份取自这条通知的发出时间 |
| `records[].content` | 反馈正文，原样。里面可能有换行 |
| `vehicle` | 本次查询标注的车辆（含 `key_role`）；未能确定时为 `null`，此时每条的 `vin` 也是 `null`。用 `--vin` 指定时 `plate`、`nickname` 为空字符串、`key_role` 为 `unknown` |
| `vehicle_annotation` | 说明 `vehicle` 与 `records[].vin` 的来源：`source` 为 `explicit`（显式指定）、`default_primary`（唯一主钥匙车自动标注）、`default_single`（账号仅有一辆非主钥匙或角色未知车辆）、`unresolved`（未能自动确定）或 `none`（无记录或无车辆）；`from_notification` 恒为 `false`，表明通知本身不含车辆标识。未能确定或缺少角色字段时另带 `reason` |
| `vehicle_choice` | 多车且未能自动确定默认标注车辆时出现（此时退出码仍为 0，且 `records` 已照常返回，`vin` 为 `null`）。含 `status`（`vehicle_required`）、`reason`（`multiple_primary_vehicles` / `no_primary_vehicle` / `role_unavailable`）、`message`、`vehicles` 清单和 `next` 后续命令 |
| `complete` | `false` 表示通知取到了页数上限（40 页）还没取全，结果可能不全 |
| `note` | 需要告诉用户的补充说明（通知不含车辆信息及标注来源、结果可能不全、退回接口无角色字段、车辆列表没取到、账号下没有车辆等）。可能不止一句 |

**规则**

- 只认“通知”里类型为 200 的消息，标题形如 `您1月15日9点30分的AD反馈成功`。
- 相邻两条反馈间隔不超过两小时算同一趟行程：从时间窗内的反馈出发逐条递推关联（例如 0 点后的反馈关联到 0 点前两小时内的反馈，再以这条 0 点前反馈继续往前关联两小时内的反馈，直到再往前两小时没有记录为止；若窗口内没有反馈，不会单独带出 0 点前的记录）。查今天时向前关联，查某一天时前后都关联，`--from`/`--to` 不关联。
- 顺序照通知列表（最新在前），只按消息编号去重。同一分钟的多次反馈都保留。
- **取通知与选车解耦**：先取回时间窗内的反馈记录，再解析车辆标注。未显式指定车辆时：
  - 账号下恰好只有一辆主钥匙车（即使同时有多辆共享/家庭钥匙车），自动用这辆主钥匙车作默认标注；
  - 账号下只有一辆车，直接用它作默认标注；
  - 有多辆主钥匙车、只有多辆共享车、或退回到车牌接口无法区分角色时，**直接返回全部记录**（退出码 0，`vehicle` 和 `records[].vin` 为 `null`），并在 `vehicle_choice` 里给出候选清单和 `next` 命令，不凭列表顺序或昵称猜测。
  - 显式给出 `--plate`、`--vin` 或 `--nickname` 时，始终优先校验并采用显式指定（即使这段时间没有记录，也会校验指定的车牌或昵称是否存在，避免把拼错的车牌误当作“没有记录”）；仅当指定的车没找到或昵称对应不止一辆车时，返回退出码 4（`vehicle_required`），带 `vehicles`、`count` 和 `next`。

**纯文本输出**（`--format text`，逐条列出，不用表格）：

```text
理想 AD 反馈记录
车辆：浙A12345（豆豆）· VIN …（主钥匙，默认标注）
时间：2026-12-19 00:00 至 2026-12-19 10:30（含跨午夜同一趟行程里的记录）

共 3 条，最新在前。

1. 2026-12-19 08:30
   反馈正文
```

**Markdown 输出**（`--format markdown`，仅在需要表格时使用）：

```markdown
# 理想 AD 反馈记录

车辆：浙A12345（豆豆）· VIN …（主钥匙，默认标注）
时间：2026-12-19 00:00 至 2026-12-19 10:30（含跨午夜同一趟行程里的记录）

共 3 条，最新在前。

| 反馈时间 | 反馈内容 |
| --- | --- |
| 2026-12-19 08:30 | 反馈正文 |
```

## lix export

把这份登录印成一段文本，供另一处的 lix 导入。不联网。登录成功的页面上给出的就是同一段文本；这个命令用于登录当时没复制、之后还要再用一次的时候。

- 标准输出**只有**这段文本（以 `LIX1.` 开头，每行不超过 76 列），方便整段复制。
- 标准错误有一句提醒：这段文本就是登录凭据。
- 没有可用登录时是 `login_required`。

文本里只有登录必需的内容：登录位、设备标识、主令牌、服务端 Cookie、设备签名身份。不含车辆缓存、手机号。约 1.4 KB。

## lix import

把别处导出的登录文本写进这台机器。不联网。

- 文本用 `--text` 给出；不给时从标准输入读（`lix import < 文件`，或经管道，例如 macOS 上 `pbpaste | lix import`）。在终端里直接运行、既没有 `--text` 也没有输入，是 `usage`。
- 空白（空格、换行、制表符）无所谓。其余任何一点不同都会被拒绝，不会写入任何东西。
- 被拒绝的原因写在 `message` 里，都是 `usage`：不是 lix 导出的文本；不完整或被改动；两边的 lix 版本对不上；内容已经不能用；这里已有一份能用的登录（最后一种带 `next: "lix import --replace"`）。
- 不可用的旧登录可以直接覆盖。
- 成功：`{"ok": true, "logged_in": true, "imported": true, "expires_at": …, "days_left": …, "next": "lix feedback"}`。

## lix logout

删除这台机器上保存的登录和进行中的对话式登录。不联网，保留设备签名身份。

```json
{"ok": true, "logged_out": true, "note": "只删除了这台机器上保存的登录，没有向官方服务器注销。"}
```

没有找到服务端注销登录的接口。这份登录在到期之前在官方那里仍然有效；别处的副本不受影响。

## lix --version

```json
{"ok": true, "version": "0.2.1"}
```
