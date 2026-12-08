"use strict";

const $ = selector => document.querySelector(selector);
const PLAYER_COLORS = [
  "#ef6aa8",
  "#55c8ff",
  "#ffd166",
  "#63d297",
  "#b59cff",
  "#ff7b47",
  "#2ee6d6",
  "#c3f05c",
  "#ff5964",
  "#7aa2ff"
];
const PREFS_STORAGE_KEY = "cs_scout_prefs_v1";
const WINDOW_DEFAULT_START_S = 0;
const WINDOW_DEFAULT_END_S = 20;
const WINDOW_MAX_S = 115;
const WINDOW_MIN_SPAN_S = 1;
const GRENADE_FILTER_MODES = ["all", "utility", "none"];
const GRENADE_FILTER_LABELS = {
  all: "道具：全部",
  utility: "道具：仅烟火",
  none: "道具：隐藏"
};

let players = new Map();
let loadingDomains = new Set();
let playerLoadAttempts = new Map();
let playerFetchControllers = new Set();
let allPlayers = [];
let sideTargets = [];
let replayViews = new Map();
let activeViewKey = null;
let pistolRounds = [];
let pistolPlayer = null;
let buyAllRounds = [];
let buyAllPlayer = null;
let nextColor = 0;
let currentSide = "CT";
let grenadeFilterMode = "all";
let serverFailures = [];
let uiFailures = new Map();
let latestProgressList = [];
let latestTotalPlayers = 0;
let latestResultsList = [];
let latestFailedList = [];
let lastPrepData = null;
let lastPrepRenderSignature = "";
let prepExpandedKeys = new Set();
let pinnedPriorityKeys = new Set();
let progressPlayersExpanded = false;
let progressAutoExpandedForRun = false;
let pollTimer = null;
let pollEpoch = 0;
let analysisMode = "normal";
let activePlatform = "5e";
let appMode = "match";
let scoutModeByPlatform = { "5e": "auto", perfectworld: "auto" };
let availableMapNames = [];
let pwaCanAnalyze = false;
let pwaSignerReady = false;
let pwaSignerMessage = "正在检测完美平台…";
let pwaAutoAnalyze = false;
let pwaAutoAnalyzeSynced = false;
let pwaVerifyOnly = false;
let pwaVerifyOnlySynced = false;
let pwaAuthState = null;
let prepAvailable = false;
let fiveECanAnalyze = false;
let fiveEAutoAnalyze = false;
let fiveEAutoAnalyzeSynced = false;
let fiveEManualFallback = false;
let fiveENeedsMap = false;
let fiveENeedsExecutable = false;
let fiveEExecutableMessage = "未找到 5E 客户端";
let fiveEConnectionCode = "";
let fiveEPhase = "standby";
let fiveECdpListening = false;
let fiveEClientRunning = false;
let fiveELaunchPending = false;
let fiveETeamOptions = [];
let fiveEMapFromServer = "";
let soundAlertEnabled = true;
let shutdownConfirmTimer = null;
let lastRunContext = { platform: "5e", map: "", mode: "normal", max_demos: 6 };
let manualUsernames = {
  "5e": ["", "", "", "", ""],
  perfectworld: ["", "", "", "", ""]
};
let lastKnownAnalysisRunning = false;
let incrementalRetryActive = false;
let analysisBoardActive = false;
let pendingBoardPlayers = [];
let pendingBoardMap = "";
let analysisBusy = false;
let analysisCancellable = false;
let analysisCancelling = false;
let fiveEModeSyncPending = null;
let fiveEConfigVersion = 0;
let windowStartS = WINDOW_DEFAULT_START_S;
let windowEndS = WINDOW_DEFAULT_END_S;
let windowConfigVersion = 0;
let activeWindowStart = WINDOW_DEFAULT_START_S;
let activeWindowEnd = WINDOW_DEFAULT_END_S;
let localDemoSessionId = "";
let localDemoMaps = [];
let localDemoTotalFiles = 0;
let localDemoMap = "";
let localDemoFiles = [];
let localDemoPlayers = [];
let localDemoSelected = new Set();
let localDemoInspecting = false;
let localDemoUploadPercent = null;
let localDemoManageView = false;
let localDemoStatusText = "";
let localDemoStatusKind = "info";
let publicMonitoringEnabled = false;
// The app keeps this only in page memory and never writes it to browser
// storage.
let accessKey = "";

const PLAYBACK_SPEEDS = [1, 2, 4];
const REPLAY_MIN_FRAME_MS = 1000 / 45;
const clock = { elapsed: 0, playing: true, speed: 2, last: null, lastDraw: null, raf: null };

function localAnalysisEnabled() {
  return Boolean(document.body && document.body.dataset &&
    document.body.dataset.localAnalysis === "true");
}

function debugToolsEnabled() {
  try {
    if (typeof window !== "undefined" && window.location && window.location.search) {
      return new URLSearchParams(window.location.search).get("debug") === "1";
    }
  } catch (_error) {
    // Ignore malformed search strings.
  }
  return false;
}

