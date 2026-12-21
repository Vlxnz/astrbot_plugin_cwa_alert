const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const { setImmediate: settle } = require("node:timers/promises");
const vm = require("node:vm");

const read = (file) => readFileSync(join(__dirname, "../pages/settings", file), "utf8");
const html = read("index.html");
const app = read("app.js");

// Only the DOM operations used by the settings page; no browser or network required.
class Element extends EventTarget {
  children = [];
  attributes = new Map();
  dataset = {};
  className = "";
  classList = { add() {} };
  value = "";
  textContent = "";
  open = false;
  get options() { return this.children; }
  get text() { return this.textContent + this.children.map((c) => c.text).join(""); }
  getAttribute(key) { return this.attributes.get(key) ?? null; }
  setAttribute(key, value) { this.attributes.set(key, value); }
  removeAttribute(key) { this.attributes.delete(key); }
  append(...items) { this.children.push(...items); }
  add(item) { this.append(item); }
  replaceChildren(...items) { this.children = items; }
  showModal() { this.open = true; }
  close(value = "") {
    this.open = false;
    this.returnValue = value;
    this.dispatchEvent(new Event("close"));
  }
  async fire(type = "click", changes = {}) {
    assert.ok(!this.disabled, "control is disabled");
    Object.assign(this, changes);
    const accepted = this.dispatchEvent(new Event(type, { cancelable: true }));
    if (type === "cancel" && accepted) this.close();
    await settle();
  }
  find(predicate) {
    if (predicate(this)) return this;
    for (const item of this.children) {
      const match = item.find(predicate);
      if (match) return match;
    }
  }
  querySelector(selector) {
    return this.find((item) => selector.startsWith(".") &&
      String(item.className || "").split(/\s+/).includes(selector.slice(1)));
  }
  querySelectorAll(selector) {
    const found = [];
    const visit = (item) => {
      if (selector.startsWith(".") &&
          String(item.className || "").split(/\s+/).includes(selector.slice(1))) found.push(item);
      for (const child of item.children) visit(child);
    };
    for (const child of this.children) visit(child);
    return found;
  }
}

async function mount(reply = () => ({ ok: true, revision: 8 })) {
  const ids = {};
  const tabs = [];
  for (const [tag] of html.matchAll(/<\w+\b[^>]*>/g)) {
    const el = new Element();
    for (const [, key, value] of tag.matchAll(/([\w-]+)="([^"]*)"/g)) el.setAttribute(key, value);
    el.hidden = /\shidden\b/.test(tag);
    const id = el.getAttribute("id");
    if (id) {
      assert.ok(!ids[id], "duplicate id: " + id);
      ids[id] = el;
    }
    if (el.getAttribute("aria-controls")) tabs.push(el);
  }
  const calls = [];
  const targets = ["North", "South"].map((display_name, i) => ({
    display_name, id: String(i), target_umo: "bot:GroupMessage:" + i, available: i === 0,
  }));
  const subscriptions = targets.map(({ id, target_umo }) => ({
    id, target_umo, enabled: true, cities: ["臺北市"], alert_types: ["typhoon"],
    forecast_enabled: true, forecast_times: ["07:30"], media_types: [],
    weather_card_enabled: false,
  }));
  const snapshot = {
    revision: 7, targets, source_state: { active_source: "rss" },
    settings: { enabled: true, source_mode: "auto", poll_interval_seconds: 120, subscriptions },
  };
  const bridge = {
    ready() {},
    apiGet: () => structuredClone(snapshot),
    apiPost(endpoint, body) {
      calls.push([endpoint, structuredClone(body)]);
      return reply(endpoint, body);
    },
  };
  const document = {
    createElement: () => new Element(), getElementById: (id) => ids[id],
    querySelector: () => new Element(),
    querySelectorAll: (selector) => selector === ".page-nav button" ? tabs : [],
  };
  const window = Object.assign(new EventTarget(), { AstrBotPluginView: bridge, setTimeout() {} });
  await vm.runInNewContext(app, { document, window, structuredClone, Option: Element });
  assert.ok(ids["page-error"].hidden, ids["page-error"].textContent);
  const edit = () => ids["rules-container"].find((el) => el.textContent === "編輯").fire();
  const city = () => ids["rule-editor"].find((el) => el.value === "桃園市");
  return { ids, tabs, calls, edit, city, subscriptions, snapshot };
}

test("navigation shows one page at a time and keeps pending source settings", async () => {
  const { ids, tabs } = await mount();
  const pages = ["groups-page", "sources-page", "history-page"];
  assert.deepEqual(tabs.map((tab) => tab.getAttribute("aria-controls")), pages);
  for (const index of [1, 2, 0]) {
    await tabs[index].fire();
    assert.deepEqual(pages.filter((page) => !ids[page].hidden), [pages[index]]);
    assert.deepEqual(tabs.filter((tab) => tab.getAttribute("aria-current") === "page"), [tabs[index]]);
    if (index === 1) await ids["poll-interval-input"].fire("input", { value: "180" });
  }
  assert.equal(ids["poll-interval-input"].value, "180");
  assert.equal(ids["save-button"].disabled, false);
});

