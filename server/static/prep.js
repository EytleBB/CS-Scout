/**
 * Pre-match panel rendering.
 *
 * Kept in its own file so the same renderer drives the live page and the
 * offline preview (prep_test.html). Browser: exposes globals; Node: module.
 */

const PREP_RADAR_ORDER = [
  ["fire_power", "火力"],
  ["marksmanship", "枪法"],
  ["follow_up_shot", "补枪"],
  ["first", "开路"],
  ["item", "道具"],
  ["1vn", "残局"],
  ["sniper", "狙击"]
];

const PREP_COMPARE_METRICS = [
  ["avg_score", "均分", 0, false],
  ["avg_adpr", "ADR", 0, false],
  ["map_win_rate", "本图胜率", 0, true],
  ["avg_recent_rating", "近期 Rating", 2, false],
  ["avg_season_rating", "赛季 Rating", 2, false],
  ["avg_kd", "K/D", 2, false],
  ["avg_rws", "RWS", 2, false],
  ["avg_perfect_power", "完美战力", 0, false],
  ["avg_recent_win_rate", "近期胜率", 0, true]
];

const PREP_MAP_LABELS = {
  de_ancient: "Ancient · 远古遗迹",
  de_anubis: "Anubis · 阿努比斯",
  de_dust2: "Dust2 · 炙热沙城 II",
  de_inferno: "Inferno · 炼狱小镇",
  de_mirage: "Mirage · 荒漠迷城",
  de_nuke: "Nuke · 核子危机",
  de_overpass: "Overpass · 死亡游乐园",
  de_train: "Train · 列车停放站",
  de_vertigo: "Vertigo · 陨落大厦"
};

const PREP_PARTY_STYLES = 5;
const PREP_MAX_COMPARE_BARS = 3;
const PREP_SNIPER_BADGE_SCORE = 75;

function formatPrepMapName(mapKey) {
  const raw = String(mapKey || "").trim();
  if (!raw) return "";
  return PREP_MAP_LABELS[raw.toLowerCase()] || raw;
}

function prepRate(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return `${Math.round(Number(value) * 100)}%`;
}

function prepNumber(value, digits = 0) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return Number(value).toFixed(digits);
}

function prepMetric(value, digits, percent) {
  return percent ? prepRate(value) : prepNumber(value, digits);
}