function loadPrefs() {
  try {
    if (typeof localStorage === "undefined" || !localStorage) return {};
    const raw = localStorage.getItem(PREFS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (_error) {
    return {};
  }
}

function savePrefs(patch = {}) {
  try {
    if (typeof localStorage === "undefined" || !localStorage) return;
    const current = loadPrefs();
    const depthEl = $("#depth");
    const depthVal = depthEl ? Number(depthEl.value) : null;
    const mappedScoutMode = appMode === "review" ? "manual" : "auto";
    const next = {
      ...current,
      appMode,
      platform: activePlatform,
      scoutModeByPlatform: { "5e": mappedScoutMode, perfectworld: mappedScoutMode },
      analysisMode,
      playbackSpeed: clock.speed,
      soundAlert: soundAlertEnabled,
      windowStartS,
      windowEndS,
      ...(Number.isFinite(depthVal) && depthVal >= 1 && depthVal <= 10 ? { maxDemos: depthVal } : {}),
      ...patch
    };
    localStorage.setItem(PREFS_STORAGE_KEY, JSON.stringify(next));
  } catch (_error) {
    // Ignore storage quota or disabled storage errors.
  }
}

function currentScoutMode() {
  if (!localAnalysisEnabled() || activePlatform === "localdemos") return "manual";
  return appMode === "review" ? "manual" : "auto";
}

function automaticScoutMode() {
  return currentScoutMode() === "auto";
}

function playbackSeconds() {
  return typeof PLAYBACK_S === "number" && PLAYBACK_S > 0 ? PLAYBACK_S : 10;
}

function windowSeconds() {
  return typeof WINDOW_S === "number" && WINDOW_S > 0 ? WINDOW_S : WINDOW_DEFAULT_END_S;
}

function formatWindowNumber(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "0";
  return Number.isInteger(num) ? String(num) : String(Number(num.toFixed(1)));
}

function formatWindowRange(start = windowStartS, end = windowEndS) {
  return `${formatWindowNumber(start)}–${formatWindowNumber(end)}s`;
}

function normalizeWindow(startVal, endVal) {
  const fallbackEnd = windowSeconds();
  const rawStart = startVal === "" || startVal === null || startVal === undefined ? NaN : Number(startVal);
  const rawEnd = endVal === "" || endVal === null || endVal === undefined ? NaN : Number(endVal);
  if (!Number.isFinite(rawStart) || !Number.isFinite(rawEnd)) {
    return {
      ok: false,
      start: WINDOW_DEFAULT_START_S,
      end: fallbackEnd,
      error: `请输入有效的时间段（0–${WINDOW_MAX_S} 秒）`
    };
  }
  if (rawStart < 0) {
    return {
      ok: false,
      start: WINDOW_DEFAULT_START_S,
      end: fallbackEnd,
      error: "开始时间不能小于 0 秒"
    };
  }
  if (rawEnd > WINDOW_MAX_S) {
    return {
      ok: false,
      start: WINDOW_DEFAULT_START_S,
      end: fallbackEnd,
      error: `结束时间不能超过 ${WINDOW_MAX_S} 秒`
    };
  }
  if (rawEnd <= rawStart || rawEnd - rawStart < WINDOW_MIN_SPAN_S) {
    return {
      ok: false,
      start: WINDOW_DEFAULT_START_S,
      end: fallbackEnd,
      error: `结束时间需至少大于开始时间 ${WINDOW_MIN_SPAN_S} 秒`
    };
  }
  return { ok: true, start: rawStart, end: rawEnd, error: "" };
}

function activeWindowSpan(start = activeWindowStart, end = activeWindowEnd) {
  const s = Number(start);
  const e = Number(end);
  if (Number.isFinite(s) && Number.isFinite(e) && e > s) return e - s;
  return windowSeconds();
}

function setActivePlaybackWindow(startS, endS) {
  const parsedStart = startS === undefined || startS === null ? WINDOW_DEFAULT_START_S : Number(startS);
  const parsedEnd = endS === undefined || endS === null ? windowSeconds() : Number(endS);
  if (Number.isFinite(parsedStart) && Number.isFinite(parsedEnd) &&
      parsedStart >= 0 && parsedEnd > parsedStart && parsedEnd <= WINDOW_MAX_S) {
    activeWindowStart = parsedStart;
    activeWindowEnd = parsedEnd;
  } else {
    activeWindowStart = WINDOW_DEFAULT_START_S;
    activeWindowEnd = windowSeconds();
  }
  updateClockControls();
}

function currentGameTime() {
  return activeWindowStart + (clock.elapsed / playbackSeconds()) * activeWindowSpan();
}

function formatTimeLabel(gameTime, start = activeWindowStart, end = activeWindowEnd) {
  if (start > 0) {
    return `${gameTime.toFixed(1)}s / ${formatWindowRange(start, end)}`;
  }
  return `${gameTime.toFixed(1)} / ${end.toFixed(1)}s`;
}

function playbackElapsedDelta(realSeconds, speed = clock.speed, startS, endS) {
  const seconds = Number(realSeconds);
  const rate = Number(speed);
  if (!Number.isFinite(seconds) || seconds < 0 || !PLAYBACK_SPEEDS.includes(rate)) return 0;
  let span;
  if (startS !== undefined || endS !== undefined) {
    const s = startS === undefined ? WINDOW_DEFAULT_START_S : Number(startS);
    const e = endS === undefined ? windowSeconds() : Number(endS);
    if (!Number.isFinite(s) || !Number.isFinite(e) || e <= s) return 0;
    span = e - s;
  } else {
    span = activeWindowSpan();
  }
  return seconds * rate * playbackSeconds() / span;
}

function setWindowError(message) {
  const errEl = $("#window-error");
  if (!errEl) return;
  const text = String(message || "");
  errEl.textContent = text;
  errEl.hidden = !text;
}

function syncWindowPresetButtons(start = windowStartS, end = windowEndS) {
  for (const button of document.querySelectorAll("[data-window-preset]")) {
    const pStart = Number(button.dataset.windowStart);
    const pEnd = Number(button.dataset.windowEnd);
    const active = pStart === start && pEnd === end;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
}

function readConfiguredWindow() {
  const startEl = $("#window-start");
  const endEl = $("#window-end");
  if (startEl && endEl) {
    return normalizeWindow(startEl.value, endEl.value);
  }
  return normalizeWindow(windowStartS, windowEndS);
}

function setConfiguredWindow(start, end, { persist = false, syncInputs = true } = {}) {
  const checked = normalizeWindow(start, end);
  if (!checked.ok) {
    setWindowError(checked.error);
    return checked;
  }
  windowStartS = checked.start;
  windowEndS = checked.end;
  if (syncInputs) {
    const startEl = $("#window-start");
    const endEl = $("#window-end");
    if (startEl) startEl.value = formatWindowNumber(windowStartS);
    if (endEl) endEl.value = formatWindowNumber(windowEndS);
  }
  setWindowError("");
  syncWindowPresetButtons(windowStartS, windowEndS);
  updateSettingsSummary();
  if (persist) savePrefs();
  return checked;
}

function syncWindowFromServerStatus(status, versionAtStart) {
  if (!status || typeof status !== "object") return;
  if (versionAtStart !== windowConfigVersion) return;
  const hasStart = typeof status.window_start_s === "number" && Number.isFinite(status.window_start_s);
  const hasEnd = typeof status.window_end_s === "number" && Number.isFinite(status.window_end_s);
  if (!hasStart && !hasEnd) return;
  const startEl = $("#window-start");
  const endEl = $("#window-end");
  const errEl = $("#window-error");
  if ((startEl && document.activeElement === startEl) ||
      (endEl && document.activeElement === endEl) ||
      (errEl && !errEl.hidden)) {
    return;
  }
  const checked = normalizeWindow(
    hasStart ? status.window_start_s : windowStartS,
    hasEnd ? status.window_end_s : windowEndS
  );
  if (checked.ok) {
    setConfiguredWindow(checked.start, checked.end, { persist: false, syncInputs: true });
  }
}

function applyWindowInputs({ persist = false, syncServer = false } = {}) {
  windowConfigVersion += 1;
  const checked = readConfiguredWindow();
  if (!checked.ok) {
    setWindowError(checked.error);
    syncWindowPresetButtons(NaN, NaN);
    return checked;
  }
  setConfiguredWindow(checked.start, checked.end, { persist, syncInputs: false });
  if (syncServer && automaticScoutMode()) {
    if (activePlatform === "perfectworld") void configurePerfectWorld();
    else if (activePlatform === "5e") void configureFiveE();
  }
  return checked;
}

function activeReplayView() {
  const view = replayViews.get(activeViewKey);
  return view && view.player ? view : null;
}

function updateGlobalControlsVisibility() {
  const controls = $("#global-controls");
  if (!controls) return;
  controls.hidden = !Boolean(activeReplayView());
}

function updateSettingsSummary() {
  const summary = $("#settings-summary");
  if (!summary) return;
  const windowText = formatWindowRange(windowStartS, windowEndS);
  if (activePlatform === "localdemos") {
    summary.textContent = windowText;
    return;
  }
  const depthEl = $("#depth");
  const depth = depthEl && depthEl.value ? Number(depthEl.value) : 6;
  const parts = [`${Number.isFinite(depth) ? depth : 6} 场`, windowText];
  if (activePlatform === "5e") {
    parts.push(analysisMode === "fast" ? "快速" : "普通");
  }
  summary.textContent = parts.join(" · ");
}

function setPlaybackSpeed(speed, { persist = false } = {}) {
  const rate = Number(speed);
  if (!PLAYBACK_SPEEDS.includes(rate)) return;
  clock.speed = rate;
  clock.last = null;
  for (const button of document.querySelectorAll("[data-playback-speed]")) {
    const active = Number(button.dataset.playbackSpeed) === rate;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  if (persist) savePrefs();
}

function setAnalysisMode(mode, { persist = false } = {}) {
  if (mode !== "normal" && mode !== "fast") return;
  analysisMode = mode;
  for (const button of document.querySelectorAll("[data-analysis-mode]")) {
    const active = button.dataset.analysisMode === mode;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  updateSettingsSummary();
  if (persist) savePrefs();
}

function setGrenadeFilter(mode) {
  if (!GRENADE_FILTER_MODES.includes(mode)) return;
  grenadeFilterMode = mode;
  for (const player of allPlayers) {
    if (player && typeof player.setGrenadeFilter === "function") {
      player.setGrenadeFilter(mode);
    }
  }
  const btn = $("#grenade-filter");
  if (btn) btn.textContent = GRENADE_FILTER_LABELS[mode] || "道具：全部";
  drawAll();
}

function friendlyStatusMessage(raw) {
  const text = String(raw || "");
  if (!text) return "";
  if (text.includes("W1/L1")) return text;
  const replacements = [
    ["正在等待自动侦察端口", "5E 已启动，正在等待连接"],
    ["未捕获到对局接口（等待匹配或确认页面）", "已连上 5E，等待进入对局"],
    ["已连接 5E，等待平台页面…", "已连上 5E，等待进入大厅"],
    ["已连接 5E，等待匹配到对局…", "已连上 5E，等待匹配对局"],
    ["观战通道实时", "实时对局"],
    ["日志实时", "实时"],
    ["日志已停更", "数据可能已过期"],
    ["完美平台组件已就绪", "完美平台已就绪"],
    ["完美平台组件未就绪", "未找到完美平台目录"],
    ["有效回合", "常规局"],
    ["AWP 持有率", "起狙率"]
  ];
  let out = text;
  for (const [from, to] of replacements) {
    if (out.includes(from)) out = out.split(from).join(to);
  }
  return out;
}

function updateRunButton() {
  const runButton = $("#run");
  if (!runButton) return;
  const localDemoUnavailable = activePlatform === "localdemos" &&
    (!localDemoSessionId || localDemoInspecting || localDemoSelected.size === 0);
  const unavailable =
    localDemoUnavailable ||
    (activePlatform === "perfectworld" &&
      (automaticScoutMode() ? !pwaCanAnalyze : !pwaSignerReady)) ||
    (activePlatform === "5e" && automaticScoutMode() &&
      (fiveEManualFallback || !fiveECanAnalyze));
  runButton.disabled = analysisBusy
    ? !analysisCancellable
    : unavailable;
  runButton.textContent = analysisCancelling
    ? "正在取消…"
    : (analysisCancellable ? "取消分析" : "开始分析");
  if (runButton.classList && typeof runButton.classList.toggle === "function") {
    runButton.classList.toggle(
      "cancel-action", analysisCancellable || analysisCancelling
    );
  }
}

function setAnalysisBusy(busy, options = {}) {
  const disabled = Boolean(busy);
  analysisBusy = disabled;
  analysisCancelling = disabled && Boolean(options.cancelling);
  analysisCancellable = disabled && !analysisCancelling &&
    Boolean(options.cancellable);
  updateRunButton();
  for (const button of document.querySelectorAll("[data-analysis-mode]")) {
    button.disabled = disabled || Boolean(fiveEModeSyncPending);
  }
  for (const button of document.querySelectorAll("[data-app-mode]")) {
    button.disabled = disabled;
  }
  for (const button of document.querySelectorAll("[data-platform]")) {
    button.disabled = disabled;
  }
  for (const button of document.querySelectorAll("[data-scout-mode]")) {
    button.disabled = disabled;
  }
  for (const button of document.querySelectorAll("[data-window-preset]")) {
    button.disabled = disabled;
  }
  for (const button of document.querySelectorAll(".prep-select-team-btn")) {
    button.disabled = disabled;
  }
  const localDemoLocked = disabled || localDemoInspecting;
  for (const checkbox of document.querySelectorAll("#local-demo-players input[type=\"checkbox\"]")) {
    checkbox.disabled = localDemoLocked;
  }
  for (const selector of [
    "#local-demo-pick-btn",
    "#local-demo-clear",
    "#local-demo-select-all",
    "#local-demo-select-common",
    "#local-demo-select-none",
    "#local-demo-map-select",
    "#local-demo-files"
  ]) {
    const el = $(selector);
    if (el) el.disabled = localDemoLocked;
  }
  for (const selector of [
    "#pwa-select-directory",
    "#settings-pwa-dir-btn",
    "#auto-analyze",
    "#pwa-auto-analyze",
    "#pwa-verify-only",
    "#fivee-launch-btn",
    "#fivee-select-executable",
    "#settings-fivee-exe-btn",
    "#fivee-auto-analyze",
    "#empty-fivee-action",
    "#depth",
    "#window-start",
    "#window-end",
    "#manual-clear",
    "#retry-failed",
    "#cache-clear-btn",
    "#shutdown-server-btn"
  ]) {
    const el = $(selector);
    if (el) el.disabled = disabled;
  }
  syncManualInputRows();
}

function getFiveEConnectionViewState() {
  const code = String(fiveEConnectionCode || "");
  const phase = String(fiveEPhase || "");
  if (["launching", "restarting", "waiting_for_cdp", "retrying_launch", "relaunch_pending"].includes(code)) {
    const restarting = code === "restarting" || code === "relaunch_pending";
    return {
      connected: false,
      stateKind: "connecting",
      barText: restarting ? "正在重启 5E…" : (code === "waiting_for_cdp" ? "等待 5E 监听…" : "正在启动 5E…"),
      actionKind: "pending",
      actionText: restarting ? "正在重启 5E…" : "正在启动 5E…",
      actionDisabled: true,
      emptyTitle: restarting ? "正在重启 5E…" : "正在启动 5E…",
      emptyHint: "请在 Windows 权限提示中确认，稍候片刻"
    };
  }
  if (code === "executable_not_found" || code === "invalid_signature" || fiveENeedsExecutable) {
    return {
      connected: false,
      stateKind: "error",
      barText: code === "invalid_signature" ? "5E 签名异常" : "未找到 5E 客户端",
      actionKind: "select_exe",
      actionText: "选择 5E",
      actionDisabled: analysisBusy,
      emptyTitle: code === "invalid_signature" ? "5E 客户端签名异常" : "未找到 5E 客户端",
      emptyHint: "请手动选择 5EClient.exe 安装路径"
    };
  }
  if (code === "client_running_without_cdp" || code === "existing_client_without_cdp" || code === "relaunch_failed") {
    return {
      connected: false,
      stateKind: "warn",
      barText: code === "relaunch_failed" ? "5E 重启未成功" : "5E 未开启监听",
      actionKind: "restart",
      actionText: "重启 5E",
      actionDisabled: analysisBusy,
      emptyTitle: "5E 未开启监听",
      emptyHint: "需要重启 5E 以开启自动侦察，点击下方按钮一键重启"
    };
  }
  if (
    code === "connected" ||
    (fiveECdpListening && phase !== "standby" && phase !== "manual") ||
    ["waiting", "detected", "awaiting_team_selection", "awaiting_confirmation", "queued", "analyzing", "ready"].includes(phase)
  ) {
    return {
      connected: true,
      stateKind: "connected",
      barText: "已连接 5E",
      actionKind: "none",
      actionText: "",
      actionDisabled: false,
      emptyTitle: phase === "awaiting_confirmation"
        ? "已识别对手，点击开始分析"
        : (phase === "awaiting_team_selection" ? "请在右侧赛前情报中选择你的队伍" : "已连接 5E，等待对局"),
      emptyHint: "进入匹配后将自动识别双方名单"
    };
  }
  if (code === "initializing" && phase === "connecting") {
    return {
      connected: false,
      stateKind: "connecting",
      barText: "正在检测 5E…",
      actionKind: "none",
      actionText: "",
      actionDisabled: true,
      emptyTitle: "正在检测 5E…",
      emptyHint: "进入匹配后将自动识别双方名单"
    };
  }
  const failTexts = {
    launch_cancelled: "已取消启动 5E",
    launch_timeout: "5E 启动超时",
    launch_failed: "5E 启动失败"
  };
  return {
    connected: false,
    stateKind: failTexts[code] ? "warn" : "idle",
    barText: failTexts[code] || "5E 未启动",
    actionKind: "launch",
    actionText: "打开 5E",
    actionDisabled: analysisBusy,
    emptyTitle: failTexts[code] || "5E 未启动",
    emptyHint: "点击下方按钮启动 5E 客户端以自动识别对局"
  };
}

function updateFiveEClientBar() {
  const bar = $("#fivee-client-bar");
  const dot = $("#fivee-client-dot");
  const textEl = $("#fivee-client-text");
  const launchBtn = $("#fivee-launch-btn");
  const selectExeBtn = $("#fivee-select-executable");
  const emptyActionBtn = $("#empty-fivee-action");

  const showFiveEBar = activePlatform === "5e" && localAnalysisEnabled() && automaticScoutMode();
  if (!showFiveEBar) {
    if (bar) bar.hidden = true;
    if (emptyActionBtn) emptyActionBtn.hidden = true;
    return;
  }
  const view = getFiveEConnectionViewState();
  if (bar) bar.hidden = false;
  if (dot && dot.dataset) dot.dataset.state = view.stateKind;
  if (textEl) textEl.textContent = view.barText;
  if (launchBtn) {
    const showLaunch = view.actionKind === "launch" || view.actionKind === "restart" || view.actionKind === "pending";
    launchBtn.hidden = !showLaunch;
    launchBtn.disabled = Boolean(view.actionDisabled || fiveELaunchPending);
    if (showLaunch) {
      launchBtn.textContent = view.actionText;
      if (launchBtn.dataset) {
        launchBtn.dataset.action = view.actionKind === "restart" ? "restart" : "launch";
      }
    }
  }
  if (selectExeBtn) {
    selectExeBtn.hidden = view.actionKind !== "select_exe";
    selectExeBtn.disabled = Boolean(view.actionDisabled);
  }
  if (emptyActionBtn) {
    const showEmptyAction = !view.connected && view.actionKind !== "none" &&
      !prepAvailable && !hasNonPrepReplayViews() && !isAnalysisBoardVisible();
    emptyActionBtn.hidden = !showEmptyAction;
    if (showEmptyAction) {
      emptyActionBtn.textContent = view.actionText;
      emptyActionBtn.disabled = Boolean(view.actionDisabled || fiveELaunchPending);
      if (emptyActionBtn.dataset) emptyActionBtn.dataset.action = view.actionKind;
    }
  }
}

function syncManualInputRows() {
  const automaticPlatform = automaticScoutMode();
  let lastFilledIdx = -1;
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    if (input && String(input.value || "").trim()) lastFilledIdx = index;
  }
  const visibleCount = Math.min(5, Math.max(2, lastFilledIdx + 2));
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    const row = document.querySelector(`[data-player-row="${index}"]`);
    const clearBtn = document.querySelector(`[data-clear-user="${index}"]`);
    const hasVal = Boolean(input && String(input.value || "").trim());
    if (row) {
      row.hidden = automaticPlatform ? false : index >= visibleCount;
    }
    if (clearBtn) {
      clearBtn.hidden = automaticPlatform || analysisBusy || !hasVal;
      clearBtn.disabled = analysisBusy;
    }
  }
}

function updatePlatformControls() {
  const perfectWorld = activePlatform === "perfectworld";
  const localDemos = activePlatform === "localdemos";
  const localFiveE = activePlatform === "5e" && localAnalysisEnabled();
  const automaticPlatform = automaticScoutMode();
  const automaticFiveE = localFiveE && automaticPlatform;

  for (const button of document.querySelectorAll("[data-app-mode]")) {
    const active = button.dataset.appMode === appMode;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  for (const button of document.querySelectorAll("[data-platform]")) {
    const isLocalDemoBtn = button.dataset.platform === "localdemos";
    if (isLocalDemoBtn) {
      button.hidden = appMode !== "review";
    }
    const active = button.dataset.platform === activePlatform;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  for (const section of document.querySelectorAll("[data-five-e-only]")) {
    if (localAnalysisEnabled() && section.id === "analysis-mode-field") {
      section.hidden = true;
    } else {
      section.hidden = perfectWorld || localDemos;
    }
  }
  if (localAnalysisEnabled()) {
    const modeField = $("#analysis-mode-field");
    if (modeField) modeField.hidden = true;
    for (const button of document.querySelectorAll("[data-analysis-mode]")) {
      button.hidden = true;
    }
  }

  const depthField = $("#depth-field");
  if (depthField) depthField.hidden = localDemos;

  for (const button of document.querySelectorAll("[data-scout-mode]")) {
    const active = button.dataset.scoutMode === currentScoutMode();
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }

  // Hide manual form in match mode and localdemos mode.
  const manualSection = $("#manual-form-section");
  const mapField = $("#map-field");
  const playerList = $("#platform-player-list");
  if (manualSection) {
    manualSection.hidden = localDemos || automaticPlatform;
  }
  if (mapField) {
    mapField.hidden = localDemos || automaticPlatform;
  }
  if (playerList) {
    playerList.hidden = localDemos || automaticPlatform;
  }

  // Progressive disclosure for Perfect World component & login:
  // show prominent banner only when action is needed; once ready, show inside Settings.
  const pwaComponent = $("#pwa-component");
  const pwaComponentStatus = $("#pwa-component-status");
  const pwaDirectoryButton = $("#pwa-select-directory");
  if (pwaComponent) pwaComponent.hidden = !(perfectWorld && !pwaSignerReady);
  if (pwaComponentStatus) pwaComponentStatus.textContent = friendlyStatusMessage(pwaSignerMessage);
  if (pwaDirectoryButton) {
    pwaDirectoryButton.hidden = pwaSignerReady;
    pwaDirectoryButton.disabled = analysisBusy;
  }
  const settingsPwaDirRow = $("#settings-pwa-dir-row");
  if (settingsPwaDirRow) settingsPwaDirRow.hidden = !(perfectWorld && localAnalysisEnabled());

  const autoRow = $("#auto-analyze-row");
  const autoCheckbox = $("#auto-analyze");
  if (autoRow) autoRow.hidden = !(localAnalysisEnabled() && automaticPlatform && !localDemos);
  if (autoCheckbox) {
    autoCheckbox.checked = perfectWorld ? pwaAutoAnalyze : fiveEAutoAnalyze;
    autoCheckbox.disabled = analysisBusy;
  }
  const pwaAutoRow = $("#pwa-auto-analyze-row");
  const pwaAutoCheckbox = $("#pwa-auto-analyze");
  if (pwaAutoRow) pwaAutoRow.hidden = !(perfectWorld && automaticPlatform);
  if (pwaAutoCheckbox) {
    pwaAutoCheckbox.checked = pwaAutoAnalyze;
    pwaAutoCheckbox.disabled = analysisBusy;
  }
  const fiveEAutoRow = $("#fivee-auto-analyze-row");
  const fiveEAutoCheckbox = $("#fivee-auto-analyze");
  if (fiveEAutoRow) fiveEAutoRow.hidden = !automaticFiveE;
  if (fiveEAutoCheckbox) {
    fiveEAutoCheckbox.checked = fiveEAutoAnalyze;
    fiveEAutoCheckbox.disabled = analysisBusy;
  }

  const pwaVerifyRow = $("#pwa-verify-only-row");
  const pwaVerifyCheckbox = $("#pwa-verify-only");
  const showVerifyToggle = Boolean(
    perfectWorld && localAnalysisEnabled() && (debugToolsEnabled() || pwaVerifyOnly)
  );
  if (pwaVerifyRow) pwaVerifyRow.hidden = !showVerifyToggle;
  if (pwaVerifyCheckbox) {
    pwaVerifyCheckbox.checked = pwaVerifyOnly;
    pwaVerifyCheckbox.disabled = analysisBusy;
  }

  const pwaAuthBox = $("#pwa-auth-box");
  if (pwaAuthBox) {
    renderPwaAuthBox();
  }

  const settingsFiveERow = $("#settings-fivee-exe-row");
  if (settingsFiveERow) settingsFiveERow.hidden = !(localFiveE);
  const settingsClientsGroup = $("#settings-clients-group");
  if (settingsClientsGroup) settingsClientsGroup.hidden = localDemos;

  const mapSelect = $("#map");
  if (mapSelect) {
    mapSelect.disabled = availableMapNames.length === 0 || automaticPlatform;
  }

  const playerLabel = $("#player-input-label");
  if (playerLabel) playerLabel.textContent = "用户";
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    if (!input) continue;
    input.readOnly = automaticPlatform;
    input.setAttribute("aria-readonly", String(automaticPlatform));
    input.setAttribute("aria-label", `用户 ${index + 1}`);
    input.placeholder = automaticPlatform
      ? "等待识别"
      : (index === 0 ? "输入用户名（可一次粘贴多行）" : `用户 ${index + 1}`);
  }
  syncManualInputRows();

  const emptyTitle = $("#empty-title");
  const emptyHint = $("#empty-hint");
  if (localDemos) {
    if (emptyTitle) emptyTitle.textContent = "本地 Demo 分析";
    if (emptyHint) emptyHint.textContent = "拖入或选择本地 .dem 文件，即可选择玩家分析回放";
    renderAutoTargetsPreview([]);
  } else if (automaticFiveE) {
    const view = getFiveEConnectionViewState();
    if (emptyTitle) emptyTitle.textContent = view.emptyTitle;
    if (emptyHint) emptyHint.textContent = view.emptyHint;
  } else if (automaticPlatform) {
    if (emptyHint) emptyHint.textContent = "进入匹配后将自动识别双方名单";
  } else {
    if (emptyTitle) emptyTitle.textContent = "复盘分析";
    if (emptyHint) emptyHint.textContent = "选择地图并输入用户名即可开始分析";
  }

  updateFiveEClientBar();
  updateSettingsSummary();
  renderLocalDemoState();
}

function shortPlatformStatus(status) {
  const phase = String(status && status.phase || "");
  const message = String(status && status.message || "");
  if (status && status.platform === "fivee") {
    const code = String(status.connection_code || "");
    if (phase === "connecting" && message) {
      return friendlyStatusMessage(message);
    }
    if (phase === "standby" || phase === "manual") {
      if (status.needs_executable || code === "executable_not_found") return "未找到 5E 客户端";
      if (code === "invalid_signature") return "5E 客户端签名异常";
      const standbyLabels = {
        client_not_running: "5E 未启动",
        client_running_without_cdp: "5E 未开启监听",
        existing_client_without_cdp: "5E 未开启监听",
        launch_cancelled: "已取消启动 5E",
        launch_timeout: "5E 启动超时",
        launch_failed: "5E 启动失败",
        relaunch_failed: "5E 重启未成功"
      };
      return standbyLabels[code] || "5E 未连接";
    }
    const capture = status.capture && typeof status.capture === "object"
      ? status.capture : null;
    if (phase === "waiting" && capture && capture.watchdog_warning) {
      return "已连上 5E，等待进入对局";
    }
  }
  if (status && status.platform === "perfectworld" && message) {
    const log = status.log && typeof status.log === "object" ? status.log : null;
    if (phase === "waiting" && log && log.unsupported_log_encryption) {
      return message;
    }
    if ((phase === "awaiting_teams" || (phase === "ready" && status.verify_only_result)) && message) {
      return friendlyStatusMessage(message);
    }
  }
  const labels = {
    standby: "等待操作",
    connecting: "正在连接客户端…",
    waiting: "等待进入对局",
    awaiting_teams: "已识别 10 人，等待分队…",
    detected: "已发现对局，正在读取名单…",
    awaiting_team_selection: "请在赛前情报中选择你的队伍",
    awaiting_confirmation: "已识别对手，点击开始分析",
    queued: "正在分析…",
    analyzing: "正在分析…",
    cancelling: "正在取消…",
    ready: "分析完成",
    manual: "输入用户名"
  };
  return labels[phase] || friendlyStatusMessage(message);
}

function renderAutoTargetsPreview(targets) {
  const box = $("#auto-targets-preview");
  if (!box) return;
  const names = Array.isArray(targets)
    ? targets.map(item => String(item && item.username || "").trim()).filter(Boolean)
    : [];
  if (!names.length || prepAvailable) {
    box.replaceChildren();
    box.hidden = true;
    return;
  }
  const pills = names.map(name => {
    const pill = document.createElement("span");
    pill.className = "target-pill";
    pill.textContent = name;
    return pill;
  });
  box.replaceChildren(...pills);
  box.hidden = false;
}

function showAutomaticTargets(targets) {
  const names = Array.isArray(targets)
    ? targets.slice(0, 5).map(item => String(item && item.username || ""))
    : [];
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    if (input) input.value = names[index] || "";
  }
  renderAutoTargetsPreview(targets);
}

const showPerfectWorldTargets = showAutomaticTargets;

function rememberManualTargets(platform = activePlatform) {
  if (currentScoutMode() !== "manual") return;
  manualUsernames[platform] = Array.from({ length: 5 }, (_item, index) => {
    const input = $(`#u${index}`);
    return input ? input.value : "";
  });
}

function restoreManualTargets(platform = activePlatform) {
  const names = manualUsernames[platform] || [];
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    if (input) input.value = names[index] || "";
  }
  syncManualInputRows();
}

function clearManualTargets() {
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    if (input) input.value = "";
  }
  manualUsernames[activePlatform] = ["", "", "", "", ""];
  syncManualInputRows();
}

function handleManualPaste(event, startIndex = 0) {
  const clipboard = event && event.clipboardData;
  const text = clipboard && typeof clipboard.getData === "function"
    ? clipboard.getData("text")
    : "";
  if (!text) return false;
  if (!/[\r\n\t,，、]/.test(text)) return false;
  const names = text
    .split(/[\r\n\t,，、]+/)
    .map(item => item.trim())
    .filter(Boolean);
  if (!names.length) return false;
  if (typeof event.preventDefault === "function") event.preventDefault();
  for (let offset = 0; offset < names.length && startIndex + offset < 5; offset += 1) {
    const input = $(`#u${startIndex + offset}`);
    if (input && !input.readOnly) input.value = names[offset];
  }
  rememberManualTargets();
  syncManualInputRows();
  return true;
}

function renderPwaAuthBox() {
  const box = $("#pwa-auth-box");
  const statusEl = $("#pwa-auth-status");
  const actionBtn = $("#pwa-auth-action");
  const qrWrap = $("#pwa-auth-qr");
  const qrImg = $("#pwa-auth-qr-img");
  const qrHint = $("#pwa-auth-qr-hint");
  const settingsAuthRow = $("#settings-pwa-auth");
  const settingsAccountEl = $("#settings-pwa-account");
  const perfectWorld = activePlatform === "perfectworld" && localAnalysisEnabled();

  const auth = pwaAuthState && typeof pwaAuthState === "object" ? pwaAuthState : null;
  const phase = String(auth && auth.phase || "idle");
  const authenticated = Boolean(auth && auth.authenticated);

  if (box) {
    // Only surface prominent auth card when Perfect World is active and not yet logged in.
    box.hidden = !(perfectWorld && !authenticated);
  }
  if (settingsAuthRow) {
    settingsAuthRow.hidden = !(perfectWorld && authenticated);
  }
  if (settingsAccountEl && authenticated) {
    const label = auth.nickname || (auth.steam_id ? `…${String(auth.steam_id).slice(-6)}` : "已登录");
    settingsAccountEl.textContent = `完美账号：${label}`;
  }

  if (statusEl) {
    if (authenticated) {
      const label = auth.nickname || (auth.steam_id ? `…${String(auth.steam_id).slice(-6)}` : "已登录");
      statusEl.textContent = `完美账号：${label}`;
    } else if (phase === "waiting_scan") {
      statusEl.textContent = "等待扫码登录";
    } else if (phase === "scanned" || phase === "validating") {
      statusEl.textContent = "已扫码，请在手机确认";
    } else if (auth && auth.error) {
      statusEl.textContent = String(auth.error);
    } else {
      statusEl.textContent = "完美账号未登录";
    }
  }
  if (actionBtn) {
    actionBtn.textContent = authenticated ? "退出账号" : (phase === "waiting_scan" ? "刷新二维码" : "扫码登录");
    actionBtn.disabled = phase === "requesting" || phase === "validating";
  }
  if (qrWrap) {
    const showQr = Boolean(auth && auth.qr_image_data_url && ["waiting_scan", "scanned"].includes(phase));
    qrWrap.hidden = !showQr;
    if (showQr && qrImg) qrImg.src = String(auth.qr_image_data_url);
    if (qrHint) {
      qrHint.textContent = phase === "scanned" ? "已扫描，请在 App 确认" : "请用完美电竞 App 扫码";
    }
  }
}

async function handlePwaAuthAction() {
  const authenticated = Boolean(pwaAuthState && pwaAuthState.authenticated);
  try {
    if (authenticated) {
      pwaAuthState = await requestJSON("/api/pwa/auth/clear", { method: "POST" });
    } else {
      pwaAuthState = await requestJSON("/api/pwa/auth/qr/start", { method: "POST" });
    }
    renderPwaAuthBox();
  } catch (error) {
    setStatus(`完美账号操作失败：${error.message}`);
  } finally {
    await poll(pollEpoch);
  }
}

async function cancelPwaAuthLogin() {
  try {
    pwaAuthState = await requestJSON("/api/pwa/auth/cancel", { method: "POST" });
    renderPwaAuthBox();
  } catch (_error) {
    // Ignore transient cancel errors.
  }
}

function renderPwaVerifyResults(results, statusObj) {
  const panel = $("#pwa-verify-panel");
  if (!panel) return;
  const verifiedRows = Array.isArray(results)
    ? results.filter(item => item && item.verify_only)
    : [];
  const failedRows = statusObj && statusObj.verify_only_result && Array.isArray(statusObj.failed)
    ? statusObj.failed.filter(item => item && (Array.isArray(item.discovered_match_ids) || item.reason))
    : [];
  if (!verifiedRows.length && !failedRows.length) {
    panel.replaceChildren();
    panel.hidden = true;
    return;
  }
  const heading = document.createElement("div");
  heading.className = "card-heading";
  const title = document.createElement("h2");
  title.textContent = `Demo 可下载校验结果（未实际下载 · ${String(statusObj && statusObj.map || "")}）`;
  heading.appendChild(title);
  const children = [heading];
  for (const item of verifiedRows) {
    const row = document.createElement("div");
    row.className = "pwa-verify-item";
    const name = document.createElement("strong");
    name.textContent = `${String(item.username || "未知玩家")} (${String(item.steamid || "")})`;
    const demos = Array.isArray(item.verified_demos) ? item.verified_demos : [];
    const sizes = demos
      .filter(d => d && d.downloadable)
      .map(d => {
        const mb = typeof d.content_length === "number" && d.content_length > 0
          ? `${(d.content_length / (1024 * 1024)).toFixed(1)}MB`
          : `HTTP ${d.status_code || 200}`;
        return `${d.match_id}(${mb})`;
      });
    const meta = document.createElement("span");
    meta.textContent = `可下载 ${item.demos_downloadable || 0}/${item.demos_found || demos.length}` +
      (sizes.length ? ` · ${sizes.join(", ")}` : "");
    row.append(name, meta);
    children.push(row);
  }
  for (const item of failedRows) {
    const row = document.createElement("div");
    row.className = "pwa-verify-item";
    const name = document.createElement("strong");
    name.textContent = String(item.username || "未知玩家");
    const ids = Array.isArray(item.discovered_match_ids) ? item.discovered_match_ids : [];
    const meta = document.createElement("span");
    meta.textContent = ids.length
      ? `${String(item.reason || "")} · 对局：${ids.join(", ")}`
      : String(item.reason || "校验失败");
    row.append(name, meta);
    children.push(row);
  }
  panel.replaceChildren(...children);
  panel.hidden = false;
  const empty = $("#empty-state");
  if (empty) empty.hidden = true;
}

async function configurePerfectWorld(options = {}) {
  const depth = $("#depth");
  const maxDemos = depth ? Number(depth.value) : 6;
  const win = readConfiguredWindow();
  const body = {
    max_demos: maxDemos,
    window_start_s: win.ok ? win.start : windowStartS,
    window_end_s: win.ok ? win.end : windowEndS
  };
  const autoCheckbox = $("#auto-analyze") || $("#pwa-auto-analyze");
  if (autoCheckbox && (pwaAutoAnalyzeSynced || options.includeAutoAnalyze)) {
    body.auto_analyze = Boolean(autoCheckbox.checked);
  }
  const verifyCheckbox = $("#pwa-verify-only");
  if (verifyCheckbox && (pwaVerifyOnlySynced || options.includeVerifyOnly)) {
    body.verify_only = Boolean(verifyCheckbox.checked);
  }
  try {
    const configured = await requestJSON("/api/pwa/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    if (configured && typeof configured.auto_analyze === "boolean") {
      pwaAutoAnalyze = configured.auto_analyze;
      pwaAutoAnalyzeSynced = true;
    }
    if (configured && typeof configured.verify_only === "boolean") {
      pwaVerifyOnly = configured.verify_only;
      pwaVerifyOnlySynced = true;
    }
  } catch (error) {
    if (error.status !== 409) throw error;
  }
}

async function selectPerfectWorldDirectory() {
  if (analysisBusy) return;
  const button = $("#pwa-select-directory");
  if (button) button.disabled = true;
  setStatus("请选择完美平台安装目录…");
  try {
    const result = await requestJSON("/api/pwa/dll/select", {
      method: "POST",
      headers: { "X-CS-Scout-Request": "1" }
    });
    const signer = result && result.signer && typeof result.signer === "object"
      ? result.signer : null;
    if (signer) {
      pwaSignerReady = Boolean(signer.ready);
      pwaSignerMessage = String(signer.message || "未找到完美平台目录");
    }
    updatePlatformControls();
    if (!result.cancelled) setStatus(friendlyStatusMessage(pwaSignerMessage));
  } catch (error) {
    setStatus(`目录选择失败：${error.message}`);
  } finally {
    if (button) button.disabled = analysisBusy;
    await poll(pollEpoch);
  }
}

async function selectFiveEExecutable() {
  if (analysisBusy) return;
  const button = $("#fivee-select-executable");
  if (button) button.disabled = true;
  setStatus("请选择 5EClient.exe…");
  try {
    const result = await requestJSON("/api/5e/exe/select", {
      method: "POST",
      headers: { "X-CS-Scout-Request": "1" }
    });
    const executable = result && result.executable &&
      typeof result.executable === "object" ? result.executable : null;
    if (executable) {
      fiveENeedsExecutable = !Boolean(executable.ready || executable.found);
      fiveEExecutableMessage = String(
        executable.message || "未找到 5E 客户端"
      );
    }
    updatePlatformControls();
    if (!result.cancelled) setStatus(friendlyStatusMessage(fiveEExecutableMessage));
  } catch (error) {
    fiveENeedsExecutable = true;
    fiveEExecutableMessage = `选择失败：${error.message}`;
    updatePlatformControls();
    setStatus(fiveEExecutableMessage);
  } finally {
    if (button) button.disabled = analysisBusy;
    await poll(pollEpoch);
  }
}

function renderFiveETeamOptions(options) {
  fiveETeamOptions = Array.isArray(options)
    ? options.filter(team => team && (team.id === "t1" || team.id === "t2"))
    : [];
}

async function selectFiveETeam(team) {
  setAnalysisBusy(true);
  try {
    await requestJSON("/api/5e/team", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ team })
    });
    renderFiveETeamOptions([]);
    setStatus("正在识别…");
  } catch (error) {
    setStatus(error.status === 409 ? "当前对局已经更新，请等待重新识别。" : `错误：${error.message}`);
  } finally {
    setAnalysisBusy(false);
    await poll(pollEpoch);
  }
}

