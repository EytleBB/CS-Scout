// CS-Scout canvas replay engine. One external clock drives every instance.
// Twenty seconds of game time are shown on a ten-second loop. Player trails are
// intentionally not persisted between frames.
const PLAYBACK_S = 10;
const WINDOW_S = 20;
const DOT_R = 10;
const SIDE_COLOR = { CT: "#55b8ff", T: "#ffd166" };
const NADE_COLOR = {
  smoke: "#dddddd",
  flash: "#fff27a",
  he: "#ff6b6b",
  molotov: "#ff8c42",
  decoy: "#9aa0a6"
};
const NADE_R = { smoke: 90, molotov: 70 };
const NADE_ICON_SRC = {
  smoke: "smokegrenade.svg",
  flash: "flashbang.svg",
  he: "hegrenade.svg",
  molotov: { CT: "incgrenade.svg", T: "molotov_bottle.svg" }
};
const NADE_EFFECT_SRC = { smoke: "map_smoke.svg", molotov: "inferno.svg" };
const NADE_ICON_HEIGHT = 22;
const iconCache = new Map();
const tintedAssetCache = new Map();
const cleanSeriesCache = typeof WeakMap !== "undefined" ? new WeakMap() : null;

const ICON_SHADOW = { color: "rgba(0,0,0,.9)", blur: 4, offsetX: 1, offsetY: 1 };
const EFFECT_SHADOW = { color: "rgba(0,0,0,.65)", blur: 3, offsetX: 0, offsetY: 0 };

function grenadeIcon(filename) {
  if (!filename || typeof Image === "undefined") return null;
  if (!iconCache.has(filename)) {
    const image = new Image();
    image.src = `/icons/${filename}`;
    iconCache.set(filename, image);
  }
  return iconCache.get(filename);
}

function tintedGrenadeAsset(filename, color, shadow = null) {
  const image = grenadeIcon(filename);
  if (!image || !image.complete || !image.naturalWidth || !image.naturalHeight) return null;
  if (typeof document === "undefined" || typeof document.createElement !== "function") {
    return { canvas: image, width: image.naturalWidth, height: image.naturalHeight, pad: 0 };
  }

  const shadowKey = shadow
    ? `${shadow.color}:${shadow.blur}:${shadow.offsetX}:${shadow.offsetY}`
    : "none";
  const cacheKey = `${filename}:${color}:${shadowKey}`;
  if (tintedAssetCache.has(cacheKey)) return tintedAssetCache.get(cacheKey);

  const w = image.naturalWidth;
  const h = image.naturalHeight;
  const tinted = document.createElement("canvas");
  tinted.width = w;
  tinted.height = h;
  const tctx = tinted.getContext("2d");
  if (!tctx) return { canvas: image, width: w, height: h, pad: 0 };
  tctx.drawImage(image, 0, 0);
  tctx.globalCompositeOperation = "source-in";
  tctx.fillStyle = color;
  tctx.fillRect(0, 0, w, h);
  tctx.globalCompositeOperation = "source-over";

  let outCanvas = tinted;
  let pad = 0;
  if (shadow && shadow.blur > 0) {
    pad = Math.ceil(shadow.blur * 2 + Math.max(Math.abs(shadow.offsetX || 0), Math.abs(shadow.offsetY || 0)));
    const baked = document.createElement("canvas");
    baked.width = w + pad * 2;
    baked.height = h + pad * 2;
    const bctx = baked.getContext("2d");
    if (bctx) {
      bctx.shadowColor = shadow.color;
      bctx.shadowBlur = shadow.blur;
      bctx.shadowOffsetX = shadow.offsetX || 0;
      bctx.shadowOffsetY = shadow.offsetY || 0;
      bctx.drawImage(tinted, pad, pad);
      outCanvas = baked;
    } else {
      pad = 0;
    }
  }
  const entry = { canvas: outCanvas, width: w, height: h, pad };
  tintedAssetCache.set(cacheKey, entry);
  return entry;
}