function prepNumberOrNull(value) {
  if (value === null || value === undefined) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function prepPlayerKey(player) {
  if (!player || typeof player !== "object") return "";
  const id = player.steam_id || player.player_id || player.nickname || "";
  return String(id).trim();
}

function prepMapOptions(options) {
  const supplied = options && Array.isArray(options.mapOptions)
    ? options.mapOptions
    : [];
  if (supplied.length) return supplied.map(String);
  if (typeof availableMapNames !== "undefined" && Array.isArray(availableMapNames)) {
    return availableMapNames.map(String);
  }
  return [];
}

function drawPrepRadar(canvas, radar, options = {}) {
  const ctx = canvas && canvas.getContext && canvas.getContext("2d");
  if (!ctx) return false;
  const labeled = Boolean(options && options.labeled);
  const size = canvas.width;
  const center = size / 2;
  const radius = labeled ? Math.max(24, size / 2 - 36) : Math.max(12, size / 2 - 5);
  ctx.clearRect(0, 0, size, size);

  const entries = PREP_RADAR_ORDER
    .map(([key, label]) => {
      const score = radar && radar[key] ? prepNumberOrNull(radar[key].score) : null;
      return score !== null ? { key, label, score } : null;
    })
    .filter(Boolean);
  if (entries.length < 3) return false;

  ctx.strokeStyle = "rgba(255,255,255,.15)";
  ctx.lineWidth = 1;
  for (const ratio of (labeled ? [0.5, 1] : [0.5, 1])) {
    ctx.beginPath();
    entries.forEach((_entry, index) => {
      const angle = (Math.PI * 2 * index) / entries.length - Math.PI / 2;
      const x = center + Math.cos(angle) * radius * ratio;
      const y = center + Math.sin(angle) * radius * ratio;
      if (index === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.closePath();
    ctx.stroke();
  }

  if (labeled) {
    entries.forEach((_entry, index) => {
      const angle = (Math.PI * 2 * index) / entries.length - Math.PI / 2;
      ctx.beginPath();
      ctx.moveTo(center, center);
      ctx.lineTo(center + Math.cos(angle) * radius, center + Math.sin(angle) * radius);
      ctx.stroke();
    });
  }

  const points = entries.map((entry, index) => {
    const angle = (Math.PI * 2 * index) / entries.length - Math.PI / 2;
    const scaled = radius * Math.max(0, Math.min(100, entry.score)) / 100;
    return [center + Math.cos(angle) * scaled, center + Math.sin(angle) * scaled];
  });
  ctx.beginPath();
  points.forEach(([x, y], index) => (index ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
  ctx.closePath();
  ctx.fillStyle = "rgba(78,168,222,.28)";
  ctx.strokeStyle = "rgba(120,200,240,.92)";
  ctx.lineWidth = labeled ? 1.5 : 1;
  ctx.fill();
  ctx.stroke();

  if (labeled && typeof ctx.fillText === "function") {
    ctx.save();
    ctx.fillStyle = "#d8d8d8";
    ctx.font = "600 11px 'Microsoft YaHei', system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    entries.forEach((entry, index) => {
      const angle = (Math.PI * 2 * index) / entries.length - Math.PI / 2;
      const labelRadius = radius + 19;
      const x = center + Math.cos(angle) * labelRadius;
      const y = center + Math.sin(angle) * labelRadius;
      ctx.fillText(`${entry.label} ${Math.round(entry.score)}`, x, y);
    });
    ctx.restore();
  }
  return true;
}

function buildPrepPartyBadge(player) {
  const badge = document.createElement("span");
  badge.className = "prep-party";
  badge.hidden = true;
  const party = prepNumberOrNull(player.party);
  const size = prepNumberOrNull(player.party_size);
  if (party === null || party < 1 || size === null || size < 2) return badge;
  badge.textContent = `${size}人开黑`;
  badge.className = [
    "prep-party",
    `prep-party-${((Math.floor(party) - 1) % PREP_PARTY_STYLES) + 1}`
  ].join(" ");
  badge.hidden = false;
  return badge;
}

function buildPrepAvatar(player, nickname) {
  const url = typeof player.avatar === "string" ? player.avatar.trim() : "";
  const initial = (nickname || "?").trim().slice(0, 1).toUpperCase() || "?";
  const makeFallback = () => {
    const fallback = document.createElement("div");
    fallback.className = "prep-avatar-fallback";
    fallback.textContent = initial;
    fallback.setAttribute("aria-hidden", "true");
    return fallback;
  };
  if (!url || !/^https?:\/\//i.test(url)) return makeFallback();
  const img = document.createElement("img");
  img.className = "prep-avatar";
  img.src = url;
  img.alt = "";
  img.loading = "lazy";
  if (typeof img.addEventListener === "function") {
    img.addEventListener("error", () => {
      if (typeof img.replaceWith === "function") img.replaceWith(makeFallback());
    });
  }
  return img;
}

function buildPrepBadge(text, extraClass) {
  const badge = document.createElement("span");
  badge.className = `prep-badge ${extraClass}`;
  badge.textContent = text;
  return badge;
}

function prepCoreMetricsText(player) {
  const parts = [];
  const score = prepNumberOrNull(player.score);
  if (score !== null) parts.push(`${Math.round(score)} 分`);
  const rating = prepNumberOrNull(player.recent_rating) ?? prepNumberOrNull(player.season_rating);
  if (rating !== null) parts.push(`R ${prepNumber(rating, 2)}`);
  const adr = prepNumberOrNull(player.adpr);
  if (adr !== null) {
    parts.push(`ADR ${prepNumber(adr)}`);
  } else {
    const kd = prepNumberOrNull(player.kd);
    if (kd !== null) parts.push(`K/D ${prepNumber(kd, 2)}`);
  }
  return parts.length ? parts.join(" · ") : "暂无平台数据";
}

function buildPrepDetail(player, source, options = {}) {
  const detail = document.createElement("div");
  detail.className = "prep-detail";
  const body = document.createElement("div");
  body.className = "prep-detail-body";

  const radarCanvas = document.createElement("canvas");
  radarCanvas.className = "prep-radar-lg";
  radarCanvas.width = 180;
  radarCanvas.height = 180;
  radarCanvas.setAttribute("aria-hidden", "true");
  const hasRadar = drawPrepRadar(radarCanvas, player.radar, { labeled: true });
  if (hasRadar) body.append(radarCanvas);

  const grid = document.createElement("div");
  grid.className = "prep-detail-grid";
  const pairs = [
    ["近期 Rating", prepNumber(player.recent_rating, 2)],
    ["赛季 Rating", prepNumber(player.season_rating, 2)],
    ["K/D", prepNumber(player.kd, 2)],
    ["ADR", prepNumber(player.adpr)],
    ["爆头率", prepRate(player.headshot_rate)],
    ["首杀率", prepRate(player.first_kill_rate)],
    ["RWS", source === "fivee" || player.we_avg !== undefined ? prepNumber(player.we_avg, 2) : "—"],
    ["完美战力", prepNumber(player.perfect_power)],
    ["段位", player.rank_desc ? String(player.rank_desc) : "—"],
    ["本图场次", player.map_total !== null && player.map_total !== undefined ? `${player.map_total} 局` : "—"],
    ["近期胜率", prepRate(player.recent_win_rate)]
  ].filter(([, value]) => value && value !== "—");

  for (const [label, value] of pairs) {
    const item = document.createElement("div");
    item.className = "prep-detail-kv";
    const keyEl = document.createElement("span");
    keyEl.textContent = label;
    const valEl = document.createElement("b");
    valEl.textContent = value;
    item.append(keyEl, valEl);
    grid.append(item);
  }
  if (pairs.length) body.append(grid);
  if (hasRadar || pairs.length) detail.append(body);

  const actions = document.createElement("div");
  actions.className = "prep-detail-actions";

  if (player.steam_id) {
    const copyIdBtn = document.createElement("button");
    copyIdBtn.type = "button";
    copyIdBtn.className = "prep-action-btn";
    copyIdBtn.textContent = "复制 SteamID";
    if (typeof copyIdBtn.addEventListener === "function") {
      copyIdBtn.addEventListener("click", (event) => {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        const nav = typeof navigator !== "undefined" ? navigator : null;
        if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
          void nav.clipboard.writeText(String(player.steam_id));
        }
        copyIdBtn.textContent = "已复制 ✓";
        if (typeof setTimeout === "function") {
          setTimeout(() => { copyIdBtn.textContent = "复制 SteamID"; }, 1500);
        }
      });
    }
    actions.append(copyIdBtn);
  }

  const replayViewKey = typeof options.getReplayViewKey === "function"
    ? options.getReplayViewKey(player)
    : null;
  if (replayViewKey && typeof options.onOpenReplay === "function") {
    const replayBtn = document.createElement("button");
    replayBtn.type = "button";
    replayBtn.className = "prep-action-btn active";
    replayBtn.textContent = "查看他的回放";
    if (typeof replayBtn.addEventListener === "function") {
      replayBtn.addEventListener("click", (event) => {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        options.onOpenReplay(replayViewKey, player);
      });
    }
    actions.append(replayBtn);
  } else if (
    options.canPinPriority &&
    options.teamLabel !== "ours" &&
    typeof options.onTogglePriority === "function"
  ) {
    const key = prepPlayerKey(player);
    const pinned = Boolean(options.pinnedKeys && options.pinnedKeys.has(key));
    const pinBtn = document.createElement("button");
    pinBtn.type = "button";
    pinBtn.className = pinned ? "prep-action-btn active" : "prep-action-btn";
    pinBtn.textContent = pinned ? "已设优先 ★" : "优先分析";
    if (typeof pinBtn.addEventListener === "function") {
      pinBtn.addEventListener("click", (event) => {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        options.onTogglePriority(player);
      });
    }
    actions.append(pinBtn);
  }

  if (actions.childElementCount) detail.append(actions);
  return detail;
}

function buildPrepRow(player, source = "", options = {}) {
  const card = document.createElement("article");
  card.className = "prep-row-card";
  card.dataset.hasStats = String(Boolean(player.has_stats));
  const playerKey = prepPlayerKey(player);
  if (playerKey) card.dataset.playerKey = playerKey;

  const nickname = player.nickname || (player.steam_id ? `…${String(player.steam_id).slice(-6)}` : "未知玩家");
  const rowBtn = document.createElement("button");
  rowBtn.type = "button";
  rowBtn.className = "prep-row";
  const expanded = Boolean(options.expandedKeys && playerKey && options.expandedKeys.has(playerKey));
  rowBtn.setAttribute("aria-expanded", String(expanded));

  const avatar = buildPrepAvatar(player, nickname);

  const who = document.createElement("div");
  who.className = "prep-who";
  const nameLine = document.createElement("div");
  nameLine.className = "prep-name-line";
  const name = document.createElement("strong");
  name.textContent = nickname;
  name.title = nickname;
  nameLine.append(name, buildPrepPartyBadge(player));

  const sniperScore = player.radar && player.radar.sniper
    ? prepNumberOrNull(player.radar.sniper.score)
    : null;
  if (sniperScore !== null && sniperScore >= PREP_SNIPER_BADGE_SCORE) {
    nameLine.append(buildPrepBadge("狙击", "prep-badge-sniper"));
  }

  const replayViewKey = typeof options.getReplayViewKey === "function"
    ? options.getReplayViewKey(player)
    : null;
  const liveProgress = !replayViewKey && options.teamLabel !== "ours" && typeof options.getPlayerProgress === "function"
    ? options.getPlayerProgress(player)
    : null;
  if (replayViewKey) {
    nameLine.append(buildPrepBadge("可看回放", "prep-badge-replay"));
  } else if (liveProgress && liveProgress.label) {
    const progressBadge = buildPrepBadge(liveProgress.label, "prep-badge-progress");
    if (liveProgress.stateKind && progressBadge.dataset) {
      progressBadge.dataset.state = String(liveProgress.stateKind);
    }
    nameLine.append(progressBadge);
  } else if (options.pinnedKeys && playerKey && options.pinnedKeys.has(playerKey)) {
    nameLine.append(buildPrepBadge("优先", "prep-badge-priority"));
  }

  const metrics = document.createElement("span");
  metrics.className = "prep-metrics";
  metrics.textContent = prepCoreMetricsText(player);
  who.append(nameLine, metrics);

  const rates = document.createElement("div");
  rates.className = "prep-rates";
  const mapLine = document.createElement("span");
  if (player.map_win_rate === null || player.map_win_rate === undefined) {
    mapLine.textContent = "本图 —";
  } else if (player.map_sample_low) {
    mapLine.textContent = `本图 ${prepRate(player.map_win_rate)}（不足3局）`;
  } else {
    mapLine.textContent = `本图 ${prepRate(player.map_win_rate)}`;
  }

  const results = Array.isArray(player.recent_results) ? player.recent_results.slice(-5) : [];
  const recentRate = prepNumberOrNull(player.recent_win_rate);
  let formNode;
  if (results.length) {
    formNode = document.createElement("span");
    formNode.className = "prep-form-dots";
    for (const item of results) {
      const dot = document.createElement("span");
      const kind = item === "win" ? "win" : (item === "lose" ? "lose" : "draw");
      dot.className = `prep-form-dot ${kind}`;
      dot.textContent = kind === "win" ? "胜" : (kind === "lose" ? "负" : "平");
      formNode.append(dot);
    }
  } else {
    formNode = document.createElement("span");
    formNode.textContent = recentRate !== null ? `近况 ${prepRate(recentRate)}` : "近况 —";
  }
  rates.append(mapLine, formNode);

  rowBtn.append(avatar, who, rates);
  const detail = buildPrepDetail(player, source, options);
  detail.hidden = !expanded;

  if (typeof rowBtn.addEventListener === "function") {
    rowBtn.addEventListener("click", () => {
      const nextExpanded = detail.hidden;
      detail.hidden = !nextExpanded;
      rowBtn.setAttribute("aria-expanded", String(nextExpanded));
      if (typeof options.onToggleExpand === "function" && playerKey) {
        options.onToggleExpand(playerKey, nextExpanded);
      }
    });
  }

  card.append(rowBtn, detail);
  return card;
}

function buildPrepTeam(team, source = "", options = {}) {
  const wrapper = document.createElement("div");
  wrapper.className = "prep-team";
  wrapper.dataset.label = team.label || "unknown";

  const head = document.createElement("div");
  head.className = "prep-team-head";
  const label = document.createElement("span");
  label.className = "prep-team-label";
  if (team.label === "ours") label.textContent = "我方";
  else if (team.label === "theirs") label.textContent = "对方";
  else if (team.label === "unassigned") {
    const total = Array.isArray(team.players) ? team.players.length : 0;
    label.textContent = team.pending_connect
      ? `正在进入服务器（${total} 人）`
      : `本局 ${total} 人（等待分队）`;
  } else {
    label.textContent = team.side === 1 ? "A 队" : "B 队";
  }
  const average = document.createElement("span");
  const scores = (team.players || [])
    .filter((player) => player.has_stats && player.score !== null && player.score !== undefined)
    .map((player) => Number(player.score));
  average.textContent = scores.length
    ? `均分 ${Math.round(scores.reduce((sum, value) => sum + value, 0) / scores.length)}`
    : "暂无评分";
  head.append(label, average);
  const teamOptions = Array.isArray(options.teamOptions) ? options.teamOptions : [];
  const inferredId = team.team_id || (team.side === 1 ? "t1" : (team.side === 2 ? "t2" : ""));
  const matchedOption = teamOptions.find((opt) => opt && opt.id === inferredId);
  if (
    matchedOption &&
    team.label !== "ours" &&
    team.label !== "theirs" &&
    team.label !== "unassigned" &&
    typeof options.onSelectTeam === "function"
  ) {
    const selectBtn = document.createElement("button");
    selectBtn.type = "button";
    selectBtn.className = "prep-select-team-btn";
    selectBtn.textContent = "这是我方";
    if (selectBtn.dataset) selectBtn.dataset.teamId = matchedOption.id;
    selectBtn.disabled = Boolean(options.teamSelectDisabled);
    if (typeof selectBtn.addEventListener === "function") {
      selectBtn.addEventListener("click", () => {
        options.onSelectTeam(matchedOption.id, team);
      });
    }
    head.append(selectBtn);
  }

  const rows = document.createElement("div");
  rows.className = "prep-rows";
  const rowOptions = { ...options, teamLabel: team.label || "unknown" };
  rows.append(...(team.players || []).map((player) => buildPrepRow(player, source, rowOptions)));
  if (!rows.childElementCount) {
    const empty = document.createElement("div");
    empty.className = "prep-empty";
    empty.textContent = "该队暂无数据";
    rows.append(empty);
  }
  wrapper.append(head, rows);
  return wrapper;
}

function prepSides(teams) {
  const ours = teams.find((team) => team.label === "ours") || teams[0] || null;
  const theirs = teams.find((team) => team.label === "theirs")
    || teams.find((team) => team !== ours)
    || null;
  return [ours, theirs];
}

function prepSideLabel(team) {
  if (!team) return "—";
  if (team.label === "ours") return "我方";
  if (team.label === "theirs") return "对方";
  return team.side === 1 ? "A 队" : "B 队";
}

function buildPrepCompare(teams) {
  const [ours, theirs] = prepSides(teams);
  if (!ours || !theirs) return [];
  const oursAgg = ours.aggregates || {};
  const theirsAgg = theirs.aggregates || {};
  const rows = [];
  for (const [key, label, digits, percent] of PREP_COMPARE_METRICS) {
    if (rows.length >= PREP_MAX_COMPARE_BARS) break;
    const oursValue = prepNumberOrNull(oursAgg[key]);
    const theirsValue = prepNumberOrNull(theirsAgg[key]);
    if (oursValue === null || theirsValue === null) continue;
    const total = oursValue + theirsValue;
    const oursShare = total > 0 ? (oursValue / total) * 100 : 50;

    const row = document.createElement("div");
    row.className = "prep-compare-item";
    const name = document.createElement("span");
    name.className = "prep-compare-label";
    name.textContent = label;
    const track = document.createElement("div");
    track.className = "prep-compare-track";
    const oursBar = document.createElement("span");
    oursBar.className = "prep-compare-side prep-compare-ours";
    oursBar.style.width = `${oursShare.toFixed(1)}%`;
    const theirsBar = document.createElement("span");
    theirsBar.className = "prep-compare-side prep-compare-theirs";
    theirsBar.style.width = `${(100 - oursShare).toFixed(1)}%`;
    track.append(oursBar, theirsBar);
    const values = document.createElement("span");
    values.className = "prep-compare-values";
    values.textContent = `${prepMetric(oursValue, digits, percent)} : ${prepMetric(theirsValue, digits, percent)}`;
    row.append(name, track, values);
    rows.push(row);
  }
  return rows;
}

function buildPrepInsights(data) {
  const teams = Array.isArray(data && data.teams) ? data.teams : [];
  const [ours, theirs] = prepSides(teams);
  if (!theirs) return [];
  const oursName = prepSideLabel(ours);
  const theirsName = prepSideLabel(theirs);
  const lines = [];
  const players = Array.isArray(theirs.players) ? theirs.players : [];

  const parties = new Map();
  for (const player of players) {
    const party = prepNumberOrNull(player.party);
    const size = prepNumberOrNull(player.party_size);
    if (party === null || party < 1 || size === null || size < 2) continue;
    if (!parties.has(party)) parties.set(party, []);
    parties.get(party).push(player.nickname || "未知玩家");
  }
  if (parties.size) {
    const groups = [...parties.values()]
      .map((names) => `${names.join("、")}（${names.length}人）`)
      .join("；");
    lines.push(`${theirsName}开黑：${groups}`);
  }

  const oursAgg = (ours && ours.aggregates) || {};
  const theirsAgg = theirs.aggregates || {};
  const oursScore = prepNumberOrNull(oursAgg.avg_score);
  const theirsScore = prepNumberOrNull(theirsAgg.avg_score);
  if (oursScore !== null && theirsScore !== null) {
    const diff = Math.round(oursScore) - Math.round(theirsScore);
    const signedDiff = diff > 0 ? `+${diff}` : String(diff);
    lines.push(`均分对比：${oursName} ${Math.round(oursScore)} vs ${theirsName} ${Math.round(theirsScore)}（${signedDiff}）`);
  }

  const scored = players.filter((player) => prepNumberOrNull(player.score) !== null);
  if (scored.length) {
    const top = scored.reduce((best, player) => (
      Number(player.score) > Number(best.score) ? player : best
    ));
    const sniperScore = top.radar && top.radar.sniper
      ? prepNumberOrNull(top.radar.sniper.score)
      : null;
    const sniperHint = sniperScore !== null && sniperScore >= PREP_SNIPER_BADGE_SCORE ? " · 强狙" : "";
    lines.push(`${theirsName}最高分：${top.nickname || "未知玩家"}（${Math.round(Number(top.score))}）${sniperHint}`);
  } else {
    const missing = players.filter((player) => !player.has_stats).length;
    if (missing) lines.push(`${theirsName} ${missing} 人暂无平台数据`);
  }

  return lines.slice(0, 3).map((text) => {
    const item = document.createElement("div");
    item.className = "prep-insight";
    item.textContent = text;
    return item;
  });
}

function buildPrepShareText(data) {
  if (!data || !data.available) return "";
  const mapLabel = formatPrepMapName(data.map) || "待定地图";
  const teams = Array.isArray(data.teams) ? data.teams : [];
  const [, theirs] = prepSides(teams);
  const lines = [`【赛前情报】${mapLabel}`];
  if (theirs && Array.isArray(theirs.players) && theirs.players.length) {
    const sideTitle = prepSideLabel(theirs);
    const parties = new Map();
    for (const player of theirs.players) {
      const party = prepNumberOrNull(player.party);
      const size = prepNumberOrNull(player.party_size);
      if (party !== null && party >= 1 && size !== null && size >= 2) {
        if (!parties.has(party)) parties.set(party, []);
        parties.get(party).push(player.nickname || "未知玩家");
      }
    }
    if (parties.size) {
      const text = [...parties.values()].map((names) => names.join("+")).join(" / ");
      lines.push(`${sideTitle}开黑：${text}`);
    }
    lines.push(`${sideTitle}阵容：`);
    for (const player of theirs.players) {
      const name = player.nickname || "未知玩家";
      const stats = [];
      if (prepNumberOrNull(player.score) !== null) stats.push(`${Math.round(Number(player.score))}分`);
      const rating = prepNumberOrNull(player.recent_rating) ?? prepNumberOrNull(player.season_rating);
      if (rating !== null) stats.push(`R ${prepNumber(rating, 2)}`);
      if (prepNumberOrNull(player.map_win_rate) !== null) stats.push(`本图${prepRate(player.map_win_rate)}`);
      const sniperScore = player.radar && player.radar.sniper ? prepNumberOrNull(player.radar.sniper.score) : null;
      if (sniperScore !== null && sniperScore >= PREP_SNIPER_BADGE_SCORE) stats.push("狙击手");
      lines.push(`- ${name}${stats.length ? `（${stats.join(" · ")}）` : ""}`);
    }
  } else if (Array.isArray(data.unassigned) && data.unassigned.length) {
    lines.push(`本局玩家：${data.unassigned.map((p) => p.nickname || "未知玩家").join("、")}`);
  }
  return lines.join("\n");
}

function renderPrepPanel(data, options = {}) {
  const doc = document;
  const panel = doc.querySelector("#prep-panel");
  const teams = doc.querySelector("#prep-teams");
  if (!panel || !teams) return false;
  const compare = doc.querySelector("#prep-compare");
  const insights = doc.querySelector("#prep-insights");
  const rawTeamOptions = Array.isArray(data && data.team_options)
    ? data.team_options
    : (Array.isArray(options && options.teamOptions) ? options.teamOptions : []);
  let teamsList = Array.isArray(data && data.teams) ? data.teams : [];
  if (!teamsList.length && rawTeamOptions.length > 0) {
    teamsList = rawTeamOptions
      .filter((opt) => opt && (opt.id === "t1" || opt.id === "t2"))
      .map((opt, idx) => ({
        side: opt.id === "t2" ? 2 : (opt.id === "t1" ? 1 : idx + 1),
        team_id: opt.id,
        label: "unknown",
        aggregates: {},
        players: Array.isArray(opt.players)
          ? opt.players.map((p) => ({
              nickname: (p && (p.nickname || p.username)) || "未知玩家",
              steam_id: (p && (p.steam_id || p.steamid)) || "",
              has_stats: Boolean(p && p.has_stats),
              ...p
            }))
          : []
      }));
  }
  const hasTeams = teamsList.length > 0;
  const unassignedPlayers = data && Array.isArray(data.unassigned) ? data.unassigned : [];
  const usable = Boolean(
    data && (data.available || rawTeamOptions.length > 0) &&
    (hasTeams || unassignedPlayers.length > 0)
  );
  if (!usable) {
    panel.hidden = true;
    teams.replaceChildren();
    if (compare) {
      compare.replaceChildren();
      compare.hidden = true;
    }
    if (insights) {
      insights.replaceChildren();
      insights.hidden = true;
    }
    return false;
  }
  const keepHidden = Boolean(options && options.keepHidden);
  panel.hidden = keepHidden;
  const needsManualMap = Boolean(
    !data.map && (data.team_source === "ipc_pregame" || data.needs_map || options.needsMap)
  );
  const mapEl = doc.querySelector("#prep-map");
  if (mapEl) {
    mapEl.textContent = formatPrepMapName(data.map)
      || (needsManualMap ? "已匹配 · 请选择地图" : (data.team_source === "ipc_pregame" ? "已匹配 · 等待地图" : "未知地图"));
  }
  const mapPicker = doc.querySelector("#prep-map-picker");
  const mapOptions = needsManualMap ? prepMapOptions(options) : [];
  let mapButtons = doc.querySelector("#prep-map-buttons");
  if (needsManualMap && mapOptions.length > 0 && mapPicker) {
    if (!mapButtons) {
      mapButtons = doc.createElement("div");
      mapButtons.id = "prep-map-buttons";
      mapButtons.className = "prep-map-buttons";
      mapPicker.appendChild(mapButtons);
    }
    mapButtons.replaceChildren();
    for (const mapName of mapOptions) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "prep-map-pill";
      button.dataset.prepMap = mapName;
      button.textContent = formatPrepMapName(mapName) || mapName;
      if (typeof options.onSelectMap === "function" && typeof button.addEventListener === "function") {
        button.addEventListener("click", () => {
          options.onSelectMap(mapName);
        });
      }
      mapButtons.appendChild(button);
    }
  } else if (mapButtons) {
    mapButtons.replaceChildren();
  }
  if (mapPicker) {
    mapPicker.hidden = !(needsManualMap && mapOptions.length > 0);
  }
  const source = String(data.source || "");
  const metaEl = doc.querySelector("#prep-meta");
  if (metaEl) {
    if (data.fresh === false) {
      metaEl.textContent = "数据可能已过期";
    } else if (rawTeamOptions.length > 0 && hasTeams) {
      metaEl.textContent = "请选择你所在的队伍";
    } else if (needsManualMap) {
      metaEl.textContent = data.team_source === "ipc_pregame" ? "已分队 · 等待地图" : "请点击下方地图开始分析";
    } else if (data.team_source === "ipc_pregame") {
      metaEl.textContent = data.map ? "已分队" : "已分队 · 等待地图";
    } else if (data.team_source === "spectator" && data.session_phase && data.session_phase !== "assigned") {
      metaEl.textContent = hasTeams ? "热身中 · 等待其余玩家进服" : "热身中 · 等待进服";
    } else if (!hasTeams && unassignedPlayers.length > 0) {
      metaEl.textContent = "等待分队";
    } else {
      metaEl.textContent = "";
    }
  }
  const coverageEl = doc.querySelector("#prep-coverage");
  const coverage = data.stats_coverage || {};
  if (coverageEl) {
    const withStats = Number(coverage.with_stats || 0);
    const total = Number(coverage.total || 0);
    coverageEl.textContent = total > 0 && withStats < total
      ? `已获取 ${withStats}/${total} 人资料`
      : "";
  }
  const teamRenderOptions = { ...options, teamOptions: rawTeamOptions };
  if (hasTeams) {
    const teamNodes = teamsList.map((team) => buildPrepTeam(team, source, teamRenderOptions));
    if (unassignedPlayers.length > 0) {
      teamNodes.push(
        buildPrepTeam(
          { side: 0, label: "unassigned", pending_connect: true, players: unassignedPlayers },
          source,
          teamRenderOptions
        )
      );
    }
    teams.replaceChildren(...teamNodes);
  } else {
    teams.replaceChildren(
      buildPrepTeam({ side: 0, label: "unassigned", players: unassignedPlayers }, source, teamRenderOptions)
    );
  }
  if (compare) {
    const rows = hasTeams ? buildPrepCompare(teamsList) : [];
    compare.replaceChildren(...rows);
    compare.hidden = rows.length === 0;
  }
  if (insights) {
    const rows = hasTeams ? buildPrepInsights({ ...data, teams: teamsList }) : [];
    insights.replaceChildren(...rows);
    insights.hidden = rows.length === 0;
  }
  const empty = doc.querySelector("#empty-state");
  if (empty && !keepHidden) empty.hidden = true;
  return true;
}

if (typeof module !== "undefined") {
  module.exports = {
    PREP_RADAR_ORDER, PREP_COMPARE_METRICS, formatPrepMapName,
    prepRate, prepNumber, prepMetric, prepMapOptions, prepSideLabel, prepPlayerKey,
    drawPrepRadar, buildPrepPartyBadge, buildPrepRow, buildPrepDetail,
    buildPrepTeam, buildPrepCompare, buildPrepInsights, buildPrepShareText,
    renderPrepPanel,
  };
}
