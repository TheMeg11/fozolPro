// Dependency-free UI regression tests. Run: node --test tests/test_challenge_ui.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../webapp/app.js'), 'utf8');
const routeSource = source.slice(source.indexOf('  var CHALLENGE_FA'), source.indexOf("  Router.def('admin-channels'"));

class Element {
  constructor(tag, props, children) {
    this.tag = tag;
    Object.assign(this, props || {});
    this.style = {};
    this.children = children.flat(Infinity).filter(x => x !== null && x !== undefined && x !== false);
    this.listeners = {};
    this.classList = { toggle() {} };
  }
  appendChild(child) { this.children.push(child); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  input(value) { this.value = value; if (this.listeners.input) this.listeners.input(); }
  get textContent() { return this._text ?? this.children.map(x => x instanceof Element ? x.textContent : x).join(''); }
  set textContent(text) { this._text = text; }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      if (child instanceof Element) { const found = child.find(predicate); if (found) return found; }
    }
  }
}

function render(data) {
  let route, sheet, now = Date.parse('2026-12-04T10:00:00Z'), interval, reloads = 0;
  const calls = [], toasts = [], cleanup = [];
  const h = (tag, props, ...children) => new Element(tag, props, children);
  class Clock extends Date { static now() { return now; } }
  const ctx = { body: h('main'), header() {}, reload() { reloads++; }, onCleanup(fn) { cleanup.push(fn); } };
  const sandbox = {
    Router: { def(name, value) { route = value; } }, h,
    icon: () => '', iconBtn: () => '', SectionTitle: () => '', Empty: () => '', Skel: {},
    fa: n => new Intl.NumberFormat('fa-IR').format(n),
    faDigits: s => String(s).replace(/\d/g, d => '۰۱۲۳۴۵۶۷۸۹'[d]),
    mkFmt: opts => new Intl.DateTimeFormat('fa-IR-u-ca-persian', opts),
    Cache: { del() {} }, Date: Clock,
    useData(ctx, key, load, callback) { callback(data); },
    api(url, options) { calls.push({ url, ...options }); return Promise.resolve({}); },
    withLoading: (btn, promise) => promise,
    openSheet(value) { sheet = value; },
    confirmDialog: () => Promise.resolve(true),
    toast(...args) { toasts.push(args); }, errMsg: String,
    setInterval(fn) { interval = fn; return 1; }, clearInterval() {},
    setTimeout() { return 2; }, clearTimeout() {},
  };
  vm.runInNewContext(routeSource, sandbox, { filename: 'app.js:admin-challenge' });
  route.render(ctx);
  return { ctx, calls, toasts, cleanup,
    get sheet() { return sheet; },
    get reloads() { return reloads; },
    advance(ms) { now += ms; interval(); },
    open() { ctx.body.find(el => el.tag === 'button' && el.textContent === 'شروع چالش').onclick(); },
  };
}

const idle = { status: 'idle', reward_days: 3, top: [] };

test('time picker updates the Persian announcement and is submitted to the API', async () => {
  const page = render(idle);
  page.open();
  const input = page.sheet.body.find(el => el.type === 'time');
  const announcement = page.sheet.body.find(el => el.tag === 'textarea' && el.rows === 8);
  const preview = page.sheet.body.find(el => el.class === 'card small');
  assert.equal(input.value, '00:00');
  input.input('21:30');
  assert.match(preview.textContent, /ساعت ۲۱:۳۰ به وقت تهران/);
  page.sheet.actions[0].onClick(() => {}, {});
  await new Promise(setImmediate);
  assert.equal(page.calls[0].url, '/admin/challenge');
  assert.equal(page.calls[0].body.start_time, '21:30');
  assert.equal(page.calls[0].body.min_participants, 0);
  assert.match(page.calls[0].body.announce_text, /{{start_time}}/);
  assert.equal(page.reloads, 1);
});

test('editing the announcement is preserved when the time changes', () => {
  const page = render({ ...idle, status: 'scheduled', start_time: '09:15' });
  page.ctx.body.find(el => el.tag === 'button' && el.textContent.includes('ویرایش زمان')).onclick();
  const input = page.sheet.body.find(el => el.type === 'time');
  const announcement = page.sheet.body.find(el => el.tag === 'textarea' && el.rows === 8);
  const preview = page.sheet.body.find(el => el.class === 'card small');
  assert.equal(input.value, '09:15');
  announcement.input('متن شخصی ادمین در {{start_time}}');
  input.input('22:45');
  assert.equal(announcement.value, 'متن شخصی ادمین در {{start_time}}');
  assert.match(preview.textContent,/متن شخصی ادمین در ۲۲:۴۵/);
});

test('challenge test preview sends the current placeholder template only to the test endpoint', async () => {
  const page = render(idle);
  page.open();
  page.sheet.body.find(el => el.tag === 'button' && el.textContent.includes('📣 اعلان ثبت‌نام')).onclick();
  await new Promise(setImmediate);
  assert.equal(page.calls[0].body.action,'test_message');
  assert.equal(page.calls[0].body.message_type,'registration');
  assert.match(page.calls[0].body.announce_text,/{{prizes}}/);
});

test('registration can be closed from the challenge panel without using pause', async () => {
  const page = render({ ...idle, id:'run-1', status:'active', registration_open:true, remaining_sec:120 });
  page.ctx.body.find(el => el.tag === 'button' && el.textContent.includes('بستن ثبت‌نام')).onclick();
  await new Promise(setImmediate);
  assert.equal(page.calls[0].body.action,'registration_toggle');
  assert.equal(page.calls[0].body.registration_open,false);
});

test('invalid or empty start time is rejected before submission', () => {
  const page = render(idle);
  page.open();
  page.sheet.body.find(el => el.type === 'time').input('');
  page.sheet.actions[0].onClick(() => {}, {});
  assert.equal(page.calls.length, 0);
  assert.equal(page.toasts[0][1], 'error');
});

test('countdown decreases and start/end display uses Tehran independently of browser timezone', () => {
  const page = render({ status: 'scheduled', reward_days: 3, top: [], remaining_sec: 60,
    start_at: '2026-12-05T18:00:00Z', end_at: '2026-12-06T18:00:00Z' });
  const countdown = page.ctx.body.find(el => el.class === 'countdown');
  assert.equal(countdown.textContent, '۰۰:۰۱:۰۰');
  page.advance(10000);
  assert.equal(countdown.textContent, '۰۰:۰۰:۵۰');
  assert.match(page.ctx.body.textContent, /۲۱:۳۰/);
  assert.match(page.ctx.body.textContent, /شروع:/);
  assert.match(page.ctx.body.textContent, /تهران/);
  page.advance(60000);
  assert.equal(countdown.textContent, '۰۰:۰۰:۰۰');
  page.cleanup.forEach(fn => fn());
});

test('cancel button sends the shared cancellation API operation', async () => {
  const page = render({ status: 'active', reward_days: 3, remaining_sec: 120, top: [] });
  page.ctx.body.find(el => el.tag === 'button' && el.textContent.includes('لغو چالش')).onclick();
  assert.match(page.sheet.title, /لغو چالش/);
  page.sheet.actions[0].onClick(() => {}, {});
  await new Promise(setImmediate);
  assert.equal(page.calls[0].body.action, 'cancel');
  assert.match(page.calls[0].body.refund_message, /لغو شد/);
  assert.equal(page.reloads, 1);
});