async function configureFiveE(options = {}) {
  const depth = $("#depth");
  const maxDemos = depth ? Number(depth.value) : 6;
  const win = readConfiguredWindow();
  const body = {
    max_demos: maxDemos,
    mode: localAnalysisEnabled() ? "fast" : analysisMode,
    window_start_s: win.ok ? win.start : windowStartS,
    window_end_s: win.ok ? win.end : windowEndS,
    retry_launch: Boolean(options.retryLaunch)
  };
  const autoCheckbox = $("#auto-analyze") || $("#fivee-auto-analyze");
  if (autoCheckbox && (fiveEAutoAnalyzeSynced || options.includeAutoAnalyze)) {
    body.auto_analyze = Boolean(autoCheckbox.checked);
  }
  try {
    const configured = await requestJSON("/api/5e/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    if (configured && typeof configured.auto_analyze === "boolean") {
      fiveEAutoAnalyze = configured.auto_analyze;
      fiveEAutoAnalyzeSynced = true;
    }
    return configured;
  } catch (error) {
    if (error.status !== 409) throw error;
  }
}

async function launchFiveEClient(action = "launch") {
  const normalized = action === "restart" ? "restart" : "launch";
  if (analysisBusy || fiveELaunchPending || activePlatform !== "5e" || !automaticScoutMode()) {
    return;
  }
  fiveELaunchPending = true;
  fiveEManualFallback = false;
  fiveENeedsExecutable = false;
  fiveEPhase = "connecting";
  fiveEConnectionCode = normalized === "restart" ? "restarting" : "launching";
  updatePlatformControls();
  setStatus(normalized === "restart" ? "正在重启 5E…" : "正在启动 5E…");
  try {
    const response = await fetch("/api/5e/client/launch", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CS-Scout-Request": "1"
      },
      body: JSON.stringify({ action: normalized })
    });
    const body = await response.json().catch(() => ({}));
    if (body && body.code) fiveEConnectionCode = String(body.code);
    if (body && body.needs_executable) fiveENeedsExecutable = true;
    if (body && body.message) setStatus(body.message);
    else if (!response.ok) setStatus(normalized === "restart" ? "重启 5E 失败" : "启动 5E 失败");
  } catch (error) {
    fiveEConnectionCode = normalized === "restart" ? "relaunch_failed" : "launch_failed";
    setStatus(`${normalized === "restart" ? "重启" : "启动"} 5E 失败：${error.message}`);
  } finally {
    fiveELaunchPending = false;
    updatePlatformControls();
    await poll(pollEpoch);
  }
}

async function retryFiveELaunch() {
  return launchFiveEClient("launch");
}

async function chooseAnalysisMode(mode) {
  if (mode !== "normal" && mode !== "fast") return;
  if (analysisBusy || fiveEModeSyncPending) return;
  setAnalysisMode(mode, { persist: true });
  if (activePlatform !== "5e" || !automaticScoutMode()) return;

  fiveEModeSyncPending = mode;
  fiveEConfigVersion += 1;
  setAnalysisBusy(analysisBusy);
  try {
    const configured = await configureFiveE();
    if (configured && (configured.mode === "normal" || configured.mode === "fast")) {
      setAnalysisMode(configured.mode, { persist: true });
    }
  } catch (error) {
    setStatus(`切换失败：${error.message}`);
  } finally {
    fiveEModeSyncPending = null;
    fiveEConfigVersion += 1;
    setAnalysisBusy(analysisBusy);
  }
}

async function setAppMode(mode, { preserveTargets = false } = {}) {
  if (analysisBusy || !localAnalysisEnabled()) return;
  if (mode !== "match" && mode !== "review") return;
  if (appMode === mode && !(mode === "match" && activePlatform === "localdemos")) return;
  if (appMode === "review" && activePlatform !== "localdemos") rememberManualTargets();

  const carriedNames = preserveTargets
    ? Array.from({ length: 5 }, (_item, idx) => {
        const input = $(`#u${idx}`);
        return input ? input.value.trim() : "";
      }).filter(Boolean)
    : [];

  appMode = mode;
  if (appMode === "match" && activePlatform === "localdemos") {
    activePlatform = "5e";
  }
  const mappedScout = appMode === "review" ? "manual" : "auto";
  scoutModeByPlatform["5e"] = mappedScout;
  scoutModeByPlatform.perfectworld = mappedScout;
  savePrefs();

  pwaCanAnalyze = false;
  fiveECanAnalyze = false;
  fiveENeedsMap = false;
  fiveEManualFallback = false;
  fiveEConnectionCode = "";
  fiveEPhase = "standby";
  fiveECdpListening = false;
  fiveEClientRunning = false;
  renderFiveETeamOptions([]);
  if (appMode === "review") {
    if (activePlatform !== "localdemos") {
      if (carriedNames.length) {
        manualUsernames[activePlatform] = Array.from(
          { length: 5 },
          (_item, idx) => carriedNames[idx] || ""
        );
      }
      restoreManualTargets();
    }
    applyPrepPanel(null);
  } else {
    showAutomaticTargets([]);
  }

  pollEpoch += 1;
  const epoch = pollEpoch;
  clearPollTimer();
  lastKnownAnalysisRunning = false;
  incrementalRetryActive = false;
  resetResults();
  updatePlatformControls();
  setAnalysisBusy(false);

  if (appMode === "review") {
    setStatus(activePlatform === "localdemos"
      ? (localDemoSessionId ? "已加载本地 Demo，勾选玩家后点击开始分析" : "拖入或选择本地 .dem 文件")
      : "请输入用户名");
  } else {
    setStatus("正在连接客户端…");
    try {
      if (activePlatform === "perfectworld") await configurePerfectWorld();
      else await configureFiveE();
    } catch (_error) {
      if (epoch !== pollEpoch) return;
      setStatus("自动连接失败，可切换复盘模式");
    }
  }
  updatePlatformControls();
  if (epoch === pollEpoch) await poll(epoch);
}

async function setScoutMode(mode, options = {}) {
  if (mode !== "auto" && mode !== "manual") return;
  return setAppMode(mode === "manual" ? "review" : "match", options);
}

