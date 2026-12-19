"""本机登录页：在 127.0.0.1 上起一个只服务这一次登录的页面，让用户在浏览器里用短信登录。

页面地址带一次性随机路径令牌；只认本机的 Host、本页的来源和本页设下的会话 Cookie。手机号、官方人机验证、
验证码都在页面里完成，不经过调用工具的 AI 助手。登录凭据由这里直接交给 session 保存。

页面结构参照 webapp/backend 的 sms_page.html 与 static/captcha.js。人机验证只有顶象（DX）在本机页面上实测过；
极验（JY）和阿里云（ALI）照官方 SDK 的接法移植，还没有在本机来源上验证。
"""

from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser

from . import config, identity, session, transfer
from .login import LoginClient, SmsLogin
from .errors import EXIT_OK, EXIT_UPSTREAM, LixError

HOST = "127.0.0.1"
COOKIE = "lix_login"
LOGIN_TIMEOUT = 600                 # 秒。这么久还没在浏览器里完成就退出
OPEN_GRACE = 20                     # 秒。打开器说打开了，这么久页面还没有被加载，就当作这台机器上看不到浏览器
BODY_LIMIT = 64 * 1024              # 页面请求的请求体上限
DISCARD_LIMIT = 1024 * 1024         # 超限的请求体先读掉这么多再回应，免得浏览器只看到连接被重置
PROOF_LIMIT = 16 * 1024             # 人机验证证明的长度上限（字符）

