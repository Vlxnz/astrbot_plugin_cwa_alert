const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

const CITY_OPTIONS = [
  ["宜蘭縣", "宜蘭縣"],
  ["花蓮縣", "花蓮縣"],
  ["臺東縣", "臺東縣"],
  ["澎湖縣", "澎湖縣"],
  ["金門縣", "金門縣"],
  ["連江縣", "連江縣"],
  ["臺北市", "臺北市"],
  ["新北市", "新北市"],
  ["桃園市", "桃園市"],
  ["臺中市", "臺中市"],
  ["臺南市", "臺南市"],
  ["高雄市", "高雄市"],
  ["基隆市", "基隆市"],
  ["新竹市", "新竹市"],
  ["嘉義市", "嘉義市"],
  ["新竹縣", "新竹縣"],
  ["苗栗縣", "苗栗縣"],
  ["彰化縣", "彰化縣"],
  ["南投縣", "南投縣"],
  ["雲林縣", "雲林縣"],
  ["嘉義縣", "嘉義縣"],
  ["屏東縣", "屏東縣"],
];

const ALERT_OPTIONS = [
  ["significant_earthquake", "顯著有感地震"],
  ["local_earthquake", "小區域有感地震"],
  ["tsunami", "海嘯"],
  ["typhoon", "颱風"],
  ["rain", "豪雨／大雨"],
  ["wind", "陸上強風"],
  ["thunderstorm", "大雷雨即時訊息"],
  ["typhoon_wind", "颱風強風告警"],
  ["mountain_rain", "山區暴雨警示"],
  ["fog", "濃霧"],
  ["heat", "高溫"],
  ["cold", "低溫"],
  ["other", "其他天氣警報"],
];

const NATIONAL_ALERT_TYPES = ["significant_earthquake", "local_earthquake", "tsunami", "typhoon"];
const DATASET_STATUSES = {
  ok: ["正常", "success"],
  missing: ["暫無檔案", "neutral"],
  error: ["失敗", "danger"],
};

const SOURCE_LABELS = {
  auto: "自動",
  api: "開放資料 API",
  rss: "官方 RSS",
  mixed: "開放資料 API＋官方 RSS",
  current: "目前設定",
  unavailable: "不可用",
  unknown: "未知",
};

const dom = {
  connectionState: document.getElementById("connection-state"),
  refreshButton: document.getElementById("refresh-button"),
  saveButton: document.getElementById("save-button"),
  pageError: document.getElementById("page-error"),
  serviceState: document.getElementById("service-state"),
  activeSource: document.getElementById("active-source"),
  targetCount: document.getElementById("target-count"),
  subscriptionCount: document.getElementById("subscription-count"),
  sourceSummary: document.getElementById("source-summary"),
  revisionLabel: document.getElementById("revision-label"),
  enabledInput: document.getElementById("enabled-input"),
  sourceModeInput: document.getElementById("source-mode-input"),
  pollIntervalInput: document.getElementById("poll-interval-input"),
  apiKeyInput: document.getElementById("api-key-input"),
  clearApiKeyInput: document.getElementById("clear-api-key-input"),
  apiKeyState: document.getElementById("api-key-state"),
  adminNotificationsInput: document.getElementById("admin-notifications-input"),
  adminTargetInput: document.getElementById("admin-target-input"),
  selectVisibleGroups: document.getElementById("select-visible-groups"),
  batchTemplateInput: document.getElementById("batch-template-input"),
  saveTemplateButton: document.getElementById("save-template-button"),
  applyTemplateButton: document.getElementById("apply-template-button"),
  deleteTemplateButton: document.getElementById("delete-template-button"),
  templateDialog: document.getElementById("template-dialog"),
  templateForm: document.getElementById("template-form"),
  templateNameInput: document.getElementById("template-name-input"),
  templateDescription: document.getElementById("template-description"),
  templateCancel: document.getElementById("template-cancel"),
  groupSearch: document.getElementById("group-search"),
  groupFilter: document.getElementById("group-filter"),
  rulesContainer: document.getElementById("rules-container"),
  rulesSummary: document.getElementById("rules-summary"),
  ruleDialog: document.getElementById("rule-dialog"),
  ruleEditor: document.getElementById("rule-editor"),
  ruleTitle: document.getElementById("rule-title"),
  ruleMeta: document.getElementById("rule-meta"),
  ruleFeedback: document.getElementById("rule-feedback"),
  ruleSave: document.getElementById("rule-save"),
  ruleCancel: document.getElementById("rule-cancel"),
  ruleClose: document.getElementById("rule-close"),
  sourceTestInput: document.getElementById("source-test-input"),
  sourceTestButton: document.getElementById("source-test-button"),
  sourceDetail: document.getElementById("source-detail"),
  sourceTestResult: document.getElementById("source-test-result"),
  sourceTestDetails: document.getElementById("source-test-details"),
  sourceTestDatasets: document.getElementById("source-test-datasets"),
  deliveryGroup: document.getElementById("delivery-group"),
  deliveryFilter: document.getElementById("delivery-filter"),
  deliveryKind: document.getElementById("delivery-kind"),
  deliveryBody: document.getElementById("delivery-body"),
  deliverySummary: document.getElementById("delivery-summary"),
  confirmDialog: document.getElementById("confirm-dialog"),
  confirmTitle: document.getElementById("confirm-title"),
  confirmMessage: document.getElementById("confirm-message"),
  confirmAccept: document.getElementById("confirm-accept"),
  previewDialog: document.getElementById("preview-dialog"),
  previewTitle: document.getElementById("preview-title"),
  previewMeta: document.getElementById("preview-meta"),
  previewContent: document.getElementById("preview-content"),
  previewClose: document.getElementById("preview-close"),
  toast: document.getElementById("toast"),
};

const state = {
  revision: 0,
  settings: null,
  targets: [],
  sourceState: {},
  deliveryStatus: [],
  cityOptions: CITY_OPTIONS,
  alertOptions: ALERT_OPTIONS,
  nationalAlertTypes: new Set(NATIONAL_ALERT_TYPES),
  mediaOptions: [],
  groupPage: 0,
  deliveryPage: 0,
  draft: null,
  draftDirty: false,
  diagnosticId: 0,
  previewId: 0,
  apiKeyFromEnvironment: false,
  dirty: false,
  busy: false,
  toastTimer: null,
  selectedTargets: new Set(),
  templateSourceTarget: null,
};

function createElement(tagName, className = "", text = "") {
  const node = document.createElement(tagName);
  if (className) node.className = className;
  if (text !== "") node.textContent = String(text);
  return node;
}