function formatLocalDemoSize(bytes) {
  const num = Number(bytes);
  if (!Number.isFinite(num) || num <= 0) return "0 B";
  if (num >= 1024 * 1024 * 1024) return `${(num / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (num >= 1024 * 1024) return `${(num / (1024 * 1024)).toFixed(1)} MB`;
  if (num >= 1024) return `${Math.round(num / 1024)} KB`;
  return `${Math.round(num)} B`;
}

function setLocalDemoStatus(message, kind = "info") {
  localDemoStatusText = String(message || "");
  localDemoStatusKind = kind === "error" ? "error" : "info";
  const statusEl = $("#local-demo-status");
  if (!statusEl) return;
  statusEl.textContent = localDemoStatusText;
  statusEl.hidden = !localDemoStatusText;
  if (statusEl.dataset) statusEl.dataset.state = localDemoStatusKind;
}

function formatLocalDemoMapLabel(mapName) {
  const raw = String(mapName || "");
  if (!raw) return "";
  return typeof formatPrepMapName === "function"
    ? (formatPrepMapName(raw) || raw)
    : raw;
}

function sortLocalDemoPlayers(playersList) {
  const list = Array.isArray(playersList) ? [...playersList] : [];
  list.sort((a, b) => {
    const aRounds = Number(a && a.rounds || 0);
    const bRounds = Number(b && b.rounds || 0);
    if (bRounds !== aRounds) return bRounds - aRounds;
    const aApp = Number(a && a.appearances || 0);
    const bApp = Number(b && b.appearances || 0);
    if (bApp !== aApp) return bApp - aApp;
    const aName = String(a && a.username || "").toLowerCase();
    const bName = String(b && b.username || "").toLowerCase();
    if (aName !== bName) return aName.localeCompare(bName);
    return String(a && a.steamid || "").localeCompare(String(b && b.steamid || ""));
  });
  return list;
}

function formatLocalDemoPlayerCount(player, totalFiles) {
  const filesCount = Math.max(1, Number(totalFiles) || 1);
  const rounds = Number(player && player.rounds);
  const appearances = Number(player && player.appearances || 0);
  const hasRounds = Number.isFinite(rounds) && rounds > 0;
  if (filesCount > 1) {
    return hasRounds ? `${rounds} 局 · ${appearances}/${filesCount}` : `${appearances}/${filesCount}`;
  }
  return hasRounds ? `${rounds} 局` : `${appearances || 1}/1`;
}

function defaultLocalDemoSelection(playersList, fileCount) {
  const list = Array.isArray(playersList) ? playersList : [];
  const total = Math.max(1, Number(fileCount) || 1);
  const common = list
    .filter(item => item && item.steamid && Number(item.appearances || 0) >= total)
    .map(item => String(item.steamid));
  if (common.length > 0) return common;
  return list.filter(item => item && item.steamid).map(item => String(item.steamid));
}

function getLocalDemoState() {
  return {
    sessionId: localDemoSessionId,
    map: localDemoMap,
    maps: [...localDemoMaps],
    totalFiles: localDemoTotalFiles,
    files: [...localDemoFiles],
    players: [...localDemoPlayers],
    selected: [...localDemoSelected],
    inspecting: localDemoInspecting,
    statusText: localDemoStatusText,
    statusKind: localDemoStatusKind
  };
}

function selectLocalDemoMap(mapName, { resetSelection = true } = {}) {
  if (!localDemoMaps.length) return;
  const target = localDemoMaps.find(group => group && group.map === mapName) || localDemoMaps[0];
  if (!target) return;
  localDemoMap = String(target.map || "");
  localDemoFiles = Array.isArray(target.files) ? target.files : [];
  localDemoPlayers = sortLocalDemoPlayers(target.players);
  if (resetSelection) {
    localDemoSelected = new Set(
      defaultLocalDemoSelection(localDemoPlayers, localDemoFiles.length)
    );
  }
  const mapLabel = formatLocalDemoMapLabel(localDemoMap);
  if (localDemoMaps.length > 1) {
    setLocalDemoStatus(
      `已读取 ${localDemoTotalFiles} 个 Demo（${localDemoMaps.length} 张地图）· 当前 ${mapLabel}：${localDemoFiles.length} 个 Demo，共 ${localDemoPlayers.length} 名玩家`,
      "info"
    );
  } else {
    setLocalDemoStatus(
      `已读取 ${localDemoFiles.length} 个 Demo · 共 ${localDemoPlayers.length} 名玩家`,
      "info"
    );
  }
  renderLocalDemoState();
}

function selectLocalDemoPlayers(mode) {
  if (analysisBusy || localDemoInspecting) return;
  const total = Math.max(1, localDemoFiles.length);
  if (mode === "all") {
    localDemoSelected = new Set(
      localDemoPlayers.filter(p => p && p.steamid).map(p => String(p.steamid))
    );
  } else if (mode === "common") {
    localDemoSelected = new Set(
      localDemoPlayers
        .filter(p => p && p.steamid && Number(p.appearances || 0) >= total)
        .map(p => String(p.steamid))
    );
  } else if (mode === "none") {
    localDemoSelected = new Set();
  }
  renderLocalDemoState();
}

function toggleLocalDemoPlayer(steamid, checked) {
  const key = String(steamid || "");
  if (!key) return;
  if (checked) localDemoSelected.add(key);
  else localDemoSelected.delete(key);
  renderLocalDemoSummaryOnly();
  updateRunButton();
}

function renderLocalDemoSummaryOnly() {
  const summaryBox = $("#local-demo-sidebar-summary");
  const summaryText = $("#local-demo-summary-text");
  const manageBtn = $("#local-demo-sidebar-manage");
  const isLocalDemos = activePlatform === "localdemos" && localAnalysisEnabled();
  if (summaryBox) summaryBox.hidden = !isLocalDemos;
  if (!isLocalDemos) return;
  const hasSession = Boolean(localDemoSessionId) || localDemoFiles.length > 0;
  if (summaryText) {
    if (hasSession) {
      const mapLabel = formatLocalDemoMapLabel(localDemoMap) || "本地 Demo";
      summaryText.textContent = `${mapLabel} · ${localDemoFiles.length} 个 Demo · 已选 ${localDemoSelected.size} 人`;
    } else {
      summaryText.textContent = "未选择 Demo";
    }
  }
  if (manageBtn) {
    const canToggle = hasNonPrepReplayViews() || isAnalysisBoardVisible();
    manageBtn.hidden = !canToggle;
    manageBtn.textContent = localDemoManageView ? "返回回放" : "管理文件";
  }
}

function renderLocalDemoProgress() {
  const wrap = $("#local-demo-progress");
  const fill = $("#local-demo-progress-fill");
  if (wrap) wrap.hidden = !localDemoInspecting;
  if (fill) {
    const pct = typeof localDemoUploadPercent === "number"
      ? Math.max(0, Math.min(100, localDemoUploadPercent))
      : 30;
    fill.style.width = `${pct}%`;
  }
}

function renderLocalDemoState() {
  const statusEl = $("#local-demo-status");
  if (statusEl) {
    statusEl.textContent = localDemoStatusText;
    statusEl.hidden = !localDemoStatusText;
    if (statusEl.dataset) statusEl.dataset.state = localDemoStatusKind;
  }
  renderLocalDemoProgress();

  const workspace = $("#local-demo-workspace");
  const showWorkspace = activePlatform === "localdemos" &&
    (localDemoManageView || (!hasNonPrepReplayViews() && !isAnalysisBoardVisible()));
  if (workspace) workspace.hidden = !showWorkspace;
  if (showWorkspace) {
    const empty = $("#empty-state");
    if (empty) empty.hidden = true;
  }

  const hasSession = Boolean(localDemoSessionId) || localDemoFiles.length > 0;
  const sessionBox = $("#local-demo-session-box");
  if (sessionBox) sessionBox.hidden = !hasSession;

  const multiMap = localDemoMaps.length > 1;
  const mapBadge = $("#local-demo-map");
  const mapSelect = $("#local-demo-map-select");
  if (mapBadge) {
    if (!multiMap && localDemoMap) {
      mapBadge.textContent = formatLocalDemoMapLabel(localDemoMap);
      mapBadge.hidden = false;
    } else {
      mapBadge.textContent = "";
      mapBadge.hidden = true;
    }
  }
  if (mapSelect) {
    if (multiMap) {
      const options = localDemoMaps.map(group => {
        const option = document.createElement("option");
        option.value = String(group.map || "");
        const count = Array.isArray(group.files) ? group.files.length : 0;
        option.textContent = `${formatLocalDemoMapLabel(group.map)} (${count} 个 Demo)`;
        return option;
      });
      mapSelect.replaceChildren(...options);
      mapSelect.value = localDemoMap;
      mapSelect.hidden = false;
    } else {
      mapSelect.replaceChildren();
      mapSelect.hidden = true;
    }
  }

  const fileListEl = $("#local-demo-file-list");
  if (fileListEl) {
    const fileNodes = localDemoFiles.map(file => {
      const row = document.createElement("div");
      row.className = "local-demo-file-item";
      const name = document.createElement("span");
      name.className = "local-demo-file-name";
      name.textContent = String(file && file.name || "");
      name.title = name.textContent;
      const size = document.createElement("span");
      size.className = "local-demo-file-size";
      size.textContent = formatLocalDemoSize(file && file.size_bytes);
      row.append(name, size);
      return row;
    });
    fileListEl.replaceChildren(...fileNodes);
  }

  const playersEl = $("#local-demo-players");
  const totalFiles = Math.max(1, localDemoFiles.length);
  const locked = analysisBusy || localDemoInspecting;
  if (playersEl) {
    const playerNodes = localDemoPlayers.map(player => {
      const sid = String(player && player.steamid || "");
      const uname = String(player && player.username || sid);
      const row = document.createElement("label");
      row.className = "local-demo-player-row";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = localDemoSelected.has(sid);
      cb.disabled = locked;
      if (cb.dataset) cb.dataset.steamid = sid;
      cb.addEventListener("change", () => {
        toggleLocalDemoPlayer(sid, Boolean(cb.checked));
      });
      const name = document.createElement("span");
      name.className = "local-demo-player-name";
      name.textContent = uname;
      name.title = uname;
      const badge = document.createElement("span");
      badge.className = "local-demo-player-count";
      badge.textContent = formatLocalDemoPlayerCount(player, totalFiles);
      row.append(cb, name, badge);
      return row;
    });
    playersEl.replaceChildren(...playerNodes);
  }

  for (const selector of [
    "#local-demo-pick-btn",
    "#local-demo-clear",
    "#local-demo-select-all",
    "#local-demo-select-common",
    "#local-demo-select-none",
    "#local-demo-map-select",
    "#local-demo-files"
  ]) {
    const el = $(selector);
    if (el) el.disabled = locked;
  }

  renderLocalDemoSummaryOnly();
  updateRunButton();
}

function applyLocalDemoInspectResponse(data) {
  const payload = data && typeof data === "object" ? data : {};
  localDemoSessionId = String(payload.session_id || "");
  localDemoManageView = true;
  const rawMaps = Array.isArray(payload.maps) && payload.maps.length > 0
    ? payload.maps
    : (payload.map || (Array.isArray(payload.files) && payload.files.length > 0)
      ? [{
          map: String(payload.map || ""),
          files: Array.isArray(payload.files) ? payload.files : [],
          players: Array.isArray(payload.players) ? payload.players : []
        }]
      : []);
  localDemoMaps = rawMaps.map(group => ({
    map: String(group && group.map || ""),
    files: Array.isArray(group && group.files) ? group.files : [],
    players: sortLocalDemoPlayers(group && group.players)
  }));
  const countedFiles = localDemoMaps.reduce((sum, group) => sum + group.files.length, 0);
  localDemoTotalFiles = Number(payload.total_files) || countedFiles;

  if (localDemoMaps.length > 0) {
    const preferredMap = String(payload.map || localDemoMaps[0].map || "");
    selectLocalDemoMap(preferredMap, { resetSelection: true });
    return;
  }
  localDemoMap = "";
  localDemoFiles = [];
  localDemoPlayers = [];
  localDemoSelected = new Set();
  setLocalDemoStatus("未读取到有效 Demo", "error");
  renderLocalDemoState();
}

async function deleteLocalDemoSession(sessionId) {
  const id = String(sessionId || "").trim();
  if (!id) return;
  try {
    await fetch(`/api/local-demos/session/${encodeURIComponent(id)}`, {
      method: "DELETE",
      headers: { "X-CS-Scout-Request": "1" }
    });
  } catch (_error) {
    // Best-effort cleanup.
  }
}

async function clearLocalDemoSession() {
  if (analysisBusy || localDemoInspecting) return;
  const previousId = localDemoSessionId;
  localDemoSessionId = "";
  localDemoMaps = [];
  localDemoTotalFiles = 0;
  localDemoMap = "";
  localDemoFiles = [];
  localDemoPlayers = [];
  localDemoSelected = new Set();
  localDemoManageView = false;
  const fileInput = $("#local-demo-files");
  if (fileInput) fileInput.value = "";
  setLocalDemoStatus("", "info");
  resetResults();
  renderLocalDemoState();
  if (activePlatform === "localdemos") {
    setStatus("拖入或选择本地 .dem 文件");
  }
  await deleteLocalDemoSession(previousId);
}

function uploadLocalDemoInspect(formData, onProgress) {
  if (typeof XMLHttpRequest === "undefined") {
    return requestJSON("/api/local-demos/inspect", {
      method: "POST",
      headers: { "X-CS-Scout-Request": "1" },
      body: formData
    });
  }
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/local-demos/inspect");
    xhr.setRequestHeader("X-CS-Scout-Request", "1");
    if (xhr.upload) {
      xhr.upload.onprogress = event => {
        if (event && event.lengthComputable && event.total > 0 && typeof onProgress === "function") {
          onProgress(Math.min(100, Math.round((event.loaded / event.total) * 100)));
        }
      };
      xhr.upload.onload = () => {
        if (typeof onProgress === "function") onProgress(100);
      };
    }
    xhr.onload = () => {
      let body;
      try {
        body = JSON.parse(xhr.responseText || "{}");
      } catch (_error) {
        reject(new Error(`${xhr.status || "网络"} 响应不是有效 JSON`));
        return;
      }
      if (xhr.status < 200 || xhr.status >= 300) {
        const err = new Error(body.error || `请求失败 (${xhr.status})`);
        err.status = xhr.status;
        reject(err);
        return;
      }
      resolve(body);
    };
    xhr.onerror = () => {
      reject(new Error("上传 Demo 失败，请重试"));
    };
    xhr.send(formData);
  });
}

async function pickLocalDemoFiles() {
  if (analysisBusy || localDemoInspecting) return;
  const previousSessionId = localDemoSessionId;
  localDemoInspecting = true;
  localDemoUploadPercent = null;
  setLocalDemoStatus("正在打开文件选择窗口…", "info");
  renderLocalDemoState();
  try {
    const response = await fetch("/api/local-demos/pick", {
      method: "POST",
      headers: { "X-CS-Scout-Request": "1" }
    });
    if (response.status === 404 || response.status === 405 || response.status === 501) {
      localDemoInspecting = false;
      setLocalDemoStatus("", "info");
      renderLocalDemoState();
      const input = $("#local-demo-files");
      if (input && typeof input.click === "function") input.click();
      return;
    }
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const err = new Error(body.error || `选择失败 (${response.status})`);
      err.status = response.status;
      throw err;
    }
    if (body && body.cancelled) {
      setLocalDemoStatus(
        localDemoFiles.length > 0 ? localDemoStatusText : "",
        "info"
      );
      if (localDemoFiles.length > 0 && localDemoMaps.length > 0) {
        selectLocalDemoMap(localDemoMap, { resetSelection: false });
      }
      return;
    }
    if (previousSessionId && previousSessionId !== body.session_id) {
      void deleteLocalDemoSession(previousSessionId);
    }
    applyLocalDemoInspectResponse(body);
    setStatus("已识别本地 Demo，勾选玩家后点击开始分析");
  } catch (error) {
    setLocalDemoStatus(error.message || "读取 Demo 失败", "error");
    setStatus(`读取失败：${error.message}`);
  } finally {
    localDemoInspecting = false;
    localDemoUploadPercent = null;
    renderLocalDemoState();
  }
}

async function handleLocalDemoFiles(fileList) {
  if (analysisBusy || localDemoInspecting) return;
  const allFiles = Array.from(fileList || []);
  const demFiles = allFiles.filter(file => file && typeof file.name === "string" && /\.dem$/i.test(file.name));
  if (!demFiles.length) {
    setLocalDemoStatus("请选择 .dem 格式的 CS2 Demo 文件", "error");
    return;
  }
  const previousSessionId = localDemoSessionId;
  const formData = new FormData();
  for (const file of demFiles) {
    formData.append("files", file, file.name);
  }
  localDemoInspecting = true;
  localDemoUploadPercent = 0;
  setLocalDemoStatus(`正在上传 ${demFiles.length} 个 Demo…`, "info");
  renderLocalDemoState();
  try {
    const inspected = await uploadLocalDemoInspect(formData, pct => {
      localDemoUploadPercent = pct;
      if (pct < 100) {
        setLocalDemoStatus(`正在上传 ${pct}%…`, "info");
      } else {
        setLocalDemoStatus("正在读取地图与玩家…", "info");
      }
      renderLocalDemoProgress();
    });
    if (previousSessionId && previousSessionId !== inspected.session_id) {
      void deleteLocalDemoSession(previousSessionId);
    }
    applyLocalDemoInspectResponse(inspected);
    setStatus("已识别本地 Demo，勾选玩家后点击开始分析");
  } catch (error) {
    setLocalDemoStatus(error.message || "读取 Demo 失败", "error");
    setStatus(`读取失败：${error.message}`);
  } finally {
    localDemoInspecting = false;
    localDemoUploadPercent = null;
    const fileInput = $("#local-demo-files");
    if (fileInput) fileInput.value = "";
    renderLocalDemoState();
  }
}

async function runLocalDemoAnalysis() {
  if (!localDemoSessionId || localDemoInspecting || localDemoSelected.size === 0) {
    setLocalDemoStatus("请先上传 Demo 并至少选择 1 名玩家", "error");
    return;
  }
  const win = readConfiguredWindow();
  if (!win.ok) {
    setWindowError(win.error);
    setStatus(win.error);
    return;
  }
  setWindowError("");
  setAnalysisBusy(true);
  const selectedNames = localDemoPlayers
    .filter(p => p && p.steamid && localDemoSelected.has(String(p.steamid)))
    .map(p => String(p.username || p.steamid));
  try {
    lastRunContext = {
      platform: "localdemos",
      map: localDemoMap,
      mode: "local",
      max_demos: localDemoFiles.length
    };
    await requestJSON("/api/local-demos/analyze", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CS-Scout-Request": "1"
      },
      body: JSON.stringify({
        session_id: localDemoSessionId,
        map: localDemoMap,
        steamids: [...localDemoSelected],
        window_start_s: win.start,
        window_end_s: win.end
      })
    });
    localDemoManageView = false;
    lastKnownAnalysisRunning = true;
    incrementalRetryActive = false;
    pollEpoch += 1;
    clearPollTimer();
    resetResults();
    activateAnalysisBoard(selectedNames, localDemoMap);
    setStatus("本地 Demo 分析已启动…");
    await poll(pollEpoch);
  } catch (error) {
    if (error.status === 409) {
      localDemoManageView = false;
      lastKnownAnalysisRunning = true;
      incrementalRetryActive = false;
      pollEpoch += 1;
      clearPollTimer();
      resetResults();
      activateAnalysisBoard(selectedNames, localDemoMap);
      setStatus("已有分析正在运行，正在恢复进度…");
      await poll(pollEpoch);
      return;
    }
    lastKnownAnalysisRunning = false;
    setLocalDemoStatus(error.message || "分析启动失败", "error");
    setStatus(`错误：${error.message}`);
    setAnalysisBusy(false);
  }
}

async function setPlatform(platform) {
  if (analysisBusy) return;
  if (platform !== "5e" && platform !== "perfectworld" && platform !== "localdemos") return;
  if (platform === activePlatform) return;
  if (activePlatform !== "localdemos" && currentScoutMode() === "manual") rememberManualTargets();
  activePlatform = platform;
  if (platform === "localdemos" && appMode !== "review") {
    appMode = "review";
  }
  savePrefs();
  pwaCanAnalyze = false;
  if (platform === "perfectworld") {
    pwaSignerReady = false;
    pwaSignerMessage = "正在检测完美平台…";
  }
  fiveECanAnalyze = false;
  fiveENeedsMap = false;
  fiveEManualFallback = false;
  fiveEConnectionCode = "";
  fiveEPhase = "standby";
  fiveECdpListening = false;
  fiveEClientRunning = false;
  renderFiveETeamOptions([]);
  if (platform !== "localdemos") {
    if (automaticScoutMode()) showAutomaticTargets([]);
    else restoreManualTargets();
  }
  pollEpoch += 1;
  const epoch = pollEpoch;
  clearPollTimer();
  lastKnownAnalysisRunning = false;
  incrementalRetryActive = false;
  localDemoManageView = false;
  applyPrepPanel(null);
  resetResults();
  updatePlatformControls();
  setAnalysisBusy(false);
  if (platform === "localdemos") {
    setStatus(localDemoSessionId ? "已加载本地 Demo，勾选玩家后点击开始分析" : "拖入或选择本地 .dem 文件");
  } else if (!automaticScoutMode()) {
    setStatus("请输入用户名");
  } else if (platform === "perfectworld") {
    setStatus("正在连接客户端…");
    try {
      await configurePerfectWorld();
    } catch (error) {
      if (epoch !== pollEpoch) return;
      setStatus(`连接失败：${error.message}`);
    }
  } else if (localAnalysisEnabled()) {
    setStatus("正在检测 5E 客户端…");
    try {
      await configureFiveE();
    } catch (_error) {
      if (epoch !== pollEpoch) return;
      setStatus("5E 检测失败，可切换复盘模式");
    }
  }
  if (epoch === pollEpoch) await poll(epoch);
}

async function runPerfectWorldAnalysis() {
  const win = readConfiguredWindow();
  if (!win.ok) {
    setWindowError(win.error);
    setStatus(win.error);
    return;
  }
  setWindowError("");
  pwaCanAnalyze = false;
  setAnalysisBusy(true);
  const priorityPlayers = [...pinnedPriorityKeys].slice(0, 5);
  try {
    await configurePerfectWorld();
    const payload = {
      window_start_s: win.start,
      window_end_s: win.end
    };
    if (priorityPlayers.length) payload.priority_players = priorityPlayers;
    await requestJSON("/api/pwa/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    lastKnownAnalysisRunning = true;
    incrementalRetryActive = false;
    pollEpoch += 1;
    clearPollTimer();
    resetResults();
    setStatus("正在分析…");
    await poll(pollEpoch);
  } catch (error) {
    lastKnownAnalysisRunning = false;
    setStatus(error.status === 409
      ? (pwaSignerReady ? "当前名单尚未就绪或分析已经开始。" : friendlyStatusMessage(pwaSignerMessage))
      : `错误：${error.message}`);
    await poll(pollEpoch);
  }
}

async function runFiveEAutomaticAnalysis(mapOverride = "") {
  const win = readConfiguredWindow();
  if (!win.ok) {
    setWindowError(win.error);
    setStatus(win.error);
    return;
  }
  setWindowError("");
  fiveECanAnalyze = false;
  setAnalysisBusy(true);
  const priorityPlayers = [...pinnedPriorityKeys].slice(0, 5);
  try {
    await configureFiveE();
    const mapSelect = $("#map");
    const chosenMap = String(mapOverride || fiveEMapFromServer || (mapSelect ? mapSelect.value : "") || "");
    const body = {
      map: chosenMap,
      window_start_s: win.start,
      window_end_s: win.end
    };
    if (priorityPlayers.length) body.priority_players = priorityPlayers;
    await requestJSON("/api/5e/analyze", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    lastKnownAnalysisRunning = true;
    incrementalRetryActive = false;
    pollEpoch += 1;
    clearPollTimer();
    resetResults();
    setStatus("正在分析…");
    await poll(pollEpoch);
  } catch (error) {
    lastKnownAnalysisRunning = false;
    setStatus(error.status === 409 ? "当前名单尚未就绪或分析已经开始。" : `错误：${error.message}`);
    setAnalysisBusy(false);
    await poll(pollEpoch);
  }
}

function drawAll(gameTime = currentGameTime()) {
  const activeView = activeReplayView();
  if (!activeView) return;
  try {
    activeView.player.drawAt(gameTime);
  } catch (error) {
    console.error("Replay draw failed", error);
  }
}

function updateClockControls() {
  const scrub = $("#scrub");
  const label = $("#timelbl");
  const button = $("#playpause");
  if (scrub && document.activeElement !== scrub) {
    scrub.value = String(Math.round(clock.elapsed / playbackSeconds() * 1000));
  }
  if (label) label.textContent = formatTimeLabel(currentGameTime());
  if (button) {
    button.textContent = clock.playing ? "⏸" : "▶";
    button.title = clock.playing ? "暂停（空格）" : "播放（空格）";
    button.setAttribute("aria-label", clock.playing ? "暂停回放" : "播放回放");
  }
}

function tick(timestamp) {
  const hidden = typeof document !== "undefined" && Boolean(document.hidden);
  const active = !hidden ? activeReplayView() : null;
  if (!active || !clock.playing) {
    clock.last = null;
    clock.lastDraw = null;
    clock.raf = requestAnimationFrame(tick);
    return;
  }
  if (clock.lastDraw !== null && (timestamp - clock.lastDraw) < REPLAY_MIN_FRAME_MS) {
    clock.raf = requestAnimationFrame(tick);
    return;
  }
  if (clock.last === null) clock.last = timestamp;
  const delta = Math.max(0, Math.min((timestamp - clock.last) / 1000, 1));
  clock.last = timestamp;
  clock.lastDraw = timestamp;
  clock.elapsed = (clock.elapsed + playbackElapsedDelta(delta)) % playbackSeconds();
  drawAll();
  updateClockControls();
  clock.raf = requestAnimationFrame(tick);
}

function setSide(side) {
  if (side !== "CT" && side !== "T") return;
  currentSide = side;
  const ct = $("#side-ct");
  const t = $("#side-t");
  if (ct) {
    const active = side === "CT";
    ct.classList.toggle("active", active);
    ct.setAttribute("aria-pressed", String(active));
  }
  if (t) {
    const active = side === "T";
    t.classList.toggle("active", active);
    t.setAttribute("aria-pressed", String(active));
  }
  for (const { player, rtype } of sideTargets) player.setFilter(side, rtype);
  drawAll();
}

function handleGlobalKeydown(event) {
  if (!event || event.ctrlKey || event.metaKey || event.altKey) return;
  const target = event.target;
  const tag = target && target.tagName ? String(target.tagName).toUpperCase() : "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (target && target.isContentEditable)) {
    return;
  }
  const key = String(event.key || "");
  if (key >= "1" && key <= "9") {
    const switcher = $("#view-switcher");
    if (!switcher) return;
    const buttons = switcher.children ? [...switcher.children] : [];
    const btn = buttons[Number(key) - 1];
    if (btn && typeof btn.click === "function") {
      btn.click();
    } else if (btn && btn.dataset && btn.dataset.viewKey) {
      activateReplayView(btn.dataset.viewKey);
    }
    return;
  }
  if (!activeReplayView()) return;
  if (key === " ") {
    if (typeof event.preventDefault === "function") event.preventDefault();
    clock.playing = !clock.playing;
    clock.last = null;
    updateClockControls();
    return;
  }
  if (key === "ArrowLeft" || key === "ArrowRight") {
    if (typeof event.preventDefault === "function") event.preventDefault();
    const stepSeconds = key === "ArrowRight" ? 1 : -1;
    const span = activeWindowSpan();
    const nextGameTime = Math.max(
      activeWindowStart,
      Math.min(activeWindowEnd, currentGameTime() + stepSeconds)
    );
    clock.playing = false;
    clock.elapsed = (nextGameTime - activeWindowStart) / span * playbackSeconds();
    clock.last = null;
    drawAll();
    updateClockControls();
    return;
  }
  if (key === "c" || key === "C") {
    setSide("CT");
  } else if (key === "t" || key === "T") {
    setSide("T");
  }
}

function formatBytes(bytes) {
  const num = Number(bytes);
  if (!Number.isFinite(num) || num <= 0) return "0 MB";
  if (num >= 1024 * 1024 * 1024) return `${(num / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  return `${(num / (1024 * 1024)).toFixed(1)} MB`;
}

async function refreshCacheStatus() {
  if (!localAnalysisEnabled()) return;
  const label = $("#cache-status");
  if (!label) return;
  try {
    const info = await requestJSON("/api/local/cache");
    const sizeText = formatBytes(info.demo_bytes || 0);
    const count = Number(info.file_count || 0);
    label.textContent = count > 0
      ? `Demo 缓存：${sizeText}（${count} 个文件）`
      : "Demo 缓存：0 MB";
  } catch (_error) {
    label.textContent = "Demo 缓存：—";
  }
}

async function clearDemoCache() {
  if (!localAnalysisEnabled() || analysisBusy) return;
  const btn = $("#cache-clear-btn");
  const label = $("#cache-status");
  if (btn) btn.disabled = true;
  try {
    const res = await requestJSON("/api/local/cache/clear", {
      method: "POST",
      headers: { "X-CS-Scout-Request": "1" }
    });
    if (label) {
      label.textContent = res.cleared_files > 0
        ? `已清理 ${res.cleared_files} 个文件，释放 ${formatBytes(res.freed_bytes)}`
        : "Demo 缓存已是空的";
    }
  } catch (error) {
    if (label) label.textContent = `清理失败：${error.message}`;
  } finally {
    if (btn) btn.disabled = analysisBusy;
  }
}

async function checkAppUpdate() {
  if (!localAnalysisEnabled()) return;
  const btn = $("#check-update-btn");
  const out = $("#update-result");
  if (btn) btn.disabled = true;
  if (out) {
    out.hidden = false;
    out.textContent = "正在检查更新…";
  }
  try {
    const res = await requestJSON("/api/update-check?force=1");
    if (!out) return;
    if (res.error && !res.checked) {
      out.textContent = res.error;
    } else if (res.has_update) {
      out.replaceChildren();
      out.append(`发现新版本 v${res.latest} `);
      const link = document.createElement("a");
      link.href = res.releases_url || "https://github.com/EytleBB/CS-Scout/releases";
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "前往下载";
      out.append(link);
    } else {
      out.textContent = `已是最新版本（v${res.current || ""}）`;
    }
  } catch (error) {
    if (out) out.textContent = `检查更新失败：${error.message}`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function requestServerShutdown() {
  if (!localAnalysisEnabled() || analysisBusy) return;
  const btn = $("#shutdown-server-btn");
  if (!btn) return;
  if (btn.dataset.armed !== "1") {
    btn.dataset.armed = "1";
    btn.textContent = "再次点击确认退出";
    if (shutdownConfirmTimer) clearTimeout(shutdownConfirmTimer);
    shutdownConfirmTimer = setTimeout(() => {
      if (btn) {
        btn.dataset.armed = "0";
        btn.textContent = "安全退出服务";
      }
    }, 4000);
    return;
  }
  btn.disabled = true;
  btn.dataset.armed = "0";
  if (shutdownConfirmTimer) clearTimeout(shutdownConfirmTimer);
  try {
    await requestJSON("/api/local/shutdown", {
      method: "POST",
      headers: { "X-CS-Scout-Request": "1" }
    });
    pollEpoch += 1;
    clearPollTimer();
    btn.textContent = "服务已停止";
    setStatus("服务已安全退出，现在可以关闭此标签页");
  } catch (error) {
    btn.disabled = false;
    btn.textContent = "安全退出服务";
    setStatus(`退出失败：${error.message}`);
  }
}

function playCompletionChime() {
  if (!soundAlertEnabled) return;
  try {
    const AudioCtx = (typeof window !== "undefined" && (window.AudioContext || window.webkitAudioContext)) || null;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    for (const [offset, freq] of [[0, 660], [0.11, 880]]) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + offset);
      gain.gain.setValueAtTime(0.001, now + offset);
      gain.gain.exponentialRampToValueAtTime(0.08, now + offset + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + offset + 0.12);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + offset);
      osc.stop(now + offset + 0.13);
    }
    setTimeout(() => { try { void ctx.close(); } catch (_e) {} }, 400);
  } catch (_error) {
    // Audio playback may be blocked prior to user interaction.
  }
}

function wireControls() {
  const playPause = $("#playpause");
  const scrub = $("#scrub");
  const ct = $("#side-ct");
  const t = $("#side-t");
  const speedButtons = document.querySelectorAll("[data-playback-speed]");
  const modeButtons = document.querySelectorAll("[data-analysis-mode]");
  const appModeButtons = document.querySelectorAll("[data-app-mode]");
  const platformButtons = document.querySelectorAll("[data-platform]");
  const scoutModeButtons = document.querySelectorAll("[data-scout-mode]");
  const windowPresetButtons = document.querySelectorAll("[data-window-preset]");
  const windowStartInput = $("#window-start");
  const windowEndInput = $("#window-end");
  const localDemoWorkspace = $("#local-demo-workspace");
  const localDemoDropzone = $("#local-demo-dropzone");
  const localDemoPickBtn = $("#local-demo-pick-btn");
  const localDemoSidebarManage = $("#local-demo-sidebar-manage");
  const localDemoFilesInput = $("#local-demo-files");
  const localDemoMapSelect = $("#local-demo-map-select");
  const localDemoClearBtn = $("#local-demo-clear");
  const localDemoSelectAllBtn = $("#local-demo-select-all");
  const localDemoSelectCommonBtn = $("#local-demo-select-common");
  const localDemoSelectNoneBtn = $("#local-demo-select-none");
  const emptyStateEl = $("#empty-state");
  const pwaDirectoryButton = $("#pwa-select-directory");
  const settingsPwaDirBtn = $("#settings-pwa-dir-btn");
  const fiveELaunchBtn = $("#fivee-launch-btn");
  const fiveEExecutableButton = $("#fivee-select-executable");
  const settingsFiveEExeBtn = $("#settings-fivee-exe-btn");
  const emptyFiveEActionBtn = $("#empty-fivee-action");
  const prepMapStart = $("#prep-map-start");
  const grenadeFilterBtn = $("#grenade-filter");
  const manualClearBtn = $("#manual-clear");
  const progressToggle = $("#progress-toggle");
  const retryFailedBtn = $("#retry-failed");
  const prepCopyBtn = $("#prep-copy-report");
  const soundCheckbox = $("#sound-alert");
  const settingsDrawer = $("#settings-drawer");
  const cacheClearBtn = $("#cache-clear-btn");
  const checkUpdateBtn = $("#check-update-btn");
  const shutdownBtn = $("#shutdown-server-btn");

  if (localAnalysisEnabled()) {
    analysisMode = "fast";
  }

  if (prepMapStart && prepMapStart.dataset.prepStartBound !== "1") {
    prepMapStart.dataset.prepStartBound = "1";
    prepMapStart.addEventListener("click", () => { void handlePrepMapStart(); });
  }
  if (playPause) {
    playPause.addEventListener("click", () => {
      clock.playing = !clock.playing;
      clock.last = null;
      updateClockControls();
    });
  }
  if (scrub) {
    scrub.addEventListener("input", event => {
      const value = Number(event.target.value);
      if (!Number.isFinite(value)) return;
      clock.playing = false;
      clock.elapsed = Math.max(0, Math.min(value, 1000)) / 1000 * playbackSeconds();
      clock.last = null;
      drawAll();
      updateClockControls();
    });
  }
  if (ct) ct.addEventListener("click", () => setSide("CT"));
  if (t) t.addEventListener("click", () => setSide("T"));
  if (grenadeFilterBtn) {
    grenadeFilterBtn.addEventListener("click", () => {
      const idx = GRENADE_FILTER_MODES.indexOf(grenadeFilterMode);
      const next = GRENADE_FILTER_MODES[(idx + 1) % GRENADE_FILTER_MODES.length];
      setGrenadeFilter(next);
    });
  }
  for (const button of speedButtons) {
    button.addEventListener("click", () => setPlaybackSpeed(button.dataset.playbackSpeed, { persist: true }));
  }
  for (const button of modeButtons) {
    button.addEventListener("click", () => { void chooseAnalysisMode(button.dataset.analysisMode); });
  }
  for (const button of appModeButtons) {
    button.addEventListener("click", () => { void setAppMode(button.dataset.appMode); });
  }
  for (const button of platformButtons) {
    button.addEventListener("click", () => { void setPlatform(button.dataset.platform); });
  }
  for (const button of scoutModeButtons) {
    button.addEventListener("click", () => { void setScoutMode(button.dataset.scoutMode); });
  }
  for (const button of windowPresetButtons) {
    button.addEventListener("click", () => {
      if (analysisBusy) return;
      windowConfigVersion += 1;
      const start = Number(button.dataset.windowStart);
      const end = Number(button.dataset.windowEnd);
      const res = setConfiguredWindow(start, end, { persist: true, syncInputs: true });
      if (res.ok && automaticScoutMode()) {
        if (activePlatform === "perfectworld") void configurePerfectWorld();
        else if (activePlatform === "5e") void configureFiveE();
      }
    });
  }
  if (windowStartInput) {
    windowStartInput.addEventListener("input", () => {
      applyWindowInputs({ persist: false, syncServer: false });
    });
    windowStartInput.addEventListener("change", () => {
      applyWindowInputs({ persist: true, syncServer: true });
    });
  }
  if (windowEndInput) {
    windowEndInput.addEventListener("input", () => {
      applyWindowInputs({ persist: false, syncServer: false });
    });
    windowEndInput.addEventListener("change", () => {
      applyWindowInputs({ persist: true, syncServer: true });
    });
  }
  if (localDemoFilesInput) {
    localDemoFilesInput.addEventListener("change", event => {
      const files = event && event.target ? event.target.files : null;
      if (files && files.length) void handleLocalDemoFiles(files);
    });
  }
  if (localDemoPickBtn) {
    localDemoPickBtn.addEventListener("click", event => {
      if (event && typeof event.stopPropagation === "function") event.stopPropagation();
      void pickLocalDemoFiles();
    });
  }
  if (localDemoSidebarManage) {
    localDemoSidebarManage.addEventListener("click", () => {
      if (localDemoManageView) {
        if (activeViewKey && replayViews.has(activeViewKey)) {
          activateReplayView(activeViewKey);
        } else if (replayViews.size > 0) {
          activateReplayView(replayViews.keys().next().value);
        } else {
          localDemoManageView = false;
          renderLocalDemoState();
          renderAnalysisBoard();
        }
      } else {
        localDemoManageView = true;
        const toolbar = $("#view-toolbar");
        if (toolbar) toolbar.hidden = true;
        for (const view of replayViews.values()) {
          if (view && view.panel) view.panel.hidden = true;
        }
        const board = $("#analysis-board");
        if (board) board.hidden = true;
        updateGlobalControlsVisibility();
        renderLocalDemoState();
      }
    });
  }
  if (localDemoDropzone) {
    localDemoDropzone.addEventListener("click", () => {
      void pickLocalDemoFiles();
    });
    localDemoDropzone.addEventListener("keydown", event => {
      if (!event || (event.key !== "Enter" && event.key !== " ")) return;
      if (typeof event.preventDefault === "function") event.preventDefault();
      void pickLocalDemoFiles();
    });
    localDemoDropzone.addEventListener("dragenter", event => {
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (localDemoDropzone.classList) localDemoDropzone.classList.toggle("dragover", true);
    });
    localDemoDropzone.addEventListener("dragover", event => {
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (localDemoDropzone.classList) localDemoDropzone.classList.toggle("dragover", true);
    });
    localDemoDropzone.addEventListener("dragleave", event => {
      if (event && event.relatedTarget && typeof localDemoDropzone.contains === "function" &&
          localDemoDropzone.contains(event.relatedTarget)) {
        return;
      }
      if (localDemoDropzone.classList) localDemoDropzone.classList.toggle("dragover", false);
    });
    localDemoDropzone.addEventListener("drop", event => {
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (event && typeof event.stopPropagation === "function") event.stopPropagation();
      if (localDemoDropzone.classList) localDemoDropzone.classList.toggle("dragover", false);
      const files = event && event.dataTransfer ? event.dataTransfer.files : null;
      void handleLocalDemoFiles(files);
    });
  }
  if (localDemoWorkspace) {
    localDemoWorkspace.addEventListener("dragover", event => {
      if (activePlatform !== "localdemos") return;
      if (event && typeof event.preventDefault === "function") event.preventDefault();
    });
    localDemoWorkspace.addEventListener("drop", event => {
      if (activePlatform !== "localdemos") return;
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (event && typeof event.stopPropagation === "function") event.stopPropagation();
      const files = event && event.dataTransfer ? event.dataTransfer.files : null;
      if (files && files.length) void handleLocalDemoFiles(files);
    });
  }
  if (emptyStateEl) {
    emptyStateEl.addEventListener("dragenter", event => {
      if (activePlatform !== "localdemos") return;
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (emptyStateEl.classList) emptyStateEl.classList.toggle("dragover", true);
    });
    emptyStateEl.addEventListener("dragover", event => {
      if (activePlatform !== "localdemos") return;
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (emptyStateEl.classList) emptyStateEl.classList.toggle("dragover", true);
    });
    emptyStateEl.addEventListener("dragleave", event => {
      if (event && event.relatedTarget && typeof emptyStateEl.contains === "function" &&
          emptyStateEl.contains(event.relatedTarget)) {
        return;
      }
      if (emptyStateEl.classList) emptyStateEl.classList.toggle("dragover", false);
    });
    emptyStateEl.addEventListener("drop", event => {
      if (activePlatform !== "localdemos") return;
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      if (event && typeof event.stopPropagation === "function") event.stopPropagation();
      if (emptyStateEl.classList) emptyStateEl.classList.toggle("dragover", false);
      const files = event && event.dataTransfer ? event.dataTransfer.files : null;
      void handleLocalDemoFiles(files);
    });
  }
  if (localDemoMapSelect) {
    localDemoMapSelect.addEventListener("change", event => {
      if (analysisBusy || localDemoInspecting) return;
      const selectedMap = event && event.target ? String(event.target.value || "") : "";
      if (selectedMap) selectLocalDemoMap(selectedMap, { resetSelection: true });
    });
  }
  if (localDemoClearBtn) {
    localDemoClearBtn.addEventListener("click", () => { void clearLocalDemoSession(); });
  }
  if (localDemoSelectAllBtn) {
    localDemoSelectAllBtn.addEventListener("click", () => selectLocalDemoPlayers("all"));
  }
  if (localDemoSelectCommonBtn) {
    localDemoSelectCommonBtn.addEventListener("click", () => selectLocalDemoPlayers("common"));
  }
  if (localDemoSelectNoneBtn) {
    localDemoSelectNoneBtn.addEventListener("click", () => selectLocalDemoPlayers("none"));
  }
  if (pwaDirectoryButton) {
    pwaDirectoryButton.addEventListener("click", () => { void selectPerfectWorldDirectory(); });
  }
  if (settingsPwaDirBtn) {
    settingsPwaDirBtn.addEventListener("click", () => { void selectPerfectWorldDirectory(); });
  }
  const autoCheckbox = $("#auto-analyze");
  if (autoCheckbox) {
    autoCheckbox.addEventListener("change", () => {
      const checked = Boolean(autoCheckbox.checked);
      if (activePlatform === "perfectworld") {
        pwaAutoAnalyze = checked;
        pwaAutoAnalyzeSynced = true;
        if (automaticScoutMode()) void configurePerfectWorld({ includeAutoAnalyze: true });
      } else if (activePlatform === "5e") {
        fiveEAutoAnalyze = checked;
        fiveEAutoAnalyzeSynced = true;
        if (automaticScoutMode()) void configureFiveE({ includeAutoAnalyze: true });
      }
    });
  }
  const pwaAutoCheckbox = $("#pwa-auto-analyze");
  if (pwaAutoCheckbox) {
    pwaAutoCheckbox.addEventListener("change", () => {
      pwaAutoAnalyze = Boolean(pwaAutoCheckbox.checked);
      pwaAutoAnalyzeSynced = true;
      if (activePlatform === "perfectworld" && automaticScoutMode()) {
        void configurePerfectWorld({ includeAutoAnalyze: true });
      }
    });
  }
  const pwaVerifyCheckbox = $("#pwa-verify-only");
  if (pwaVerifyCheckbox) {
    pwaVerifyCheckbox.addEventListener("change", () => {
      pwaVerifyOnly = Boolean(pwaVerifyCheckbox.checked);
      pwaVerifyOnlySynced = true;
      if (activePlatform === "perfectworld") {
        void configurePerfectWorld({ includeVerifyOnly: true });
      }
    });
  }
  const pwaAuthAction = $("#pwa-auth-action");
  if (pwaAuthAction) {
    pwaAuthAction.addEventListener("click", () => { void handlePwaAuthAction(); });
  }
  const settingsPwaLogout = $("#settings-pwa-logout");
  if (settingsPwaLogout) {
    settingsPwaLogout.addEventListener("click", () => { void handlePwaAuthAction(); });
  }
  const pwaAuthCancel = $("#pwa-auth-cancel");
  if (pwaAuthCancel) {
    pwaAuthCancel.addEventListener("click", () => { void cancelPwaAuthLogin(); });
  }
  if (fiveELaunchBtn) {
    fiveELaunchBtn.addEventListener("click", () => {
      const action = fiveELaunchBtn.dataset && fiveELaunchBtn.dataset.action === "restart"
        ? "restart"
        : "launch";
      void launchFiveEClient(action);
    });
  }
  if (emptyFiveEActionBtn) {
    emptyFiveEActionBtn.addEventListener("click", () => {
      const action = emptyFiveEActionBtn.dataset ? emptyFiveEActionBtn.dataset.action : "";
      if (action === "select_exe") void selectFiveEExecutable();
      else void launchFiveEClient(action === "restart" ? "restart" : "launch");
    });
  }
  if (fiveEExecutableButton) {
    fiveEExecutableButton.addEventListener("click", () => { void selectFiveEExecutable(); });
  }
  if (settingsFiveEExeBtn) {
    settingsFiveEExeBtn.addEventListener("click", () => { void selectFiveEExecutable(); });
  }
  const fiveEAutoCheckbox = $("#fivee-auto-analyze");
  if (fiveEAutoCheckbox) {
    fiveEAutoCheckbox.addEventListener("change", () => {
      fiveEAutoAnalyze = Boolean(fiveEAutoCheckbox.checked);
      fiveEAutoAnalyzeSynced = true;
      if (activePlatform === "5e" && automaticScoutMode()) {
        void configureFiveE({ includeAutoAnalyze: true });
      }
    });
  }
  if (soundCheckbox) {
    soundCheckbox.checked = soundAlertEnabled;
    soundCheckbox.addEventListener("change", () => {
      soundAlertEnabled = Boolean(soundCheckbox.checked);
      savePrefs();
    });
  }
  if (manualClearBtn) {
    manualClearBtn.addEventListener("click", clearManualTargets);
  }
  if (progressToggle) {
    progressToggle.addEventListener("click", () => {
      progressPlayersExpanded = !progressPlayersExpanded;
      progressToggle.setAttribute("aria-expanded", String(progressPlayersExpanded));
      const chevron = $("#progress-chevron");
      if (chevron) chevron.textContent = progressPlayersExpanded ? "▾" : "▸";
      renderProgressPlayers();
    });
  }
  if (retryFailedBtn) {
    retryFailedBtn.addEventListener("click", event => {
      if (event) {
        if (typeof event.preventDefault === "function") event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
      }
      void retryFailedPlayers();
    });
  }
  if (prepCopyBtn) {
    prepCopyBtn.addEventListener("click", () => {
      if (typeof buildPrepShareText !== "function" || !lastPrepData) return;
      const text = buildPrepShareText(lastPrepData);
      if (!text) return;
      const nav = typeof navigator !== "undefined" ? navigator : null;
      if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
        void nav.clipboard.writeText(text);
      }
      prepCopyBtn.textContent = "已复制 ✓";
      setTimeout(() => { prepCopyBtn.textContent = "复制战报"; }, 1500);
    });
  }
  if (settingsDrawer) {
    settingsDrawer.addEventListener("toggle", () => {
      if (settingsDrawer.open) void refreshCacheStatus();
    });
  }
  if (cacheClearBtn) {
    cacheClearBtn.addEventListener("click", () => { void clearDemoCache(); });
  }
  if (checkUpdateBtn) {
    checkUpdateBtn.addEventListener("click", () => { void checkAppUpdate(); });
  }
  if (shutdownBtn) {
    shutdownBtn.addEventListener("click", () => { void requestServerShutdown(); });
  }
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    if (input) {
      input.addEventListener("input", () => {
        rememberManualTargets();
        syncManualInputRows();
      });
      input.addEventListener("paste", event => { handleManualPaste(event, index); });
      input.addEventListener("keydown", event => {
        if (event.key !== "Enter" || input.readOnly) return;
        if (typeof event.preventDefault === "function") event.preventDefault();
        void runAnalysis();
      });
    }
    const clearBtn = document.querySelector(`[data-clear-user="${index}"]`);
    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        if (analysisBusy || automaticScoutMode()) return;
        const target = $(`#u${index}`);
        if (target) {
          target.value = "";
          if (typeof target.focus === "function") target.focus();
        }
        rememberManualTargets();
        syncManualInputRows();
      });
    }
  }

  setPlaybackSpeed(clock.speed);
  setAnalysisMode(analysisMode);
  setConfiguredWindow(windowStartS, windowEndS, { persist: false, syncInputs: true });
  updatePlatformControls();
  updateGlobalControlsVisibility();
  document.addEventListener("visibilitychange", () => {
    clock.last = null;
    clock.lastDraw = null;
    if (typeof document !== "undefined" && !document.hidden) drawAll();
  });
  document.addEventListener("keydown", handleGlobalKeydown);
  document.addEventListener("dragover", event => {
    if (activePlatform === "localdemos" && event && typeof event.preventDefault === "function") {
      event.preventDefault();
    }
  });
  document.addEventListener("drop", event => {
    if (activePlatform === "localdemos" && event && typeof event.preventDefault === "function") {
      event.preventDefault();
      const files = event.dataTransfer ? event.dataTransfer.files : null;
      if (files && files.length) void handleLocalDemoFiles(files);
    }
  });
}

