// lix 本机登录页脚本的测试：在假的 DOM 和假的 fetch 上把登录的各个步骤走一遍。
// 页面 HTML 从标准输入读入（它内嵌在 scripts/lix/login_page.py 里），由 test_lix_login_page.py 调用。
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const html = fs.readFileSync(0, 'utf8');
const scripts = [...html.matchAll(/<script(?: type="module")?>([\s\S]*?)<\/script>/g)];
assert.equal(scripts.length, 1, '页面只有一个内嵌脚本');
const source = scripts[0][1];
// 地址栏里的一次性路径令牌；页面脚本的请求都要带在它下面。
const TOKEN = 'fake-page-token-0123456789abcdef';
const BASE = '/' + TOKEN + '/';
const PHONE = '10000000000';
const CODE = '000000';
const EXPORT = 'LIX1.0a1b2c3d.fake-export-text-for-the-test';
const flush = () => new Promise(resolve => setImmediate(resolve));

async function fixture(initial = { status: 'idle' }) {
  const nodes = new Map();
  const requests = [];
  const loaded = [];
  const responses = [{ status: 200, payload: initial }];
  function node(id) {
    if (!nodes.has(id)) {
      nodes.set(id, { id, value: '', hidden: false, disabled: false, dataset: {}, textContent: '', handlers: {}, setAttribute() {},
        addEventListener(type, fn) { this.handlers[type] = fn; }, click() { this.handlers.click?.(); }, select() { this.selected = true; }, focus() {} });
    }
    return nodes.get(id);
  }
  // 页面用“main fieldset, main button”这个选择器统一禁用控件。
  const controls = ['phone-fieldset', 'code-fieldset', 'captcha-button'].map(node);
  let clip, fallbacks = 0, allowFallback = true;
  const context = vm.createContext({
    console,
    location: { pathname: '/' + TOKEN },
    navigator: { clipboard: { writeText: async text => { clip = text; } } },
    document: {
      getElementById: node, querySelectorAll: () => controls, createElement: () => ({}),
      head: { appendChild(script) { loaded.push(script.src); queueMicrotask(() => script.onload()); } },
      execCommand: command => { fallbacks += command === 'copy'; return allowFallback; },
    },
    fetch: async (url, options) => {
      requests.push({ url, ...options });
      const next = responses.shift();
      assert.ok(next, 'unexpected request ' + url);
      const response = typeof next === 'function' ? await next() : next;
      return { status: response.status, ok: response.status < 400,
        json: async () => { if (response.invalidJSON) throw Error('not json'); return response.payload; } };
    },
  });
  context.window = context;
  vm.runInContext(source, context);
  await flush();
  const submit = (form, value) => { const [field] = form === 'phone-form' ? ['phone'] : ['code']; node(field).value = value; node(form).handlers.submit({ preventDefault() {} }); };
  return { context, node, controls, requests, loaded, responses, submit, evaluate: expression => vm.runInContext(expression, context),
    copied: () => clip, fallbacks: () => fallbacks, refuseFallback: () => { allowFallback = false; } };
}