FORBIDDEN_DETAIL = "登录页只接受从本机这一个页面发起的请求。"
NOT_FOUND_DETAIL = "页面不存在。"
TOO_LARGE_DETAIL = "请求内容过大，已拒绝。"
BAD_INPUT_DETAIL = "输入格式不正确，请检查手机号、六位验证码。"
BAD_SESSION_DETAIL = "本机登录会话无效，请刷新页面。"
BUSY_DETAIL = "上一次请求还在进行，请等它结束，不要重复提交。"
WRONG_STEP_DETAIL = "当前这一步不能执行这个操作，请按页面提示继续。"
UNEXPECTED_DETAIL = "登录过程中出现了没有预料到的错误，已停止。请回到对话窗口，重新运行 lix login。"
ALREADY_NOTE = "这台机器上已经保存着登录，所以没有重新登录。要换账号，请先运行 lix logout。"
# 端口被占用时用它拼提示；人机验证只在默认端口上验证过，所以要说清楚。
OTHER_PORT_NOTE = "端口 %d 被别的程序占用，这次登录页换了别的端口。如果人机验证加载失败，请先退出占用 %d 的程序，再重新运行 lix login。"
TIMEOUT_MESSAGE = "登录页在 %d 分钟内没有完成登录，已经关闭。需要登录时请重新运行 lix login。" % (LOGIN_TIMEOUT // 60)
BROWSER_MESSAGE = ("这台机器上看不到浏览器窗口，没法在这里完成登录。请在你自己的电脑上运行 lix login，"
                   "登录成功后在页面上点“复制”，把复制到的文本交给这里的 AI 助手运行 lix import；"
                   "实在没有别的电脑时，也可以改用对话式登录（lix login --phone）。")

PHONE = re.compile(r"(?:\+86)?1\d{10}")
CODE = re.compile(r"\d{6}")
TERMINAL = ("complete", "stopped")


def display_available(platform=None, environment=None):
    """这台机器上有没有给人看的浏览器窗口可开。

    macOS 和 Windows 默认有。类 Unix（Linux 等）看有没有图形会话：DISPLAY 或 WAYLAND_DISPLAY 任一非空。
    云主机、容器、远程登录的机器没有图形会话，系统自带的打开器启动了也打不开页面，所以不等到那一步。
    """
    name = sys.platform if platform is None else platform
    if name == "darwin" or name[:3] == "win":
        return True
    env = os.environ if environment is None else environment
    return any(env.get(key) for key in ("DISPLAY", "WAYLAND_DISPLAY"))


def _no_browser():
    return {"ok": False, "status": "browser_unavailable", "message": BROWSER_MESSAGE, "next": "lix import"}, EXIT_UPSTREAM


def login(home, transport, *, clock=time.time, port=config.PAGE_PORT, open_browser=None, timeout=LOGIN_TIMEOUT,
          open_grace=OPEN_GRACE, platform=None, environment=None):
    """打开本机登录页，等用户完成登录。返回 (给标准输出的 JSON, 退出码)。

    已经登录时不重新登录；看不到浏览器时不空等；超过 timeout 秒没完成就关闭页面。
    """
    existing = already_logged_in(home, transport, clock=clock)
    if existing is not None:
        return existing, EXIT_OK
    if not display_available(platform, environment):
        return _no_browser()                # 没有图形会话：不占端口，也不去启动打不开页面的打开器
    flow = _Flow(home, transport, clock)
    try:
        server, note = _Server(flow, port), None
    except OSError:
        if port == 0:
            raise LixError("upstream", "无法在本机启动登录页服务；请检查本机网络或端口限制。") from None
        try:
            server, note = _Server(flow, 0), OTHER_PORT_NOTE % (port, port)
        except OSError:
            raise LixError("upstream", "无法在本机启动登录页服务；请检查本机网络或端口限制。") from None
    with server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            url = "http://%s:%d/%s" % (HOST, server.server_address[1], flow.token)
            if not _open(open_browser, url):
                # 指向“本机登录 → 页面上复制 → 这里导入”。对话式登录只是备选，不放进 next：Agent 往往照着 next 直接执行。
                return _no_browser()
            deadline = time.monotonic() + timeout
            # 打开器说打开了还不够：系统自带的打开器（Linux 上的 xdg-open）只要启动就算成功，页面有没有真的打开它不管。
            # 页面被加载过才算数；之后一直等到用户完成，或到了整体时限。
            if not flow.viewed.wait(min(open_grace, timeout)):
                return _no_browser()
            if not flow.done.wait(max(deadline - time.monotonic(), 0)):
                return {"ok": False, "status": "timeout", "message": TIMEOUT_MESSAGE, "next": "lix login"}, EXIT_UPSTREAM
        finally:
            server.shutdown()
        payload, code = flow.outcome
    if code == EXIT_OK and note:
        payload["note"] = note
    return payload, code


def already_logged_in(home, transport, *, clock):
    """这台机器上已经有一份能用的登录时，返回“已登录”的输出；否则返回 None。不联网。页面登录和对话式登录共用。"""
    try:
        account = session.Account.load(home, transport, clock=clock)
    except LixError:
        return None               # 没有登录，或保存的登录已经不可用
    return {"ok": True, "logged_in": True, "already_logged_in": True, **session.summary(account, clock()),
            "note": ALREADY_NOTE}


def _open(open_browser, url):
    try:
        return bool((open_browser or webbrowser.open)(url))
    except Exception:
        return False


class _Flow:
    """这一次登录的状态。页面请求由多个线程处理，同一时刻只允许一个操作在改它。"""

    def __init__(self, home, transport, clock):
        self.home, self.transport, self.clock = home, transport, clock
        self.token, self.cookie = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.viewed = threading.Event()      # 浏览器确实加载了页面
        self.view = {"status": "idle"}
        self.outcome = None
        self.login = self.account = None

    def perform(self, action, data):
        """执行登录的一步，返回 (给页面的 HTTP 状态码, 给页面的 JSON, 本次调用是否进入终态)。"""
        if not self.lock.acquire(blocking=False):
            return 409, {"detail": BUSY_DETAIL}, False
        try:
            if self.view["status"] != {"start": "idle", "captcha": "captcha_required", "code": "sms_sent"}[action]:
                return 409, {**self.view, "detail": WRONG_STEP_DETAIL}, False
            try:
                return self._succeeded(self._step(action, data))
            except LixError as error:
                return self._failed(error)
            except Exception as error:
                return self._crashed(error)
        finally:
            self.lock.release()

    def _step(self, action, data):
        if action == "start":
            signing = identity.ensure_identity(self.home, self.transport, clock=self.clock)
            client = LoginClient(signing.device_id, self.transport, clock=self.clock)
            self.login = SmsLogin(client, clock=self.clock)
            self.account = session.Account(self.home, self.transport, device_id=signing.device_id,
                                           identity=signing, clock=self.clock)
            return self.login.start(data["phone"])
        result = self.login.submit_captcha(data["proof"]) if action == "captcha" else self.login.submit_code(data["code"])
        if result["status"] == "complete":          # 两条路都可能在这里登录成功：验证码，或验证码之后的人机验证
            self.account.sign_in(self.login.credentials, self.login.client.cookies())
            self.home.delete(config.PENDING_FILE)   # 之前对话式登录做到一半的进度随之作废
        return result

    def _succeeded(self, result):
        view = dict(result)
        if result["status"] == "complete":
            summary = session.summary(self.account, self.clock())
            view["expires_at"] = summary["expires_at"]
            # 登录成功的同时给页面一段可以复制给另一处的文本（见 transfer.py），用户不用再回来找 Agent 要。
            view["export"] = transfer.encode(*transfer.extract(self.home, self.transport, clock=self.clock))
            self.outcome = ({"ok": True, "logged_in": True, **summary, "next": "lix feedback"}, EXIT_OK)
        self.view = view
        return 200, view, result["status"] in TERMINAL

    def _failed(self, error):
        # 验证码这一步遇到说不清的拒绝时，登录流程停在 sms_sent，由用户决定要不要手动再试。
        stage = self.login.stage if self.login is not None else "stopped"
        stage = stage if stage in ("captcha_required", "sms_sent") else "stopped"
        # 留在原来那一步时保留已有的信息（例如还要等多久才能再申请短信）；登录已停止时它不再适用。
        view = dict(self.view)
        if stage == "stopped":
            view.pop("retry_after", None)
        view.update(status=stage, detail=error.message)
        if error.retry_after is not None:
            view["retry_after"] = error.retry_after
        self.view = view
        if stage == "stopped":
            self.outcome = (error.to_dict(), error.exit_code)
        return {"rate_limited": 429, "code_rejected": 400}.get(error.status, 502), view, stage in TERMINAL

    def _crashed(self, error):
        view = {"status": "stopped", "detail": UNEXPECTED_DETAIL}
        self.outcome = ({"ok": False, "status": "error", "message": (
            "登录时工具遇到了没有预料到的错误（%s）。请重新运行 lix login；反复出现时把这个信息反馈给维护者。"
            % type(error).__name__)}, EXIT_UPSTREAM)
        self.view = view
        return 500, view, True


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, flow, port):
        super().__init__((HOST, port), _Handler)
        self.flow = flow

    def handle_error(self, request, client_address):
        """浏览器先关掉连接是常事。其余错误也不把调用栈打出来：页面请求里带着手机号和验证码。"""