async function requestJSON(url, options) {
  const response = await fetch(url, options);
  let body;
  try {
    body = await response.json();
  } catch (_error) {
    throw new Error(`${response.status || "网络"} 响应不是有效 JSON`);
  }
  if (!response.ok) {
    const error = new Error(body.error || `请求失败 (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return body;
}

function protectedRequestOptions(options = {}) {
  if (!accessKey) {
    const error = new Error("请输入访问密钥");
    error.status = 401;
    throw error;
  }
  return {
    ...options,
    headers: {
      ...(options.headers || {}),
      "Authorization": `Bearer ${accessKey}`
    }
  };
}

async function requestProtectedJSON(url, options = {}) {
  return requestJSON(url, protectedRequestOptions(options));
}

async function connectWithEnteredKey() {
  const keyInput = $("#key");
  accessKey = keyInput && typeof keyInput.value === "string" ? keyInput.value.trim() : "";
  pollEpoch += 1;
  clearPollTimer();
  setStatus(accessKey ? "分析密钥已输入，正在刷新结果…" : "分析密钥已清除，仍可查看已有结果…");
  await poll(pollEpoch);
}

function setStatus(message) {
  const target = $("#status");
  if (target) target.textContent = friendlyStatusMessage(message || "");
}

function progressForStep(item) {
  const step = Number(item && item.step);
  const message = String(item && item.msg || "");
  const fractionMatch = message.match(/(\d+)\s*\/\s*(\d+)/);
  const current = fractionMatch ? Number(fractionMatch[1]) : 0;
  const total = fractionMatch ? Number(fractionMatch[2]) : 0;
  const fraction = total > 0 ? Math.max(0, Math.min(1, current / total)) : 0;
  const percentMatch = message.match(/·\s*(\d+(?:\.\d+)?)%/);
  const byteFraction = percentMatch
    ? Math.max(0, Math.min(1, Number(percentMatch[1]) / 100))
    : 0;
  if (step <= 0) return 5;
  if (step === 1) return 15;
  if (step === 2) return 25;
  if (step === 3) return 25 + 35 * Math.max(fraction, byteFraction);
  if (step === 4) return 60 + 30 * fraction;
  if (step === 5) return 95;
  if (step === 6) return 100;
  return 0;
}

function progressFromMessage(message) {
  const text = String(message || "");
  const fractionMatch = text.match(/(\d+)\s*\/\s*(\d+)/);
  const fraction = fractionMatch && Number(fractionMatch[2]) > 0
    ? Math.max(0, Math.min(1, Number(fractionMatch[1]) / Number(fractionMatch[2])))
    : 0;
  if (text.includes("完成")) return 100;
  if (text.includes("解析")) return 60 + 35 * fraction;
  if (text.includes("下载")) return 20 + 40 * fraction;
  if (text.includes("查询") || text.includes("识别")) return 12;
  return 5;
}

function renderProgressPlayers() {
  const container = $("#progress-players");
  if (!container) return;
  const items = [];
  const seen = new Set();
  const resultMap = new Map();
  for (const r of latestResultsList) {
    if (r && r.username) resultMap.set(String(r.username), r);
  }
  const failedMap = new Map();
  for (const f of latestFailedList) {
    if (f && f.username) failedMap.set(String(f.username), f.reason || "失败");
  }
  for (const p of latestProgressList) {
    const name = String(p && p.id || "").trim();
    if (!name || seen.has(name)) continue;
    seen.add(name);
    const doneResult = resultMap.get(name);
    const failReason = failedMap.get(name);
    let stateLabel = "等待中";
    let stateKind = "pending";
    if (doneResult) {
      stateLabel = "已完成";
      stateKind = "done";
    } else if (failReason) {
      stateLabel = "失败";
      stateKind = "error";
    } else if (Number(p.step) === 6) {
      stateLabel = "结束";
      stateKind = "error";
    } else if (Number(p.step) >= 4) {
      stateLabel = "解析中";
      stateKind = "running";
    } else if (Number(p.step) === 3) {
      stateLabel = "下载中";
      stateKind = "running";
    } else {
      stateLabel = "查询中";
      stateKind = "running";
    }
    items.push({ name, stateLabel, stateKind, domain: doneResult ? doneResult.domain : null });
  }
  for (const r of latestResultsList) {
    const name = String(r && r.username || "").trim();
    if (!name || seen.has(name)) continue;
    seen.add(name);
    items.push({ name, stateLabel: "已完成", stateKind: "done", domain: r.domain });
  }
  for (const f of latestFailedList) {
    const name = String(f && f.username || "").trim();
    if (!name || seen.has(name)) continue;
    seen.add(name);
    items.push({ name, stateLabel: "失败", stateKind: "error", domain: null });
  }
  if (!progressPlayersExpanded || items.length === 0) {
    container.hidden = true;
    container.replaceChildren();
    return;
  }
  const nodes = items.map(item => {
    const row = document.createElement("div");
    row.className = "progress-player-item";
    row.dataset.state = item.stateKind;
    const left = document.createElement("span");
    left.className = "progress-player-name";
    const dot = document.createElement("i");
    dot.className = "progress-dot";
    left.append(dot, item.name);
    const right = document.createElement("span");
    right.textContent = item.stateLabel;
    if (item.domain && replayViews.has(`buy:${item.domain}`)) {
      row.style.cursor = "pointer";
      row.title = "点击查看回放";
      row.addEventListener("click", () => activateReplayView(`buy:${item.domain}`));
    }
    row.append(left, right);
    return row;
  });
  container.replaceChildren(...nodes);
  container.hidden = false;
}

function isAnalysisBoardVisible() {
  return Boolean(
    analysisBoardActive &&
    players.size === 0 &&
    !prepAvailable &&
    !incrementalRetryActive &&
    !localDemoManageView
  );
}

function activateAnalysisBoard(playerNames = [], mapName = "") {
  if (prepAvailable || players.size > 0 || incrementalRetryActive) return;
  analysisBoardActive = true;
  pendingBoardPlayers = Array.isArray(playerNames) ? playerNames.filter(Boolean) : [];
  pendingBoardMap = String(mapName || "");
  renderAnalysisBoard({ status: "running", map: pendingBoardMap, progress: [], results: [], failed: [] }, true);
}

function renderAnalysisBoard(resultStatus = null, running = lastKnownAnalysisRunning) {
  const board = $("#analysis-board");
  const titleEl = $("#analysis-board-title");
  const subEl = $("#analysis-board-sub");
  const grid = $("#analysis-board-grid");
  if (!board) return;

  const show = isAnalysisBoardVisible();
  board.hidden = !show;
  if (!show) {
    if (grid) grid.replaceChildren();
    return;
  }

  const empty = $("#empty-state");
  if (empty) empty.hidden = true;
  const workspace = $("#local-demo-workspace");
  if (workspace) workspace.hidden = true;

  const value = resultStatus && typeof resultStatus === "object" ? resultStatus : {};
  const progress = Array.isArray(value.progress) ? value.progress : latestProgressList;
  const results = Array.isArray(value.results) ? value.results : latestResultsList;
  const failures = Array.isArray(value.failed) ? value.failed : latestFailedList;

  const mapKey = String(value.map || pendingBoardMap || lastRunContext.map || "");
  const mapLabel = mapKey
    ? (typeof formatPrepMapName === "function" ? (formatPrepMapName(mapKey) || mapKey) : mapKey)
    : "对局分析";
  if (titleEl) {
    titleEl.textContent = running
      ? `${mapLabel} · 正在分析`
      : (failures.length > 0 ? `${mapLabel} · 分析未完成` : mapLabel);
  }

  const resultMap = new Map();
  for (const r of results) {
    if (r && r.username) resultMap.set(String(r.username), r);
  }
  const failedMap = new Map();
  for (const f of failures) {
    if (f && f.username) failedMap.set(String(f.username), String(f.reason || "分析失败"));
  }
  const progressMap = new Map();
  for (const p of progress) {
    if (p && p.id) progressMap.set(String(p.id), p);
  }

  const orderedNames = [];
  const seen = new Set();
  for (const name of [
    ...progress.map(p => p && p.id),
    ...pendingBoardPlayers,
    ...results.map(r => r && r.username),
    ...failures.map(f => f && f.username)
  ]) {
    const clean = String(name || "").trim();
    if (!clean || seen.has(clean)) continue;
    seen.add(clean);
    orderedNames.push(clean);
  }

  if (subEl) {
    const total = Number(value.total_players) || orderedNames.length;
    const doneCount = results.length + failures.length;
    subEl.textContent = total > 0 ? `${doneCount}/${total} 名玩家` : "";
  }

  if (!grid) return;
  const cards = orderedNames.map(name => {
    const p = progressMap.get(name) || null;
    const doneResult = resultMap.get(name) || null;
    const failReason = failedMap.get(name) || "";
    let stateKind = "pending";
    let stepMsg = "排队等待…";
    let pct = 5;
    if (doneResult) {
      stateKind = "done";
      stepMsg = "已完成，正在加载回放…";
      pct = 100;
    } else if (failReason) {
      stateKind = "error";
      stepMsg = failReason;
      pct = 100;
    } else if (p) {
      stepMsg = String(p.msg || "分析中…").replace(/\.{3}|…/g, "");
      if (Number(p.step) === 6) {
        stateKind = "error";
        pct = 100;
      } else {
        stateKind = "running";
        pct = Math.round(progressForStep(p));
      }
    }

    const card = document.createElement("div");
    card.className = "analysis-player-card";
    if (card.dataset) card.dataset.state = stateKind;

    const head = document.createElement("div");
    head.className = "analysis-player-head";
    const dot = document.createElement("i");
    dot.className = "progress-dot";
    const nameEl = document.createElement("strong");
    nameEl.className = "analysis-player-name";
    nameEl.textContent = name;
    const pctEl = document.createElement("span");
    pctEl.className = "analysis-player-pct";
    pctEl.textContent = stateKind === "error" ? "失败" : `${pct}%`;
    head.append(dot, nameEl, pctEl);

    const stepEl = document.createElement("div");
    stepEl.className = "analysis-player-step";
    stepEl.textContent = stepMsg;

    const track = document.createElement("div");
    track.className = "progress-track";
    const fill = document.createElement("span");
    fill.className = "analysis-player-fill";
    fill.style.width = `${pct}%`;
    track.appendChild(fill);

    card.append(head, stepEl, track);
    return card;
  });
  grid.replaceChildren(...cards);
}

function renderAnalysisProgress(status, running) {
  const panel = $("#progress-panel");
  const track = $("#progress-track");
  const fill = $("#progress-fill");
  const count = $("#progress-count");
  if (!panel || !track || !fill || !count) return;

  const value = status && typeof status === "object" ? status : {};
  const progress = Array.isArray(value.progress) ? value.progress : [];
  const results = Array.isArray(value.results) ? value.results : [];
  const failures = Array.isArray(value.failed) ? value.failed : [];
  latestProgressList = progress;
  latestResultsList = results;
  latestFailedList = failures;

  if (running && !progressAutoExpandedForRun) {
    progressAutoExpandedForRun = true;
    progressPlayersExpanded = true;
  } else if (!running) {
    progressAutoExpandedForRun = false;
  }
  const toggle = $("#progress-toggle");
  if (toggle) toggle.setAttribute("aria-expanded", String(progressPlayersExpanded));
  const chevron = $("#progress-chevron");
  if (chevron) chevron.textContent = progressPlayersExpanded ? "▾" : "▸";

  const isIdle = !running && results.length === 0 && failures.length === 0 &&
    value.status !== "error" && value.status !== "cancelled" && value.phase !== "error";
  panel.hidden = isIdle;

  const targetCount = Array.isArray(value.targets) ? value.targets.length : 0;
  const total = Math.max(
    0,
    Number(value.total_players) || targetCount || progress.length ||
      results.length + failures.length
  );
  latestTotalPlayers = total;
  const progressCompleted = progress.filter(
    item => Number(item && item.step) === 6
  ).length;
  const completed = Math.min(
    total || Number.MAX_SAFE_INTEGER,
    Math.max(results.length + failures.length, progressCompleted)
  );
  const finished = value.status === "done" || value.phase === "ready";
  const cancelled = value.status === "cancelled";
  let percent = 0;

  if (finished && (total > 0 || results.length + failures.length > 0)) {
    percent = 100;
  } else if (running || cancelled || value.status === "error" || value.phase === "error") {
    if (progress.length > 0 && total > 0) {
      const completedNames = new Set([
        ...results.map(item => String(item && item.username || "")),
        ...failures.map(item => String(item && item.username || "")),
      ]);
      const scores = new Map();
      for (const item of progress) {
        const name = String(item && item.id || "");
        scores.set(name, completedNames.has(name) ? 100 : progressForStep(item));
      }
      for (const name of completedNames) {
        if (name && !scores.has(name)) scores.set(name, 100);
      }
      let sum = 0;
      for (const score of scores.values()) sum += score;
      percent = sum / total;
    } else {
      percent = progressFromMessage(value.message);
    }
  }

  percent = Math.round(Math.max(0, Math.min(100, percent)));
  fill.style.width = `${percent}%`;
  track.setAttribute("aria-valuenow", String(percent));
  count.textContent = cancelled
    ? "已取消"
    : (total > 0
      ? `${completed}/${total} · ${percent}%`
      : (running ? `${percent}%` : "—"));
  panel.dataset.state = value.status === "error" || value.phase === "error"
    ? "error" : (cancelled ? "cancelled" :
      (running ? "running" : (finished ? "done" : "idle")));

  if (running) {
    const completedNames = new Set([
      ...results.map(item => String(item && item.username || "")),
      ...failures.map(item => String(item && item.username || "")),
    ]);
    const sorted = [...progress].sort((left, right) =>
      Number(right && right.updated_at || 0) - Number(left && left.updated_at || 0)
    );
    const latestActive = sorted.find(item => {
      const n = String(item && item.id || "");
      return n && !completedNames.has(n) && Number(item && item.step) < 6;
    }) || sorted[0] || null;
    const latestName = String(latestActive && latestActive.id || "");
    const latestMsg = String(latestActive && latestActive.msg || "").replace(/\.{3}|…/g, "").trim();
    if (results.length > 0 && total > 0) {
      if (latestActive && latestMsg) {
        setStatus(`已出 ${results.length}/${total} · ${latestName ? `${latestName} ${latestMsg}` : latestMsg}`);
      } else {
        setStatus(`已出 ${results.length}/${total}，可先查看已出回放`);
      }
    } else if (latestActive) {
      setStatus(latestName ? `${latestName} · ${latestMsg}` : latestMsg);
    }
  }
  renderProgressPlayers();
}

function renderFailures() {
  const target = $("#failed");
  if (!target) return;
  const details = $("#failure-details");
  const summary = $("#failure-summary");
  const retryBtn = $("#retry-failed");
  target.replaceChildren();
  const failures = [
    ...serverFailures.map(item => ({
      username: String(item && item.username || "未知玩家"),
      reason: String(item && item.reason || "分析失败")
    })),
    ...[...uiFailures.entries()].map(([username, reason]) => ({ username, reason }))
  ];
  for (const failure of failures) {
    const line = document.createElement("div");
    line.textContent = `${failure.username}：${failure.reason}`;
    target.appendChild(line);
  }
  if (details) {
    details.hidden = failures.length === 0;
    if (failures.length === 0) details.open = false;
  }
  if (summary) summary.textContent = `失败 ${failures.length}`;
  if (retryBtn) {
    retryBtn.hidden = failures.length === 0 || analysisBusy || activePlatform === "localdemos";
    retryBtn.disabled = analysisBusy;
  }
}

function buildRetryFailedPayload() {
  const names = [];
  const seen = new Set();
  const sourceFailures = serverFailures.length ? serverFailures : latestFailedList;
  for (const item of sourceFailures) {
    const name = String(item && item.username || "").trim();
    if (!name) continue;
    const key = name.toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      names.push(name);
    }
  }
  if (!names.length) return null;
  const mapEl = $("#map");
  const depthEl = $("#depth");
  const map = lastRunContext.map || fiveEMapFromServer || (mapEl ? String(mapEl.value || "") : "");
  const maxDemos = depthEl ? Number(depthEl.value) : (lastRunContext.max_demos || 6);
  return {
    platform: activePlatform,
    usernames: names.slice(0, 5),
    map,
    max_demos: Number.isFinite(maxDemos) ? maxDemos : 6,
    mode: localAnalysisEnabled() ? "fast" : analysisMode
  };
}

async function retryFailedPlayers() {
  if (analysisBusy) return;
  const payload = buildRetryFailedPayload();
  if (!payload || !payload.usernames.length) return;
  if (!payload.map && availableMapNames.length) {
    payload.map = availableMapNames[0];
  }
  if (!payload.map) {
    setStatus("缺少地图，请先选择地图");
    return;
  }
  const win = readConfiguredWindow();
  if (!win.ok) {
    setWindowError(win.error);
    setStatus(win.error);
    return;
  }
  setWindowError("");
  if (!localAnalysisEnabled()) {
    const key = $("#key");
    accessKey = key && typeof key.value === "string" ? key.value.trim() : "";
  }
  incrementalRetryActive = true;
  setAnalysisBusy(true);
  for (const name of payload.usernames) {
    uiFailures.delete(name);
  }
  try {
    if (activePlatform === "5e" && automaticScoutMode()) {
      await requestJSON("/api/5e/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          usernames: payload.usernames,
          map: payload.map,
          window_start_s: win.start,
          window_end_s: win.end
        })
      });
    } else if (activePlatform === "perfectworld") {
      await requestJSON("/api/pwa/manual/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          usernames: payload.usernames,
          map: payload.map,
          max_demos: payload.max_demos,
          mode: payload.mode,
          window_start_s: win.start,
          window_end_s: win.end
        })
      });
    } else {
      const options = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          usernames: payload.usernames,
          map: payload.map,
          max_demos: payload.max_demos,
          mode: payload.mode,
          window_start_s: win.start,
          window_end_s: win.end
        })
      };
      if (localAnalysisEnabled()) await requestJSON("/api/analyze", options);
      else await requestProtectedJSON("/api/analyze", options);
    }
    lastKnownAnalysisRunning = true;
    pollEpoch += 1;
    clearPollTimer();
    setStatus(`正在重试 ${payload.usernames.length} 名失败玩家…`);
    await poll(pollEpoch);
  } catch (error) {
    if (error.status === 409) {
      lastKnownAnalysisRunning = true;
      pollEpoch += 1;
      clearPollTimer();
      setStatus("已有分析正在运行，正在恢复进度…");
      await poll(pollEpoch);
      return;
    }
    incrementalRetryActive = false;
    lastKnownAnalysisRunning = false;
    setStatus(`重试失败：${error.message}`);
    setAnalysisBusy(false);
  }
}

async function loadMaps() {
  const select = $("#map");
  if (!select) return;
  try {
    const data = await requestJSON("/api/maps");
    const mapNames = Array.isArray(data.maps) ? data.maps : [];
    availableMapNames = mapNames.map(String);
    select.replaceChildren();
    for (const mapName of mapNames) {
      const option = document.createElement("option");
      option.value = String(mapName);
      option.textContent = typeof formatPrepMapName === "function"
        ? (formatPrepMapName(String(mapName)) || String(mapName))
        : String(mapName);
      select.appendChild(option);
    }
    updatePlatformControls();
    if (mapNames.length === 0) setStatus("没有可用地图，请先生成地图资源。");
  } catch (error) {
    availableMapNames = [];
    select.replaceChildren();
    select.disabled = true;
    setStatus(`地图加载失败：${error.message}`);
  }
}

function enteredNames() {
  const result = [];
  for (let index = 0; index < 5; index += 1) {
    const input = $(`#u${index}`);
    const value = input ? input.value.trim() : "";
    if (value) result.push(value);
  }
  return result;
}

function clearPollTimer() {
  if (pollTimer !== null) clearTimeout(pollTimer);
  pollTimer = null;
}

function schedulePoll(epoch, delay = 2000) {
  if (epoch !== pollEpoch) return;
  clearPollTimer();
  pollTimer = setTimeout(() => poll(epoch), delay);
}

function activateReplayView(viewKey) {
  if (!replayViews.has(viewKey)) return;
  activeViewKey = viewKey;
  localDemoManageView = false;
  analysisBoardActive = false;
  const toolbar = $("#view-toolbar");
  if (toolbar) toolbar.hidden = false;
  const workspace = $("#local-demo-workspace");
  if (workspace) workspace.hidden = true;
  const board = $("#analysis-board");
  if (board) board.hidden = true;
  for (const [key, view] of replayViews) {
    const active = key === viewKey;
    view.panel.hidden = !active;
    view.button.classList.toggle("active", active);
    if (active && view.button.classList) {
      view.button.classList.toggle("has-new-replay", false);
    }
    view.button.setAttribute("aria-pressed", String(active));
  }
  const isPrep = viewKey === "prep";
  const sideControls = $(".view-side-controls");
  if (sideControls) sideControls.hidden = isPrep;
  const grenadeBtn = $("#grenade-filter");
  if (grenadeBtn) grenadeBtn.hidden = isPrep;
  renderLocalDemoSummaryOnly();
  updateGlobalControlsVisibility();
  updateClockControls();
  drawAll();
}

function hasNonPrepReplayViews() {
  for (const key of replayViews.keys()) {
    if (key !== "prep") return true;
  }
  return false;
}

function ensurePrepViewTab() {
  if (!prepAvailable || replayViews.has("prep")) return;
  const switcher = $("#view-switcher");
  const toolbar = $("#view-toolbar");
  const panel = $("#prep-panel");
  if (!switcher || !panel) return;

  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "赛前情报";
  button.title = "赛前情报";
  button.dataset.viewKey = "prep";
  button.setAttribute("aria-label", "赛前情报面板");
  button.setAttribute("aria-pressed", "false");
  if (panel.id) button.setAttribute("aria-controls", panel.id);
  button.style.setProperty("--view-color", "#4ea8de");
  button.addEventListener("click", () => activateReplayView("prep"));

  if (typeof switcher.prepend === "function") switcher.prepend(button);
  else if (typeof switcher.insertBefore === "function") {
    switcher.insertBefore(button, switcher.firstChild || null);
  } else switcher.appendChild(button);

  replayViews.set("prep", { panel, player: null, button });
  switcher.hidden = false;
  if (toolbar) toolbar.hidden = false;
}

function removePrepViewTab() {
  const existing = replayViews.get("prep");
  if (!existing) return;
  if (existing.button && typeof existing.button.remove === "function") {
    existing.button.remove();
  }
  replayViews.delete("prep");
  if (activeViewKey === "prep") {
    activeViewKey = null;
    const nextKey = replayViews.keys().next().value;
    if (nextKey) activateReplayView(nextKey);
    else updateGlobalControlsVisibility();
  }
}

function syncPrepViewTab() {
  const hasReplays = hasNonPrepReplayViews();
  const panel = $("#prep-panel");
  const empty = $("#empty-state");
  if (prepAvailable && hasReplays) {
    ensurePrepViewTab();
    if (activeViewKey === null) activateReplayView("prep");
    else if (panel) panel.hidden = activeViewKey !== "prep";
    return;
  }
  if (replayViews.has("prep")) removePrepViewTab();
  if (prepAvailable) {
    if (panel) panel.hidden = false;
    if (empty) empty.hidden = true;
  } else if (!hasReplays) {
    if (panel) panel.hidden = true;
    if (empty) empty.hidden = activePlatform === "localdemos" || isAnalysisBoardVisible();
  }
  updateGlobalControlsVisibility();
}

function registerReplayView(viewKey, label, panel, player, color = "", accessibleLabel = label) {
  if (replayViews.has(viewKey)) return replayViews.get(viewKey);
  const switcher = $("#view-switcher");
  const toolbar = $("#view-toolbar");
  const empty = $("#empty-state");
  if (!switcher || !panel || !player) throw new Error("页面缺少回放视图容器");

  if (prepAvailable && !replayViews.has("prep")) {
    ensurePrepViewTab();
    if (activeViewKey === null && replayViews.has("prep")) {
      activateReplayView("prep");
    }
  }

  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.title = label;
  button.dataset.viewKey = viewKey;
  button.setAttribute("aria-label", accessibleLabel);
  button.setAttribute("aria-pressed", "false");
  if (panel.id) button.setAttribute("aria-controls", panel.id);
  if (color) button.style.setProperty("--view-color", color);
  if (activeViewKey === "prep" && button.classList) {
    button.classList.toggle("has-new-replay", true);
  }
  button.addEventListener("click", () => activateReplayView(viewKey));

  panel.hidden = true;
  switcher.appendChild(button);
  const view = { panel, player, button };
  replayViews.set(viewKey, view);
  switcher.hidden = false;
  if (toolbar) toolbar.hidden = false;
  if (empty) empty.hidden = true;
  if (activeViewKey === null) activateReplayView(viewKey);
  return view;
}

function findReplayViewKeyForPrepPlayer(player) {
  if (!player) return null;
  const steamId = String(player.steam_id || "").trim();
  const nickname = String(player.nickname || "").trim().toLowerCase();
  for (const [domain, entry] of players.entries()) {
    const data = entry && entry.data;
    if (!data) continue;
    if (steamId && String(data.steamid || "").trim() === steamId) return `buy:${domain}`;
    if (nickname && String(data.username || "").trim().toLowerCase() === nickname) {
      return `buy:${domain}`;
    }
  }
  return null;
}

function getPrepPlayerProgress(player) {
  if (!player) return null;
  const hasAny = lastKnownAnalysisRunning || latestProgressList.length > 0 ||
    latestResultsList.length > 0 || latestFailedList.length > 0 || serverFailures.length > 0;
  if (!hasAny) return null;

  const nickname = String(player.nickname || "").trim().toLowerCase();
  const steamId = String(player.steam_id || "").trim();
  const matches = (candidateName, candidateSid) => {
    if (steamId && candidateSid && String(candidateSid).trim() === steamId) return true;
    return Boolean(nickname && candidateName && String(candidateName).trim().toLowerCase() === nickname);
  };

  for (const r of latestResultsList) {
    if (r && matches(r.username, r.steamid)) {
      return { stateKind: "running", label: "加载回放" };
    }
  }
  for (const f of [...serverFailures, ...latestFailedList]) {
    if (f && matches(f.username, f.steamid)) {
      return { stateKind: "error", label: "失败" };
    }
  }
  for (const p of latestProgressList) {
    if (!p || !matches(p.id, p.steamid)) continue;
    const step = Number(p.step);
    const msg = String(p.msg || "");
    if (step === 6) return { stateKind: "error", label: "失败" };
    if (step >= 4) return { stateKind: "running", label: "解析中" };
    if (step === 3) {
      const m = msg.match(/(\d+\s*\/\s*\d+)/);
      return { stateKind: "running", label: m ? `下载 ${m[1].replace(/\s+/g, "")}` : "下载中" };
    }
    return { stateKind: "running", label: "查询中" };
  }
  return null;
}

function buildPrepRenderOptions(keepHidden) {
  return {
    keepHidden,
    mapOptions: availableMapNames,
    needsMap: Boolean(activePlatform === "5e" && fiveENeedsMap),
    teamSelectDisabled: analysisBusy,
    expandedKeys: prepExpandedKeys,
    pinnedKeys: pinnedPriorityKeys,
    canPinPriority: localAnalysisEnabled() && automaticScoutMode() && !analysisBusy,
    getReplayViewKey: findReplayViewKeyForPrepPlayer,
    getPlayerProgress: getPrepPlayerProgress,
    onSelectTeam(teamId) {
      void selectFiveETeam(teamId);
    },
    onSelectMap(mapName) {
      void applyPrepMap(mapName);
    },
    onToggleExpand(key, open) {
      if (open) prepExpandedKeys.add(key);
      else prepExpandedKeys.delete(key);
    },
    onTogglePriority(player) {
      const key = typeof prepPlayerKey === "function"
        ? prepPlayerKey(player)
        : String(player && (player.steam_id || player.nickname) || "");
      if (!key) return;
      if (pinnedPriorityKeys.has(key)) pinnedPriorityKeys.delete(key);
      else pinnedPriorityKeys.add(key);
      lastPrepRenderSignature = "";
      applyPrepPanel(lastPrepData, { force: true });
    },
    onOpenReplay(viewKey) {
      activateReplayView(viewKey);
    }
  };
}

function applyPrepPanel(data, options = {}) {
  if (typeof renderPrepPanel !== "function") return;
  const hasTeamOpts = Boolean(data && Array.isArray(data.team_options) && data.team_options.length > 0);
  const usableData = data && (data.available || hasTeamOpts) ? data : null;
  lastPrepData = usableData;
  const keepHidden = activeViewKey !== null && activeViewKey !== "prep";
  const loadedKeys = [...players.keys()].sort().join(",");
  const progressSig = latestProgressList
    .map(p => `${p && p.id}:${p && p.step}:${p && p.msg}`)
    .join(";") + "|" + latestFailedList.map(f => f && f.username).join(",");
  const signature = usableData
    ? `${JSON.stringify(usableData)}|${loadedKeys}|${keepHidden}|${fiveENeedsMap}|${analysisBusy}|${progressSig}|${[...pinnedPriorityKeys].sort().join(",")}`
    : "null";
  if (!options.force && signature === lastPrepRenderSignature && signature !== "null") {
    return;
  }
  lastPrepRenderSignature = signature;
  prepAvailable = Boolean(renderPrepPanel(usableData, buildPrepRenderOptions(keepHidden)));
  syncPrepViewTab();
}

async function applyPrepMap(map) {
  const value = String(map || "");
  if (!value) {
    setStatus("请先选择比赛地图");
    return;
  }
  const isPwaPrep = activePlatform === "perfectworld" ||
    Boolean(lastPrepData && (lastPrepData.source === "perfectworld" || lastPrepData.team_source === "ipc_pregame"));
  if (activePlatform === "5e" && !isPwaPrep) {
    await runFiveEAutomaticAnalysis(value);
    return;
  }
  const button = $("#prep-map-start");
  if (button) button.disabled = true;
  try {
    const result = await requestJSON("/api/pwa/pregame-map", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ map: value, start: true })
    });
    setStatus(`已选 ${result && result.map ? result.map : value}，开始分析…`);
  } catch (error) {
    setStatus(`选择地图失败：${error.message}`);
  } finally {
    if (button) button.disabled = false;
  }
}