function cleanMonotonicSeries(series) {
  if (!Array.isArray(series) || series.length === 0) return [];
  if (cleanSeriesCache) {
    const cached = cleanSeriesCache.get(series);
    if (cached && cached.rawLen === series.length) return cached.samples;
  }
  const cleaned = [];
  for (let i = 0; i < series.length; i += 1) {
    const sample = series[i];
    if (!validSample(sample)) continue;
    if (cleaned.length > 0 && sample[0] <= cleaned[cleaned.length - 1][0]) {
      cleaned[cleaned.length - 1] = sample;
    } else {
      cleaned.push(sample);
    }
  }
  if (cleanSeriesCache) {
    cleanSeriesCache.set(series, { rawLen: series.length, samples: cleaned });
  }
  return cleaned;
}

function finiteNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

function validSample(sample) {
  return Array.isArray(sample) && sample.length >= 3 &&
    finiteNumber(sample[0]) && finiteNumber(sample[1]) && finiteNumber(sample[2]);
}

class ReplayPlayer {
  constructor(canvas, options = {}) {
    if (!canvas || typeof canvas.getContext !== "function") {
      throw new TypeError("ReplayPlayer requires a canvas element");
    }
    this.cv = canvas;
    this.ctx = canvas.getContext("2d");
    if (!this.ctx) throw new Error("2D canvas is not available");
    this.transform = options.transform || {};
    this.allRounds = Array.isArray(options.rounds) ? options.rounds : [];
    this.side = options.side || "CT";
    this.rtype = options.rtype || "Buy";
    this.disabled = new Set();
    this.hiddenPlayers = new Set();
    this.grenadeFilter = "all";
    this.destroyed = false;
    this.imgReady = false;
    this.imgFailed = false;
    this.onReady = typeof options.onReady === "function" ? options.onReady : null;
    this.img = new Image();
    this.img.onload = () => {
      if (this.destroyed) return;
      const width = this.img.naturalWidth || this.img.width;
      const height = this.img.naturalHeight || this.img.height;
      if (width > 0 && height > 0) {
        this.cv.width = width;
        this.cv.height = height;
        this.imgReady = true;
        if (this.onReady) this.onReady();
      }
    };
    this.img.onerror = () => {
      if (!this.destroyed) this.imgFailed = true;
    };
    if (typeof options.radar === "string" && options.radar) this.img.src = options.radar;
    else this.imgFailed = true;
  }

  destroy() {
    this.destroyed = true;
    this.img.onload = null;
    this.img.onerror = null;
  }

  g2p(x, y) {
    const transform = this.transform || {};
    const scale = transform.scale;
    if (!finiteNumber(x) || !finiteNumber(y) || !finiteNumber(transform.pos_x) ||
        !finiteNumber(transform.pos_y) || !finiteNumber(scale) || scale === 0) return null;
    const px = (x - transform.pos_x) / scale;
    const py = (transform.pos_y - y) / scale;
    return finiteNumber(px) && finiteNumber(py) ? [px, py] : null;
  }

  _unfilteredRounds() {
    return this.allRounds.filter(round => round && round.side === this.side &&
      round.rtype === this.rtype && !this.disabled.has(round.round_id));
  }

  _rounds() {
    return this._unfilteredRounds().filter(
      round => !round.playerKey || !this.hiddenPlayers.has(round.playerKey)
    );
  }

  setFilter(side, rtype) {
    this.side = side;
    this.rtype = rtype;
  }

  setGrenadeFilter(mode) {
    if (mode === "all" || mode === "utility" || mode === "none") {
      this.grenadeFilter = mode;
    }
  }

  setPlayerVisible(playerKey, visible) {
    const key = String(playerKey || "");
    if (!key) return;
    if (visible) this.hiddenPlayers.delete(key);
    else this.hiddenPlayers.add(key);
  }

  showAllPlayers() {
    this.hiddenPlayers.clear();
  }