function makeId() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return `subscription-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function unwrapPayload(value) {
  if (value?.status === "error") throw new Error(value.message || "操作失敗。");
  if (value && value.status === "ok" && Object.hasOwn(value, "data")) {
    return value.data;
  }
  return value ?? {};
}

function sourceLabel(value) {
  return SOURCE_LABELS[value] || String(value || SOURCE_LABELS.unknown);
}

function targetLabel(target) {
  return String(
    target?.display_name ||
      target?.group_name ||
      target?.group_id ||
      target?.target_umo ||
      "未命名群組",
  );
}

function targetId(target) {
  return String(target?.id || target?.target_id || "");
}

function findTargetByUmo(umo) {
  return state.targets.find((target) => target.target_umo === umo) || null;
}

function formatTime(value) {
  if (!value) return "--";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("zh-TW", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function setStatusPill(node, text, kind = "neutral") {
  node.textContent = text;
  node.className = `status-pill status-${kind}`;
}

function setDirty(value = true) {
  state.dirty = value;
  dom.saveButton.disabled = state.busy || !value;
}

function setBusy(value) {
  state.busy = value;
  dom.refreshButton.disabled = value;
  dom.saveButton.disabled = value || !state.dirty;
  dom.enabledInput.disabled = value || !state.settings;
  document.querySelector(".operations-main").inert = value || !state.settings;
  dom.ruleEditor.inert = value;
  dom.ruleSave.disabled = value || !state.draftDirty;
  dom.ruleCancel.disabled = value;
  dom.ruleClose.disabled = value;
  if (state.settings) updateBatchActions();
}

function showError(message, label = "載入失敗") {
  dom.pageError.textContent = String(message || "發生未知錯誤");
  dom.pageError.hidden = false;
  setStatusPill(dom.connectionState, label, "danger");
}

function clearError() {
  dom.pageError.textContent = "";
  dom.pageError.hidden = true;
}

function showToast(message, success = false) {
  if (dom.ruleDialog.open) {
    dom.ruleFeedback.className = success ? "rule-notice status-success" : "rule-notice status-warning";
    dom.ruleFeedback.textContent = String(message);
    dom.ruleFeedback.hidden = false;
    return;
  }
  if (state.toastTimer) window.clearTimeout(state.toastTimer);
  dom.toast.textContent = String(message || "完成");
  dom.toast.hidden = false;
  state.toastTimer = window.setTimeout(() => {
    dom.toast.hidden = true;
  }, 3800);
}

function requestConfirmation(title, message, confirmLabel = "確認") {
  dom.confirmTitle.textContent = title;
  dom.confirmMessage.textContent = message;
  dom.confirmAccept.textContent = confirmLabel;
  dom.confirmDialog.returnValue = "";
  dom.confirmDialog.showModal();
  return new Promise((resolve) => {
    dom.confirmDialog.addEventListener(
      "close",
      () => resolve(dom.confirmDialog.returnValue === "confirm"),
      { once: true },
    );
  });
}

function emptyState(text) {
  return createElement("div", "empty-state", text);
}

function normalizeSettings(raw) {
  const settings = raw && typeof raw === "object" ? raw : {};
  return {
    revision: Number(settings.revision || state.revision || 0),
    enabled: settings.enabled === true,
    source_mode: ["auto", "api", "rss"].includes(settings.source_mode)
      ? settings.source_mode
      : "auto",
    poll_interval_seconds: Math.min(
      600,
      Math.max(60, Number(settings.poll_interval_seconds || 120)),
    ),
    subscriptions: asArray(settings.subscriptions).map((subscription) => ({
      id: String(subscription?.id || makeId()),
      target_umo: String(subscription?.target_umo || ""),
      enabled: subscription?.enabled !== false,
      cities: asArray(subscription?.cities).map(String),
      forecast_enabled: subscription?.forecast_enabled === true,
      forecast_times: asArray(subscription?.forecast_times)
        .map(String)
        .slice(0, 4),
      alert_types: asArray(subscription?.alert_types).map(String),
      media_types: asArray(subscription?.media_types).map(String),
      weather_card_enabled: subscription?.weather_card_enabled === true,
    })),
    admin_notifications_enabled: settings.admin_notifications_enabled === true,
    admin_notify_target_umo: String(settings.admin_notify_target_umo || ""),
    subscription_templates: asArray(settings.subscription_templates).map((template) => ({
      id: String(template?.id || ""),
      name: String(template?.name || ""),
      enabled: template?.enabled !== false,
      cities: asArray(template?.cities).map(String),
      forecast_enabled: template?.forecast_enabled === true,
      forecast_times: asArray(template?.forecast_times).map(String).slice(0, 4),
      alert_types: asArray(template?.alert_types).map(String),
      media_types: asArray(template?.media_types).map(String),
      weather_card_enabled: template?.weather_card_enabled === true,
    })),
  };
}

function defaultSubscription(target) {
  return {
    id: makeId(),
    target_umo: String(target?.target_umo || ""),
    enabled: false,
    cities: [],
    forecast_enabled: false,
    forecast_times: ["07:30", "18:30"],
    alert_types: [],
    media_types: [],
    weather_card_enabled: false,
  };
}

async function apiGet(endpoint, params = undefined) {
  return unwrapPayload(await bridge.apiGet(endpoint, params));
}

async function apiPost(endpoint, body = {}) {
  return unwrapPayload(await bridge.apiPost(endpoint, body));
}

function applyState(payload) {
  if (!payload?.settings) throw new Error("未取得播報設定，請重新整理。");
  resetDiagnostic();
  state.revision = Number(payload?.revision || payload?.settings?.revision || 0);
  state.settings = normalizeSettings(payload?.settings);
  state.settings.revision = state.revision;
  state.targets = asArray(payload?.targets).map((target) => ({ ...target }));
  state.sourceState = payload?.source_state || {};
  state.deliveryStatus = asArray(payload?.delivery_status);
  state.mediaOptions = Object.entries(payload?.media_types || {});
  state.cityOptions = asArray(payload?.cities).length
    ? payload.cities.map((city) => [String(city), String(city)])
    : CITY_OPTIONS;
  state.alertOptions =
    payload?.alert_types && typeof payload.alert_types === "object"
      ? Object.entries(payload.alert_types).map(([value, label]) => [
          String(value),
          String(label),
        ])
      : ALERT_OPTIONS;
  state.nationalAlertTypes = new Set(
    Array.isArray(payload?.national_alert_types) ? payload.national_alert_types : NATIONAL_ALERT_TYPES,
  );

  dom.enabledInput.checked = state.settings.enabled;
  dom.sourceModeInput.value = state.settings.source_mode;
  dom.pollIntervalInput.value = String(state.settings.poll_interval_seconds);
  dom.adminNotificationsInput.checked = state.settings.admin_notifications_enabled;
  dom.adminTargetInput.replaceChildren(new Option("請選擇已登記群組", ""));
  for (const target of state.targets) {
    dom.adminTargetInput.add(new Option(targetLabel(target), target.target_umo));
  }
  dom.adminTargetInput.value = state.settings.admin_notify_target_umo;
  dom.adminTargetInput.disabled = state.targets.length === 0;
  dom.batchTemplateInput.replaceChildren(new Option("選擇範本", ""));
  for (const template of state.settings.subscription_templates) {
    dom.batchTemplateInput.add(new Option(template.name, template.id));
  }
  state.selectedTargets = new Set(
    [...state.selectedTargets].filter((targetId) => state.targets.some((target) => target.id === targetId)),
  );
  dom.apiKeyInput.value = "";
  dom.clearApiKeyInput.checked = false;
  const keyConfigured =
    payload?.api_key_configured ?? payload?.settings?.api_key_configured ?? false;
  const keySuffix = payload?.api_key_suffix || payload?.settings?.api_key_suffix || "****";
  const keyFromEnvironment =
    payload?.api_key_from_environment ??
    payload?.settings?.api_key_from_environment ??
    false;
  state.apiKeyFromEnvironment = Boolean(keyFromEnvironment);
  dom.apiKeyInput.disabled = state.apiKeyFromEnvironment;
  dom.clearApiKeyInput.disabled = state.apiKeyFromEnvironment;
  dom.apiKeyState.textContent = keyConfigured
    ? `已設定（尾碼 ${keySuffix}${keyFromEnvironment ? "，來自環境變數" : ""}）`
    : "未設定；自動模式將使用 RSS";

  setDirty(false);
  renderStatus();
  renderSourceDetail();
  renderRules();
  refreshDeliveryList();
}

function refreshDeliveryList() {
  const selectedGroup = dom.deliveryGroup.value;
  dom.deliveryGroup.replaceChildren(new Option("所有群組", ""));
  for (const umo of new Set([
    ...state.targets.map((target) => target.target_umo),
    ...state.deliveryStatus.map((record) => record.target_umo),
  ])) {
    if (!umo) continue;
    const target = findTargetByUmo(umo);
    dom.deliveryGroup.add(new Option(target ? targetLabel(target) : umo, umo));
  }
  if (Array.from(dom.deliveryGroup.options).some((option) => option.value === selectedGroup)) {
    dom.deliveryGroup.value = selectedGroup;
  }
  renderDelivery();
}

function renderStatus() {
  const enabledRules = state.settings.subscriptions.filter(
    (subscription) => subscription.enabled,
  ).length;
  const activeSource = state.sourceState.active_source || "unknown";
  const activeSourceLabel =
    state.sourceState.status_label ||
    (activeSource === "rss"
      ? state.sourceState.is_fallback
        ? "RSS 降級中"
        : "RSS 模式"
      : sourceLabel(activeSource));

  dom.serviceState.hidden = state.settings.enabled && dom.enabledInput.checked;
  dom.serviceState.textContent = dom.enabledInput.checked !== state.settings.enabled
    ? "自動播報開關已變更，請儲存設定後生效。"
    : "自動播報已關閉。設定群組後，請打開上方的「自動播報」並儲存。";
  dom.activeSource.textContent = activeSourceLabel;
  dom.targetCount.textContent = String(state.targets.length);
  dom.subscriptionCount.textContent = String(enabledRules);
  dom.revisionLabel.textContent = `設定版本 ${state.revision}`;

  const apiError = state.sourceState.last_api_error;
  const rssError = state.sourceState.last_rss_error;
  if (apiError && rssError) {
    dom.sourceSummary.textContent = "API 與 RSS 最近皆有錯誤";
  } else if (state.sourceState.is_fallback) {
    dom.sourceSummary.textContent = "API 異常，已切換 RSS";
  } else {
    dom.sourceSummary.textContent = apiError || rssError ? "最近有查詢錯誤" : "詳見自動輪詢狀態";
  }

  setStatusPill(
    dom.connectionState,
    state.dirty ? "尚未儲存" : "已同步",
    state.dirty ? "warning" : "success",
  );
}

function appendDetail(label, value) {
  dom.sourceDetail.append(
    createElement("dt", "", label),
    createElement("dd", "", value),
  );
}

function renderSourceDetail() {
  const source = state.sourceState;
  dom.sourceDetail.replaceChildren();
  appendDetail("要求模式", sourceLabel(source.requested_mode || state.settings.source_mode));
  appendDetail(
    "API 可用",
    source.api_available == null ? "--" : source.api_available ? "是" : "否",
  );
  appendDetail(
    "RSS 可用",
    source.rss_available == null ? "--" : source.rss_available ? "是" : "否",
  );
  appendDetail("API 連續失敗", String(source.api_consecutive_failures || 0));
  appendDetail("API 最近成功", formatTime(source.last_api_success_at));
  appendDetail("RSS 最近成功", formatTime(source.last_rss_success_at));
  const typhoon = source.typhoon_tracker;
  if (typhoon && typeof typhoon === "object") {
    appendDetail(
      "颱風追蹤",
      `${typhoon.status || "狀態未知"}${typhoon.bulletin_no ? ` · ${typhoon.bulletin_no}` : ""} · ${formatTime(typhoon.updated_at)}`,
    );
  }
  appendDetail("最近切換", formatTime(source.last_switch_at));
  if (source.last_api_error) appendDetail("API 錯誤", String(source.last_api_error));
  if (source.last_rss_error) appendDetail("RSS 錯誤", String(source.last_rss_error));
  if (source.last_weather_api_error) appendDetail("天氣 API 錯誤", source.last_weather_api_error);
  if (source.last_weather_rss_error) appendDetail("天氣 RSS 錯誤", source.last_weather_rss_error);
  if (source.last_loop_error) appendDetail("排程錯誤", source.last_loop_error);
}

function createCheckboxGrid(options, selectedValues, onChange) {
  const selected = new Set(selectedValues);
  const grid = createElement("div", "checkbox-grid");
  for (const [value, label] of options) {
    const wrapper = createElement("label", "checkbox-option");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = value;
    checkbox.checked = selected.has(value);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selected.add(value);
      else selected.delete(value);
      onChange(Array.from(selected));
    });
    wrapper.append(checkbox, createElement("span", "", label));
    grid.append(wrapper);
  }
  return grid;
}

function createTimeList(subscription, onChange) {
  const container = createElement("div", "time-list");

  subscription.forecast_times.forEach((time, timeIndex) => {
    const item = createElement("div", "time-item");
    const input = document.createElement("input");
    input.type = "time";
    input.setAttribute("aria-label", `播報時刻 ${timeIndex + 1}`);
    input.value = time;
    input.disabled = !subscription.forecast_enabled;
    input.addEventListener("input", () => {
      subscription.forecast_times[timeIndex] = input.value;
      onChange();
    });
    const remove = createElement("button", "time-remove", "×");
    remove.type = "button";
    remove.title = "移除時刻";
    remove.setAttribute("aria-label", "移除播報時刻 " + (timeIndex + 1));
    remove.addEventListener("click", () => {
      subscription.forecast_times.splice(timeIndex, 1);
      onChange(true);
    });
    item.append(input, remove);
    container.append(item);
  });

  if (subscription.forecast_times.length === 0) {
    container.append(createElement("span", "metadata-text", "未設定播報時刻"));
  }
  return container;
}

function needsCitiesForAlerts(rule) {
  return rule.cities.length === 0 &&
    rule.alert_types.some((type) => !state.nationalAlertTypes.has(type));
}

function groupReadiness(rule, target) {
  if (!rule.forecast_enabled && rule.alert_types.length === 0) {
    return ["尚未設定", "neutral", "請選擇要播報的天氣或災害內容。"];
  }
  if (!rule.enabled) return ["未啟用", "neutral", "此群組的播報已停用。"];
  if (target.available === false) {
    return ["平台不可用", "warning", target.availability_message || "目前無法主動傳送。"];
  }
  if (needsCitiesForAlerts(rule) || (rule.forecast_enabled && !rule.cities.length)) {
    return ["缺少縣市", "warning", "請選擇縣市以接收地方警報或定時天氣。"];
  }
  if (rule.forecast_enabled && !rule.forecast_times.some(Boolean)) {
    return ["缺少時刻", "warning", "請設定定時天氣的播報時刻。"];
  }
  if (!state.settings.enabled) return ["全域未啟用", "warning", "請啟用全域播報並儲存設定。"];
  if (state.sourceState.active_source === "unavailable") {
    return ["來源不可用", "warning", "請檢查資料來源設定及授權碼。"];
  }
  return ["設定完成", "success", "已符合播報設定；實際結果請看傳送紀錄。"];
}

function renderRule(subscription, target, onChange) {
  const body = createElement("div", "rule-body");
  const cityNotice = createElement("p", "rule-notice");
  cityNotice.setAttribute("role", "status");
  const updateCityNotice = () => {
    const missingLocal = needsCitiesForAlerts(subscription);
    const missingForecast = subscription.forecast_enabled && !subscription.cities.length;
    cityNotice.hidden = !missingLocal && !missingForecast;
    cityNotice.textContent = missingForecast
      ? "定時天氣需要至少一個縣市。"
      : "尚未選擇縣市，地方警報不會播報。全國性警報不受影響。";
  };
  updateCityNotice();
  const header = createElement("div", "rule-toolbar");
  const enabledField = createElement("label", "field field-inline");
  enabledField.append(createElement("span", "", "啟用本群組播報"));
  const enabledInput = document.createElement("input");
  enabledInput.type = "checkbox";
  enabledInput.checked = subscription.enabled;
  enabledInput.role = "switch";
  enabledInput.addEventListener("change", () => {
    subscription.enabled = enabledInput.checked;
    onChange();
  });
  enabledField.append(enabledInput);
  header.append(enabledField);

  const removeButton = createElement("button", "button button-quiet-danger button-small", "移除群組");
  removeButton.type = "button";
  removeButton.addEventListener("click", () => deleteTarget(target));
  const availability = createElement("span", "metadata-text", target.availability_message || "");
  header.append(availability);

  body.append(header);

  const citiesSection = createElement("section", "rule-section");
  const citiesHeading = createElement("div", "rule-section-heading");
  citiesHeading.append(
    createElement("span", "", "播報縣市"),
    createElement("small", "metadata-text", "用於定時天氣與地方警報"),
  );
  citiesSection.append(citiesHeading);
  citiesSection.append(
    createCheckboxGrid(state.cityOptions, subscription.cities, (values) => {
      subscription.cities = values;
      updateCityNotice();
      onChange();
    }),
  );
  citiesSection.append(cityNotice);
  body.append(citiesSection);

  const alertsSection = createElement("section", "rule-section alert-options");
  const alertsHeading = createElement("div", "rule-section-heading");
  alertsHeading.append(
    createElement("span", "", "災害與警特報"),
  );
  alertsSection.append(alertsHeading);
  for (const national of [true, false]) {
    const options = state.alertOptions.filter(([id]) => state.nationalAlertTypes.has(id) === national);
    alertsSection.append(
      createElement("p", "option-label", national ? "全國性警報 · 不限縣市" : "地方警報 · 依縣市篩選"),
      createCheckboxGrid(options, subscription.alert_types, (values) => {
        const other = subscription.alert_types.filter((id) => state.nationalAlertTypes.has(id) !== national);
        subscription.alert_types = [...other, ...values.filter((id) => state.nationalAlertTypes.has(id) === national)];
        updateCityNotice();
        onChange();
      }),
    );
  }
  body.append(alertsSection);

  const mediaSection = createElement("section", "rule-section");
  mediaSection.append(
    createElement("div", "rule-section-heading", "官方圖資"),
    createElement("p", "option-label", "須同時勾選對應的警報。圖片隨文字傳送，PDF 另發。"),
    createCheckboxGrid(state.mediaOptions, subscription.media_types, (values) => {
      subscription.media_types = values;
      onChange();
    }),
  );
  mediaSection.classList.add("media-options");

  const forecastSection = createElement("section", "rule-section");
  const forecastHeading = createElement("div", "rule-section-heading");
  const forecastToggle = createElement("label", "checkbox-option");
  const forecastInput = document.createElement("input");
  forecastInput.type = "checkbox";
  forecastInput.checked = subscription.forecast_enabled;
  forecastToggle.append(forecastInput, createElement("span", "", "定時天氣"));
  const addTimeButton = createElement("button", "button button-secondary button-small", "新增時刻");
  addTimeButton.type = "button";
  addTimeButton.disabled = !subscription.forecast_enabled || subscription.forecast_times.length >= 4;
  addTimeButton.addEventListener("click", () => {
    if (subscription.forecast_times.length >= 4) return;
    const nextTime = ["07:30", "18:30", "12:00", "21:00"]
      .find((time) => !subscription.forecast_times.includes(time));
    subscription.forecast_times.push(nextTime);
    onChange(true);
  });
  forecastHeading.append(forecastToggle, addTimeButton);
  forecastSection.append(
    forecastHeading,
    createElement("p", "option-label", "臺灣時間，每天最多四次。"),
    createTimeList(subscription, onChange),
  );
  const weatherCardToggle = createElement("label", "checkbox-option weather-card-toggle");
  const weatherCardInput = document.createElement("input");
  weatherCardInput.type = "checkbox";
  weatherCardInput.checked = subscription.weather_card_enabled;
  weatherCardInput.disabled = !subscription.forecast_enabled;
  weatherCardToggle.append(
    weatherCardInput,
    createElement("span", "", "在天氣訊息中附加圖片卡片"),
  );
  weatherCardInput.addEventListener("change", () => {
    subscription.weather_card_enabled = weatherCardInput.checked;
    onChange();
  });
  forecastSection.append(
    weatherCardToggle,
    createElement("p", "option-label", "圖片卡片產生失敗時仍會傳送文字預報。"),
  );
  forecastInput.addEventListener("change", () => {
    subscription.forecast_enabled = forecastInput.checked;
    weatherCardInput.disabled = !subscription.forecast_enabled;
    if (subscription.forecast_enabled && subscription.forecast_times.length === 0) {
      subscription.forecast_times.push("07:30");
    }
    onChange(true);
  });
  body.append(forecastSection, mediaSection);

  const actions = createElement("div", "rule-actions");
  const weatherPreview = createElement("button", "button button-secondary button-small", "預覽天氣");
  weatherPreview.type = "button";
  weatherPreview.addEventListener("click", () => previewSubscription(subscription, "weather"));
  const alertsPreview = createElement("button", "button button-secondary button-small", "預覽警報");
  alertsPreview.type = "button";
  alertsPreview.addEventListener("click", () => previewSubscription(subscription, "alerts"));
  const testSend = createElement("button", "button button-secondary button-small", "測試傳送");
  testSend.type = "button";
  testSend.disabled = !targetId(target) || target.available === false;
  testSend.addEventListener("click", () => sendTest(subscription));
  actions.append(weatherPreview, alertsPreview, testSend);
  header.append(actions);
  body.append(removeButton);

  return body;
}

function renderRules() {
  dom.rulesContainer.replaceChildren();
  const rules = new Map(state.settings.subscriptions.map((rule) => [rule.target_umo, rule]));
  const search = dom.groupSearch.value.trim().toLowerCase();
  const filter = dom.groupFilter.value;
  const matches = state.targets.filter((target) => {
    const rule = rules.get(target.target_umo);
    if (filter === "attention" && rule && groupReadiness(rule, target)[1] === "success") return false;
    if (filter === "enabled" && !rule?.enabled) return false;
    if (filter === "disabled" && rule?.enabled) return false;
    return [targetLabel(target), target.group_id, target.platform_type, target.platform_id]
      .some((value) => String(value || "").toLowerCase().includes(search));
  });
  dom.rulesSummary.textContent = `${matches.length}／${state.targets.length} 個群組`;
  const page = listPage("group", matches, 12);
  updateBatchActions();
  dom.selectVisibleGroups.checked = page.length > 0 && page.every((target) => state.selectedTargets.has(target.id));
  if (page.length === 0) {
    dom.rulesContainer.append(emptyState(state.targets.length
      ? "找不到符合條件的群組，請調整搜尋或篩選條件。"
      : "尚未登記群組。請由 AstrBot 管理員在群組內輸入 /cwa_register，再按「重新整理」。"));
    return;
  }
  for (const target of page) {
    const rule = rules.get(target.target_umo) || defaultSubscription(target);
    const row = createElement("div", "group-row");
    row.dataset.targetId = target.id;
    const info = createElement("div", "group-info");
    const select = document.createElement("input");
    select.type = "checkbox";
    select.className = "group-select";
    select.checked = state.selectedTargets.has(target.id);
    select.setAttribute("aria-label", `選取${targetLabel(target)}`);
    select.addEventListener("change", () => {
      if (select.checked) state.selectedTargets.add(target.id);
      else state.selectedTargets.delete(target.id);
      updateBatchActions();
      dom.selectVisibleGroups.checked = [...dom.rulesContainer.querySelectorAll(".group-select")]
        .every((input) => input.checked);
    });
    const name = createElement("div", "target-name", targetLabel(target));
    name.title = targetLabel(target);
    const identity = createElement("div", "group-identity");
    identity.append(select, name);
    info.append(identity, createElement("div", "metadata-text", [
      target.platform_type || target.platform_id, target.group_id,
    ].filter(Boolean).join(" · ")));
    const content = createElement("div", "group-content");
    const summary = [
      rule.forecast_enabled ? `天氣 ${rule.forecast_times.join("、")}` : "",
      rule.weather_card_enabled ? "含圖片卡片" : "",
      rule.alert_types.length ? `${rule.alert_types.length} 種警報` : "",
      rule.media_types.length ? `${rule.media_types.length} 種圖資` : "",
    ].filter(Boolean);
    content.append(createElement("div", "", summary.join(" · ") || "請選擇播報內容"));
    if (rule.cities.length) {
      const cityNames = rule.cities.slice(0, 3).join("、");
      content.append(createElement("div", "metadata-text", rule.cities.length > 3
        ? `${cityNames}等 ${rule.cities.length} 縣市` : cityNames));
    }
    const status = createElement("div", "group-status");
    const badge = createElement("span");
    const [label, tone, reason] = groupReadiness(rule, target);
    setStatusPill(badge, label, tone);
    status.append(badge);
    if (tone !== "success" && reason) {
      status.append(createElement("p", "metadata-text", reason));
    }
    const actions = createElement("div", "group-row-actions");
    const diagnose = createElement("button", "button button-secondary button-small", "為何沒播報");
    diagnose.type = "button";
    diagnose.addEventListener("click", () => diagnoseTarget(target));
    const edit = createElement("button", "button button-secondary button-small", "編輯");
    edit.type = "button";
    edit.setAttribute("aria-label", `編輯${targetLabel(target)}`);
    edit.addEventListener("click", () => openRule(rule, target));
    actions.append(diagnose, edit);
    row.append(info, content, status, actions);
    dom.rulesContainer.append(row);
  }
}

function updateBatchActions() {
  dom.applyTemplateButton.disabled =
    state.selectedTargets.size === 0 || !dom.batchTemplateInput.value || state.busy;
  dom.saveTemplateButton.disabled = state.selectedTargets.size !== 1 || state.busy;
  dom.deleteTemplateButton.disabled = !dom.batchTemplateInput.value || state.busy;
}

function renderTemplateOptions() {
  const selected = dom.batchTemplateInput.value;
  dom.batchTemplateInput.replaceChildren(new Option("選擇範本", ""));
  for (const template of state.settings.subscription_templates) {
    dom.batchTemplateInput.add(new Option(template.name, template.id));
  }
  if (state.settings.subscription_templates.some((item) => item.id === selected)) {
    dom.batchTemplateInput.value = selected;
  }
  updateBatchActions();
}

function openRule(rule, target) {
  state.draft = structuredClone(rule);
  state.draftDirty = false;
  dom.ruleSave.disabled = true;
  dom.ruleTitle.textContent = targetLabel(target);
  dom.ruleMeta.textContent = [target.platform_type || target.platform_id, target.group_id]
    .filter(Boolean).join(" · ");
  dom.ruleFeedback.hidden = true;
  const renderEditor = () => {
    const offset = dom.ruleEditor.scrollTop;
    dom.ruleEditor.replaceChildren(renderRule(state.draft, target, (rerender = false) => {
      state.draftDirty = true;
      dom.ruleSave.disabled = false;
      dom.ruleFeedback.hidden = true;
      if (rerender) renderEditor();
    }));
    dom.ruleEditor.scrollTop = offset;
  };
  renderEditor();
  dom.ruleDialog.showModal();
  dom.ruleEditor.scrollTop = 0;
}

async function cancelRule() {
  if (state.busy) return;
  if (state.draftDirty && !(await requestConfirmation(
    "放棄群組變更", "這次修改尚未儲存，關閉後會捨棄變更。", "放棄變更",
  ))) return;
  dom.ruleDialog.close();
}

async function saveRule() {
  if (state.busy || !state.draft) return;
  const draft = state.draft;
  const settings = state.settings;
  const invalid = validateSettings({ ...settings, subscriptions: [draft] });
  if (invalid) return showToast(invalid);
  if (draft.enabled && needsCitiesForAlerts(draft) &&
      !draft.alert_types.some((id) => state.nationalAlertTypes.has(id))) {
    return showToast("只訂閱地方警報時，請至少選擇一個縣市。");
  }
  if (draft.forecast_times.some((time) => !time)) {
    return showToast("請填入所有播報時刻，或移除空白時刻。");
  }
  if (new Set(draft.forecast_times).size !== draft.forecast_times.length) {
    return showToast("播報時刻不可重複，請調整或移除重複的時刻。");
  }
  const subscriptions = [...settings.subscriptions];
  const index = subscriptions.findIndex((item) => item.target_umo === draft.target_umo);
  subscriptions[index < 0 ? subscriptions.length : index] = {
    ...draft, forecast_times: [...draft.forecast_times].sort(),
  };
  setBusy(true);
  try {
    const result = await apiPost("settings", {
      revision: state.revision,
      enabled: settings.enabled,
      source_mode: settings.source_mode,
      poll_interval_seconds: settings.poll_interval_seconds,
      subscriptions,
      admin_notifications_enabled: settings.admin_notifications_enabled,
      admin_notify_target_umo: settings.admin_notify_target_umo,
      subscription_templates: settings.subscription_templates,
    });
    if (result?.ok === false) throw new Error(result.message || "群組儲存失敗");
    state.revision = Number(result?.revision || state.revision + 1);
    settings.revision = state.revision;
    settings.subscriptions = subscriptions;
    dom.ruleDialog.close();
    renderRules();
    renderStatus();
    showToast(state.dirty ? "群組已儲存，其他設定仍待儲存。" : "群組已儲存。");
  } catch (error) {
    showToast(error?.message || "群組儲存失敗，請稍後再試。");
  } finally {
    setBusy(false);
  }
}

function listPage(name, items, size) {
  const key = `${name}Page`;
  const pages = Math.max(1, Math.ceil(items.length / size));
  state[key] = Math.max(0, Math.min(state[key], pages - 1));
  const index = state[key];
  document.getElementById(`${name}-pagination`).hidden = pages === 1;
  document.getElementById(`${name}-page-label`).textContent = `${index + 1}／${pages} 頁`;
  document.getElementById(`${name}-previous`).disabled = index === 0;
  document.getElementById(`${name}-next`).disabled = index >= pages - 1;
  return items.slice(index * size, (index + 1) * size);
}

function renderDelivery() {
  dom.deliveryBody.replaceChildren();
  const kind = dom.deliveryKind.value;
  const matches = state.deliveryStatus.filter((record) => {
    const media = record.part !== "text";
    const type = media ? "media" : record.kind || (
      record.event_fingerprint?.startsWith("forecast:") ? "weather" : "alerts"
    );
    const groupMatches = !dom.deliveryGroup.value || record.target_umo === dom.deliveryGroup.value;
    const statusMatches = !dom.deliveryFilter.value || record.status === dom.deliveryFilter.value;
    const kindMatches = !kind || type === kind ||
      (kind === "alerts" && !["media", "weather", "test"].includes(type));
    return groupMatches && statusMatches && kindMatches;
  });
  const records = listPage("delivery", matches, 12);
  dom.deliverySummary.textContent = `${matches.length}／${state.deliveryStatus.length} 筆`;

  if (records.length === 0) {
    const row = document.createElement("tr");
    const cell = createElement(
      "td", "empty-state", state.deliveryStatus.length ? "沒有符合條件的傳送紀錄" : "尚無傳送紀錄",
    );
    cell.colSpan = 6;
    row.append(cell);
    dom.deliveryBody.append(row);
    return;
  }

  records.forEach((record) => {
    const row = document.createElement("tr");
    const target = findTargetByUmo(record.target_umo);
    const [status, statusClass] = record.status === "success"
      ? ["已交給平台", "status-success"]
      : record.status === "unconfirmed"
        ? ["逾時未確認", "status-warning"]
        : ["失敗", "status-danger"];
    const statusCell = document.createElement("td");
    statusCell.append(createElement("span", `status-pill ${statusClass}`, status));
    const details = createElement("td");
    const open = createElement("button", "button button-secondary button-small", "查看");
    open.type = "button";
    open.addEventListener("click", () => viewDelivery(record, target));
    details.append(open);
    const label = record.title ||
      (record.part === "image" ? "颱風警報單" : record.part === "text" ? "文字播報" : "官方圖資");
    row.append(
      createElement("td", "", formatTime(record.last_attempt_at || record.delivered_at)),
      createElement("td", "", target ? targetLabel(target) : record.target_umo || "--"),
      createElement("td", "delivery-title", label),
      statusCell,
      createElement("td", "", String(record.attempts || 0)),
      details,
    );
    dom.deliveryBody.append(row);
  });
}

async function viewDelivery(record, target) {
  const id = ++state.previewId;
  dom.previewTitle.textContent = record.title || "傳送紀錄";
  dom.previewMeta.textContent = [
    target ? targetLabel(target) : record.target_umo, formatTime(record.last_attempt_at),
  ].join(" · ");
  dom.previewContent.replaceChildren(emptyState("載入中…"));
  dom.previewDialog.showModal();
  try {
    const result = await apiPost("delivery/detail", { id: record.id });
    if (!dom.previewDialog.open || id !== state.previewId) return;
    if (!result?.record) throw new Error(result?.message || "無法讀取傳送紀錄");
    const detail = result.record;
    const source = sourceLabel(detail.source);
    const dataset = detail.dataset_id ? `（${detail.dataset_id}）` : "";
    dom.previewMeta.textContent = [
      target ? targetLabel(target) : detail.target_umo,
      formatTime(detail.last_attempt_at),
      `來源：${source}${dataset}`,
    ].join(" · ");
    const snapshot = detail.content;
    dom.previewContent.replaceChildren();
    if (detail.error) {
      dom.previewContent.append(createElement("p", "cell-error", detail.error));
    }
    if (!snapshot) {
      dom.previewContent.append(emptyState("此紀錄尚未保存訊息內容。"));
      return;
    }
    const chunks = asArray(snapshot.chunks);
    const accepted = detail.status === "success" ? chunks.length : (snapshot.accepted || 0);
    if (snapshot.media_name) {
      const label = detail.status === "success" ? "已交給平台的附件"
        : detail.status === "unconfirmed" ? "逾時未確認的附件" : "嘗試傳送的附件";
      dom.previewContent.append(createElement("p", "", `${label}：${snapshot.media_name}`));
    }
    if (!chunks.length && !snapshot.media_name) {
      dom.previewContent.append(emptyState("沒有可預覽的傳送內容。"));
    }
    chunks.forEach((chunk, index) => {
      if (detail.status !== "success" || chunks.length > 1) {
        const status = index < accepted ? "已交給平台"
          : detail.status === "unconfirmed" && index === accepted ? "逾時未確認" : "尚未交付";
        dom.previewContent.append(createElement("p", "metadata-text", `第 ${index + 1} 段 · ${status}`));
      }
      dom.previewContent.append(createElement("pre", "preview-message", chunk));
    });
  } catch (error) {
    if (dom.previewDialog.open && id === state.previewId) {
      dom.previewContent.replaceChildren(emptyState(error?.message || String(error)));
    }
  }
}

function markChanged() {
  setDirty(true);
  renderStatus();
}

function buildSettingsPayload() {
  const pollInterval = Number(dom.pollIntervalInput.value);
  const subscriptions = state.settings.subscriptions.map((subscription) => ({
    id: String(subscription.id),
    target_umo: String(subscription.target_umo).trim(),
    enabled: Boolean(subscription.enabled),
    cities: Array.from(new Set(subscription.cities)),
    forecast_enabled: Boolean(subscription.forecast_enabled),
    forecast_times: Array.from(
      new Set(subscription.forecast_times.filter((value) => /^\d{2}:\d{2}$/.test(value))),
    ).slice(0, 4),
    alert_types: Array.from(new Set(subscription.alert_types)),
    media_types: Array.from(new Set(subscription.media_types)),
    weather_card_enabled: Boolean(subscription.weather_card_enabled),
  }));

  const payload = {
    revision: state.revision,
    enabled: dom.enabledInput.checked,
    source_mode: dom.sourceModeInput.value,
    poll_interval_seconds: pollInterval,
    subscriptions,
    admin_notifications_enabled: dom.adminNotificationsInput.checked,
    admin_notify_target_umo: dom.adminTargetInput.value,
    subscription_templates: state.settings.subscription_templates,
  };

  const apiKey = dom.apiKeyInput.value.trim();
  if (dom.clearApiKeyInput.checked) payload.api_key = "";
  else if (apiKey) payload.api_key = apiKey;
  return payload;
}

function validateSettings(payload) {
  if (!Number.isInteger(payload.poll_interval_seconds)) {
    return "輪詢間隔必須是整數。";
  }
  if (payload.poll_interval_seconds < 60 || payload.poll_interval_seconds > 600) {
    return "輪詢間隔必須介於 60 至 600 秒。";
  }
  if (payload.admin_notifications_enabled &&
      !new Set(state.targets.map((target) => target.target_umo)).has(payload.admin_notify_target_umo)) {
    return "啟用管理員異常通知時，請選擇一個已登記群組。";
  }

  const registeredUmos = new Set(state.targets.map((target) => target.target_umo));
  const selectedUmos = new Set();
  for (const subscription of payload.subscriptions) {
    const label = targetLabel(findTargetByUmo(subscription.target_umo));
    if (!subscription.target_umo || (subscription.enabled && !registeredUmos.has(subscription.target_umo))) {
      return `「${label}」尚未登記。`;
    }
    if (selectedUmos.has(subscription.target_umo)) {
      return `「${targetLabel(findTargetByUmo(subscription.target_umo))}」有重複規則。`;
    }
    selectedUmos.add(subscription.target_umo);
    if (subscription.forecast_enabled && subscription.cities.length === 0) {
      return `請為「${label}」選擇定時天氣的縣市。`;
    }
    if (subscription.forecast_enabled && subscription.forecast_times.length === 0) {
      return `請為「${label}」設定定時天氣的時刻。`;
    }
    if (subscription.enabled && subscription.alert_types.length === 0 && !subscription.forecast_enabled) {
      return `請為「${label}」選擇播報內容。`;
    }
  }
  return "";
}

async function loadState(force = false) {
  if (state.busy) return;
  if (state.dirty && !force) {
    const accepted = await requestConfirmation(
      "捨棄未儲存變更",
      "重新整理將捨棄目前尚未儲存的設定。",
      "捨棄並重新整理",
    );
    if (!accepted) return;
  }

  setBusy(true);
  clearError();
  setStatusPill(dom.connectionState, "同步中", "neutral");
  try {
    applyState(await apiGet("state"));
    setStatusPill(dom.connectionState, "已同步", "success");
  } catch (error) {
    showError(error?.message || error);
  } finally {
    setBusy(false);
  }
}

async function saveSettings() {
  if (state.busy) return;
  const payload = buildSettingsPayload();
  const validationError = validateSettings({ ...payload, subscriptions: [] });
  if (validationError) {
    showToast(validationError);
    return;
  }

  setBusy(true);
  clearError();
  setStatusPill(dom.connectionState, "儲存中", "neutral");
  try {
    const result = await apiPost("settings", payload);
    if (result?.ok === false) throw new Error(result.message || "儲存失敗");
    state.revision = Number(result?.revision || state.revision + 1);
    state.settings = normalizeSettings({ ...payload, revision: state.revision });
    dom.apiKeyInput.value = "";
    dom.clearApiKeyInput.checked = false;
    dom.apiKeyInput.disabled = state.apiKeyFromEnvironment;
    setDirty(false);
    showToast(result?.message || "設定已儲存");
    setBusy(false);
    await loadState(true);
  } catch (error) {
    showError(error?.message || error, "儲存失敗");
  } finally {
    setBusy(false);
  }
}

function resetDiagnostic() {
  state.diagnosticId++;
  dom.sourceTestButton.disabled = false;
  dom.sourceTestResult.hidden = true;
  dom.sourceTestDetails.hidden = true;
  dom.sourceTestDetails.open = false;
  dom.sourceTestDatasets.replaceChildren();
}

async function testSource() {
  if (state.busy) return;
  const requestedSource = dom.sourceTestInput.value;
  const testingApi =
    requestedSource === "api" ||
    (requestedSource === "current" &&
      (state.sourceState.active_source === "api" ||
        state.sourceState.requested_mode === "api"));
  const hasPendingKeyChange =
    dom.apiKeyInput.value.trim() !== "" || dom.clearApiKeyInput.checked;
  if (requestedSource === "current" && dom.sourceModeInput.value !== state.settings.source_mode) {
    showToast("資料來源已變更，請先儲存設定，或指定要測試的來源。");
    return;
  }
  if ((testingApi || requestedSource === "current") && hasPendingKeyChange) {
    showToast("授權碼變更尚未儲存。請先儲存設定，再測試 API。");
    return;
  }
  resetDiagnostic();
  const id = state.diagnosticId;
  dom.sourceTestButton.disabled = true;
  dom.sourceTestResult.hidden = false;
  dom.sourceTestResult.textContent = "測試中…";
  try {
    const result = await apiPost("source/test", {
      source: requestedSource,
    });
    if (id !== state.diagnosticId) return;
    const datasets = asArray(result?.datasets);
    const details = [
      result?.ok === false ? "失敗" : result?.partial ? "部分可用" : "成功",
      sourceLabel(result?.source),
      result?.latency_ms != null ? `${result.latency_ms} ms` : "",
      datasets.length === 0 && result?.item_count != null ? `${result.item_count} 筆` : "",
      result?.message || "",
    ].filter(Boolean);
    dom.sourceTestResult.textContent = details.join(" · ");
    for (const dataset of datasets) {
      const [label, tone] = DATASET_STATUSES[dataset.status] || ["未知", "neutral"];
      const row = createElement("li", "dataset-row");
      const heading = createElement("div", "dataset-heading");
      const badge = createElement("span");
      setStatusPill(badge, label, tone);
      heading.append(createElement("strong", "", dataset.label || dataset.id), badge);
      const metadata = [
        dataset.id,
        dataset.checked_at ? formatTime(dataset.checked_at) : "",
        dataset.count != null ? `${dataset.count} 筆` : "",
      ].filter(Boolean).join(" · ");
      row.append(heading, createElement("div", "metadata-text", metadata));
      if (dataset.error) row.append(createElement("div", "cell-error", dataset.error));
      dom.sourceTestDatasets.append(row);
    }
    dom.sourceTestDetails.hidden = datasets.length === 0;
    dom.sourceTestDetails.open = datasets.some((dataset) => dataset.status === "error");
  } catch (error) {
    if (id === state.diagnosticId) dom.sourceTestResult.textContent = `失敗 · ${error?.message || error}`;
  } finally {
    if (id === state.diagnosticId) dom.sourceTestButton.disabled = false;
  }
}

async function previewSubscription(subscription, kind) {
  const id = ++state.previewId;
  dom.previewTitle.textContent = kind === "weather" ? "天氣訊息預覽" : "災害警報預覽";
  dom.previewMeta.textContent = "產生中…";
  dom.previewContent.replaceChildren();
  dom.previewDialog.showModal();
  try {
    const result = await apiPost("preview", {
      kind,
      rule: {
        target_umo: subscription.target_umo,
        cities: subscription.cities,
        alert_types: subscription.alert_types,
        weather_card_enabled: subscription.weather_card_enabled,
      },
      source: "current",
    });
    if (!dom.previewDialog.open || id !== state.previewId) return;
    if (result?.ok === false) throw new Error(result.message || "無法產生預覽");
    dom.previewMeta.textContent = `依目前編輯的規則 · ${sourceLabel(result?.source)} · ${formatTime(result?.generated_at)}`;
    if (result?.warning) {
      dom.previewContent.append(emptyState(result.warning));
    }
    if (typeof result?.weather_card === "string" &&
        result.weather_card.startsWith("data:image/png;base64,")) {
      const image = document.createElement("img");
      image.className = "weather-card-preview";
      image.alt = "天氣預報圖片卡片預覽";
      image.src = result.weather_card;
      dom.previewContent.append(image);
    }
    const messages = asArray(result?.messages);
    if (messages.length === 0) {
      dom.previewContent.append(emptyState(
        kind === "alerts" ? "目前沒有符合這個群組設定的警報。" : "目前沒有可預覽的天氣。",
      ));
      return;
    }
    messages.forEach((message) => {
      dom.previewContent.append(createElement("pre", "preview-message", message));
    });
  } catch (error) {
    if (!dom.previewDialog.open || id !== state.previewId) return;
    dom.previewMeta.textContent = "預覽失敗";
    dom.previewContent.append(emptyState(error?.message || String(error)));
  }
}

async function diagnoseTarget(target) {
  if (state.busy) return;
  const id = ++state.previewId;
  dom.previewTitle.textContent = `「${targetLabel(target)}」播報診斷`;
  dom.previewMeta.textContent = "檢查設定與最新警報中…";
  dom.previewContent.replaceChildren();
  dom.previewDialog.showModal();
  try {
    const result = await apiPost("diagnose", { target_id: targetId(target) });
    if (!dom.previewDialog.open || id !== state.previewId) return;
    if (result?.ok === false) throw new Error(result.message || "診斷失敗");
    dom.previewMeta.textContent = `${sourceLabel(result.source)} · ${formatTime(result.checked_at)}`;
    const checks = createElement("ul", "diagnostic-checks");
    for (const item of asArray(result.checks)) checks.append(createElement("li", "", item));
    dom.previewContent.append(checks);
    for (const event of asArray(result.events)) {
      const card = createElement("article", "diagnostic-event");
      card.append(
        createElement("strong", "", event.title || "警報"),
        createElement("div", "metadata-text", [event.category, formatTime(event.published_at)].filter(Boolean).join(" · ")),
        createElement("p", "", event.reason || "沒有診斷結果。"),
      );
      dom.previewContent.append(card);
    }
    if (!result.events?.length) {
      dom.previewContent.append(emptyState("最近沒有可檢查的警報事件；天氣排程狀態請查看服務診斷。"));
    }
  } catch (error) {
    if (dom.previewDialog.open && id === state.previewId) {
      dom.previewMeta.textContent = "診斷失敗";
      dom.previewContent.replaceChildren(emptyState(error?.message || String(error)));
    }
  }
}

function beginSaveTemplate() {
  if (state.selectedTargets.size !== 1) return showToast("請只選取一個已設定群組，作為範本來源。");
  const targetIdValue = [...state.selectedTargets][0];
  const target = state.targets.find((item) => item.id === targetIdValue);
  const rule = state.settings.subscriptions.find((item) => item.target_umo === target?.target_umo);
  if (!target || !rule) return showToast("來源群組尚未設定訂閱規則。");
  state.templateSourceTarget = target;
  dom.templateDescription.textContent = `將複製「${targetLabel(target)}」的縣市、天氣時刻、警報與圖資設定。`;
  dom.templateNameInput.value = "";
  dom.templateDialog.showModal();
  dom.templateNameInput.focus();
}

async function saveSelectedTemplate(event) {
  event.preventDefault();
  const target = state.templateSourceTarget;
  const rule = state.settings.subscriptions.find((item) => item.target_umo === target?.target_umo);
  const name = dom.templateNameInput.value.trim();
  if (!rule || !name) return showToast("請輸入範本名稱。");
  const template = {
    id: makeId(), name, enabled: rule.enabled, cities: [...rule.cities],
    forecast_enabled: rule.forecast_enabled, forecast_times: [...rule.forecast_times],
    alert_types: [...rule.alert_types], media_types: [...rule.media_types],
    weather_card_enabled: rule.weather_card_enabled,
  };
  setBusy(true);
  try {
    const result = await apiPost("templates/save", { revision: state.revision, template });
    if (result?.ok === false) throw new Error(result.message || "範本儲存失敗");
    state.revision = Number(result.revision || state.revision + 1);
    state.settings.revision = state.revision;
    state.settings.subscription_templates = asArray(result.templates);
    dom.templateDialog.close();
    renderTemplateOptions();
    dom.revisionLabel.textContent = `設定版本 ${state.revision}`;
    showToast("訂閱範本已儲存。");
  } catch (error) {
    showToast(error?.message || String(error));
  } finally {
    setBusy(false);
  }
}

async function applySelectedTemplate() {
  const templateId = dom.batchTemplateInput.value;
  if (!templateId || !state.selectedTargets.size || state.busy) return;
  const template = state.settings.subscription_templates.find((item) => item.id === templateId);
  const selected = state.targets.filter((target) => state.selectedTargets.has(target.id));
  if (!template || !selected.length) return;
  const accepted = await requestConfirmation(
    "批次套用訂閱範本",
    `將「${template.name}」套用到 ${selected.length} 個選取群組，並覆蓋這些群組目前的訂閱設定。`,
    "確認套用",
  );
  if (!accepted) return;
  setBusy(true);
  try {
    const result = await apiPost("templates/apply", {
      revision: state.revision, template_id: templateId,
      target_ids: selected.map((target) => target.id),
    });
    if (result?.ok === false) throw new Error(result.message || "批次套用失敗");
    state.selectedTargets.clear();
    showToast(result.message || "範本已套用。");
    await loadState(true);
  } catch (error) {
    showToast(error?.message || String(error));
  } finally {
    setBusy(false);
  }
}

async function deleteSelectedTemplate() {
  const templateId = dom.batchTemplateInput.value;
  const template = state.settings.subscription_templates.find((item) => item.id === templateId);
  if (!template || state.busy) return;
  const accepted = await requestConfirmation(
    "刪除訂閱範本",
    `確定刪除「${template.name}」？已套用到群組的設定不會變更。`,
    "刪除範本",
  );
  if (!accepted) return;
  setBusy(true);
  try {
    const result = await apiPost("templates/delete", {
      revision: state.revision, template_id: templateId,
    });
    if (result?.ok === false) throw new Error(result.message || "範本刪除失敗");
    state.revision = Number(result.revision || state.revision + 1);
    state.settings.revision = state.revision;
    state.settings.subscription_templates = asArray(result.templates);
    dom.batchTemplateInput.value = "";
    renderTemplateOptions();
    dom.revisionLabel.textContent = `設定版本 ${state.revision}`;
    showToast("訂閱範本已刪除。");
  } catch (error) {
    showToast(error?.message || String(error));
  } finally {
    setBusy(false);
  }
}

async function sendTest(subscription) {
  const target = findTargetByUmo(subscription.target_umo);
  if (!target || state.busy) return;
  const accepted = await requestConfirmation(
    "傳送測試訊息",
    `測試訊息將立即傳送至「${targetLabel(target)}」。不會儲存目前的設定。`,
    "確認傳送",
  );
  if (!accepted) return;

  setBusy(true);
  showToast("正在傳送測試訊息…");
  try {
    const result = await apiPost("test-send", { target_id: targetId(target) });
    if (result?.delivery_status === "unconfirmed") {
      showToast(result.message || "測試傳送逾時，請先確認群組是否已收到。");
    } else {
      if (result?.ok !== true) throw new Error(result?.message || "傳送失敗");
      showToast(`${result.message || "測試訊息已交給平台"} · ${formatTime(result.sent_at)}`, true);
    }
  } catch (error) {
    showToast(`測試傳送失敗：${error?.message || error}`);
  } finally {
    setBusy(false);
  }
  // Never replace settings or advance the revision while a draft is open.
  try {
    const latest = await apiGet("state");
    if (Array.isArray(latest?.delivery_status)) {
      state.deliveryStatus = latest.delivery_status;
      refreshDeliveryList();
    }
  } catch {
    dom.deliverySummary.textContent = "未取得最新紀錄，請重新整理。";
  }
}

async function deleteTarget(target) {
  if (state.busy) return;
  const accepted = await requestConfirmation(
    "移除已登記群組",
    `確定移除「${targetLabel(target)}」？此群組的播報規則和未儲存的變更也會一併移除。`,
    "移除群組",
  );
  if (!accepted) return;

  setBusy(true);
  try {
    const result = await apiPost("targets/delete", {
      target_id: targetId(target),
      revision: state.revision,
    });
    if (result?.ok !== true) throw new Error(result?.message || "移除失敗");
    state.revision = state.settings.revision = result.revision;
    state.targets = state.targets.filter((item) => item.target_umo !== target.target_umo);
    state.settings.subscriptions = state.settings.subscriptions.filter(
      (subscription) => subscription.target_umo !== target.target_umo,
    );
    dom.ruleDialog.close();
    renderRules();
    renderStatus();
    refreshDeliveryList();
    showToast(result.message || "群組已移除");
  } catch (error) {
    showToast(`移除失敗：${error?.message || error}`);
  } finally {
    setBusy(false);
  }
}

function bindEvents() {
  const tabs = document.querySelectorAll(".page-nav button");
  for (const tab of tabs) {
    tab.addEventListener("click", () => {
      for (const button of tabs) {
        const active = button === tab;
        document.getElementById(button.getAttribute("aria-controls")).hidden = !active;
        if (active) button.setAttribute("aria-current", "page");
        else button.removeAttribute("aria-current");
      }
    });
  }
  document.getElementById("register-help").addEventListener("click", () => {
    dom.previewTitle.textContent = "新增群組";
    dom.previewMeta.textContent = "請由 AstrBot 管理員在要接收播報的群組操作。";
    dom.previewContent.replaceChildren(
      createElement("p", "", "1. 在群組內傳送以下指令。顯示名稱可以省略。"),
      createElement("pre", "preview-message", "/cwa_register"),
      createElement("p", "", "2. 收到登記成功的回覆後，回到這裡按「重新整理」。"),
      createElement("p", "", "3. 按「編輯」，選擇縣市和播報內容，開啟「啟用本群組播報」並按「儲存群組」。"),
      createElement("p", "", "4. 確認頁首的「自動播報」已開啟。若變更開關，請按「儲存設定」。"),
    );
    dom.previewDialog.showModal();
  });
  dom.ruleClose.addEventListener("click", cancelRule);
  dom.ruleCancel.addEventListener("click", cancelRule);
  dom.ruleSave.addEventListener("click", saveRule);
  dom.ruleDialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    cancelRule();
  });
  dom.ruleDialog.addEventListener("close", () => {
    if (dom.ruleDialog.open) return;
    state.draft = null;
    state.draftDirty = false;
    dom.ruleEditor.replaceChildren();
  });
  dom.refreshButton.addEventListener("click", () => loadState(false));
  dom.saveButton.addEventListener("click", saveSettings);
  dom.sourceTestInput.addEventListener("change", resetDiagnostic);
  dom.sourceTestButton.addEventListener("click", testSource);
  dom.previewClose.addEventListener("click", () => dom.previewDialog.close());
  dom.previewDialog.addEventListener("close", () => {
    if (!dom.previewDialog.open) state.previewId++;
  });
  dom.groupSearch.addEventListener("input", () => {
    state.groupPage = 0;
    renderRules();
  });
  dom.groupFilter.addEventListener("change", () => {
    state.groupPage = 0;
    renderRules();
  });
  dom.selectVisibleGroups.addEventListener("change", () => {
    for (const row of dom.rulesContainer.querySelectorAll(".group-row")) {
      const targetIdValue = row.dataset.targetId;
      const checkbox = row.querySelector(".group-select");
      if (!targetIdValue || !checkbox) continue;
      checkbox.checked = dom.selectVisibleGroups.checked;
      if (checkbox.checked) state.selectedTargets.add(targetIdValue);
      else state.selectedTargets.delete(targetIdValue);
    }
    updateBatchActions();
  });
  dom.batchTemplateInput.addEventListener("change", updateBatchActions);
  dom.saveTemplateButton.addEventListener("click", beginSaveTemplate);
  dom.applyTemplateButton.addEventListener("click", applySelectedTemplate);
  dom.deleteTemplateButton.addEventListener("click", deleteSelectedTemplate);
  dom.templateCancel.addEventListener("click", () => dom.templateDialog.close());
  dom.templateForm.addEventListener("submit", saveSelectedTemplate);
  for (const filter of [dom.deliveryGroup, dom.deliveryFilter, dom.deliveryKind]) {
    filter.addEventListener("change", () => {
      state.deliveryPage = 0;
      renderDelivery();
    });
  }
  for (const [name, render] of [["group", renderRules], ["delivery", renderDelivery]]) {
    document.getElementById(`${name}-previous`).addEventListener("click", () => {
      state[`${name}Page`] -= 1;
      render();
    });
    document.getElementById(`${name}-next`).addEventListener("click", () => {
      state[`${name}Page`] += 1;
      render();
    });
  }

  dom.enabledInput.addEventListener("input", () => markChanged());
  dom.adminNotificationsInput.addEventListener("input", () => markChanged());
  dom.adminTargetInput.addEventListener("input", () => markChanged());
  dom.clearApiKeyInput.addEventListener("input", () => {
    dom.apiKeyInput.disabled = state.apiKeyFromEnvironment || dom.clearApiKeyInput.checked;
  });
  [
    dom.sourceModeInput,
    dom.pollIntervalInput,
    dom.apiKeyInput,
    dom.clearApiKeyInput,
  ].forEach((input) => input.addEventListener("input", () => {
    markChanged();
    if (input !== dom.pollIntervalInput) resetDiagnostic();
  }));

  window.addEventListener("beforeunload", (event) => {
    if (!state.dirty && !state.draftDirty) return;
    event.preventDefault();
    event.returnValue = "";
  });
}

async function start() {
  const theme = window.matchMedia?.("(prefers-color-scheme: dark)");
  if (theme) {
    const syncTheme = () => document.documentElement.setAttribute(
      "data-system-theme", theme.matches ? "dark" : "light",
    );
    theme.addEventListener("change", syncTheme);
    syncTheme();
  }
  bindEvents();
  if (!bridge) {
    showError("無法連接 AstrBot，請從 AstrBot 後台開啟「氣象播報設定」。");
    return;
  }
  try {
    await bridge.ready();
    await loadState(true);
  } catch (error) {
    showError(error?.message || error);
  }
}

start();