async function handlePrepMapStart() {
  const select = $("#prep-map-select");
  await applyPrepMap(select ? String(select.value || "") : "");
}

function prepSupportedForActivePlatform() {
  return localAnalysisEnabled() &&
    (activePlatform === "perfectworld" || activePlatform === "5e");
}

async function refreshPrepPanel(epoch = pollEpoch) {
  if (!prepSupportedForActivePlatform() || !automaticScoutMode()) {
    applyPrepPanel(null);
    return;
  }
  const url = activePlatform === "5e"
    ? "/api/prep/current?platform=5e"
    : "/api/prep/current";
  try {
    const data = await requestJSON(url);
    if (epoch !== pollEpoch) return;
    applyPrepPanel(data);
  } catch (_error) {
    if (epoch !== pollEpoch) return;
    applyPrepPanel(null);
  }
}

function resetResults() {
  for (const controller of playerFetchControllers) controller.abort();
  if (!prepSupportedForActivePlatform()) applyPrepPanel(null);
  for (const player of allPlayers) {
    if (typeof player.destroy === "function") player.destroy();
  }
  players = new Map();
  loadingDomains = new Set();
  playerLoadAttempts = new Map();
  playerFetchControllers = new Set();
  allPlayers = [];
  sideTargets = [];
  replayViews = new Map();
  activeViewKey = null;
  pistolRounds = [];
  pistolPlayer = null;
  buyAllRounds = [];
  buyAllPlayer = null;
  nextColor = 0;
  serverFailures = [];
  uiFailures = new Map();
  latestProgressList = [];
  latestResultsList = [];
  latestFailedList = [];
  latestTotalPlayers = 0;
  analysisBoardActive = false;
  pendingBoardPlayers = [];
  pendingBoardMap = "";
  progressAutoExpandedForRun = false;

  const cards = $("#cards");
  const switcher = $("#view-switcher");
  const toolbar = $("#view-toolbar");
  const pistolLegend = $("#pistol-legend");
  const pistol = $("#pistol");
  const buyAllLegend = $("#buy-all-legend");
  const buyAll = $("#buy-all");
  const verifyPanel = $("#pwa-verify-panel");
  const empty = $("#empty-state");
  const board = $("#analysis-board");

  if (cards) cards.replaceChildren();
  if (verifyPanel) {
    verifyPanel.replaceChildren();
    verifyPanel.hidden = true;
  }
  if (switcher) {
    switcher.replaceChildren();
    switcher.hidden = true;
  }
  if (toolbar) toolbar.hidden = true;
  if (pistolLegend) pistolLegend.replaceChildren();
  if (pistol) pistol.hidden = true;
  if (buyAllLegend) buyAllLegend.replaceChildren();
  if (buyAll) buyAll.hidden = true;
  if (board) board.hidden = true;

  const keepPrep = prepSupportedForActivePlatform() && prepAvailable;
  const prepPanel = $("#prep-panel");
  if (prepPanel) prepPanel.hidden = !keepPrep;
  if (empty) empty.hidden = keepPrep || activePlatform === "localdemos";
  const sideControls = $(".view-side-controls");
  if (sideControls) sideControls.hidden = false;
  const grenadeBtn = $("#grenade-filter");
  if (grenadeBtn) grenadeBtn.hidden = false;
  clock.elapsed = 0;
  clock.last = null;
  activeWindowStart = WINDOW_DEFAULT_START_S;
  activeWindowEnd = windowSeconds();
  setSide("CT");
  updateClockControls();
  updateGlobalControlsVisibility();
  renderFailures();
  renderProgressPlayers();
  renderLocalDemoSummaryOnly();
  updateFiveEClientBar();
}