test("discard requires confirmation and only discards the drawer draft", async () => {
  const { ids, calls, edit, city } = await mount();
  await ids["enabled-input"].fire("input", { checked: false });
  await edit();
  await city().fire("change", { checked: true });
  await ids["rule-dialog"].fire("cancel");
  assert.ok(ids["confirm-dialog"].open);
  ids["confirm-dialog"].close("cancel");
  await settle();
  assert.ok(ids["rule-dialog"].open && city().checked);
  await ids["rule-cancel"].fire();
  assert.ok(ids["confirm-dialog"].open);
  ids["confirm-dialog"].close("confirm");
  await settle();
  assert.equal(ids["rule-dialog"].open, false);
  await edit();
  assert.equal(city().checked, false);
  assert.equal(ids["enabled-input"].checked, false);
  assert.deepEqual(calls, []);
});

test("saving one group preserves other rules and global drafts, then advances revision", async () => {
  const { ids, calls, edit, city, subscriptions } = await mount();
  await ids["enabled-input"].fire("input", { checked: false });
  await ids["source-mode-input"].fire("input", { value: "api" });
  await ids["api-key-input"].fire("input", { value: "pending" });
  await edit();
  await city().fire("change", { checked: true });
  await ids["rule-save"].fire();
  assert.equal(ids["rule-dialog"].open, false);
  assert.deepEqual(calls, [["settings", {
    revision: 7, enabled: true, source_mode: "auto", poll_interval_seconds: 120,
    admin_notifications_enabled: false, admin_notify_target_umo: "",
    subscription_templates: [],
    subscriptions: [{ ...subscriptions[0], cities: ["臺北市", "桃園市"] }, subscriptions[1]],
  }]]);
  await ids["save-button"].fire();
  assert.deepEqual(calls[1], ["settings", {
    ...calls[0][1], revision: 8, enabled: false, source_mode: "api", api_key: "pending",
  }]);
});

test("new forecast slots are distinct and duplicate edits block saving", async () => {
  const { ids, calls, edit } = await mount();
  await edit();
  const editor = ids["rule-editor"];
  await editor.find((el) => el.textContent === "新增時刻").fire();
  const second = editor.find((el) => el.getAttribute("aria-label") === "播報時刻 2");
  assert.notEqual(second.value, "07:30");
  await second.fire("input", { value: "07:30" });
  await ids["rule-save"].fire();
  assert.match(ids["rule-feedback"].text, /重複/);
  assert.deepEqual(calls, []);
  await second.fire("input", { value: "06:00" });
  await ids["rule-save"].fire();
  assert.deepEqual(calls[0][1].subscriptions[0].forecast_times, ["06:00", "07:30"]);
});

test("preview uses draft cities and both national and local alerts without saving", async () => {
  const { ids, calls, edit, city } = await mount(() => ({ messages: ["<notice>"] }));
  await edit();
  await city().fire("change", { checked: true });
  const editor = ids["rule-editor"];
  await editor.find((el) => el.value === "rain").fire("change", { checked: true });
  await editor.find((el) => el.textContent === "預覽警報").fire();
  assert.deepEqual(calls, [["preview", {
    kind: "alerts", source: "current",
    rule: { target_umo: "bot:GroupMessage:0", cities: ["臺北市", "桃園市"], alert_types: ["typhoon", "rain"], weather_card_enabled: false },
  }]]);
  assert.equal(ids["preview-content"].text, "<notice>");
  await ids["preview-close"].fire();
  assert.ok(ids["rule-dialog"].open && city().checked);
});

test("weather preview labels mixed sources in Traditional Chinese", async () => {
  const { ids, calls, edit, city } = await mount(() => ({
    source: "mixed", generated_at: "2026-12-20T05:30:00Z",
    messages: ["臺北市：晴", "桃園市：多雲"], warning: "部分縣市使用官方 RSS。",
  }));
  await edit();
  await city().fire("change", { checked: true });
  await ids["rule-editor"].find((el) => el.textContent === "預覽天氣").fire();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "preview");
  assert.equal(calls[0][1].kind, "weather");
  assert.deepEqual(calls[0][1].rule.cities, ["臺北市", "桃園市"]);
  assert.match(ids["preview-meta"].text, /開放資料 API＋官方 RSS/);
  assert.doesNotMatch(ids["preview-meta"].text, /mixed/);
  assert.match(ids["preview-content"].text, /部分縣市使用官方 RSS.*臺北市：晴.*桃園市：多雲/);
});