(async () => {
  // 约束写在页面上：手机号 11 位、验证码恰好 6 位；没有密码框；不使用浏览器存储；不预先加载外部脚本。
  const phoneInput = html.match(/<input id="phone"[^>]*>/)[0];
  assert.match(phoneInput, /pattern="1\[0-9\]\{10\}"/);
  assert.match(phoneInput, /maxlength="11"/);
  const codeInput = html.match(/<input id="code"[^>]*>/)[0];
  assert.match(codeInput, /pattern="\[0-9\]\{6\}"/);
  assert.match(codeInput, /minlength="6" maxlength="6"/);
  assert.doesNotMatch(html, /type="password"/);
  assert.doesNotMatch(html, /<script src=/);
  for (const storage of ['localStorage', 'sessionStorage', 'indexedDB', 'document.cookie']) assert.ok(!source.includes(storage), storage);

  // 1 打开页面：只查一次本机状态，不加载任何外部脚本。
  const flow = await fixture();
  assert.deepEqual(flow.requests.map(request => request.method + ' ' + request.url), ['GET ' + BASE + 'status']);
  assert.equal(flow.requests[0].credentials, 'same-origin');
  assert.equal(flow.loaded.length, 0);
  assert.equal(flow.node('phone-panel').hidden, false);
  assert.match(flow.node('message').textContent, /手机号/);
  assert.ok(flow.controls.every(control => !control.disabled));

  // 2 提交手机号：请求进行中不允许重复提交；成功后清空输入框，进入验证码这一步，不自动重发。
  let respond;
  flow.responses.push(() => new Promise(resolve => { respond = resolve; }));
  const send = form => flow.node(form).handlers.submit({ preventDefault() {} });
  flow.submit('phone-form', PHONE);
  send('phone-form');
  send('phone-form');
  assert.equal(flow.requests.length, 2, '进行中不重复提交');
  assert.ok(flow.controls.every(control => control.disabled));
  assert.deepEqual(JSON.parse(flow.requests[1].body), { phone: PHONE });
  assert.equal(flow.requests[1].method + ' ' + flow.requests[1].url, 'POST ' + BASE + 'start');
  respond({ status: 200, payload: { status: 'sms_sent', retry_after: 60 } });
  await flush();
  assert.equal(flow.node('phone').value, '', '手机号提交后清空');
  assert.equal(flow.node('code-panel').hidden, false);
  assert.equal(flow.node('phone-panel').hidden, true);
  assert.match(flow.node('message').textContent, /60 秒/);
  assert.equal(flow.requests.length, 2, '不自动重发短信');
  assert.ok(flow.controls.every(control => !control.disabled));

  // 3 验证码不对：留在验证码这一步，说明原因，可以重新输入。
  flow.responses.push({ status: 400, payload: { status: 'sms_sent', detail: '验证码验证未通过，请核对后重新输入。' } });
  flow.submit('code-form', CODE);
  await flush();
  assert.equal(flow.node('code-panel').hidden, false);
  assert.equal(flow.node('code').value, '', '验证码提交后清空');
  assert.match(flow.node('message').textContent, /验证码验证未通过/);
  assert.equal(flow.node('message').dataset.error, 'true');
  assert.ok(flow.controls.every(control => !control.disabled));
  assert.equal(flow.requests.length, 3, '不会自动再提交一次');

  // 4 验证码对了：登录完成，页面不再接受任何提交。
  flow.responses.push({ status: 200, payload: { status: 'complete', expires_at: '2027-04-15 16:00', export: EXPORT } });
  flow.submit('code-form', CODE);
  await flush();
  assert.equal(flow.node('done-panel').hidden, false);
  assert.equal(flow.node('code-panel').hidden, true);
  assert.match(flow.node('message').textContent, /登录成功/);
  assert.ok(!flow.node('message').textContent.includes('结果未知') && flow.node('message').dataset.error === 'false');
  assert.match(flow.node('done').textContent, /2027-04-15 16:00/);
  // 登录成功的同时给出可以复制给另一处的文本；其余控件都锁住了，复制按钮仍然可用。
  assert.equal(flow.node('export-box').hidden, false);
  assert.equal(flow.node('export-text').value, EXPORT);
  assert.equal(flow.node('copy-button').disabled, false);
  assert.ok(flow.controls.every(control => control.disabled));
  flow.submit('code-form', CODE);
  await flush();
  assert.equal(flow.requests.length, 4, '登录完成后不再发请求');

  // 5 中途刷新页面：只查状态，回到验证码这一步。
  const resumed = await fixture({ status: 'sms_sent', retry_after: 30 });
  assert.equal(resumed.requests.length, 1, '刷新只查状态');
  assert.equal(resumed.node('code-panel').hidden, false);
  assert.equal(resumed.node('phone-panel').hidden, true);

  // 6 本机页面返回了可以更正的错误（验证码不对之外的非终态）：说明原因，仍可继续。
  resumed.responses.push({ status: 502, payload: { status: 'sms_sent', detail: '官方接口暂时没有响应。' } });
  resumed.submit('code-form', CODE);
  await flush();
  assert.match(resumed.node('message').textContent, /没有响应/);
  assert.equal(resumed.node('code-panel').hidden, false);
  assert.ok(resumed.controls.every(control => !control.disabled));
  resumed.responses.push({ status: 401, payload: { detail: '本机登录会话无效，请刷新页面。' } });
  resumed.submit('code-form', CODE);
  await flush();
  assert.match(resumed.node('message').textContent, /刷新页面/);
  resumed.responses.push({ status: 409, payload: { detail: '上一次请求还在进行。' } });
  resumed.submit('code-form', CODE);
  await flush();
  assert.match(resumed.node('message').textContent, /还在进行/);

  // 7 限流、认不出的响应、连接中断：都是结果未知或已停止，不再发第二个请求。
  for (const invalidJSON of [false, true]) {
    const env = await fixture();
    env.responses.push({ status: 429, payload: { status: 'stopped', detail: '请求被限制。', retry_after: 60 }, invalidJSON });
    await env.evaluate("perform(() => request('start', { phone: '" + PHONE + "' }))");
    await env.evaluate("perform(() => request('start', { phone: '" + PHONE + "' }))");
    assert.equal(env.requests.length, 2);
    assert.ok(env.controls.every(control => control.disabled));
    assert.ok(env.node('message').textContent.includes('停止'));
  }
  // 后端 429 detail 已带等待秒数与“已停止”时，前端不重复拼接。
  const dedup = await fixture();
  dedup.responses.push({ status: 429, payload: { status: 'stopped', detail: '服务端限制请求，已停止，未自动重试；服务端建议至少等待 120 秒', retry_after: 120 } });
  await dedup.evaluate("perform(() => request('start', { phone: '" + PHONE + "' }))");
  assert.equal(dedup.node('message').textContent.split('120 秒').length - 1, 1);
  assert.equal(dedup.node('message').textContent.split('已停止').length - 1, 1);
  for (const failure of [() => { throw Error('connection lost'); }, { status: 200, invalidJSON: true }]) {
    const env = await fixture();
    env.responses.push(failure);
    await env.evaluate("perform(() => request('start', { phone: '" + PHONE + "' }))");
    await env.evaluate("perform(() => request('start', { phone: '" + PHONE + "' }))");
    assert.equal(env.requests.length, 2, '结果未知时不发第二个请求');
    assert.ok(env.controls.every(control => control.disabled));
    assert.ok(env.node('message').textContent.includes('结果未知'));
  }
  for (const initial of [{ status: 'stopped', detail: '本次登录已停止。' }, { status: 'captcha_required', captcha: { strategy: 'UNKNOWN', app_id: 'test-app' } }]) {
    const env = await fixture(initial);
    assert.ok(env.controls.every(control => control.disabled));
    assert.equal(env.loaded.length, 0);
    assert.match(env.node('message').textContent, /停止/);
  }

  // 8 顶象：点击按钮才加载验证服务；验证通过后把证明交给本机页面。
  const captcha = { status: 'captcha_required', captcha: { strategy: 'DX', app_id: 'test-app' } };
  const dx = await fixture(captcha);
  assert.equal(dx.node('captcha-panel').hidden, false);
  let dxOptions;
  const dxHandlers = {};
  dx.context._dx = { Captcha(container, options) { dxOptions = options; return { on(type, fn) { dxHandlers[type] = fn; }, show() {}, hide() { dxHandlers.hide(); } }; } };
  dx.node('captcha-button').handlers.click();
  await flush();
  await flush();
  assert.deepEqual(dx.loaded, ['https://cdn.dingxiang-inc.com/ctu-group/captcha-ui/index.js']);
  assert.equal(dxOptions.appId, 'test-app');
  assert.equal(dx.requests.length, 1, '打开人机验证不发请求');
  dx.responses.push({ status: 200, payload: { status: 'sms_sent' } });
  dxOptions.success('fake-proof');
  await flush();
  assert.equal(dx.requests.length, 2);
  assert.equal(dx.requests[1].method + ' ' + dx.requests[1].url, 'POST ' + BASE + 'captcha');
  assert.deepEqual(JSON.parse(dx.requests[1].body), { proof: 'fake-proof' });
  assert.equal(dx.node('code-panel').hidden, false);
  assert.equal(dx.node('captcha-panel').hidden, true);

  // 9 关掉人机验证弹窗：算取消，不提交证明，还可以再打开。
  const cancelled = await fixture(captcha);
  let hide;
  cancelled.context._dx = { Captcha() { return { on(type, fn) { hide = fn; }, show() {}, hide() {} }; } };
  cancelled.node('captcha-button').handlers.click();
  await flush();
  await flush();
  hide();
  await flush();
  assert.match(cancelled.node('message').textContent, /取消/);
  assert.equal(cancelled.requests.length, 1, '关闭弹窗不提交');
  assert.equal(cancelled.node('captcha-panel').hidden, false, '可以再打开');
  assert.ok(cancelled.controls.every(control => !control.disabled));

  // 10 极验。
  const jy = await fixture({ status: 'captcha_required', captcha: { strategy: 'JY', app_id: 'test-app' } });
  const callbacks = {};
  const jyInstance = { onReady(fn) { callbacks.ready = fn; return this; }, onSuccess(fn) { callbacks.success = fn; return this; },
    onError(fn) { callbacks.error = fn; return this; }, onClose(fn) { callbacks.close = fn; return this; }, showCaptcha() {}, getValidate() { return { lot_number: 'fake-lot' }; } };
  jy.context.initGeetest4 = (options, ready) => { assert.equal(options.captchaId, 'test-app'); ready(jyInstance); };
  jy.node('captcha-button').handlers.click();
  await flush();
  await flush();
  jy.responses.push({ status: 200, payload: { status: 'sms_sent' } });
  callbacks.success();
  await flush();
  assert.deepEqual(JSON.parse(jy.requests[1].body), { proof: { lot_number: 'fake-lot' } });
  assert.equal(jy.loaded[0], 'https://p.ampmake.com/cfe/js/gt4.js');

  // 11 阿里云：验证结果要等本机页面确认；官方再要求一次验证时告诉验证服务“没通过”。
  const ali = await fixture({ status: 'captcha_required', captcha: { strategy: 'ALI', app_id: 'scene:prefix' } });
  let aliOptions;
  ali.context.initAliyunCaptcha = options => { aliOptions = options; options.getInstance({ hide() {} }); };
  ali.node('captcha-button').handlers.click();
  await flush();
  await flush();
  assert.equal(ali.requests.length, 1);
  assert.equal(ali.loaded[0], 'https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js');
  let accept;
  ali.responses.push(() => new Promise(resolve => { accept = resolve; }));
  const outcome = aliOptions.captchaVerifyCallback('fake-proof');
  await flush();
  assert.deepEqual(JSON.parse(ali.requests[1].body), { proof: 'fake-proof' });
  accept({ status: 200, payload: { status: 'sms_sent' } });
  assert.deepEqual({ ...await outcome }, { captchaResult: true, bizResult: true });
  assert.equal(ali.node('code-panel').hidden, false);
  assert.equal(aliOptions.SceneId, 'scene');
  assert.equal(ali.context.AliyunCaptchaConfig.prefix, 'prefix');
  // 验证码之后官方又要求一次人机验证，而这次的证明没有被接受：如实告诉验证服务“没通过”，留在人机验证这一步。
  const aliAgain = { status: 'captcha_required', captcha: { strategy: 'ALI', app_id: 'scene:prefix' } };
  const again = await fixture({ status: 'sms_sent' });
  let againOptions;
  again.context.initAliyunCaptcha = options => { againOptions = options; options.getInstance({ hide() {} }); };
  again.responses.push({ status: 200, payload: aliAgain });
  again.submit('code-form', CODE);
  await flush();
  assert.equal(again.node('captcha-panel').hidden, false);
  assert.equal(again.node('code-panel').hidden, true);
  again.node('captcha-button').handlers.click();
  await flush();
  await flush();
  again.responses.push({ status: 200, payload: aliAgain });
  assert.deepEqual({ ...await againOptions.captchaVerifyCallback('fake-proof-2') }, { captchaResult: false, bizResult: false });
  assert.equal(again.node('captcha-panel').hidden, false, '可以再做一次');
  assert.ok(again.controls.every(control => !control.disabled));

  // 12 复制按钮：优先写进剪贴板；浏览器不允许时退回到选中文本再复制；都不行就提示手动复制。文本不进浏览器存储。
  const copy = await fixture({ status: 'complete', expires_at: '2027-04-15 16:00', export: EXPORT });
  assert.equal(copy.node('export-box').hidden, false);
  copy.node('copy-button').handlers.click();
  await flush();
  assert.deepEqual({ copied: copy.copied(), fallbacks: copy.fallbacks(), label: copy.node('copy-button').textContent },
    { copied: EXPORT, fallbacks: 0, label: '已复制' });
  copy.context.navigator.clipboard.writeText = async text => { copy.copied = text; throw Error('denied'); };
  copy.node('copy-button').handlers.click();
  await flush();
  assert.deepEqual({ fallbacks: copy.fallbacks(), selected: copy.node('export-text').selected, label: copy.node('copy-button').textContent },
    { fallbacks: 1, selected: true, label: '已复制' });
  copy.refuseFallback();
  copy.node('copy-button').handlers.click();
  await flush();
  assert.match(copy.node('copy-button').textContent, /Ctrl\+C/);
  assert.equal(copy.node('export-text').selected, true, '提示手动复制时文本已经选中');
  for (const storage of ['localStorage', 'sessionStorage', 'indexedDB']) assert.equal(storage in copy.context, false, storage);
  const withoutText = await fixture({ status: 'complete', expires_at: '2027-04-15 16:00' });
  assert.equal(withoutText.node('export-box').hidden, true, '没有可复制的文本时不显示这个框');
  assert.equal(withoutText.node('export-text').value, '');

  console.log('PASS: 登录页脚本——打开只查状态；提交中不重复；不自动重发、不自动重提；验证码错了可更正；完成后不再提交；刷新续接；可更正的错误不终止；限流、未知响应、断线即停；三家验证服务的加载、证明提交与取消；不使用浏览器存储；登录成功后的可复制文本与复制按钮。');
})().catch(error => { console.error(error); process.exitCode = 1; });