  setSoloPlayer(playerKey) {
    const key = String(playerKey || "");
    if (!key) return null;
    const keys = new Set();
    for (const round of this.allRounds) {
      if (round && round.playerKey) keys.add(String(round.playerKey));
    }
    const others = [...keys].filter(candidate => candidate !== key);
    const alreadySolo = !this.hiddenPlayers.has(key) &&
      others.length > 0 &&
      others.every(candidate => this.hiddenPlayers.has(candidate));
    this.hiddenPlayers.clear();
    if (alreadySolo) return null;
    for (const other of others) this.hiddenPlayers.add(other);
    return key;
  }

  toggleRound(roundId, enabled) {
    if (enabled) this.disabled.delete(roundId);
    else this.disabled.add(roundId);
  }

  // Interpolate a [[t,x,y(,yaw)], ...] series. Returns [x, y] (or [x, y, yaw]
  // when the series carries yaw). `holdLast` is useful for death markers and
  // grenade heads, while live players disappear after their final position.
  _interp(series, gameTime, holdLast = false) {
    if (!Array.isArray(series) || !finiteNumber(gameTime)) return null;
    const samples = cleanMonotonicSeries(series);
    const len = samples.length;
    if (len === 0) return null;
    const first = samples[0];
    if (gameTime < first[0]) return null;
    if (gameTime === first[0]) return first.slice(1);
    const last = samples[len - 1];
    if (gameTime > last[0]) return holdLast ? last.slice(1) : null;
    if (gameTime === last[0]) return last.slice(1);

    let lo = 0;
    let hi = len - 1;
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1;
      if (samples[mid][0] <= gameTime) lo = mid;
      else hi = mid;
    }
    const previous = samples[lo];
    const sample = samples[hi];
    const fraction = Math.max(0, Math.min(1,
      (gameTime - previous[0]) / (sample[0] - previous[0])));
    const result = [
      previous[1] + (sample[1] - previous[1]) * fraction,
      previous[2] + (sample[2] - previous[2]) * fraction
    ];
    // Yaw is circular; don't interpolate across wrap-around.
    if (previous.length >= 4 && sample.length >= 4 &&
        finiteNumber(previous[3]) && finiteNumber(sample[3]) &&
        Math.abs(sample[3] - previous[3]) < 180) {
      result.push(previous[3] + (sample[3] - previous[3]) * fraction);
    } else if (previous.length >= 4 && finiteNumber(previous[3])) {
      result.push(previous[3]);
    }
    return result;
  }

  _velocityAt(series, gameTime) {
    if (!Array.isArray(series) || !finiteNumber(gameTime)) return null;
    const samples = cleanMonotonicSeries(series);
    const len = samples.length;
    if (len < 2 || gameTime > samples[len - 1][0]) return null;
    if (gameTime <= samples[1][0]) {
      return [samples[1][1] - samples[0][1], samples[1][2] - samples[0][2]];
    }
    let lo = 1;
    let hi = len - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (samples[mid][0] < gameTime) lo = mid + 1;
      else hi = mid;
    }
    const previous = samples[lo - 1];
    const sample = samples[lo];
    return [sample[1] - previous[1], sample[2] - previous[2]];
  }

  drawAt(gameTime) {
    if (this.destroyed || !finiteNumber(gameTime)) return;
    const ctx = this.ctx;
    ctx.clearRect(0, 0, this.cv.width, this.cv.height);
    if (this.imgReady) {
      ctx.drawImage(this.img, 0, 0, this.cv.width, this.cv.height);
    } else {
      ctx.fillStyle = "#11141e";
      ctx.fillRect(0, 0, this.cv.width, this.cv.height);
      if (this.imgFailed) {
        ctx.save();
        ctx.fillStyle = "#ff7777";
        ctx.font = "600 16px system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("雷达图加载失败", this.cv.width / 2, this.cv.height / 2);
        ctx.restore();
        return;
      }
    }

    const activeRounds = this._rounds();
    if (activeRounds.length === 0 && this.imgReady) {
      const unfilteredCount = this._unfilteredRounds().length;
      const hint = unfilteredCount > 0
        ? "已隐藏全部玩家，点击上方名字恢复"
        : `当前阵营（${this.side}）暂无${this.rtype === "Pistol" ? "手枪局" : "常规局"}数据`;
      this._drawEmptyHint(hint);
      return;
    }

    for (const round of activeRounds) {
      const color = typeof round.color === "string" && round.color ?
        round.color : (SIDE_COLOR[this.side] || SIDE_COLOR.CT);
      for (const grenade of (Array.isArray(round.grenades) ? round.grenades : [])) {
        this._drawGrenade(grenade, gameTime);
      }

      const path = Array.isArray(round.path) ? round.path : [];
      if (finiteNumber(round.death_t) && gameTime >= round.death_t) {
        let death = this._interp(path, round.death_t, true);
        if (!death && Array.isArray(round.death_pos) && round.death_pos.length >= 2 &&
            finiteNumber(round.death_pos[0]) && finiteNumber(round.death_pos[1])) {
          death = [round.death_pos[0], round.death_pos[1]];
        }
        if (!death) {
          const firstValid = path.find(validSample);
          if (firstValid) death = [firstValid[1], firstValid[2]];
        }
        const deathPixel = death && this.g2p(death[0], death[1]);
        if (deathPixel) this._drawX(deathPixel, color);
        continue;
      }

      const position = this._interp(path, gameTime);
      const pixel = position && this.g2p(position[0], position[1]);
      if (!pixel) continue;
      // Yaw ≈ atan2(dy, dx) in game coords (measured from demo data). Radar
      // flips Y, so canvas_angle = -atan2(dy, dx) = -yaw.
      let arrowAngle = null;
      if (position.length >= 3 && finiteNumber(position[2])) {
        arrowAngle = -position[2] * Math.PI / 180;
      } else {
        const velocity = this._velocityAt(path, gameTime);
        if (velocity) {
          const scale = this.transform.scale;
          const vx = velocity[0] / scale;
          const vy = -velocity[1] / scale;
          if (finiteNumber(vx) && finiteNumber(vy) && Math.hypot(vx, vy) > 0.5) {
            arrowAngle = Math.atan2(vy, vx);
          }
        }
      }
      if (arrowAngle !== null) this._drawArrow(pixel[0], pixel[1], arrowAngle, color);
      ctx.save();
      ctx.globalAlpha = 0.86;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(pixel[0], pixel[1], DOT_R, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }
  }

  _drawGrenade(grenade, gameTime) {
    if (!grenade || !finiteNumber(grenade.throw_t) || !finiteNumber(grenade.land_t)) return;
    if (this.grenadeFilter === "none") return;
    const type = grenade.type;
    if (this.grenadeFilter === "utility" && type !== "smoke" && type !== "molotov") return;
    const color = NADE_COLOR[type] || "#ffffff";
    if (gameTime >= grenade.throw_t && gameTime < grenade.land_t) {
      const arc = cleanMonotonicSeries(grenade.arc);
      const ctx = this.ctx;
      let started = false;
      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      for (let i = 0; i < arc.length; i += 1) {
        const sample = arc[i];
        if (sample[0] > gameTime) break;
        const pixel = this.g2p(sample[1], sample[2]);
        if (!pixel) continue;
        if (started) ctx.lineTo(pixel[0], pixel[1]);
        else {
          ctx.moveTo(pixel[0], pixel[1]);
          started = true;
        }
      }
      const head = this._interp(arc, gameTime, true);
      const headPixel = head && this.g2p(head[0], head[1]);
      if (headPixel) {
        if (started) ctx.lineTo(headPixel[0], headPixel[1]);
        else {
          ctx.moveTo(headPixel[0], headPixel[1]);
          started = true;
        }
      }
      if (started) ctx.stroke();
      ctx.restore();

      if (headPixel) this._drawNadeIcon(type, headPixel, color);
      return;
    }

    if (!finiteNumber(grenade.expire_t) || gameTime < grenade.land_t || gameTime >= grenade.expire_t ||
        !Array.isArray(grenade.land) || grenade.land.length < 2) return;
    const landing = this.g2p(grenade.land[0], grenade.land[1]);
    if (!landing) return;
    const ctx = this.ctx;
    ctx.save();
    let radius = null;
    if (NADE_R[type] && finiteNumber(this.transform.scale) && this.transform.scale !== 0) {
      radius = NADE_R[type] / Math.abs(this.transform.scale);
      ctx.globalAlpha = 0.28;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(landing[0], landing[1], radius, 0, Math.PI * 2);
      ctx.fill();
      ctx.globalAlpha = 1;
    }
    if (radius) this._drawNadeEffect(type, landing, radius, color);
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(landing[0], landing[1], 4, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  _nadeIconSource(type) {
    const source = NADE_ICON_SRC[type];
    if (type !== "molotov") return source;
    return source[this.side] || source.T;
  }

  _drawNadeIcon(type, point, color) {
    // There is deliberately no decoy entry in NADE_ICON_SRC.
    const asset = tintedGrenadeAsset(this._nadeIconSource(type), color, ICON_SHADOW);
    if (!asset || !asset.width || !asset.height) return;
    const scale = NADE_ICON_HEIGHT / asset.height;
    const drawW = (asset.width + asset.pad * 2) * scale;
    const drawH = (asset.height + asset.pad * 2) * scale;
    this.ctx.drawImage(asset.canvas, point[0] - drawW / 2, point[1] - drawH / 2, drawW, drawH);
  }

  _drawNadeEffect(type, point, radius, color) {
    const asset = tintedGrenadeAsset(NADE_EFFECT_SRC[type], color, EFFECT_SHADOW);
    if (!asset || !asset.width || !asset.height || !finiteNumber(radius) || radius <= 0) return;
    const maxSize = radius * 2;
    const scale = maxSize / Math.max(asset.width, asset.height);
    const drawW = (asset.width + asset.pad * 2) * scale;
    const drawH = (asset.height + asset.pad * 2) * scale;
    const ctx = this.ctx;
    ctx.save();
    ctx.globalAlpha = type === "smoke" ? 0.72 : 0.82;
    ctx.drawImage(asset.canvas, point[0] - drawW / 2, point[1] - drawH / 2, drawW, drawH);
    ctx.restore();
  }

  _drawArrow(x, y, angle, color) {
    const ctx = this.ctx;
    const radius = DOT_R + 8;
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angle);
    ctx.globalAlpha = 0.95;
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(radius, 0);
    ctx.lineTo(radius - 9, -6);
    ctx.lineTo(radius - 9, 6);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  _drawX(point, color) {
    const ctx = this.ctx;
    const size = DOT_R * 0.85;
    ctx.save();
    ctx.globalAlpha = 0.92;
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(point[0] - size, point[1] - size);
    ctx.lineTo(point[0] + size, point[1] + size);
    ctx.moveTo(point[0] + size, point[1] - size);
    ctx.lineTo(point[0] - size, point[1] + size);
    ctx.stroke();
    ctx.restore();
  }

  _drawEmptyHint(message) {
    const ctx = this.ctx;
    if (!ctx || typeof ctx.fillText !== "function") return;
    const cx = this.cv.width / 2;
    const cy = this.cv.height / 2;
    ctx.save();
    ctx.font = "600 18px 'Microsoft YaHei', system-ui, sans-serif";
    const measured = typeof ctx.measureText === "function"
      ? ctx.measureText(message).width
      : message.length * 16;
    const boxW = Math.min(this.cv.width - 40, measured + 40);
    const boxH = 44;
    ctx.fillStyle = "rgba(18, 18, 18, 0.82)";
    ctx.beginPath();
    if (typeof ctx.roundRect === "function") {
      ctx.roundRect(cx - boxW / 2, cy - boxH / 2, boxW, boxH, 10);
    } else {
      ctx.rect(cx - boxW / 2, cy - boxH / 2, boxW, boxH);
    }
    ctx.fill();
    ctx.fillStyle = "#e6e6e6";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(message, cx, cy);
    ctx.restore();
  }
}

if (typeof module !== "undefined") {
  module.exports = { ReplayPlayer, PLAYBACK_S, WINDOW_S, NADE_ICON_SRC, NADE_EFFECT_SRC };
}