for (const status of ["success", "failed", "unconfirmed"]) {
  test("test send refreshes only delivery history: " + status, async () => {
    const { ids, calls, edit, city, snapshot } = await mount(() => ({
      ok: status === "success", delivery_status: status,
    }));
    await ids["api-key-input"].fire("input", { value: "pending" });
    await edit();
    await city().fire("change", { checked: true });
    await ids["rule-editor"].find((el) => el.textContent === "測試傳送").fire();
    assert.ok(ids["confirm-dialog"].open);
    assert.deepEqual(calls, []);
    snapshot.revision = 99;
    snapshot.delivery_status = [{ status, part: "text", kind: "test", title: "Test delivery" }];
    ids["confirm-dialog"].close("confirm");
    await settle();
    assert.deepEqual(calls, [["test-send", { target_id: "0" }]]);
    assert.match(ids["delivery-body"].text, /Test delivery/);
    if (status === "unconfirmed") {
      assert.match(ids["rule-feedback"].text, /逾時.*確認群組/);
      assert.doesNotMatch(ids["rule-feedback"].text, /失敗|已交給平台/);
      assert.match(ids["delivery-body"].text, /逾時未確認/);
    }
    assert.equal(ids["api-key-input"].value, "pending");
    assert.ok(ids["rule-dialog"].open && city().checked);
    await ids["rule-save"].fire();
    assert.equal(calls[1][1].revision, 7, "refresh must not bypass conflict checks");
  });
}

test("history isolates unconfirmed sends and labels each chunk accurately", async () => {
  const entries = ["failed", "success", "unconfirmed"].map((status) => ({
    id: status, status, title: status, part: "text", kind: "test",
    target_umo: "bot:GroupMessage:0",
  }));
  const { ids, calls, tabs, snapshot } = await mount(() => ({ record: {
    ...entries[2], error: "平台傳送逾時", content: { chunks: ["One", "Two", "Three"], accepted: 1 },
  } }));
  snapshot.delivery_status = entries;
  await ids["refresh-button"].fire();
  await tabs[2].fire();
  assert.match(html, /<option value="unconfirmed">逾時未確認<\/option>/);
  const body = ids["delivery-body"];
  assert.match(body.text, /failed失敗.*success已交給平台.*unconfirmed逾時未確認/);
  await ids["delivery-filter"].fire("change", { value: "unconfirmed" });
  assert.equal(body.children.length, 1);
  assert.match(body.text, /unconfirmed逾時未確認/);
  assert.doesNotMatch(body.text, /failed|success/);
  assert.match(body.find((el) => el.textContent === "逾時未確認").className, /status-warning/);
  await body.find((el) => el.textContent === "查看").fire();
  assert.deepEqual(calls, [["delivery/detail", { id: "unconfirmed" }]]);
  assert.deepEqual(ids["preview-content"].children.map((el) => el.text), [
    "平台傳送逾時", "第 1 段 · 已交給平台", "One", "第 2 段 · 逾時未確認", "Two",
    "第 3 段 · 尚未交付", "Three",
  ]);
});

test("conflicts leave the drawer and unsaved changes available", async () => {
  const { ids, edit, city } = await mount(() => { throw new Error("revision conflict"); });
  await edit();
  await city().fire("change", { checked: true });
  await ids["rule-save"].fire();
  assert.ok(ids["rule-dialog"].open && city().checked);
  assert.match(ids["rule-feedback"].text, /revision conflict/);
  assert.equal(ids["rule-feedback"].hidden, false);
  assert.equal(ids["rule-save"].disabled, false);
});

test("attention filter and case-insensitive search combine", async () => {
  const { ids } = await mount();
  const list = ids["rules-container"];
  await ids["group-filter"].fire("change", { value: "attention" });
  assert.match(list.text, /South/);
  assert.doesNotMatch(list.text, /North/);
  await ids["group-search"].fire("input", { value: "NORTH" });
  assert.doesNotMatch(list.text, /North|South/);
  await ids["group-filter"].fire("change", { value: "" });
  assert.match(list.text, /North/);
});

test("API diagnostics distinguish missing files from failures and clear on RSS", async () => {
  const { ids, tabs } = await mount((_, { source }) => source === "rss" ? { source } : {
    source, partial: true, datasets: [
      { id: "F-C0032-001", status: "ok", count: 22 },
      { id: "W-C0033-007", status: "missing" },
      { id: "W-C0033-008", status: "error", error: "timeout" },
    ],
  });
  await tabs[1].fire();
  await ids["source-test-input"].fire("change", { value: "api" });
  await ids["source-test-button"].fire();
  const list = ids["source-test-datasets"];
  assert.equal(list.children.length, 3);
  assert.match(list.children[0].text, /正常.*22 筆/);
  assert.match(list.children[1].text, /暫無檔案/);
  assert.match(list.children[2].text, /失敗.*timeout/);
  await ids["source-test-input"].fire("change", { value: "rss" });
  await ids["source-test-button"].fire();
  assert.ok(ids["source-test-details"].hidden);
  assert.equal(list.children.length, 0);
});