async function cancelAnalysis() {
  if (!analysisCancellable || analysisCancelling) return;
  const key = $("#key");
  if (!localAnalysisEnabled()) {
    accessKey = key && typeof key.value === "string" ? key.value.trim() : "";
  }
  setAnalysisBusy(true, { cancelling: true });
  setStatus("正在取消分析…");
  try {
    const options = {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({})
    };
    if (localAnalysisEnabled()) await requestJSON("/api/cancel", options);
    else await requestProtectedJSON("/api/cancel", options);
  } catch (error) {
    setStatus(`取消失败：${error.message}`);
  } finally {
    await poll(pollEpoch);
  }
}

async function runAnalysis() {
  if (analysisCancelling) return;
  if (analysisCancellable) {
    await cancelAnalysis();
    return;
  }
  if (analysisBusy) return;
  if (activePlatform === "localdemos") {
    await runLocalDemoAnalysis();
    return;
  }
  if (activePlatform === "perfectworld" && automaticScoutMode()) {
    await runPerfectWorldAnalysis();
    return;
  }
  if (activePlatform === "5e" && automaticScoutMode()) {
    await runFiveEAutomaticAnalysis();
    return;
  }
  const win = readConfiguredWindow();
  if (!win.ok) {
    setWindowError(win.error);
    setStatus(win.error);
    return;
  }
  setWindowError("");
  const mapSelect = $("#map");
  const depth = $("#depth");
  const key = $("#key");
  setAnalysisBusy(true);
  const names = enteredNames();
  const selectedMap = mapSelect ? mapSelect.value : "";
  const effectiveMode = localAnalysisEnabled() ? "fast" : analysisMode;
  try {
    accessKey = key && typeof key.value === "string" ? key.value.trim() : "";
    const maxDemos = depth ? Number(depth.value) : 6;
    lastRunContext = {
      platform: activePlatform,
      map: selectedMap,
      mode: effectiveMode,
      max_demos: maxDemos
    };
    const body = {
      usernames: names,
      map: selectedMap,
      max_demos: maxDemos,
      mode: effectiveMode,
      window_start_s: win.start,
      window_end_s: win.end
    };
    const options = {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    };
    if (activePlatform === "perfectworld") {
      await requestJSON("/api/pwa/manual/analyze", options);
    } else if (localAnalysisEnabled()) await requestJSON("/api/analyze", options);
    else await requestProtectedJSON("/api/analyze", options);
    lastKnownAnalysisRunning = true;
    incrementalRetryActive = false;
    pollEpoch += 1;
    clearPollTimer();
    resetResults();
    activateAnalysisBoard(names, selectedMap);
    setStatus(`${effectiveMode === "fast" ? "快速" : "普通"}分析已启动…`);
    await poll(pollEpoch);
  } catch (error) {
    if (error.status === 409) {
      lastKnownAnalysisRunning = true;
      incrementalRetryActive = false;
      pollEpoch += 1;
      clearPollTimer();
      resetResults();
      activateAnalysisBoard(names, selectedMap);
      setStatus("已有分析正在运行，正在恢复进度…");
      await poll(pollEpoch);
      return;
    }
    lastKnownAnalysisRunning = false;
    setStatus(`错误：${error.message}`);
    setAnalysisBusy(false);
  }
}

function ensureBuyAllPlayer(data) {
  if (buyAllPlayer) return;
  const canvas = $("#buy-all-canvas");
  const buyAll = $("#buy-all");
  if (!canvas || !buyAll) return;
  const player = new ReplayPlayer(canvas, {
    radar: data.radar,
    transform: data.transform,
    rounds: buyAllRounds,
    side: currentSide,
    rtype: "Buy",
    onReady: () => drawAll()
  });
  player.setGrenadeFilter(grenadeFilterMode);
  try {
    registerReplayView("buy-all", "常规局（全员）", buyAll, player, "#5d86ff");
  } catch (error) {
    player.destroy();
    throw error;
  }
  buyAllPlayer = player;
  allPlayers.push(buyAllPlayer);
  sideTargets.push({ player: buyAllPlayer, rtype: "Buy" });
}

function ensurePistolPlayer(data) {
  if (pistolPlayer) return;
  const canvas = $("#pistol-canvas");
  const pistol = $("#pistol");
  if (!canvas) throw new Error("页面缺少合并手枪局画布");
  if (!pistol) throw new Error("页面缺少合并手枪局面板");
  const player = new ReplayPlayer(canvas, {
    radar: data.radar,
    transform: data.transform,
    rounds: pistolRounds,
    side: currentSide,
    rtype: "Pistol",
    onReady: () => drawAll()
  });
  if (typeof player.setGrenadeFilter === "function") {
    player.setGrenadeFilter(grenadeFilterMode);
  }
  try {
    registerReplayView("pistol", "手枪局（全员）", pistol, player, "#5d86ff");
  } catch (error) {
    player.destroy();
    throw error;
  }
  pistolPlayer = player;
  allPlayers.push(pistolPlayer);
  sideTargets.push({ player: pistolPlayer, rtype: "Pistol" });
}

function syncLegendStates(legendSelector, replayPlayer) {
  const legend = $(legendSelector);
  if (!legend || !replayPlayer || !legend.children) return;
  for (const item of legend.children) {
    const key = item.dataset && item.dataset.playerKey;
    if (!key) continue;
    const visible = !replayPlayer.hiddenPlayers || !replayPlayer.hiddenPlayers.has(key);
    item.setAttribute("aria-pressed", String(visible));
  }
}

function toggleLegendPlayer(replayPlayer, legendSelector, domain) {
  if (!replayPlayer || typeof replayPlayer.setPlayerVisible !== "function") return;
  const currentlyHidden = Boolean(
    replayPlayer.hiddenPlayers && replayPlayer.hiddenPlayers.has(domain)
  );
  replayPlayer.setPlayerVisible(domain, currentlyHidden);
  syncLegendStates(legendSelector, replayPlayer);
  drawAll();
}

function soloLegendPlayer(replayPlayer, legendSelector, domain) {
  if (!replayPlayer || typeof replayPlayer.setSoloPlayer !== "function") return;
  replayPlayer.setSoloPlayer(domain);
  syncLegendStates(legendSelector, replayPlayer);
  drawAll();
}

function addLegendItem(username, color, domain = "") {
  const targets = [
    ["#pistol-legend", () => pistolPlayer],
    ["#buy-all-legend", () => buyAllPlayer]
  ];
  for (const [selector, getPlayer] of targets) {
    const legend = $(selector);
    if (!legend) continue;
    const item = document.createElement("button");
    item.type = "button";
    item.className = "legend-item";
    item.title = "点击隐藏/显示，双击或 Shift+点击单独显示";
    item.setAttribute("aria-pressed", "true");
    if (domain) item.dataset.playerKey = domain;
    const swatch = document.createElement("i");
    swatch.className = "legend-swatch";
    swatch.style.backgroundColor = color;
    const label = document.createElement("span");
    label.textContent = username;
    item.append(swatch, label);
    if (domain) {
      item.addEventListener("click", event => {
        const targetPlayer = getPlayer();
        if (event && event.shiftKey) soloLegendPlayer(targetPlayer, selector, domain);
        else toggleLegendPlayer(targetPlayer, selector, domain);
      });
      item.addEventListener("dblclick", () => {
        soloLegendPlayer(getPlayer(), selector, domain);
      });
    }
    legend.appendChild(item);
  }
}

function stat(label, value, suffix = "") {
  const item = document.createElement("span");
  item.className = "stat";
  item.append(`${label} `);
  const strong = document.createElement("strong");
  strong.textContent = value === null || value === undefined ? "-" : `${value}${suffix}`;
  item.appendChild(strong);
  return item;
}