class _Handler(BaseHTTPRequestHandler):
    """登录页的四个接口：页面、查状态、申请短信、交人机验证证明、交验证码。"""

    server_version = "lix"
    sys_version = ""
    timeout = 30                    # 浏览器预先连上却空闲的连接：到期自己断开
    FIELD = {"start": "phone", "captcha": "proof", "code": "code"}

    def log_message(self, format, *args):
        pass                        # 请求行里有路径令牌，不写访问日志

    def do_GET(self):
        self._dispatch(False)

    def do_POST(self):
        self._dispatch(True)

    def _dispatch(self, posted):
        server = self.server
        path = urllib.parse.urlsplit(self.path).path
        base = "/" + server.flow.token
        authority = "127.0.0.1:%d" % server.server_address[1]
        if self.headers.get("Host") != authority:
            return self._json(403, {"detail": FORBIDDEN_DETAIL})
        action = None
        if not posted and path == base:
            return self._page()
        # GET 只有查状态；POST 只有登录的三个步骤。
        allowed = self.FIELD if posted else {"status"}
        action = path[len(base) + 1:] if path.startswith(base + "/") else None
        if action not in allowed:
            return self._json(404, {"detail": NOT_FOUND_DETAIL})
        if posted and self.headers.get("Origin") != "http://" + authority:
            return self._json(403, {"detail": FORBIDDEN_DETAIL})
        if _cookie(self.headers.get("Cookie")) != server.flow.cookie:
            return self._json(401, {"detail": BAD_SESSION_DETAIL})
        if action == "status":
            return self._api("status", None)
        data = self._read_json(action) if posted else None
        if data is not None:
            self._api(action, data)

    def _page(self):
        cookie = "%s=%s; Path=/%s; Max-Age=%d; HttpOnly; SameSite=Strict" % (
            COOKIE, self.server.flow.cookie, self.server.flow.token, LOGIN_TIMEOUT)
        self.server.flow.viewed.set()        # 只有带着正确 Host、走对路径的请求才会走到这里
        self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"), [("Set-Cookie", cookie)])

    def _api(self, action, data):
        if action == "status":
            status, payload, finished = 200, self.server.flow.view, False
        else:
            status, payload, finished = self.server.flow.perform(action, data)
        try:
            self._json(status, payload)
        finally:
            # 只有真正把状态推进到终态的那次 POST 才通知主线程退出；即使浏览器提前断开连接，也要放行退出。
            if finished:
                self.server.flow.done.set()

    def _read_json(self, action):
        """读出并校验页面提交的一项内容。不合规时回给页面一句说明并返回 None；不回显用户输入。"""
        raw = self._read_body()
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            data = None
        value = data.get(self.FIELD[action]) if isinstance(data, dict) else None
        if action == "captcha":
            try:
                valid = (isinstance(value, str) and 0 < len(value) <= PROOF_LIMIT) or \
                    (isinstance(value, dict) and 0 < len(json.dumps(value)) <= PROOF_LIMIT)
            except (ValueError, TypeError):
                valid = False
        else:
            valid = isinstance(value, str) and bool((PHONE if action == "start" else CODE).fullmatch(value))
        if not valid:
            self._json(422, {"detail": BAD_INPUT_DETAIL})
            return None
        return {self.FIELD[action]: value}

    def _read_body(self):
        """按 Content-Length 读出请求体。读不了或超限时直接回给页面，返回 None。"""
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit() or len(length) > 12:
            self._json(400, {"detail": BAD_INPUT_DETAIL})
            return None
        size = int(length)
        if size > BODY_LIMIT:
            # 先把请求体读掉再回应，否则浏览器只看得到连接被重置，看不到说明。
            remaining = min(size, DISCARD_LIMIT)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, BODY_LIMIT))
                if not chunk:
                    break
                remaining -= len(chunk)
            self._json(413, {"detail": TOO_LARGE_DETAIL})
            return None
        return self.rfile.read(size)

    def _json(self, status, payload, headers=()):
        self._send(status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers)

    def _send(self, status, content_type, body, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Connection", "close")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True


def _cookie(header):
    try:
        morsel = SimpleCookie(header or "").get(COOKIE)
    except CookieError:
        return None
    return morsel.value if morsel is not None else None


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <link rel="icon" href="data:,">
  <title>登录理想账号 · lix</title>
  <style>
    :root { color-scheme: light; font-family: system-ui, -apple-system, sans-serif; color: #1f2a33; background: #f3f5f7; }
    * { box-sizing: border-box; }
    body { margin: 0; padding: 32px 16px; }
    main { max-width: 560px; margin: auto; }
    .eyebrow { color: #5d6f7c; font-size: .8rem; letter-spacing: .12em; }
    h1 { font-size: 1.8rem; line-height: 1.3; margin: 12px 0; }
    p { line-height: 1.65; }
    .intro, .hint { color: #52606d; font-size: .92rem; }
    .card { background: #fff; border: 1px solid #d8e0e6; border-radius: 20px; padding: 24px; margin-top: 24px; }
    h2 { margin: 0 0 20px; font-size: 1.2rem; }
    fieldset { border: 0; padding: 0; margin: 0; min-width: 0; }
    label { display: block; font-weight: 600; margin-bottom: 8px; }
    input, button { width: 100%; min-height: 48px; border-radius: 10px; font: inherit; }
    input { padding: 12px; border: 1px solid #a3b1bd; background: #fff; color: inherit; }
    input:focus-visible, button:focus-visible { outline: 3px solid #8fb8d8; outline-offset: 3px; }
    button { cursor: pointer; border: 0; background: #1f5f8b; color: #fff; padding: 12px 16px; margin-top: 18px; font-weight: 600; }
    button:disabled { opacity: .5; cursor: not-allowed; }
    #message { margin: 20px 0 0; padding: 12px 16px; border-radius: 10px; background: #e4edf3; overflow-wrap: anywhere; }
    #message[data-error="true"] { background: #fae9e3; color: #8b3523; }
    #export-text { display: block; width: 100%; min-height: 48px; box-sizing: border-box; font: .8rem/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      color: inherit; background: #f3f5f7; border: 1px solid #d8e0e6; border-radius: 10px; padding: 12px; resize: vertical; overflow-wrap: anywhere; }
    #copy-button { width: auto; margin-top: 12px; padding: 10px 20px; min-height: 44px; }
    [hidden] { display: none !important; }
    @media (max-width: 420px) { body { padding-top: 20px; } .card { padding: 20px; } h1 { font-size: 1.5rem; } }
  </style>
</head>
<body>
  <main>
    <div class="eyebrow">lix · 本机登录页</div>
    <h1>通过短信登录理想账号</h1>
    <p class="intro">这是 lix 工具（非官方）在你自己的电脑上打开的页面。手机号和验证码只交给理想的官方账号接口，不会出现在 AI 助手的对话里。登录成功后，这台电脑会保存这份登录约 90 天，用来查询 AD 智驾反馈记录。</p>
    <div id="message" role="status" aria-live="polite">正在读取本机登录状态…</div>

    <section id="phone-panel" class="card" hidden>
      <h2>1 · 接收短信验证码</h2>
      <form id="phone-form">
        <fieldset>
          <label for="phone">理想账号手机号</label>
          <input id="phone" type="tel" inputmode="tel" autocomplete="off" required pattern="1[0-9]{10}" maxlength="11">
          <p class="hint">点击后向理想官方申请一条验证码短信。如果官方先要求人机验证，完成之后才会申请短信。这里不会自动重发。</p>
          <button type="submit">发送验证码</button>
        </fieldset>
      </form>
    </section>

    <section id="captcha-panel" class="card" hidden>
      <h2>完成官方人机验证</h2>
      <p class="hint">点击后加载理想官方使用的验证服务（由第三方提供），请亲自完成弹窗里的滑块或点选。这个验证只能由人来做。</p>
      <button id="captcha-button" type="button">打开人机验证</button>
    </section>

    <section id="code-panel" class="card" hidden>
      <h2>2 · 输入短信验证码</h2>
      <form id="code-form">
        <fieldset>
          <label for="code">短信验证码</label>
          <input id="code" type="text" inputmode="numeric" autocomplete="one-time-code" required pattern="[0-9]{6}" minlength="6" maxlength="6">
          <p class="hint">输入刚收到的六位验证码。验证码不对时可以重新输入，这里不会自动再申请一条短信。</p>
          <button type="submit">验证并登录</button>
        </fieldset>
      </form>
    </section>

    <section id="done-panel" class="card" hidden>
      <h2>登录成功</h2>
      <p id="done"></p>
      <div id="export-box" hidden>
        <p class="intro">想让另一台电脑或云端的 AI 助手也用上这份登录：点“复制”，把下面这段文本粘贴给它，让它运行 lix import。
          只在这台电脑上用的话，可以不管它。</p>
        <textarea id="export-text" readonly rows="10" spellcheck="false" autocomplete="off" autocapitalize="off" aria-label="可以复制给另一处的登录文本"></textarea>
        <button id="copy-button" type="button">复制</button>
        <p class="hint">这段文本就是这份登录的凭据，有效期内谁拿到都能用。只交给你自己信任的 AI 助手，不要发到群里或公开的地方。</p>
      </div>
      <p class="hint">现在可以关闭这个页面，回到对话窗口继续。</p>
    </section>
    <p class="hint">手机号和验证码不写入浏览器存储，提交后输入框会清空。想换账号或遇到解决不了的问题，请回到对话窗口。</p>
  </main>
  <div id="captcha-container"></div>
  <button id="ali-trigger" type="button" hidden tabindex="-1" aria-hidden="true"></button>

  <script type="module">
    const el = id => document.getElementById(id);
    // 页面地址的路径就是这一次登录的令牌，所有请求都发到它下面。
    const base = location.pathname.replace(/\/+$/, '') + '/';
    const STATES = ['idle', 'captcha_required', 'sms_sent', 'complete', 'stopped'];
    let state = 'idle';
    let busy = true;
    let locked = false;      // 停止或完成之后不再发任何请求
    let captcha = null;
    const sdkLoads = new Map();

    function showMessage(text, error = false) {
      el('message').textContent = text;
      el('message').dataset.error = String(error);
    }

    function render() {
      const panels = { 'phone-panel': 'idle', 'captcha-panel': 'captcha_required', 'code-panel': 'sms_sent', 'done-panel': 'complete' };
      for (const [id, visibleState] of Object.entries(panels)) el(id).hidden = state !== visibleState;
      document.querySelectorAll('main fieldset, main button').forEach(control => { control.disabled = busy || locked; });
      el('copy-button').disabled = false;       // 登录完成后别的都不能再提交，复制仍然可以
      el('message').setAttribute('aria-busy', String(busy));
    }

    function applyResult(result) {
      if (!STATES.includes(result.status)) {
        locked = true; state = 'stopped';
        throw new Error('本机页面返回了认不出的状态，已停止继续请求。请回到对话窗口。');
      }
      state = result.status;
      if (state === 'stopped') {
        locked = true;
        showMessage((result.detail || '本次登录已停止。') + ' 请回到对话窗口，让助手重新运行 lix login。', true);
      } else if (state === 'captcha_required') {
        captcha = result.captcha;
        if (!captcha || !['DX', 'JY', 'ALI'].includes(captcha.strategy) || !captcha.app_id) {
          locked = true; state = 'stopped';
          showMessage('官方要求的人机验证方式是这里没有见过的，本次登录已停止。请回到对话窗口。', true);
        } else showMessage('需要先完成官方的人机验证。点击下面的按钮，在弹窗里完成滑块或点选。');
      } else if (state === 'sms_sent') {
        const wait = Number(result.retry_after);
        showMessage(`短信已申请，请输入收到的验证码。${wait > 0 ? `服务要求至少间隔 ${Math.ceil(wait)} 秒才能再申请一条。` : ''}`);
      } else if (state === 'complete') {
        locked = true;
        el('done').textContent = result.expires_at ? '这份登录有效至 ' + result.expires_at + '。' : '';
        const text = typeof result.export === 'string' ? result.export : '';
        el('export-text').value = text;
        el('export-text').rows = Math.max(3, Math.min(12, text.split('\n').length));
        el('export-box').hidden = !text;
        showMessage('登录成功，这份登录已经保存在这台电脑上。');
      } else showMessage('准备就绪。输入手机号，点击“发送验证码”。');
      render();
    }

    async function request(path, body) {
      let response;
      try {
        response = await fetch(base + path, {
          method: body === undefined ? 'GET' : 'POST',
          credentials: 'same-origin',
          headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
          ...(body === undefined ? {} : { body: JSON.stringify(body) })
        });
      } catch {
        locked = true; state = 'stopped';
        throw new Error('与本机页面的连接中断了，这次请求的结果未知，已停止继续请求。请回到对话窗口。');
      }
      let result;
      try { result = await response.json(); }
      catch {
        locked = true; state = 'stopped';
        if (response.status === 429) throw new Error('官方限制了这次请求（HTTP 429）。本次登录已停止，不会自动重试。');
        throw new Error('本机页面没有返回认得出的内容，这次请求的结果未知，已停止继续请求。请回到对话窗口。');
      }
      if (response.status === 429 || result.status === 'stopped') {
        locked = true; state = 'stopped';
        const detail = typeof result.detail === 'string' && result.detail ? result.detail : '官方限制了这次请求。';
        const wait = Number(result.retry_after);
        const waitHint = wait > 0 && !detail.includes(`${Math.ceil(wait)} 秒`) ? `建议至少等待 ${Math.ceil(wait)} 秒。` : '';
        const stopHint = detail.includes('已停止') ? '' : '本次登录已停止，不会自动重试。';
        throw new Error(`${detail}${waitHint}${stopHint}`);
      }
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : `本机请求失败（HTTP ${response.status}）。请回到对话窗口查看。`);
      return result;
    }

    async function perform(action) {
      if (busy || locked) return;
      busy = true;
      render();
      try { applyResult(await action()); }
      catch (error) { showMessage(error instanceof Error ? error.message : '登录没有完成，请回到对话窗口查看。', true); }
      finally { busy = false; render(); }
    }

    function loadSdk(url) {
      if (!sdkLoads.has(url)) {
        const loading = new Promise((resolve, reject) => {
          const script = document.createElement('script');
          script.src = url;
          script.async = true;
          script.onload = resolve;
          script.onerror = () => reject(new Error('人机验证服务加载失败。请检查网络；也可能这个验证服务不支持本机页面，请回到对话窗口。'));
          document.head.appendChild(script);
        });
        sdkLoads.set(url, loading);
        loading.catch(() => sdkLoads.delete(url));
      }
      return sdkLoads.get(url);
    }

    // 打开官方的人机验证；用户通过后把验证证明交给本机页面。三家服务的接法照官方 SDK 移植。
    function openCaptcha(config) {
      return new Promise((resolve, reject) => {
        let settled = false;
        let submitted = false;
        let instance;
        const closeHandlers = [];

        function finish(error, result) {
          if (settled) return;
          settled = true;
          for (const [node, handler] of closeHandlers) {
            if (node.onclick === handler) node.onclick = null;
          }
          instance?.hide?.();
          if (error) instance?.destroy?.();
          if (error) reject(error); else resolve(result);
        }

        function cancel() { finish(new Error('已取消人机验证。需要时可以再点一次按钮。')); }
        function close() { if (!submitted) cancel(); }

        async function send(proof) {
          if (settled || submitted || locked) return;
          submitted = true;
          try {
            const result = await request('captcha', { proof });
            if (settled) return;          // 弹窗已经关了：迟到的结果不再采用
            finish(null, result);
            return result;
          } catch (error) { finish(error); }
        }

        if (locked) { cancel(); return; }

        async function show() {
          if (config.strategy === 'ALI') {
            const [sceneId, prefix] = config.app_id.split(':');
            if (!sceneId || !prefix) throw new Error('官方给的阿里云人机验证配置不完整，本次登录已停止。');
            window.AliyunCaptchaConfig = { region: 'cn', prefix };
            await loadSdk('https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js');
            if (settled) return;
            window.initAliyunCaptcha({
              SceneId: sceneId, mode: 'popup', element: '#captcha-container', button: '#ali-trigger', language: 'cn', autoRefresh: false,
              getInstance(value) {
                instance = value;
                if (settled) { instance.hide(); instance.destroy?.(); return; }
                el('ali-trigger').click();
                for (const id of ['aliyunCaptcha-mask', 'aliyunCaptcha-btn-close']) {
                  const node = el(id);
                  if (node) {
                    const handler = () => { instance.hide(); close(); };
                    node.onclick = handler;
                    closeHandlers.push([node, handler]);
                  }
                }
              },
              onError() { if (!submitted) finish(new Error('阿里云人机验证没有完成。这个验证服务是否支持本机页面还没有确认，请回到对话窗口。')); },
              async captchaVerifyCallback(proof) {
                const result = await send(proof);
                const accepted = result?.status === 'sms_sent' || result?.status === 'complete';
                return { captchaResult: accepted, bizResult: accepted };
              }
            });
            return;
          }
          if (config.strategy === 'JY') {
            await loadSdk('https://p.ampmake.com/cfe/js/gt4.js');
            if (settled) return;
            window.initGeetest4({ captchaId: config.app_id, product: 'bind', language: 'zho', hideSuccess: true }, value => {
              instance = value;
              if (settled) { instance.destroy?.(); return; }
              instance.onReady(() => { if (!settled) instance.showCaptcha(); }).onSuccess(() => {
                if (!settled) void send(instance.getValidate());
              }).onError(() => {
                if (!submitted) finish(new Error('极验人机验证没有完成。这个验证服务是否支持本机页面还没有确认，请回到对话窗口。'));
              }).onClose(close);
            });
            return;
          }
          if (config.strategy !== 'DX') throw new Error('暂不支持这个人机验证服务，本次登录已停止。');
          await loadSdk('https://cdn.dingxiang-inc.com/ctu-group/captcha-ui/index.js');
          if (settled) return;
          instance = window._dx.Captcha(el('captcha-container'), {
            appId: config.app_id, style: 'popup', language: 'cn',
            success(proof) { void send(proof); }
          });
          instance.on('hide', close);
          instance.show();
        }

        show().catch(error => finish(error));
      });
    }

    el('phone-form').addEventListener('submit', event => {
      event.preventDefault();
      perform(() => {
        const phone = el('phone').value.trim();
        el('phone').value = '';
        return request('start', { phone });
      });
    });
    el('captcha-button').addEventListener('click', () => perform(() => openCaptcha(captcha)));
    // 复制给另一处的文本：优先写进剪贴板；浏览器不允许时退回到选中文本再复制；都不行就提示手动复制。
    el('copy-button').addEventListener('click', async () => {
      const box = el('export-text');
      const write = navigator.clipboard?.writeText?.bind(navigator.clipboard);
      let copied = false;
      try { if (write) copied = (await write(box.value)) !== false; } catch { copied = false; }
      if (!copied) {
        box.focus();
        box.select();
        try { copied = document.execCommand('copy'); } catch { copied = false; }
      }
      el('copy-button').textContent = copied ? '已复制' : '没有权限写入剪贴板：文本已经选中，请按 Ctrl+C（Mac 上 ⌘C）复制';
    });

    el('code-form').addEventListener('submit', event => {
      event.preventDefault();
      perform(() => {
        const code = el('code').value.trim();
        el('code').value = '';
        return request('code', { code });
      });
    });

    request('status').then(applyResult).catch(error => {
      locked = true;
      showMessage(error.message, true);
    }).finally(() => { busy = false; render(); });
  </script>
</body>
</html>
"""