function buildPlayerCard(data, username, color) {
  const card = document.createElement("article");
  card.className = "card player-card";
  card.style.borderLeftColor = color;
  card.style.borderLeftWidth = "3px";

  const heading = document.createElement("div");
  heading.className = "card-heading";
  const title = document.createElement("h2");
  title.textContent = username;
  title.style.color = color;
  const stats = document.createElement("div");
  stats.className = "stats";
  const combat = data.combat_stats || {};
  const roundCount = data.round_count ?? (Array.isArray(data.rounds) ? data.rounds.length : 0);
  stats.append(
    stat("K/D", combat.kd),
    stat("起狙率", combat.awp_rate, "%"),
    stat("常规局", roundCount, " 局")
  );
  heading.append(title, stats);

  const canvas = document.createElement("canvas");
  canvas.className = "replay-canvas";
  canvas.dataset.rtype = "Buy";
  canvas.setAttribute("aria-label", `${username} 常规局回放`);
  card.append(heading, canvas);
  return { card, canvas };
}

async function addPlayer(result, epoch = pollEpoch) {
  if (epoch !== pollEpoch) return;
  const domain = String(result && result.domain || "");
  if (!domain || players.has(domain) || loadingDomains.has(domain)) return;
  const runLoadingDomains = loadingDomains;
  const runFetchControllers = playerFetchControllers;
  const fetchController = new AbortController();
  runLoadingDomains.add(domain);
  runFetchControllers.add(fetchController);
  try {
    const data = activePlatform === "perfectworld"
      ? await requestJSON(`/api/pwa/player/${encodeURIComponent(domain)}`, {
        signal: fetchController.signal
      })
      : await requestJSON(`/api/player/${encodeURIComponent(domain)}`, {
        signal: fetchController.signal
      });
    if (epoch !== pollEpoch || runLoadingDomains !== loadingDomains) return;
    if (players.has(domain)) return;
    if (!data || !Array.isArray(data.rounds) || !data.transform || !data.radar) {
      throw new Error("玩家回放数据不完整");
    }
    const hasWinStart = typeof data.window_start_s === "number" && Number.isFinite(data.window_start_s);
    const hasWinEnd = typeof data.window_end_s === "number" && Number.isFinite(data.window_end_s);
    if (hasWinStart || hasWinEnd) {
      const start = hasWinStart ? data.window_start_s : WINDOW_DEFAULT_START_S;
      const end = hasWinEnd
        ? data.window_end_s
        : (typeof data.window_s === "number" && Number.isFinite(data.window_s)
          ? start + data.window_s
          : windowSeconds());
      if (end > start) {
        setActivePlaybackWindow(start, end);
      }
    }
    const username = String(data.username || result.username || domain);
    const color = PLAYER_COLORS[nextColor % PLAYER_COLORS.length];
    nextColor += 1;

    const { card, canvas } = buildPlayerCard(data, username, color);
    card.id = `buy-${domain}`;
    const buyPlayer = new ReplayPlayer(canvas, {
      radar: data.radar,
      transform: data.transform,
      rounds: data.rounds,
      side: currentSide,
      rtype: "Buy",
      onReady: () => drawAll()
    });
    if (typeof buyPlayer.setGrenadeFilter === "function") {
      buyPlayer.setGrenadeFilter(grenadeFilterMode);
    }
    try {
      ensureBuyAllPlayer(data);
      ensurePistolPlayer(data);
      const cards = $("#cards");
      if (!cards) throw new Error("页面缺少玩家卡片容器");
      cards.appendChild(card);
      allPlayers.push(buyPlayer);
      sideTargets.push({ player: buyPlayer, rtype: "Buy" });
      registerReplayView(`buy:${domain}`, username, card, buyPlayer, color, `${username} 常规局`);
      players.set(domain, { data, buyPlayer, color });
      analysisBoardActive = false;
      localDemoManageView = false;
      renderAnalysisBoard();
      renderLocalDemoSummaryOnly();

      for (const round of data.rounds) {
        if (!round) continue;
        if (round.rtype === "Pistol") pistolRounds.push({ ...round, color, playerKey: domain });
        else if (round.rtype === "Buy") buyAllRounds.push({ ...round, color, playerKey: domain });
      }
      addLegendItem(username, color, domain);
      uiFailures.delete(username);
      if (prepAvailable && lastPrepData) {
        applyPrepPanel(lastPrepData, { force: true });
      }
      drawAll();
    } catch (error) {
      buyPlayer.destroy();
      card.remove();
      throw error;
    }
  } finally {
    runLoadingDomains.delete(domain);
    runFetchControllers.delete(fetchController);
  }
}

async function poll(epoch = pollEpoch) {
  const configVersionAtStart = fiveEConfigVersion;
  const windowVersionAtStart = windowConfigVersion;
  try {
    const perfectWorld = activePlatform === "perfectworld";
    const localDemos = activePlatform === "localdemos";
    if (perfectWorld) void refreshPrepPanel(epoch);
    const localFiveE = activePlatform === "5e" && localAnalysisEnabled();
    const automaticMode = automaticScoutMode();
    const status = perfectWorld
      ? await requestJSON("/api/pwa/status")
      : (localFiveE
        ? await requestJSON("/api/5e/status")
        : await requestJSON("/api/status"));
    if (epoch !== pollEpoch) return;
    const localDemoOwnsStatus = !localDemos || status.platform === "localdemos";
    const analysisStatus = (perfectWorld || localFiveE) && status.analysis &&
      typeof status.analysis === "object" ? status.analysis : null;
    const resultStatus = localDemos
      ? (localDemoOwnsStatus
        ? status
        : {
            status: ["running", "cancelling"].includes(status.status) ? status.status : "idle",
            message: "",
            results: [],
            failed: [],
            progress: [],
            total_players: 0
          })
      : (analysisStatus || status);
    const concisePlatformStatus = automaticMode &&
      (perfectWorld || localFiveE) && !analysisStatus
      ? shortPlatformStatus(status)
      : "";
    const localDemoIdleStatus = localDemos && !localDemoOwnsStatus
      ? (["running", "cancelling"].includes(status.status) || Boolean(status.analysis_busy)
        ? "其他平台正在分析中，请稍候…"
        : (localDemoSessionId ? "已加载本地 Demo，勾选玩家后点击开始分析" : "拖入或选择本地 .dem 文件"))
      : "";
    const manualIdleStatus = !localDemos && localAnalysisEnabled() &&
      !automaticMode && !analysisStatus
      ? "请输入用户名" : "";
    setStatus(localDemoIdleStatus || manualIdleStatus || concisePlatformStatus ||
      resultStatus.message || status.message || resultStatus.status || "");

    const cancelling = status.phase === "cancelling" ||
      resultStatus.status === "cancelling";
    const activeAnalysis = perfectWorld
      ? (automaticMode && ["queued", "analyzing"].includes(status.phase)) ||
        Boolean(analysisStatus && analysisStatus.status === "running")
      : (localFiveE
        ? (automaticMode && ["queued", "analyzing"].includes(status.phase)) ||
          Boolean(analysisStatus && analysisStatus.status === "running")
        : status.status === "running");
    const platformRunning = perfectWorld
      ? (automaticMode && ["detected", "queued", "analyzing", "cancelling"].includes(status.phase)) ||
        Boolean(analysisStatus && ["running", "cancelling"].includes(
          analysisStatus.status
        ))
      : (localFiveE
        ? (automaticMode && ["queued", "analyzing", "cancelling"].includes(status.phase)) ||
          Boolean(analysisStatus && ["running", "cancelling"].includes(
            analysisStatus.status
          ))
        : ["running", "cancelling"].includes(status.status));
    const running = platformRunning || Boolean(status.analysis_busy);

    if (status.map && !localDemos) fiveEMapFromServer = String(status.map);
    if (resultStatus.map && localDemoOwnsStatus) {
      lastRunContext.map = String(resultStatus.map);
    }

    if (automaticMode && (perfectWorld || localFiveE) && status.map) {
      const mapSelect = $("#map");
      if (mapSelect && availableMapNames.includes(String(status.map))) {
        mapSelect.value = String(status.map);
      }
    }
    if (perfectWorld) {
      const signer = status.signer && typeof status.signer === "object"
        ? status.signer : {};
      pwaSignerReady = Boolean(signer.ready);
      pwaSignerMessage = String(signer.message || "正在检测完美平台…");
      if (typeof status.auto_analyze === "boolean") {
        pwaAutoAnalyze = status.auto_analyze;
        pwaAutoAnalyzeSynced = true;
      }
      if (typeof status.verify_only === "boolean") {
        pwaVerifyOnly = status.verify_only;
        pwaVerifyOnlySynced = true;
      }
      if (status.auth && typeof status.auth === "object") {
        pwaAuthState = status.auth;
      }
      syncWindowFromServerStatus(status, windowVersionAtStart);
      if (!prepAvailable && status.prep && typeof status.prep === "object" && status.prep.available) {
        applyPrepPanel({ ...status.prep, fresh: status.prep.fresh ?? true });
      }
      pwaCanAnalyze = automaticMode && pwaSignerReady &&
        status.phase === "awaiting_confirmation";
      if (automaticMode) showAutomaticTargets(status.targets);
      updatePlatformControls();
      const emptyTitle = $("#empty-title");
      if (automaticMode && emptyTitle && status.phase === "awaiting_confirmation") {
        emptyTitle.textContent = "已识别对手，点击开始分析";
      } else if (emptyTitle) {
        emptyTitle.textContent = "等待对局";
      }
    } else if (localFiveE) {
      fiveEPhase = String(status.phase || "standby");
      fiveECdpListening = Boolean(status.cdp_listening);
      fiveEClientRunning = Boolean(status.client_running);
      fiveEManualFallback = automaticMode && Boolean(status.manual_fallback);
      fiveENeedsExecutable = automaticMode && Boolean(status.needs_executable);
      fiveEExecutableMessage = String(status.message || "未找到 5E 客户端");
      fiveEConnectionCode = String(status.connection_code || "");
      fiveENeedsMap = automaticMode && Boolean(status.needs_map);
      if (typeof status.auto_analyze === "boolean") {
        fiveEAutoAnalyze = status.auto_analyze;
        fiveEAutoAnalyzeSynced = true;
      }
      syncWindowFromServerStatus(status, windowVersionAtStart);
      fiveECanAnalyze = automaticMode &&
        status.phase === "awaiting_confirmation";
      const activeTeamOpts = automaticMode && Array.isArray(status.team_options)
        ? status.team_options : [];
      renderFiveETeamOptions(activeTeamOpts);
      if (automaticMode && status.prep && typeof status.prep === "object" &&
          (status.prep.available || activeTeamOpts.length > 0)) {
        applyPrepPanel({
          ...status.prep,
          available: Boolean(status.prep.available || activeTeamOpts.length > 0),
          team_options: activeTeamOpts,
          needs_map: fiveENeedsMap
        });
      } else if (automaticMode && activeTeamOpts.length > 0) {
        applyPrepPanel({
          available: true,
          source: "fivee",
          map: status.map || "",
          needs_map: fiveENeedsMap,
          team_options: activeTeamOpts,
          teams: []
        });
      } else if (Object.prototype.hasOwnProperty.call(status, "prep") || !automaticMode) {
        applyPrepPanel(null);
      }
      if (automaticMode && !fiveEManualFallback) showAutomaticTargets(status.targets);
      updatePlatformControls();
      const emptyTitle = $("#empty-title");
      if (automaticMode && emptyTitle) {
        emptyTitle.textContent = getFiveEConnectionViewState().emptyTitle;
      } else if (emptyTitle) {
        emptyTitle.textContent = "复盘分析";
      }
      const reportedMode = analysisStatus ? analysisStatus.mode : status.mode;
      if (!localAnalysisEnabled() && !fiveEModeSyncPending &&
          configVersionAtStart === fiveEConfigVersion &&
          (reportedMode === "normal" || reportedMode === "fast")) {
        setAnalysisMode(reportedMode);
      }
    }

    if (running && !lastKnownAnalysisRunning && players.size > 0 && !incrementalRetryActive) {
      resetResults();
    }
    const wasRunning = lastKnownAnalysisRunning;
    lastKnownAnalysisRunning = running;

    if (!perfectWorld && !localFiveE && !localDemos && !localAnalysisEnabled() && running &&
        (resultStatus.mode === "normal" || resultStatus.mode === "fast")) {
      setAnalysisMode(resultStatus.mode);
    }
    setAnalysisBusy(running, {
      cancellable: activeAnalysis && !cancelling,
      cancelling
    });

    serverFailures = Array.isArray(resultStatus.failed) ? resultStatus.failed : [];
    const results = Array.isArray(resultStatus.results) ? resultStatus.results : [];
    renderAnalysisProgress(resultStatus, running);

    const hasVerifyOnlyResults =
      results.some(item => item && item.verify_only) ||
      Boolean(resultStatus && resultStatus.verify_only_result);

    if (running && !prepAvailable && players.size === 0 &&
        !incrementalRetryActive && !hasVerifyOnlyResults) {
      analysisBoardActive = true;
    }
    renderAnalysisBoard(resultStatus, running);
    renderLocalDemoSummaryOnly();
    updateFiveEClientBar();

    if (wasRunning && !running) {
      incrementalRetryActive = false;
      if (results.length > 0 && (resultStatus.status === "done" || status.phase === "ready")) {
        playCompletionChime();
      }
    }

    let retryNeeded = false;
    if (hasVerifyOnlyResults) {
      renderPwaVerifyResults(results, resultStatus);
    } else {
      renderPwaVerifyResults([], resultStatus);
      for (const result of results) {
        if (epoch !== pollEpoch) return;
        const domain = String(result && result.domain || "");
        if (!domain || players.has(domain)) continue;
        try {
          await addPlayer(result, epoch);
          if (epoch !== pollEpoch) return;
          playerLoadAttempts.delete(domain);
        } catch (error) {
          if (epoch !== pollEpoch) return;
          const attempts = (playerLoadAttempts.get(domain) || 0) + 1;
          playerLoadAttempts.set(domain, attempts);
          uiFailures.set(String(result.username || domain), `回放加载失败：${error.message}`);
          retryNeeded = retryNeeded || attempts < 3;
        }
      }
    }
    if (prepAvailable && lastPrepData && (running || wasRunning)) {
      applyPrepPanel(lastPrepData);
    }
    renderFailures();

    if (running) schedulePoll(epoch, perfectWorld ? 1000 : 2000);
    else if (retryNeeded) schedulePoll(epoch, 2500);
    else if (perfectWorld) schedulePoll(epoch, status.phase === "error" ? 3000 : 1500);
    else if (localFiveE && publicMonitoringEnabled) schedulePoll(epoch, 1500);
    else if (publicMonitoringEnabled) schedulePoll(epoch, 5000);
  } catch (error) {
    if (epoch !== pollEpoch) return;
    setStatus(`状态读取失败：${error.message}`);
    setAnalysisBusy(lastKnownAnalysisRunning);
    schedulePoll(epoch, 3000);
  }
}

function applySavedPrefsOnBoot() {
  const prefs = loadPrefs();
  if (localAnalysisEnabled()) {
    if (prefs.platform === "5e" || prefs.platform === "perfectworld" || prefs.platform === "localdemos") {
      activePlatform = prefs.platform;
    }
    if (prefs.scoutModeByPlatform && typeof prefs.scoutModeByPlatform === "object") {
      for (const p of ["5e", "perfectworld"]) {
        if (prefs.scoutModeByPlatform[p] === "auto" || prefs.scoutModeByPlatform[p] === "manual") {
          scoutModeByPlatform[p] = prefs.scoutModeByPlatform[p];
        }
      }
    }
    if (prefs.appMode === "match" || prefs.appMode === "review") {
      appMode = prefs.appMode;
    } else if (activePlatform === "localdemos") {
      appMode = "review";
    } else {
      const legacy = prefs.scoutModeByPlatform && prefs.scoutModeByPlatform[activePlatform];
      appMode = legacy === "manual" ? "review" : "match";
    }
    if (appMode === "match" && activePlatform === "localdemos") {
      activePlatform = "5e";
    }
    const mappedScout = appMode === "review" ? "manual" : "auto";
    scoutModeByPlatform["5e"] = mappedScout;
    scoutModeByPlatform.perfectworld = mappedScout;
    analysisMode = "fast";
  } else if (prefs.analysisMode === "normal" || prefs.analysisMode === "fast") {
    analysisMode = prefs.analysisMode;
  }
  if (PLAYBACK_SPEEDS.includes(Number(prefs.playbackSpeed))) {
    clock.speed = Number(prefs.playbackSpeed);
  }
  if (typeof prefs.soundAlert === "boolean") {
    soundAlertEnabled = prefs.soundAlert;
  }
  const depthInput = $("#depth");
  if (depthInput && Number.isFinite(Number(prefs.maxDemos))) {
    const clamped = Math.max(1, Math.min(10, Math.round(Number(prefs.maxDemos))));
    depthInput.value = String(clamped);
  }
  const savedWindow = normalizeWindow(prefs.windowStartS, prefs.windowEndS);
  if (savedWindow.ok) {
    windowStartS = savedWindow.start;
    windowEndS = savedWindow.end;
  } else {
    windowStartS = WINDOW_DEFAULT_START_S;
    windowEndS = windowSeconds();
  }
}

function boot() {
  applySavedPrefsOnBoot();
  try { wireControls(); } catch (error) { console.error("Control setup failed", error); }
  const runButton = $("#run");
  const keyInput = $("#key");
  const depthInput = $("#depth");
  if (runButton) runButton.addEventListener("click", runAnalysis);
  if (keyInput) {
    keyInput.addEventListener("change", connectWithEnteredKey);
    keyInput.addEventListener("keydown", event => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      connectWithEnteredKey();
    });
  }
  if (depthInput) {
    depthInput.addEventListener("change", () => {
      savePrefs();
      updateSettingsSummary();
      if (!automaticScoutMode()) return;
      if (activePlatform === "perfectworld") void configurePerfectWorld();
      else if (activePlatform === "5e") void configureFiveE();
    });
  }
  publicMonitoringEnabled = true;
  void (async () => {
    await loadMaps();
    if (localAnalysisEnabled() && automaticScoutMode()) {
      updatePlatformControls();
      setStatus("正在连接客户端…");
      try {
        if (activePlatform === "perfectworld") await configurePerfectWorld();
        else await configureFiveE();
      } catch (_error) {
        updatePlatformControls();
        setStatus("自动连接失败，可切换复盘模式");
      }
    }
    void poll(pollEpoch);
  })();
  updateClockControls();
  if (typeof requestAnimationFrame === "function") clock.raf = requestAnimationFrame(tick);
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot, { once: true });
  else boot();
}

if (typeof module !== "undefined") {
  module.exports = {
    PLAYER_COLORS,
    activateReplayView, registerReplayView, drawAll, playbackElapsedDelta,
    currentGameTime, normalizeWindow, formatWindowRange, formatTimeLabel,
    setActivePlaybackWindow, setConfiguredWindow, updateSettingsSummary,
    wireControls, setAnalysisMode, chooseAnalysisMode, setAnalysisBusy,
    runAnalysis, cancelAnalysis,
    connectWithEnteredKey, setPlatform, setAppMode, setScoutMode, updatePlatformControls,
    updateFiveEClientBar, launchFiveEClient, syncManualInputRows,
    prepSupportedForActivePlatform, applySavedPrefsOnBoot,
    showPerfectWorldTargets, showAutomaticTargets, runPerfectWorldAnalysis,
    handlePrepMapStart, applyPrepMap,
    selectPerfectWorldDirectory, selectFiveEExecutable,
    runFiveEAutomaticAnalysis, renderFiveETeamOptions,
    applyLocalDemoInspectResponse, selectLocalDemoMap, selectLocalDemoPlayers,
    toggleLocalDemoPlayer, sortLocalDemoPlayers, formatLocalDemoPlayerCount,
    clearLocalDemoSession, pickLocalDemoFiles, handleLocalDemoFiles, runLocalDemoAnalysis,
    getLocalDemoState, defaultLocalDemoSelection,
    addPlayer, resetResults, poll,
    progressForStep, progressFromMessage, renderAnalysisProgress,
    renderAnalysisBoard, activateAnalysisBoard, isAnalysisBoardVisible,
    applyPrepPanel, refreshPrepPanel, getPrepPlayerProgress,
    setGrenadeFilter, toggleLegendPlayer, soloLegendPlayer,
    handleManualPaste, handleGlobalKeydown, friendlyStatusMessage,
    buildRetryFailedPayload, retryFailedPlayers, loadPrefs, savePrefs,
    clearDemoCache, checkAppUpdate, requestServerShutdown
  };
}
