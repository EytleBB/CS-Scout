import json
import os
import shutil
import subprocess

import pytest


NODE = shutil.which("node")
REPLAY_JS = os.path.join(os.path.dirname(__file__), "..", "static", "replay.js")
PREP_JS = os.path.join(os.path.dirname(__file__), "..", "static", "prep.js")
APP_JS = os.path.join(os.path.dirname(__file__), "..", "static", "app.js")
INDEX_HTML = os.path.join(os.path.dirname(__file__), "..", "templates", "index.html")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")


def test_fivee_non_default_install_has_visible_graphical_picker():
    with open(APP_JS, encoding="utf-8") as source:
        app_source = source.read()
    with open(INDEX_HTML, encoding="utf-8") as source:
        html_source = source.read()

    assert 'id="fivee-select-executable"' in html_source
    assert "/api/5e/exe/select" in app_source
    assert 'headers: { "X-CS-Scout-Request": "1" }' in app_source


def test_replay_player_runtime_contract():
    script = f"""
global.Image = class FakeImage {{
  constructor() {{
    this.complete = false;
    this.naturalWidth = 0;
    this.naturalHeight = 0;
  }}
  set src(value) {{ this._src = value; }}
}};

const {{ ReplayPlayer, NADE_ICON_SRC, NADE_EFFECT_SRC }} = require({json.dumps(os.path.abspath(REPLAY_JS))});
const calls = {{ lineTo: [], fillText: [] }};
const ctx = {{
  clearRect() {{}}, fillRect() {{}}, drawImage() {{}}, save() {{}}, restore() {{}},
  beginPath() {{}}, moveTo() {{}}, stroke() {{}}, arc() {{}}, fill() {{}},
  translate() {{}}, rotate() {{}}, closePath() {{}},
  lineTo(x, y) {{ calls.lineTo.push([x, y]); }},
  fillText(text, x, y) {{ calls.fillText.push([text, x, y]); }}
}};
const canvas = {{ width: 300, height: 150, getContext() {{ return ctx; }} }};
const rounds = [];
const player = new ReplayPlayer(canvas, {{
  radar: "/maps/de_test/radar.png",
  transform: {{ pos_x: 0, pos_y: 0, scale: 1 }},
  rounds,
  side: "CT",
  rtype: "Pistol"
}});

if (NADE_ICON_SRC.smoke !== "smokegrenade.svg" ||
    NADE_ICON_SRC.flash !== "flashbang.svg" ||
    NADE_ICON_SRC.he !== "hegrenade.svg") throw new Error("new flying icons are not mapped");
if (NADE_EFFECT_SRC.smoke !== "map_smoke.svg" ||
    NADE_EFFECT_SRC.molotov !== "inferno.svg") throw new Error("landing effects are not mapped");
if (player._nadeIconSource("molotov") !== "incgrenade.svg") throw new Error("CT incendiary icon missing");
player.setFilter("T", "Pistol");
if (player._nadeIconSource("molotov") !== "molotov_bottle.svg") throw new Error("T molotov icon missing");
player.setFilter("CT", "Pistol");

if (player._interp([[5, 10, 20]], 4) !== null) throw new Error("path appeared before first sample");
if (JSON.stringify(player._interp([[5, 10, 20]], 5)) !== "[10,20]") throw new Error("exact sample missing");
if (player._interp([[5, 10, 20]], 6) !== null) throw new Error("live path persisted after last sample");
if (JSON.stringify(player._interp([[5, 10, 20]], 6, true)) !== "[10,20]") throw new Error("held marker missing");

rounds.push({{ side: "CT", rtype: "Pistol", round_id: 1, path: [], grenades: [] }});
if (player._rounds().length !== 1) throw new Error("mutable merged-round reference was lost");
player.setFilter("T", "Pistol");
if (player._rounds().length !== 0) throw new Error("side filter did not update");

player._drawGrenade({{
  type: "smoke", throw_t: 1, land_t: 3, expire_t: 20,
  arc: [[1, 0, 0], [3, 10, 0]], land: [10, 0]
}}, 2);
const lastLine = calls.lineTo[calls.lineTo.length - 1];
if (JSON.stringify(lastLine) !== "[5,0]") throw new Error("airborne arc did not reach interpolated icon head");

player.imgFailed = true;
player.drawAt(0);
if (!calls.fillText.some(call => call[0] === "雷达图加载失败")) throw new Error("radar failure was not visible");
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_playback_speed_math_preserves_default_two_x():
    script = f"""
const {{ playbackElapsedDelta }} = require({json.dumps(os.path.abspath(APP_JS))});
const values = [1, 2, 4].map(speed => playbackElapsedDelta(1, speed));
if (JSON.stringify(values) !== "[0.5,1,2]") {{
  throw new Error(`unexpected elapsed deltas: ${{JSON.stringify(values)}}`);
}}
if (playbackElapsedDelta(1, 3) !== 0 || playbackElapsedDelta(-1, 2) !== 0) {{
  throw new Error("invalid playback speed input was accepted");
}}
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_speed_buttons_wire_to_clock_rate():
    script = f"""
const {{ playbackElapsedDelta, wireControls }} = require({json.dumps(os.path.abspath(APP_JS))});

function speedButton(rate) {{
  const classes = new Set(rate === 2 ? ["active"] : []);
  return {{
    dataset: {{ playbackSpeed: String(rate) }},
    attributes: {{}},
    listeners: {{}},
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener(name, handler) {{ this.listeners[name] = handler; }}
  }};
}}

const buttons = [1, 2, 4].map(speedButton);
global.document = {{
  activeElement: null,
  querySelector() {{ return null; }},
  querySelectorAll(selector) {{ return selector === "[data-playback-speed]" ? buttons : []; }},
  addEventListener() {{}}
}};

wireControls();
if (buttons.some(button => typeof button.listeners.click !== "function")) {{
  throw new Error("a speed button has no click handler");
}}
if (!buttons[1].classList.contains("active") || buttons[1].attributes["aria-pressed"] !== "true") {{
  throw new Error("2x was not initialized as the active speed");
}}
buttons[0].listeners.click();
if (playbackElapsedDelta(1) !== 0.5 || !buttons[0].classList.contains("active") ||
    buttons[1].classList.contains("active") || buttons[0].attributes["aria-pressed"] !== "true") {{
  throw new Error("1x click did not update the clock and pressed state");
}}
buttons[2].listeners.click();
if (playbackElapsedDelta(1) !== 2 || !buttons[2].classList.contains("active")) {{
  throw new Error("4x click did not update the clock rate");
}}
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_analysis_mode_buttons_default_switch_and_lock_while_running():
    script = f"""
const {{ wireControls, setAnalysisBusy }} = require({json.dumps(os.path.abspath(APP_JS))});

function modeButton(mode) {{
  const classes = new Set(mode === "normal" ? ["active"] : []);
  return {{
    dataset: {{ analysisMode: mode }}, disabled: false,
    attributes: {{}}, listeners: {{}},
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener(name, handler) {{ this.listeners[name] = handler; }}
  }};
}}

const modes = [modeButton("normal"), modeButton("fast")];
const platforms = [modeButton("normal"), modeButton("fast")];
platforms[0].dataset = {{ platform: "5e" }};
platforms[1].dataset = {{ platform: "perfectworld" }};
const run = {{ disabled: false }};
global.document = {{
  activeElement: null,
  querySelector(selector) {{ return selector === "#run" ? run : null; }},
  querySelectorAll(selector) {{
    if (selector === "[data-analysis-mode]") return modes;
    if (selector === "[data-platform]") return platforms;
    if (selector === "[data-playback-speed]") return [];
    return [];
  }},
  addEventListener() {{}}
}};

wireControls();
if (!modes[0].classList.contains("active") ||
    modes[0].attributes["aria-pressed"] !== "true" ||
    modes[1].attributes["aria-pressed"] !== "false") {{
  throw new Error("normal mode was not the accessible default");
}}
modes[1].listeners.click();
if (!modes[1].classList.contains("active") ||
    modes[0].classList.contains("active") ||
    modes[1].attributes["aria-pressed"] !== "true") {{
  throw new Error("fast mode click did not switch the pressed state");
}}
setAnalysisBusy(true);
if (!run.disabled || modes.some(button => !button.disabled) ||
    platforms.some(button => !button.disabled)) {{
  throw new Error("analysis controls stayed enabled while running");
}}
setAnalysisBusy(false);
if (run.disabled || modes.some(button => button.disabled) ||
    platforms.some(button => button.disabled)) {{
  throw new Error("analysis controls did not unlock after completion");
}}
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_local_scout_mode_switches_between_readonly_auto_and_saved_manual_names():
    script = f"""
const {{ setScoutMode }} = require({json.dumps(os.path.abspath(APP_JS))});

function classes(initial = []) {{
  const values = new Set(initial);
  return {{
    toggle(name, enabled) {{ if (enabled) values.add(name); else values.delete(name); }},
    contains(name) {{ return values.has(name); }}
  }};
}}
function button(mode) {{
  return {{
    dataset: {{ scoutMode: mode }}, disabled: false,
    classList: classes(mode === "auto" ? ["active"] : []),
    attributes: {{}},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener() {{}}
  }};
}}
function input(value = "") {{
  return {{
    value, readOnly: true, disabled: false, placeholder: "", attributes: {{}},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener() {{}}
  }};
}}

const scoutModes = [button("auto"), button("manual")];
const elements = {{
  "#run": {{ disabled: true, textContent: "", classList: classes() }},
  "#map": {{ value: "de_mirage", disabled: true }},
  "#depth": input("2"),
  "#status": {{ textContent: "" }},
  "#u0": input(), "#u1": input(), "#u2": input(), "#u3": input(), "#u4": input()
}};
global.document = {{
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  activeElement: null,
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll(selector) {{
    if (selector === "[data-scout-mode]") return scoutModes;
    return [];
  }},
  addEventListener() {{}}
}};
global.fetch = async (url, options = {{}}) => {{
  if (url === "/api/5e/config") return {{
    ok: true, status: 200,
    async json() {{ return {{ max_demos: 2, mode: "normal" }}; }}
  }};
  if (url === "/api/5e/status") return {{
    ok: true, status: 200,
    async json() {{ return {{
      platform: "fivee", phase: "waiting", message: "等待对局",
      manual_fallback: false, needs_map: false, mode: "normal",
      targets: [], team_options: [], analysis_busy: false
    }}; }}
  }};
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  await setScoutMode("manual");
  if (elements["#u0"].readOnly || elements["#run"].disabled) {{
    throw new Error("manual mode did not unlock inputs and analysis");
  }}
  if (!scoutModes[1].classList.contains("active") ||
      scoutModes[1].attributes["aria-pressed"] !== "true") {{
    throw new Error("manual mode button did not become active");
  }}

  elements["#u0"].value = "Alpha";
  await setScoutMode("auto");
  if (!elements["#u0"].readOnly || !elements["#map"].disabled ||
      !scoutModes[0].classList.contains("active")) {{
    throw new Error("automatic mode did not restore readonly controls");
  }}

  await setScoutMode("manual");
  if (elements["#u0"].value !== "Alpha") {{
    throw new Error("manual username was not restored after switching modes");
  }}
}})().catch(error => {{ console.error(error); process.exit(1); }});
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout



def test_running_button_cancels_and_unlocks_for_retry():
    script = f"""
const {{ setAnalysisBusy, runAnalysis }} = require({json.dumps(os.path.abspath(APP_JS))});

function element() {{
  const classes = new Set();
  return {{
    value: "", disabled: false, hidden: false, textContent: "",
    dataset: {{}}, attributes: {{}}, children: [],
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    replaceChildren(...children) {{ this.children = children; }}
  }};
}}

const run = element();
const status = element();
global.document = {{
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(selector) {{
    if (selector === "#run") return run;
    if (selector === "#status") return status;
    return null;
  }},
  querySelectorAll() {{ return []; }},
  createElement() {{ return element(); }}
}};

let releaseCancel;
const requests = [];
global.fetch = async (url) => {{
  requests.push(url);
  if (url === "/api/cancel") {{
    await new Promise(resolve => {{ releaseCancel = resolve; }});
    return {{ ok: true, status: 202, async json() {{ return {{ status: "cancelling" }}; }} }};
  }}
  if (url === "/api/5e/status") return {{
    ok: true, status: 200,
    async json() {{ return {{
      platform: "fivee", phase: "awaiting_confirmation",
      message: "分析已取消，可重新开始", analysis_busy: false,
      targets: [], team_options: []
    }}; }}
  }};
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  setAnalysisBusy(true, {{ cancellable: true }});
  if (run.disabled || run.textContent !== "取消分析" ||
      !run.classList.contains("cancel-action")) {{
    throw new Error("running task did not expose the cancel action");
  }}
  const task = runAnalysis();
  await new Promise(resolve => setImmediate(resolve));
  if (!run.disabled || run.textContent !== "正在取消…") {{
    throw new Error("cancel request did not enter a protected cancelling state");
  }}
  releaseCancel();
  await task;
  if (JSON.stringify(requests) !== JSON.stringify(["/api/cancel", "/api/5e/status"])) {{
    throw new Error(`wrong cancel requests: ${{JSON.stringify(requests)}}`);
  }}
  if (run.disabled || run.textContent !== "开始分析" ||
      run.classList.contains("cancel-action")) {{
    throw new Error("cancelled task did not unlock for retry");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_local_fivee_mode_click_is_saved_and_not_reverted_by_stale_status():
    script = f"""
const {{ wireControls }} = require({json.dumps(os.path.abspath(APP_JS))});

function button(mode) {{
  const classes = new Set(mode === "normal" ? ["active"] : []);
  return {{
    dataset: {{ analysisMode: mode }}, disabled: false, listeners: {{}}, attributes: {{}},
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener(name, handler) {{ this.listeners[name] = handler; }}
  }};
}}

const modes = [button("normal"), button("fast")];
const depth = {{ value: "2", disabled: false }};
const run = {{ disabled: false }};
global.document = {{
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  activeElement: null,
  querySelector(selector) {{
    if (selector === "#depth") return depth;
    if (selector === "#run") return run;
    return null;
  }},
  querySelectorAll(selector) {{
    if (selector === "[data-analysis-mode]") return modes;
    if (selector === "[data-playback-speed]" || selector === "[data-platform]" ||
        selector === "#fivee-team-choice button") return [];
    return [];
  }},
  addEventListener() {{}}
}};

let releaseConfig;
const requests = [];
global.fetch = async (url, options) => {{
  requests.push([url, options]);
  if (url !== "/api/5e/config") throw new Error(`unexpected URL: ${{url}}`);
  await new Promise(resolve => {{ releaseConfig = resolve; }});
  return {{ ok: true, status: 200, async json() {{ return {{ mode: "fast", max_demos: 2 }}; }} }};
}};

(async () => {{
  wireControls();
  modes[1].listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  if (!modes[1].classList.contains("active") || !modes[0].disabled || !modes[1].disabled) {{
    throw new Error("fast mode was not held while the server configuration was pending");
  }}
  if (requests.length !== 1) throw new Error(`mode click sent ${{requests.length}} requests`);
  const body = JSON.parse(requests[0][1].body);
  if (body.mode !== "fast" || body.max_demos !== 2) {{
    throw new Error(`wrong 5E configuration: ${{requests[0][1].body}}`);
  }}
  releaseConfig();
  await new Promise(resolve => setImmediate(resolve));
  if (!modes[1].classList.contains("active") || modes[0].classList.contains("active") ||
      modes.some(item => item.disabled)) {{
    throw new Error("confirmed fast mode did not stay selected and unlock");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_progress_card_calculates_parallel_progress_and_collapses_failures():
    script = f"""
const {{ renderAnalysisProgress }} = require({json.dumps(os.path.abspath(APP_JS))});

function element() {{
  return {{
    textContent: "", hidden: false, open: false, dataset: {{}},
    style: {{}}, attributes: {{}}, children: [],
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    replaceChildren(...children) {{ this.children = children; }}
  }};
}}
const elements = {{
  "#progress-panel": element(), "#progress-track": element(),
  "#progress-fill": element(), "#progress-count": element(),
  "#status": element()
}};
global.document = {{ querySelector(selector) {{ return elements[selector] || null; }} }};

renderAnalysisProgress({{
  status: "running", total_players: 5, message: "running",
  progress: [
    {{ id: "Alpha", step: 5, msg: "生成回放数据...", updated_at: 1 }},
    {{ id: "Bravo", step: 3, msg: "下载 demo 2/4...", updated_at: 2 }}
  ],
  results: [], failed: []
}}, true);

if (elements["#progress-fill"].style.width !== "28%" ||
    elements["#progress-count"].textContent !== "0/5 · 28%") {{
  throw new Error(`wrong overall progress: ${{JSON.stringify(elements)}}`);
}}
if (!elements["#status"].textContent.startsWith("Bravo · 下载 demo 2/4")) {{
  throw new Error(`latest step was not shown: ${{elements["#status"].textContent}}`);
}}
if (elements["#progress-track"].attributes["aria-valuenow"] !== "28" ||
    elements["#progress-panel"].dataset.state !== "running") {{
  throw new Error("progress accessibility/state was not updated");
}}

renderAnalysisProgress({{
  status: "running", total_players: 1, message: "running",
  progress: [
    {{ id: "Alpha", step: 3, msg: "下载 demo 0/6 · 50%...", updated_at: 3 }}
  ],
  results: [], failed: []
}}, true);
if (elements["#progress-fill"].style.width !== "43%") {{
  throw new Error(`byte progress was ignored: ${{elements["#progress-fill"].style.width}}`);
}}

renderAnalysisProgress({{
  status: "running", total_players: 2, message: "running",
  progress: [
    {{ id: "Missing", step: 6, msg: "5E 上未找到该玩家", updated_at: 4 }},
    {{ id: "Alpha", step: 3, msg: "下载 demo 0/6 · 20%...", updated_at: 5 }}
  ],
  results: [], failed: []
}}, true);
if (!elements["#progress-count"].textContent.startsWith("1/2 ·")) {{
  throw new Error(`finished failure was not counted: ${{elements["#progress-count"].textContent}}`);
}}
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_409_recovery_clears_stale_results_before_polling_other_tab():
    script = f"""
const {{ runAnalysis }} = require({json.dumps(os.path.abspath(APP_JS))});

function element(overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    value: "", disabled: false, hidden: false, children: [], textContent: "",
    attributes: {{}}, dataset: {{}},
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    appendChild(child) {{ this.children.push(child); }},
    replaceChildren(...children) {{ this.children = children; }},
  }}, overrides);
}}

const elements = {{
  "#map": element({{ value: "de_mirage" }}),
  "#depth": element({{ value: "2" }}),
  "#key": element({{ value: "test-key" }}),
  "#run": element(),
  "#u0": element({{ value: "Alpha" }}),
  "#u1": element(), "#u2": element(), "#u3": element(), "#u4": element(),
  "#status": element(), "#failed": element(),
  "#cards": element({{ children: [{{ stale: true }}] }}),
  "#view-switcher": element({{ children: [{{ stale: true }}] }}),
  "#view-toolbar": element(), "#pistol-legend": element({{ children: [{{ stale: true }}] }}),
  "#pistol": element(), "#empty-state": element({{ hidden: true }}),
  "#side-ct": element(), "#side-t": element(),
}};
const modeButtons = [element({{ dataset: {{ analysisMode: "normal" }} }}),
                     element({{ dataset: {{ analysisMode: "fast" }} }})];
global.document = {{
  activeElement: null,
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll(selector) {{
    return selector === "[data-analysis-mode]" ? modeButtons : [];
  }},
  createElement() {{ return element(); }},
}};

const requests = [];
global.fetch = async (url, options) => {{
  requests.push([url, options]);
  if (url === "/api/analyze") return {{
    ok: false, status: 409,
    async json() {{ return {{ error: "Analysis already running" }}; }}
  }};
  if (url === "/api/status") return {{
    ok: true, status: 200,
    async json() {{ return {{ status: "idle", message: "idle", results: [], failed: [] }}; }}
  }};
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  await runAnalysis();
  if (requests.length !== 2 || requests[0][0] !== "/api/analyze" ||
      requests[1][0] !== "/api/status") {{
    throw new Error(`409 recovery did not resume polling: ${{JSON.stringify(requests)}}`);
  }}
  if (!requests[0][1] || requests[0][1].headers.Authorization !== "Bearer test-key") {{
    throw new Error(`analysis request missed Bearer key: ${{JSON.stringify(requests)}}`);
  }}
  if (requests[1][1] && requests[1][1].headers &&
      requests[1][1].headers.Authorization) {{
    throw new Error(`public status request carried a key: ${{JSON.stringify(requests)}}`);
  }}
  const analyzeBody = JSON.parse(requests[0][1].body);
  if (Object.prototype.hasOwnProperty.call(analyzeBody, "key")) {{
    throw new Error("access key was duplicated into the analysis JSON body");
  }}
  if (elements["#cards"].children.length !== 0 ||
      elements["#view-switcher"].children.length !== 0 ||
      elements["#pistol-legend"].children.length !== 0) {{
    throw new Error("stale replay results survived 409 recovery");
  }}
  if (!elements["#view-switcher"].hidden || !elements["#view-toolbar"].hidden ||
      !elements["#pistol"].hidden || elements["#empty-state"].hidden) {{
    throw new Error("empty-state visibility was not restored during 409 recovery");
  }}
  if (elements["#run"].disabled || modeButtons.some(button => button.disabled)) {{
    throw new Error("controls stayed locked after recovered task was already idle");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_frontend_does_not_start_analysis_without_key():
    script = f"""
const {{ runAnalysis }} = require({json.dumps(os.path.abspath(APP_JS))});

function element(overrides = {{}}) {{
  return Object.assign({{
    value: "", disabled: false, textContent: "", children: [],
    replaceChildren(...children) {{ this.children = children; }}
  }}, overrides);
}}

const elements = {{
  "#map": element({{ value: "de_mirage" }}),
  "#depth": element({{ value: "2" }}),
  "#key": element({{ value: "" }}),
  "#run": element(),
  "#u0": element({{ value: "Alpha" }}),
  "#u1": element(), "#u2": element(), "#u3": element(), "#u4": element(),
  "#status": element()
}};
global.document = {{
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll() {{ return []; }}
}};

let fetchCount = 0;
global.fetch = async () => {{ fetchCount += 1; throw new Error("fetch must not run"); }};

(async () => {{
  await runAnalysis();
  if (fetchCount !== 0) throw new Error("a protected endpoint was called without a key");
  if (!elements["#status"].textContent.includes("请输入访问密钥")) {{
    throw new Error(`missing-key guidance was not shown: ${{elements["#status"].textContent}}`);
  }}
  if (elements["#run"].disabled) throw new Error("run button stayed disabled");
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_local_frontend_confirms_detected_fivee_match_without_access_key():
    script = f"""
const {{ runAnalysis }} = require({json.dumps(os.path.abspath(APP_JS))});

function element(overrides = {{}}) {{
  return Object.assign({{
    value: "", disabled: false, hidden: false, textContent: "", children: [],
    attributes: {{}}, classList: {{ toggle() {{}} }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    replaceChildren(...children) {{ this.children = children; }}
  }}, overrides);
}}

const elements = {{
  "#map": element({{ value: "de_mirage" }}),
  "#depth": element({{ value: "1" }}),
  "#run": element(),
  "#u0": element({{ value: "Alpha" }}),
  "#u1": element(), "#u2": element(), "#u3": element(), "#u4": element(),
  "#status": element(), "#failed": element()
}};
global.document = {{
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll() {{ return []; }},
  createElement() {{ return element(); }}
}};

const requests = [];
global.fetch = async (url, options) => {{
  requests.push([url, options]);
  if (url === "/api/5e/config") return {{
    ok: true, status: 200, async json() {{ return {{ max_demos: 1, mode: "normal" }}; }}
  }};
  if (url === "/api/5e/analyze") return {{
    ok: true, status: 200, async json() {{ return {{ status: "started" }}; }}
  }};
  if (url === "/api/5e/status") return {{
    ok: true, status: 200,
    async json() {{ return {{
      platform: "fivee", phase: "ready", message: "done",
      analysis_busy: false, targets: [], team_options: [],
      analysis: {{ status: "done", message: "done", results: [], failed: [] }}
    }}; }}
  }};
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  await runAnalysis();
  if (requests.length !== 3 || requests[0][0] !== "/api/5e/config" ||
      requests[1][0] !== "/api/5e/analyze" || requests[2][0] !== "/api/5e/status") {{
    throw new Error(`automatic 5E analysis did not start: ${{JSON.stringify(requests)}}`);
  }}
  const headers = requests[1][1] && requests[1][1].headers;
  if (headers && headers.Authorization) {{
    throw new Error("local analysis unexpectedly sent an Authorization header");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_entered_key_refreshes_public_analysis_without_sending_key():
    script = f"""
const {{ connectWithEnteredKey }} = require({json.dumps(os.path.abspath(APP_JS))});

function element(overrides = {{}}) {{
  return Object.assign({{
    value: "", disabled: false, textContent: "", children: [],
    replaceChildren(...children) {{ this.children = children; }}
  }}, overrides);
}}

const elements = {{
  "#key": element({{ value: "shared-secret" }}),
  "#status": element(), "#run": element(), "#failed": element()
}};
global.document = {{
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll() {{ return []; }}
}};

const requests = [];
global.fetch = async (url, options) => {{
  requests.push([url, options]);
  return {{
    ok: true, status: 200,
    async json() {{ return {{ status: "idle", message: "idle", results: [], failed: [] }}; }}
  }};
}};

(async () => {{
  await connectWithEnteredKey();
  if (requests.length !== 1 || requests[0][0] !== "/api/status") {{
    throw new Error(`key entry did not read status: ${{JSON.stringify(requests)}}`);
  }}
  if (requests[0][1] && requests[0][1].headers &&
      requests[0][1].headers.Authorization) {{
    throw new Error("public status request unexpectedly carried the entered key");
  }}
  if (elements["#status"].textContent !== "idle") {{
    throw new Error(`existing status was not shown: ${{elements["#status"].textContent}}`);
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_app_button_views_reset_and_replay_when_switching_players():
    script = f"""
const {{ registerReplayView, drawAll, wireControls }} = require({json.dumps(os.path.abspath(APP_JS))});

function element(id = "") {{
  const classes = new Set();
  return {{
    id, hidden: false, children: [], dataset: {{}}, attributes: {{}}, listeners: {{}},
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    style: {{ setProperty(name, value) {{ this[name] = value; }} }},
    appendChild(child) {{ this.children.push(child); }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener(name, handler) {{ this.listeners[name] = handler; }}
  }};
}}

const switcher = element("view-switcher");
const toolbar = element("view-toolbar");
toolbar.hidden = true;
const empty = element("empty-state");
const scrub = element("scrub");
scrub.value = "0";
const timeLabel = element("timelbl");
const playPause = element("playpause");
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "false" }} }},
  querySelector(selector) {{
    if (selector === "#view-switcher") return switcher;
    if (selector === "#view-toolbar") return toolbar;
    if (selector === "#empty-state") return empty;
    if (selector === "#scrub") return scrub;
    if (selector === "#timelbl") return timeLabel;
    if (selector === "#playpause") return playPause;
    return null;
  }},
  querySelectorAll() {{ return []; }},
  addEventListener() {{}},
  createElement() {{ return element(); }}
}};

const panels = Array.from({{length: 6}}, (_, index) =>
  element(index === 0 ? "pistol" : `buy-${{index}}`));
const draws = [[], [], [], [], [], []];
const players = draws.map((_, index) => ({{ drawAt(time) {{ draws[index].push(time); }} }}));

wireControls();
registerReplayView("pistol", "手枪局（全员）", panels[0], players[0], "#5d86ff");
registerReplayView("buy:one", "一号", panels[1], players[1], "#ef6aa8", "一号 购买局");
if (switcher.children.length !== 2) throw new Error("initial buttons were not registered");
if (switcher.children[1].textContent !== "一号" ||
    switcher.children[1].attributes["aria-label"] !== "一号 购买局") {{
  throw new Error("Buy suffix was not limited to the accessible label");
}}
if (panels[0].hidden || !panels[1].hidden) throw new Error("pistol was not the initial view");

scrub.listeners.input({{ target: {{ value: "750" }} }});
if (timeLabel.textContent !== "15.0 / 20.0s" || playPause.textContent !== "▶") {{
  throw new Error("test playback did not move to a paused nonzero time");
}}
switcher.children[1].listeners.click();
if (!panels[0].hidden || panels[1].hidden) throw new Error("Buy view did not activate");
if (switcher.children[0].attributes["aria-pressed"] !== "false" ||
    switcher.children[1].attributes["aria-pressed"] !== "true") {{
  throw new Error("button pressed state is inconsistent");
}}
if (scrub.value !== "750" || timeLabel.textContent !== "15.0 / 20.0s" ||
    playPause.textContent !== "▶" || draws[1][draws[1].length - 1] !== 15) {{
  throw new Error("switching players did not preserve playback timestamp and pause state");
}}

scrub.listeners.input({{ target: {{ value: "500" }} }});
switcher.children[1].listeners.click();
if (timeLabel.textContent !== "10.0 / 20.0s" || playPause.textContent !== "▶") {{
  throw new Error("clicking the already active player unexpectedly restarted playback");
}}

for (let index = 2; index <= 5; index += 1) {{
  registerReplayView(`buy:${{index}}`, `${{index}}号`, panels[index], players[index], "#55c8ff");
}}
if (switcher.children.length !== 6) throw new Error("five player buttons were not appended");
if (panels[1].hidden || panels.slice(2).some(panel => !panel.hidden)) {{
  throw new Error("later player stole the active view");
}}
registerReplayView("buy:5", "重复", panels[5], players[5]);
if (switcher.children.length !== 6) throw new Error("duplicate domain created another button");

const before = draws.map(values => values.length);
drawAll(7);
if (draws[0].length !== before[0] || draws[1].length !== before[1] + 1 ||
    draws.slice(2).some((values, index) => values.length !== before[index + 2])) {{
  throw new Error("hidden replay players were still drawn");
}}
if (!empty.hidden || switcher.hidden || toolbar.hidden) throw new Error("result navigation visibility is wrong");
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_prep_panel_offers_manual_map_only_for_ipc_pregame_without_map():
    script = """
const { renderPrepPanel } = require(__PREP_JS__);

function element(overrides = {}) {
  const node = {
    hidden: false, textContent: "", value: "", disabled: false,
    children: [], dataset: {}, listeners: {}, className: "", title: "",
    attributes: {}, style: { setProperty(name, value) { this[name] = value; } },
    replaceChildren(...nodes) { this.children = nodes; },
    appendChild(node) { this.children.push(node); },
    append(...nodes) { this.children.push(...nodes); },
    prepend(node) { this.children.unshift(node); },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    addEventListener(name, handler) { this.listeners[name] = handler; },
    get childElementCount() { return this.children.length; },
    getContext() {
      return {
        clearRect() {}, beginPath() {}, arc() {}, stroke() {},
        moveTo() {}, lineTo() {}, closePath() {}, fill() {}
      };
    }
  };
  return Object.assign(node, overrides);
}

const elements = {
  "#prep-panel": element({ hidden: true }),
  "#prep-teams": element(),
  "#prep-compare": element({ hidden: true }),
  "#prep-insights": element({ hidden: true }),
  "#prep-map": element(),
  "#prep-meta": element(),
  "#prep-coverage": element(),
  "#prep-map-picker": element({ hidden: true }),
  "#prep-map-select": element(),
  "#prep-map-start": element({ disabled: true }),
  "#empty-state": element({ hidden: false })
};
global.document = {
  querySelector(selector) { return elements[selector] || null; },
  querySelectorAll() { return []; },
  createElement() { return element(); }
};

const team = {
  side: 1, label: "ours", aggregates: {},
  players: [{
    nickname: "me", has_stats: false, score: null, adpr: null,
    season_rating: null, perfect_power: null, map_win_rate: null,
    map_total: null, map_sample_low: false, recent_results: [], radar: {},
    party: null, party_size: 1
  }]
};
renderPrepPanel({
  available: true, map: "", team_source: "ipc_pregame",
  stats_coverage: { with_stats: 0, total: 10 }, teams: [team]
}, { mapOptions: ["de_dust2", "de_mirage"] });

if (elements["#prep-map-picker"].hidden) throw new Error("map picker stayed hidden");
if (elements["#prep-map-select"].children.length !== 3) {
  throw new Error("expected placeholder + 2 map options");
}
if (elements["#prep-map-start"].disabled !== true) {
  throw new Error("start button must stay disabled before a map is selected");
}
const buttonBox = elements["#prep-map-picker"].children.find(
  (child) => child.id === "prep-map-buttons"
);
if (!buttonBox) throw new Error("quick map buttons were not created");
if (buttonBox.children.length !== 2) {
  throw new Error("expected one quick button per map");
}
if (buttonBox.children[0].dataset.prepMap !== "de_dust2" ||
    buttonBox.children[1].dataset.prepMap !== "de_mirage") {
  throw new Error("quick map buttons carry wrong map keys");
}
elements["#prep-map-select"].value = "de_dust2";
elements["#prep-map-select"].listeners.change();
if (elements["#prep-map-start"].disabled !== false) {
  throw new Error("start button did not unlock after selection");
}

renderPrepPanel({
  available: true, map: "de_dust2", team_source: "ipc_pregame",
  stats_coverage: { with_stats: 0, total: 10 }, teams: [team]
}, { mapOptions: ["de_dust2", "de_mirage"] });
if (!elements["#prep-map-picker"].hidden) {
  throw new Error("map picker must hide once the map is known");
}

renderPrepPanel({
  available: true, map: "", team_source: "spectator",
  stats_coverage: { with_stats: 0, total: 10 }, teams: [team]
}, { mapOptions: ["de_dust2", "de_mirage"] });
if (!elements["#prep-map-picker"].hidden) {
  throw new Error("map picker must only appear for IPC pre-game matches");
}
"""
    script = script.replace("__PREP_JS__", json.dumps(os.path.abspath(PREP_JS)))
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_manual_map_button_posts_to_pregame_map_and_starts_analysis():
    script = f"""
global.document = {{
  readyState: "loading",
  addEventListener() {{}},
  querySelector() {{ return null; }}
}};
const {{ handlePrepMapStart }} = require({json.dumps(os.path.abspath(APP_JS))});

const select = {{ value: "de_dust2" }};
const button = {{ disabled: false }};
const status = {{ textContent: "" }};
global.document = {{
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(selector) {{
    if (selector === "#prep-map-select") return select;
    if (selector === "#prep-map-start") return button;
    if (selector === "#status") return status;
    return null;
  }},
  querySelectorAll() {{ return []; }}
}};

const requests = [];
global.fetch = async (url, options) => {{
  requests.push([url, options]);
  return {{
    ok: true, status: 200,
    async json() {{ return {{ accepted: true, map: "de_dust2", start: true }}; }}
  }};
}};

(async () => {{
  await handlePrepMapStart();
  if (requests.length !== 1 || requests[0][0] !== "/api/pwa/pregame-map") {{
    throw new Error(`unexpected requests: ${{JSON.stringify(requests)}}`);
  }}
  const body = JSON.parse(requests[0][1].body);
  if (body.map !== "de_dust2" || body.start !== true) {{
    throw new Error(`wrong pregame-map body: ${{requests[0][1].body}}`);
  }}
  if (!status.textContent.includes("开始分析") || button.disabled) {{
    throw new Error("manual map action did not report progress/unlock");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_quick_map_button_applies_map_without_native_select():
    script = f"""
global.document = {{
  readyState: "loading",
  addEventListener() {{}},
  querySelector() {{ return null; }}
}};
const {{ applyPrepMap }} = require({json.dumps(os.path.abspath(APP_JS))});

const button = {{ disabled: false }};
const status = {{ textContent: "" }};
global.document = {{
  querySelector(selector) {{
    if (selector === "#prep-map-start") return button;
    if (selector === "#status") return status;
    return null;
  }},
  querySelectorAll() {{ return []; }}
}};

const requests = [];
global.fetch = async (url, options) => {{
  requests.push([url, options]);
  return {{
    ok: true, status: 200,
    async json() {{ return {{ accepted: true, map: "de_mirage", start: true }}; }}
  }};
}};

(async () => {{
  await applyPrepMap("de_mirage");
  if (requests.length !== 1 || requests[0][0] !== "/api/pwa/pregame-map") {{
    throw new Error(`unexpected requests: ${{JSON.stringify(requests)}}`);
  }}
  const body = JSON.parse(requests[0][1].body);
  if (body.map !== "de_mirage" || body.start !== true) {{
    throw new Error(`wrong quick-map body: ${{requests[0][1].body}}`);
  }}
  if (!status.textContent.includes("开始分析") || button.disabled) {{
    throw new Error("quick map action did not report progress/unlock");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_prep_panel_renders_both_teams_and_degrades_without_data():
    script = """
const { renderPrepPanel, buildPrepRow, prepSideLabel } = require(__PREP_JS__);

function element(overrides = {}) {
  const node = {
    hidden: false, textContent: "", title: "", className: "", children: [], dataset: {},
    width: 0, height: 0, attributes: {}, style: {},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    append(...nodes) { for (const item of nodes) this.children.push(item); },
    replaceChildren(...nodes) { this.children = nodes; },
    getContext() {
      return {
        clearRect() {}, beginPath() {}, arc() {}, stroke() {},
        moveTo() {}, lineTo() {}, closePath() {}, fill() {}
      };
    },
    get childElementCount() { return this.children.length; }
  };
  return Object.assign(node, overrides);
}

const elements = {
  "#prep-panel": element({ hidden: true }),
  "#prep-teams": element(),
  "#prep-compare": element({ hidden: true }),
  "#prep-insights": element({ hidden: true }),
  "#prep-map": element(),
  "#prep-meta": element(),
  "#prep-coverage": element(),
  "#empty-state": element({ hidden: false })
};
global.document = {
  querySelector(selector) { return elements[selector] || null; },
  querySelectorAll() { return []; },
  createElement() { return element(); }
};

const radar = { fire_power: { score: 65 }, marksmanship: { score: 50 }, first: { score: 70 } };
renderPrepPanel({
  available: true, map: "de_dust2", fresh: true, own_side: 1,
  stats_coverage: { with_stats: 3, total: 4 },
  teams: [
    { side: 1, label: "ours",
      aggregates: { avg_score: 2101, avg_adpr: 83, avg_season_rating: 1.09,
        avg_perfect_power: 3997, map_win_rate: 3 / 7, with_stats: 2, map_sample_low: 0 },
      players: [
        { nickname: "me", has_stats: true, score: 2101, adpr: 83, season_rating: 1.09,
          map_win_rate: 3 / 7, map_total: 7, map_sample_low: false,
          recent_results: ["win", "lose", "win"], radar, party: 1, party_size: 2 },
        { nickname: "mate", has_stats: true, score: 2101, adpr: 83, season_rating: 1.09,
          map_win_rate: 3 / 7, map_total: 7, map_sample_low: false,
          recent_results: ["lose"], radar, party: 1, party_size: 2 }
      ] },
    { side: 2, label: "theirs",
      aggregates: { avg_score: 1900, avg_adpr: 70, avg_season_rating: 0.95,
        avg_perfect_power: 3000, map_win_rate: 1 / 3, with_stats: 1, map_sample_low: 1 },
      players: [
        { nickname: "enemy", has_stats: false, score: null, adpr: null,
          season_rating: null, perfect_power: null, map_win_rate: null,
          map_total: null, map_sample_low: false, recent_results: [], radar: {},
          party: 2, party_size: 2 },
        { nickname: "enemy2", has_stats: true, score: 1900, adpr: 70, season_rating: 0.95,
          perfect_power: 3000, map_win_rate: 1 / 3, map_total: 2, map_sample_low: true,
          recent_results: ["lose"], radar, party: 2, party_size: 2 }
      ] }
  ]
});

if (elements["#prep-panel"].hidden) throw new Error("panel stayed hidden");
if (elements["#prep-map"].textContent !== "Dust2 · 炙热沙城 II") throw new Error("map label missing");
if (elements["#prep-meta"].textContent !== "") throw new Error("freshness should stay quiet when live");
if (elements["#prep-coverage"].textContent !== "已获取 3/4 人资料") throw new Error("coverage missing");
if (elements["#empty-state"].hidden !== true) throw new Error("empty state still visible");

const teams = elements["#prep-teams"].children;
if (teams.length !== 2) throw new Error(`expected 2 teams, got ${teams.length}`);
if (teams[0].dataset.label !== "ours" || teams[1].dataset.label !== "theirs") {
  throw new Error("team labels lost");
}

const oursRow = teams[0].children[1].children[0];
if (oursRow.dataset.hasStats !== "true") throw new Error("stats flag missing");
const oursBtn = oursRow.children[0];
const facts = oursBtn.children[1].children[1].textContent;
if (!facts.includes("2101 分") || !facts.includes("ADR 83")) throw new Error(`facts wrong: ${facts}`);
const rates = oursBtn.children[2].children;
if (!rates[0].textContent.includes("43%")) throw new Error(`map rate wrong: ${rates[0].textContent}`);
const formText = rates[1].children.map((dot) => dot.textContent).join("");
if (formText !== "胜负胜") throw new Error(`form wrong: ${formText}`);

const mateBadge = teams[0].children[1].children[1].children[0].children[1].children[0].children[1];
if (mateBadge.textContent !== "2人开黑") throw new Error(`party size missing: ${mateBadge.textContent}`);
if (!mateBadge.className.includes("prep-party-1")) throw new Error("party colour missing");

const solo = buildPrepRow({ nickname: "solo", has_stats: false, party: null, party_size: 1 });
const soloBadge = solo.children[0].children[1].children[0].children[1];
if (!soloBadge.hidden) throw new Error("solo player must not get a party badge");

if (prepSideLabel({ side: 2, label: "unknown" }) !== "B 队") {
  throw new Error("unknown side must fall back to a neutral label");
}
if (prepSideLabel({ side: 1, label: "theirs" }) !== "对方") {
  throw new Error("labelled side must use the friendly word");
}

const enemyRow = teams[1].children[1].children[0];
if (enemyRow.dataset.hasStats !== "false") throw new Error("missing stats flag on enemy");

const compare = elements["#prep-compare"];
if (compare.hidden) throw new Error("compare strip stayed hidden");
if (compare.children.length !== 3) throw new Error(`expected 3 compare rows, got ${compare.children.length}`);
const scoreRow = compare.children[0];
if (scoreRow.children[0].textContent !== "均分") throw new Error("compare label missing");
const track = scoreRow.children[1];
if (track.children[0].style.width !== "52.5%") throw new Error(`ours bar wrong: ${track.children[0].style.width}`);
if (track.children[1].style.width !== "47.5%") throw new Error(`theirs bar wrong: ${track.children[1].style.width}`);
if (scoreRow.children[2].textContent !== "2101 : 1900") {
  throw new Error(`compare values wrong: ${scoreRow.children[2].textContent}`);
}

const insights = elements["#prep-insights"];
if (insights.hidden) throw new Error("insights stayed hidden");
if (insights.children.length !== 3) throw new Error(`expected 3 insights, got ${insights.children.length}`);
const insightText = insights.children.map((item) => item.textContent).join("\\n");
if (!insightText.includes("对方开黑：enemy、enemy2（2人）")) throw new Error(`party insight wrong: ${insightText}`);
if (!insightText.includes("均分对比：我方 2101 vs 对方 1900（+201）")) throw new Error(`score insight wrong: ${insightText}`);
if (!insightText.includes("对方最高分：enemy2（1900）")) throw new Error(`top player insight wrong: ${insightText}`);

// Without a session the panel must not claim "对方" (D-2: never guess).
renderPrepPanel({
  available: true, map: "de_mirage", fresh: false,
  stats_coverage: { with_stats: 1, total: 2 },
  teams: [
    { side: 1, label: "unknown",
      aggregates: { avg_score: 2000, avg_adpr: null, avg_season_rating: null,
        avg_perfect_power: null, map_win_rate: null, with_stats: 1, map_sample_low: 0 },
      players: [{ nickname: "a", has_stats: true, score: 2000, party: null,
        party_size: 1, recent_results: [], radar: {} }] },
    { side: 2, label: "unknown",
      aggregates: { avg_score: 1900, avg_adpr: null, avg_season_rating: null,
        avg_perfect_power: null, map_win_rate: null, with_stats: 1, map_sample_low: 0 },
      players: [{ nickname: "b", has_stats: true, score: 1900, party: null,
        party_size: 1, recent_results: [], radar: {} }] }
  ]
});
const neutral = elements["#prep-insights"].children
  .map((item) => item.textContent).join("\\n");
if (!neutral.includes("B 队 1900")) throw new Error(`neutral label missing: ${neutral}`);
if (neutral.includes("对方")) throw new Error(`guessed a side: ${neutral}`);

renderPrepPanel(null);
if (!elements["#prep-panel"].hidden) throw new Error("panel did not hide without a match");
if (!compare.hidden) throw new Error("compare did not hide without a match");
if (!insights.hidden) throw new Error("insights did not hide without a match");
"""
    script = script.replace("__PREP_JS__", json.dumps(os.path.abspath(PREP_JS)))
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_prep_panel_renders_extended_metrics_and_integrates_with_view_switcher():
    script = """
const prepModule = require(__PREP_JS__);
Object.assign(global, prepModule);
const { applyPrepPanel, registerReplayView, activateReplayView } = require(__APP_JS__);

function element(id = "") {
  const classes = new Set();
  const node = {
    id, hidden: false, textContent: "", title: "", className: "", children: [],
    dataset: {}, width: 0, height: 0, attributes: {}, style: {
      setProperty(name, value) { this[name] = value; }
    },
    listeners: {},
    classList: {
      toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); },
      contains(name) { return classes.has(name); }
    },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    addEventListener(name, handler) { this.listeners[name] = handler; },
    append(...nodes) { for (const item of nodes) this.children.push(item); },
    appendChild(child) { this.children.push(child); },
    prepend(child) { this.children.unshift(child); },
    remove() { this.removed = true; },
    replaceChildren(...nodes) { this.children = nodes; },
    getContext() {
      return {
        clearRect() {}, beginPath() {}, arc() {}, stroke() {},
        moveTo() {}, lineTo() {}, closePath() {}, fill() {}
      };
    },
    get childElementCount() { return this.children.length; }
  };
  return node;
}

const elements = {
  "#prep-panel": element("prep-panel"),
  "#prep-teams": element("prep-teams"),
  "#prep-compare": element("prep-compare"),
  "#prep-insights": element("prep-insights"),
  "#prep-map": element("prep-map"),
  "#prep-meta": element("prep-meta"),
  "#prep-coverage": element("prep-coverage"),
  "#view-switcher": element("view-switcher"),
  "#view-toolbar": element("view-toolbar"),
  "#empty-state": element("empty-state"),
  ".view-side-controls": element("side-controls"),
  "#scrub": element("scrub"),
  "#timelbl": element("timelbl"),
  "#playpause": element("playpause"),
};
elements["#prep-panel"].hidden = true;
elements["#view-toolbar"].hidden = true;
elements["#view-switcher"].hidden = true;

global.document = {
  activeElement: null,
  body: { dataset: { localAnalysis: "true" } },
  querySelector(selector) { return elements[selector] || null; },
  querySelectorAll() { return []; },
  createElement() { return element(); },
  addEventListener() {}
};

const radar = { fire_power: { score: 72 }, marksmanship: { score: 66 }, first: { score: 70 } };
applyPrepPanel({
  available: true, map: "de_mirage", fresh: true, own_side: 1,
  stats_coverage: { with_stats: 2, total: 2 },
  teams: [
    {
      side: 1, label: "ours",
      aggregates: {
        avg_score: 2100, avg_adpr: 85, avg_recent_rating: 1.15, avg_season_rating: 1.09,
        avg_perfect_power: 3900, avg_recent_win_rate: 0.67, map_win_rate: 0.55,
        with_stats: 1, map_sample_low: 0
      },
      players: [{
        steam_id: "76561198348200662", nickname: "Alpha", has_stats: true,
        score: 2100, adpr: 85, recent_rating: 1.15, season_rating: 1.09,
        kills_per_round: 0.81, headshot_rate: 0.53,
        map_win_rate: 0.55, map_total: 11, map_sample_low: false,
        recent_win_rate: 0.67, recent_results: ["win", "lose", "win"],
        radar, party: null, party_size: 1
      }]
    },
    {
      side: 2, label: "theirs",
      aggregates: {
        avg_score: 1950, avg_adpr: 74, avg_recent_rating: 0.98, avg_season_rating: 0.96,
        avg_perfect_power: 3200, avg_recent_win_rate: 0.4, map_win_rate: 0.45,
        with_stats: 1, map_sample_low: 0
      },
      players: [{
        steam_id: "76561198123456789", nickname: "Bravo", has_stats: true,
        score: 1950, adpr: 74, recent_rating: 0.98, season_rating: 0.96,
        kills_per_round: 0.69, headshot_rate: 0.44,
        map_win_rate: 0.45, map_total: 10, map_sample_low: false,
        recent_win_rate: 0.4, recent_results: ["lose", "win"],
        radar, party: null, party_size: 1
      }]
    }
  ]
});

if (elements["#prep-panel"].hidden) throw new Error("prep panel must show before replays");
if (elements["#prep-compare"].children.length !== 3) {
  throw new Error(`expected 3 compare bars, got ${elements["#prep-compare"].children.length}`);
}
const rowCard = elements["#prep-teams"].children[0].children[1].children[0];
const rowBtn = rowCard.children[0];
const facts = rowBtn.children[1].children[1].textContent;
if (!facts.includes("2100 分") || !facts.includes("R 1.15") || !facts.includes("ADR 85")) {
  throw new Error(`main row metrics missing: ${facts}`);
}
const detailDrawer = rowCard.children[1];
if (!detailDrawer.hidden) throw new Error("detail drawer should start collapsed");
const formDots = rowBtn.children[2].children[1].children.map((dot) => dot.textContent).join("");
if (formDots !== "胜负胜") throw new Error(`recent form dots wrong: ${formDots}`);

// Now replay views arrive: "赛前情报" must appear first in #view-switcher and stay active.
const pistolPanel = element("pistol");
const draws = [];
registerReplayView("pistol", "手枪局（全员）", pistolPanel, { drawAt(t) { draws.push(t); } });
if (elements["#view-switcher"].children.length !== 2 ||
    elements["#view-switcher"].children[0].textContent !== "赛前情报") {
  throw new Error("prep tab was not prepended to #view-switcher");
}
if (elements["#prep-panel"].hidden || !pistolPanel.hidden) {
  throw new Error("prep tab did not stay visible when first replay arrived");
}
if (!elements[".view-side-controls"].hidden) {
  throw new Error("CT/T side controls should hide while prep tab is active");
}

// Switch to replay view -> prep hides, pistol shows, side controls show.
activateReplayView("pistol");
if (!elements["#prep-panel"].hidden || pistolPanel.hidden ||
    elements[".view-side-controls"].hidden) {
  throw new Error("switching to pistol tab did not toggle panel visibility");
}

// Match ends -> prep tab removed cleanly while replay remains visible.
applyPrepPanel(null);
if (elements["#view-switcher"].children[0].removed !== true || pistolPanel.hidden) {
  throw new Error("ending match did not cleanly remove prep tab");
}
"""
    script = (
        script
        .replace("__PREP_JS__", json.dumps(os.path.abspath(PREP_JS)))
        .replace("__APP_JS__", json.dumps(os.path.abspath(APP_JS)))
    )
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout




def test_pwa_auto_analyze_toggle_and_v2_encrypted_log_status():
    script = f"""
global.setTimeout = () => 0;
global.clearTimeout = () => {{}};
const {{ wireControls, setPlatform }} = require({json.dumps(os.path.abspath(APP_JS))});

function el(overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    value: "", checked: false, disabled: false, hidden: false, textContent: "",
    dataset: {{}}, attributes: {{}}, listeners: {{}}, children: [], style: {{}},
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener(name, handler) {{ this.listeners[name] = handler; }},
    replaceChildren(...nodes) {{ this.children = nodes; }},
  }}, overrides);
}}

const elements = {{
  "#depth": el({{ value: "4" }}),
  "#run": el(),
  "#status": el(),
  "#failed": el(),
  "#pwa-auto-analyze-row": el({{ hidden: true }}),
  "#pwa-auto-analyze": el({{ checked: false }}),
}};
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll() {{ return []; }},
  createElement() {{ return el(); }},
  addEventListener() {{}}
}};

const configBodies = [];
global.fetch = async (url, options = {{}}) => {{
  if (url === "/api/pwa/config") {{
    const body = JSON.parse(options.body);
    configBodies.push(body);
    return {{ ok: true, status: 200, async json() {{ return {{ ...body, busy: false }}; }} }};
  }}
  if (url === "/api/prep/current") {{
    return {{ ok: true, status: 200, async json() {{ return {{ available: false, teams: [] }}; }} }};
  }}
  if (url === "/api/pwa/status") {{
    return {{
      ok: true, status: 200,
      async json() {{ return {{
        platform: "perfectworld", phase: "waiting",
        message: "检测到新版完美加密日志（W1/L1），当前无法离线读取对局",
        auto_analyze: true,
        log: {{ unsupported_log_encryption: true }},
        signer: {{ ready: true, message: "完美平台组件已就绪" }},
        targets: [], results: [], failed: [], analysis_busy: false
      }}; }}
    }};
  }}
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  wireControls();
  await setPlatform("perfectworld");
  if (elements["#pwa-auto-analyze-row"].hidden) {{
    throw new Error("auto-analyze toggle stayed hidden in Perfect World auto mode");
  }}
  if (!elements["#pwa-auto-analyze"].checked) {{
    throw new Error("auto-analyze checkbox did not sync from server status");
  }}
  if (!elements["#status"].textContent.includes("W1/L1")) {{
    throw new Error(`encrypted log diagnostic was swallowed: ${{elements["#status"].textContent}}`);
  }}
  elements["#pwa-auto-analyze"].checked = false;
  elements["#pwa-auto-analyze"].listeners.change();
  await new Promise(resolve => setImmediate(resolve));
  const lastBody = configBodies[configBodies.length - 1];
  if (!lastBody || lastBody.auto_analyze !== false || lastBody.max_demos !== 4) {{
    throw new Error(`checkbox change did not persist auto_analyze: ${{JSON.stringify(configBodies)}}`);
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_fivee_prep_panel_and_auto_analyze_toggle():
    script = """
global.setTimeout = () => 0;
global.clearTimeout = () => {};
const prepModule = require(__PREP_JS__);
Object.assign(global, prepModule);
const { wireControls, applyPrepPanel, registerReplayView, activateReplayView } = require(__APP_JS__);

function el(id = "", overrides = {}) {
  const classes = new Set();
  return Object.assign({
    id, value: "", checked: false, disabled: false, hidden: false, textContent: "",
    title: "", className: "", dataset: {}, attributes: {}, listeners: {}, children: [],
    width: 0, height: 0,
    style: { setProperty(name, value) { this[name] = value; } },
    classList: {
      toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); },
      contains(name) { return classes.has(name); }
    },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    addEventListener(name, handler) { this.listeners[name] = handler; },
    append(...nodes) { for (const item of nodes) this.children.push(item); },
    appendChild(child) { this.children.push(child); },
    prepend(child) { this.children.unshift(child); },
    remove() { this.removed = true; },
    replaceChildren(...nodes) { this.children = nodes; },
    getContext() {
      return {
        clearRect() {}, beginPath() {}, arc() {}, stroke() {},
        moveTo() {}, lineTo() {}, closePath() {}, fill() {}
      };
    },
    get childElementCount() { return this.children.length; }
  }, overrides);
}

const elements = {
  "#depth": el("depth", { value: "5" }),
  "#run": el("run"),
  "#status": el("status"),
  "#failed": el("failed"),
  "#fivee-auto-analyze-row": el("fivee-auto-analyze-row", { hidden: true }),
  "#fivee-auto-analyze": el("fivee-auto-analyze", { checked: false }),
  "#prep-panel": el("prep-panel", { hidden: true }),
  "#prep-teams": el("prep-teams"),
  "#prep-compare": el("prep-compare", { hidden: true }),
  "#prep-insights": el("prep-insights", { hidden: true }),
  "#prep-map": el("prep-map"),
  "#prep-meta": el("prep-meta"),
  "#prep-coverage": el("prep-coverage"),
  "#view-switcher": el("view-switcher", { hidden: true }),
  "#view-toolbar": el("view-toolbar", { hidden: true }),
  "#empty-state": el("empty-state", { hidden: false }),
  ".view-side-controls": el("side-controls", { hidden: false }),
};
global.document = {
  activeElement: null,
  body: { dataset: { localAnalysis: "true" } },
  querySelector(selector) { return elements[selector] || null; },
  querySelectorAll() { return []; },
  createElement() { return el(); },
  addEventListener() {}
};

const configBodies = [];
global.fetch = async (url, options = {}) => {
  if (url === "/api/5e/config") {
    const body = JSON.parse(options.body);
    configBodies.push(body);
    return { ok: true, status: 200, async json() { return { ...body, busy: false }; } };
  }
  throw new Error(`unexpected URL: ${url}`);
};

(async () => {
  wireControls();
  if (elements["#fivee-auto-analyze-row"].hidden) {
    throw new Error("5E auto-analyze toggle stayed hidden in local 5E auto mode");
  }
  elements["#fivee-auto-analyze"].checked = true;
  elements["#fivee-auto-analyze"].listeners.change();
  await new Promise(resolve => setImmediate(resolve));
  if (configBodies.length !== 1 || configBodies[0].auto_analyze !== true || configBodies[0].max_demos !== 5) {
    throw new Error(`5E auto_analyze toggle did not POST config: ${JSON.stringify(configBodies)}`);
  }

  applyPrepPanel({
    available: true, source: "fivee", map: "de_mirage", fresh: true, own_side: 1,
    stats_coverage: { with_stats: 2, total: 2 },
    teams: [
      {
        side: 1, label: "ours",
        aggregates: { avg_score: 1850, avg_adpr: 82, avg_recent_rating: 1.12, avg_season_rating: 1.15, avg_kd: 1.28, avg_rws: 10.9, avg_recent_win_rate: 0.6, map_win_rate: 0.55 },
        players: [{
          nickname: "Me5E", steam_id: "76561198000000001", has_stats: true,
          score: 1850, adpr: 82, recent_rating: 1.12, season_rating: 1.15, kd: 1.28, we_avg: 10.9,
          map_win_rate: 0.55, map_total: 10, map_sample_low: false,
          recent_win_rate: 0.6, recent_results: ["win", "lose", "win"], party: 1, party_size: 2, radar: {}
        }]
      },
      {
        side: 2, label: "theirs",
        aggregates: { avg_score: 1790, avg_adpr: 75, avg_recent_rating: 1.01, avg_season_rating: 1.02, avg_kd: 1.05, avg_rws: 9.6, avg_recent_win_rate: 0.4, map_win_rate: 0.45 },
        players: [{
          nickname: "Enemy5E", steam_id: "76561198000000006", has_stats: true,
          score: 1790, adpr: 75, recent_rating: 1.01, season_rating: 1.02, kd: 1.05, we_avg: 9.6,
          map_win_rate: 0.45, map_total: 12, map_sample_low: false,
          recent_win_rate: 0.4, recent_results: ["lose", "win"], party: null, party_size: 1, radar: {}
        }]
      }
    ]
  });

  if (elements["#prep-meta"].textContent !== "") {
    throw new Error(`wrong 5E meta label: ${elements["#prep-meta"].textContent}`);
  }
  const facts = elements["#prep-teams"].children[0].children[1].children[0].children[0].children[1].children[1].textContent;
  if (!facts.includes("1850 分") || !facts.includes("R 1.12") || !facts.includes("ADR 82")) {
    throw new Error(`missing 5E stats in facts: ${facts}`);
  }
  const compareLabels = elements["#prep-compare"].children.map(item => item.children[0].textContent);
  if (!compareLabels.includes("均分") || !compareLabels.includes("ADR") || !compareLabels.includes("本图胜率")) {
    throw new Error(`missing expected compare bars: ${compareLabels.join(",")}`);
  }

  const pistolPanel = el("pistol", { hidden: true });
  registerReplayView("pistol", "手枪局（全员）", pistolPanel, { drawAt() {} }, "#5d86ff");
  if (elements["#view-switcher"].children[0].textContent !== "赛前情报") {
    throw new Error("5E prep tab was not inserted first in switcher");
  }
  activateReplayView("pistol");
  if (pistolPanel.hidden || !elements["#prep-panel"].hidden) {
    throw new Error("could not switch from 5E prep tab to pistol replay");
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    script = (
        script
        .replace("__PREP_JS__", json.dumps(os.path.abspath(PREP_JS)))
        .replace("__APP_JS__", json.dumps(os.path.abspath(APP_JS)))
    )
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout



def test_prep_panel_renders_unassigned_ten_players_before_team_split():
    script = """
const prepModule = require(__PREP_JS__);
Object.assign(global, prepModule);

function el(id = "", overrides = {}) {
  return Object.assign({
    id, hidden: false, textContent: "", title: "", className: "",
    dataset: {}, attributes: {}, children: [], width: 0, height: 0,
    style: {},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    append(...nodes) { for (const item of nodes) this.children.push(item); },
    replaceChildren(...nodes) { this.children = nodes; },
    getContext() { return null; }
  }, overrides);
}

const elements = {
  "#prep-panel": el("prep-panel", { hidden: true }),
  "#prep-map": el("prep-map"),
  "#prep-meta": el("prep-meta"),
  "#prep-coverage": el("prep-coverage"),
  "#prep-teams": el("prep-teams"),
  "#prep-compare": el("prep-compare"),
  "#prep-insights": el("prep-insights"),
  "#empty-state": el("empty-state"),
};
global.document = {
  querySelector(selector) { return elements[selector] || null; },
  createElement(tag) { return el(tag); },
};

const ok = renderPrepPanel({
  available: true,
  source: "perfectworld",
  fresh: true,
  map: "de_nuke",
  teams: [],
  stats_coverage: { with_stats: 10, total: 10 },
  unassigned: Array.from({ length: 10 }, (_, idx) => ({
    steam_id: `7656119810000000${idx}`,
    nickname: `Player${idx}`,
    has_stats: true,
    score: 2100 + idx,
    recent_rating: 1.15,
    kd: 1.32,
    recent_win_rate: 0.6,
    map_win_rate: 0.55,
    map_total: 10,
    map_sample_low: false,
    recent_results: ["win", "lose", "win"],
    radar: {},
    party: idx < 2 ? 1 : null,
    party_size: idx < 2 ? 2 : 1,
  })),
});

if (!ok) throw new Error("unassigned 10-player panel should render");
if (elements["#prep-panel"].hidden) throw new Error("prep panel stayed hidden");
if (elements["#prep-teams"].children.length !== 1) {
  throw new Error(`expected 1 unassigned group, got ${elements["#prep-teams"].children.length}`);
}
const group = elements["#prep-teams"].children[0];
if (group.dataset.label !== "unassigned") throw new Error("wrong unassigned label");
if (!group.children[0].children[0].textContent.includes("10 人")) {
  throw new Error(`unexpected header: ${group.children[0].children[0].textContent}`);
}
const firstRowFacts = group.children[1].children[0].children[0].children[1].children[1].textContent;
if (!firstRowFacts.includes("2100 分") || !firstRowFacts.includes("R 1.15")) {
  throw new Error(`missing stats on unassigned row: ${firstRowFacts}`);
}
if (!elements["#prep-compare"].hidden) throw new Error("compare should stay hidden before team split");
"""
    script = script.replace("__PREP_JS__", json.dumps(os.path.abspath(PREP_JS)))
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_pwa_verify_only_results_render_without_fetching_player_replays():
    script = f"""
global.setTimeout = () => 0;
global.clearTimeout = () => {{}};
const {{ wireControls, setPlatform }} = require({json.dumps(os.path.abspath(APP_JS))});

function el(overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    value: "", checked: false, disabled: false, hidden: false, textContent: "",
    src: "", dataset: {{}}, attributes: {{}}, listeners: {{}}, children: [], style: {{}},
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener(name, handler) {{ this.listeners[name] = handler; }},
    append(...nodes) {{ for (const item of nodes) this.children.push(item); }},
    appendChild(child) {{ this.children.push(child); }},
    replaceChildren(...nodes) {{ this.children = nodes; }},
  }}, overrides);
}}

const elements = {{
  "#depth": el({{ value: "3" }}),
  "#run": el(),
  "#status": el(),
  "#failed": el(),
  "#empty-state": el(),
  "#pwa-verify-only-row": el({{ hidden: true }}),
  "#pwa-verify-only": el({{ checked: false }}),
  "#pwa-verify-panel": el({{ hidden: true }}),
  "#pwa-auth-box": el({{ hidden: true }}),
  "#pwa-auth-status": el(),
  "#pwa-auth-action": el(),
  "#pwa-auth-qr": el({{ hidden: true }}),
}};
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll() {{ return []; }},
  createElement() {{ return el(); }},
  addEventListener() {{}}
}};

global.fetch = async (url, options = {{}}) => {{
  if (url === "/api/pwa/config") {{
    return {{ ok: true, status: 200, async json() {{ return {{ max_demos: 3, busy: false }}; }} }};
  }}
  if (url === "/api/prep/current") {{
    return {{ ok: true, status: 200, async json() {{ return {{ available: false, teams: [] }}; }} }};
  }}
  if (url === "/api/pwa/status") {{
    return {{
      ok: true, status: 200,
      async json() {{ return {{
        platform: "perfectworld",
        phase: "ready",
        map: "de_mirage",
        message: "Demo 校验完成（未下载）：1 人可用（2/2 个 Demo 可下载）",
        verify_only: true,
        verify_only_result: true,
        auth: {{ phase: "authenticated", authenticated: true, nickname: "Me", steam_id: "76561198100000000" }},
        signer: {{ ready: true, message: "完美平台组件已就绪" }},
        targets: [{{ username: "EnemyA" }}],
        results: [{{
          username: "EnemyA",
          steamid: "76561198100000005",
          domain: "pwa_76561198100000005",
          verify_only: true,
          demos_found: 2,
          demos_downloadable: 2,
          verified_demos: [{{ match_id: "9001", downloadable: true, content_length: 104857600, status_code: 206 }}],
        }}],
        failed: [],
        analysis_busy: false
      }}; }}
    }};
  }}
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  wireControls();
  await setPlatform("perfectworld");
  if (!elements["#pwa-verify-only"].checked) {{
    throw new Error("verify_only checkbox did not sync from status");
  }}
  if (!elements["#pwa-auth-status"].textContent.includes("Me")) {{
    throw new Error(`auth box did not sync nickname: ${{elements["#pwa-auth-status"].textContent}}`);
  }}
  if (elements["#pwa-verify-panel"].hidden || elements["#pwa-verify-panel"].children.length < 2) {{
    throw new Error("verify-only report panel did not render");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_replay_grenade_filter_empty_hint_and_legend_controls():
    script = f"""
global.Image = class FakeImage {{
  constructor() {{ this.complete = true; this.naturalWidth = 100; this.naturalHeight = 100; }}
  set src(v) {{ this._src = v; }}
}};
const {{ ReplayPlayer }} = require({json.dumps(os.path.abspath(REPLAY_JS))});
const drawnTexts = [];
const ctx = {{
  clearRect() {{}}, fillRect() {{}}, drawImage() {{}}, save() {{}}, restore() {{}},
  beginPath() {{}}, moveTo() {{}}, lineTo() {{}}, stroke() {{}}, arc() {{}}, fill() {{}},
  rect() {{}}, closePath() {{}}, translate() {{}}, rotate() {{}},
  measureText(text) {{ return {{ width: text.length * 10 }}; }},
  fillText(text) {{ drawnTexts.push(text); }}
}};
const canvas = {{ width: 400, height: 400, getContext() {{ return ctx; }} }};
const rounds = [
  {{
    side: "CT", rtype: "Buy", round_id: 1, playerKey: "p1",
    path: [[0, 0, 0], [5, 10, 10]],
    grenades: [
      {{ type: "smoke", throw_t: 1, land_t: 3, expire_t: 10, arc: [[1, 0, 0], [3, 5, 5]], land: [5, 5] }},
      {{ type: "flash", throw_t: 1, land_t: 3, expire_t: 3.5, arc: [[1, 0, 0], [3, 5, 5]], land: [5, 5] }}
    ]
  }},
  {{
    side: "CT", rtype: "Buy", round_id: 2, playerKey: "p2",
    path: [[0, 20, 20], [5, 30, 30]], grenades: []
  }}
];
const player = new ReplayPlayer(canvas, {{
  radar: "/maps/de_mirage/radar.png",
  transform: {{ pos_x: 0, pos_y: 100, scale: 1 }},
  rounds,
  side: "CT",
  rtype: "Buy"
}});
player.imgReady = true;

// Grenade filter: utility keeps smoke, skips flash; none skips all.
let drawnGrenades = [];
const origDrawNade = player._drawGrenade.bind(player);
player._drawGrenade = (g, t) => {{ drawnGrenades.push(g.type); origDrawNade(g, t); }};
player.setGrenadeFilter("utility");
if (player.grenadeFilter !== "utility") throw new Error("grenade filter did not update");

// Empty-side hint on T (no T rounds)
player.setFilter("T", "Buy");
player.drawAt(2);
if (!drawnTexts.some(t => t.includes("当前阵营（T）暂无常规局数据"))) {{
  throw new Error(`missing empty-side hint: ${{JSON.stringify(drawnTexts)}}`);
}}

// Solo & hide all hint
player.setFilter("CT", "Buy");
player.setSoloPlayer("p1");
if (player._rounds().length !== 1 || player._rounds()[0].playerKey !== "p1") {{
  throw new Error("solo player filter failed");
}}
player.setSoloPlayer("p1");
if (player._rounds().length !== 2) throw new Error("second solo call did not restore all");
player.setPlayerVisible("p1", false);
player.setPlayerVisible("p2", false);
player.drawAt(2);
if (!drawnTexts.some(t => t.includes("已隐藏全部玩家"))) {{
  throw new Error(`missing all-hidden hint: ${{JSON.stringify(drawnTexts)}}`);
}}
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_global_shortcuts_and_manual_bulk_paste():
    script = f"""
const {{
  registerReplayView, wireControls, handleGlobalKeydown, handleManualPaste
}} = require({json.dumps(os.path.abspath(APP_JS))});

function el(id = "", overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    id, hidden: false, value: "", textContent: "", disabled: false, readOnly: false,
    children: [], dataset: {{}}, attributes: {{}}, listeners: {{}},
    style: {{ setProperty(n, v) {{ this[n] = v; }} }},
    classList: {{
      toggle(n, en) {{ if (en) classes.add(n); else classes.delete(n); }},
      contains(n) {{ return classes.has(n); }}
    }},
    setAttribute(n, v) {{ this.attributes[n] = String(v); }},
    addEventListener(n, h) {{ this.listeners[n] = h; }},
    appendChild(c) {{ this.children.push(c); }},
    click() {{ if (this.listeners.click) this.listeners.click(); }}
  }}, overrides);
}}

const elements = {{
  "#view-switcher": el("view-switcher"),
  "#view-toolbar": el("view-toolbar"),
  "#empty-state": el("empty-state"),
  "#global-controls": el("global-controls", {{ hidden: true }}),
  "#scrub": el("scrub", {{ value: "0" }}),
  "#timelbl": el("timelbl"),
  "#playpause": el("playpause"),
  "#side-ct": el("side-ct"),
  "#side-t": el("side-t"),
  "#u0": el("u0"), "#u1": el("u1"), "#u2": el("u2"), "#u3": el("u3"), "#u4": el("u4")
}};
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(sel) {{ return elements[sel] || null; }},
  querySelectorAll() {{ return []; }},
  addEventListener() {{}},
  createElement() {{ return el(); }}
}};

const sides = [];
const draws = [];
const fakePlayer = {{
  setFilter(s) {{ sides.push(s); }},
  drawAt(t) {{ draws.push(t); }}
}};
const fakePlayer2 = {{
  setFilter(s) {{ sides.push(s); }},
  drawAt(t) {{ draws.push(t); }}
}};

wireControls();
registerReplayView("buy-all", "常规局（全员）", el("buy-all"), fakePlayer, "#5d86ff");
registerReplayView("pistol", "手枪局（全员）", el("pistol"), fakePlayer2, "#5d86ff");

if (elements["#global-controls"].hidden) {{
  throw new Error("global controls stayed hidden when replay view became active");
}}

// Space pauses playback
let prevented = false;
handleGlobalKeydown({{ key: " ", target: {{ tagName: "BODY" }}, preventDefault() {{ prevented = true; }} }});
if (!prevented || elements["#playpause"].textContent !== "▶") {{
  throw new Error("Space shortcut did not toggle pause");
}}

// ArrowRight steps +1s
handleGlobalKeydown({{ key: "ArrowRight", target: {{ tagName: "BODY" }}, preventDefault() {{}} }});
if (elements["#timelbl"].textContent !== "1.0 / 20.0s") {{
  throw new Error(`ArrowRight did not advance 1s: ${{elements["#timelbl"].textContent}}`);
}}

// 't' switches to T side
handleGlobalKeydown({{ key: "t", target: {{ tagName: "BODY" }} }});
if (!elements["#side-t"].classList.contains("active") ||
    elements["#side-t"].attributes["aria-pressed"] !== "true") {{
  throw new Error("T shortcut did not switch side");
}}

// '2' switches to second view
handleGlobalKeydown({{ key: "2", target: {{ tagName: "BODY" }} }});
if (!elements["#view-switcher"].children[1].classList.contains("active")) {{
  throw new Error("Number 2 shortcut did not switch to second view");
}}

// Ignored inside INPUT
handleGlobalKeydown({{ key: "c", target: {{ tagName: "INPUT" }} }});
if (!elements["#side-t"].classList.contains("active")) throw new Error("Shortcut fired inside INPUT");

// Multi-line paste populates u0..u2 in manual mode
for (const key of ["#u0", "#u1", "#u2", "#u3", "#u4"]) elements[key].readOnly = false;
let pastePrevented = false;
const ok = handleManualPaste({{
  clipboardData: {{ getData() {{ return "Alice\\nBob, Carol"; }} }},
  preventDefault() {{ pastePrevented = true; }}
}}, 0);
if (!ok || !pastePrevented || elements["#u0"].value !== "Alice" ||
    elements["#u1"].value !== "Bob" || elements["#u2"].value !== "Carol") {{
  throw new Error("bulk paste failed");
}}
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_progress_players_retry_payload_prefs_and_prep_share():
    script = f"""
const storage = new Map();
global.localStorage = {{
  getItem(k) {{ return storage.has(k) ? storage.get(k) : null; }},
  setItem(k, v) {{ storage.set(k, v); }}
}};
const prepMod = require(__PREP_JS__);
Object.assign(global, prepMod);
const {{
  renderAnalysisProgress, renderFailures, buildRetryFailedPayload,
  wireControls, setAnalysisMode, savePrefs, loadPrefs, friendlyStatusMessage
}} = require(__APP_JS__);

function el(id = "", overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    id, hidden: false, open: false, value: "", textContent: "", disabled: false,
    children: [], dataset: {{}}, attributes: {{}}, listeners: {{}}, style: {{}},
    classList: {{
      toggle(n, en) {{ if (en) classes.add(n); else classes.delete(n); }},
      contains(n) {{ return classes.has(n); }}
    }},
    setAttribute(n, v) {{ this.attributes[n] = String(v); }},
    addEventListener(n, h) {{ this.listeners[n] = h; }},
    append(...nodes) {{ for (const c of nodes) this.children.push(c); }},
    appendChild(c) {{ this.children.push(c); }},
    replaceChildren(...nodes) {{ this.children = nodes; }},
    getContext() {{ return null; }},
    get childElementCount() {{ return this.children.length; }}
  }}, overrides);
}}

const elements = {{
  "#progress-panel": el("progress-panel"),
  "#progress-toggle": el("progress-toggle"),
  "#progress-track": el("progress-track"),
  "#progress-fill": el("progress-fill"),
  "#progress-count": el("progress-count"),
  "#progress-players": el("progress-players", {{ hidden: true }}),
  "#status": el("status"),
  "#failure-details": el("failure-details", {{ hidden: true }}),
  "#failure-summary": el("failure-summary"),
  "#retry-failed": el("retry-failed", {{ hidden: true }}),
  "#failed": el("failed"),
  "#map": el("map", {{ value: "de_mirage" }}),
  "#depth": el("depth", {{ value: "4" }}),
}};
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(sel) {{ return elements[sel] || null; }},
  querySelectorAll() {{ return []; }},
  createElement(tag) {{ return el(tag); }},
  addEventListener() {{}}
}};

wireControls();
setAnalysisMode("fast", {{ persist: true }});
if (loadPrefs().analysisMode !== "fast") throw new Error("prefs did not persist analysisMode");

if (!friendlyStatusMessage("正在等待自动侦察端口").includes("等待连接")) {{
  throw new Error("friendlyStatusMessage did not soften technical jargon");
}}
if (!friendlyStatusMessage("新版日志 W1/L1 错误").includes("W1/L1")) {{
  throw new Error("friendlyStatusMessage stripped W1/L1 diagnostic");
}}

renderAnalysisProgress({{
  status: "running", total_players: 2, map: "de_mirage",
  progress: [
    {{ id: "P1", step: 6, msg: "完成", updated_at: 1 }},
    {{ id: "P2", step: 3, msg: "下载 1/2", updated_at: 2 }}
  ],
  results: [{{ username: "P1", domain: "d1" }}],
  failed: [{{ username: "P2", reason: "未找到" }}]
}}, true);
if (!elements["#status"].textContent.includes("已完成 1/2")) {{
  throw new Error(`partial-ready status missing: ${{elements["#status"].textContent}}`);
}}
elements["#progress-toggle"].listeners.click();
if (elements["#progress-players"].hidden || elements["#progress-players"].children.length !== 2) {{
  throw new Error("progress player expansion failed");
}}

// Failures & retry payload
const retry = buildRetryFailedPayload();
if (!retry || JSON.stringify(retry.usernames) !== '["P2"]') {{
  throw new Error(`wrong retry payload: ${{JSON.stringify(retry)}}`);
}}

// Prep expand survival + share brief
const expanded = new Set();
const prepData = {{
  available: true, map: "de_mirage", fresh: true,
  teams: [
    {{ side: 1, label: "ours", aggregates: {{ avg_score: 2000 }}, players: [] }},
    {{
      side: 2, label: "theirs", aggregates: {{ avg_score: 2100 }},
      players: [{{
        steam_id: "76561198000000009", nickname: "AWPer", has_stats: true,
        score: 2300, recent_rating: 1.25, map_win_rate: 0.65, map_total: 10,
        recent_results: ["win", "win"], party: 1, party_size: 2,
        radar: {{ fire_power: {{ score: 80 }}, marksmanship: {{ score: 82 }}, sniper: {{ score: 88 }} }}
      }}]
    }}
  ]
}};
const share = prepMod.buildPrepShareText(prepData);
if (!share.includes("Mirage · 荒漠迷城") || !share.includes("AWPer") || !share.includes("狙击手")) {{
  throw new Error(`share text incomplete: ${{share}}`);
}}
"""
    script = (
        script
        .replace("__PREP_JS__", json.dumps(os.path.abspath(PREP_JS)))
        .replace("__APP_JS__", json.dumps(os.path.abspath(APP_JS)))
    )
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout



def test_replay_pre_window_death_draws_x_and_no_live_dot():
    script = f"""
global.Image = class FakeImage {{
  constructor() {{ this.complete = true; this.naturalWidth = 100; this.naturalHeight = 100; }}
  set src(v) {{ this._src = v; }}
}};
const {{ ReplayPlayer, PLAYBACK_S, WINDOW_S }} = require({json.dumps(os.path.abspath(REPLAY_JS))});
if (PLAYBACK_S !== 10 || WINDOW_S !== 20) {{
  throw new Error(`PLAYBACK_S/WINDOW_S exports altered: ${{PLAYBACK_S}}/${{WINDOW_S}}`);
}}
const ops = {{ strokes: [], arcs: [], moves: [], lines: [] }};
const ctx = {{
  clearRect() {{}}, fillRect() {{}}, drawImage() {{}}, save() {{}}, restore() {{}},
  beginPath() {{}}, closePath() {{}}, fill() {{}}, translate() {{}}, rotate() {{}},
  moveTo(x, y) {{ ops.moves.push([x, y]); }},
  lineTo(x, y) {{ ops.lines.push([x, y]); }},
  stroke() {{ ops.strokes.push([ops.moves[ops.moves.length - 1], ops.lines[ops.lines.length - 1]]); }},
  arc(x, y, r) {{ ops.arcs.push([x, y, r]); }},
  fillText() {{}}
}};
const canvas = {{ width: 400, height: 400, getContext() {{ return ctx; }} }};

// Case 1: death_t < path[0][0] with explicit death_pos
const rounds1 = [{{
  side: "CT", rtype: "Buy", round_id: 1,
  death_t: 8.5,
  death_pos: [120, -40],
  path: [[15, 200, -100], [20, 200, -100]],
  grenades: []
}}];
const player1 = new ReplayPlayer(canvas, {{
  radar: "/maps/de_mirage/radar.png",
  transform: {{ pos_x: 0, pos_y: 100, scale: 1 }},
  rounds: rounds1,
  side: "CT",
  rtype: "Buy"
}});
player1.imgReady = true;
player1.drawAt(16);
if (ops.arcs.length !== 0) {{
  throw new Error(`pre-window death drew a live dot: ${{JSON.stringify(ops.arcs)}}`);
}}
if (ops.strokes.length !== 1) {{
  throw new Error(`pre-window death with death_pos did not draw X: ${{JSON.stringify(ops.strokes)}}`);
}}
const lastMove1 = ops.moves[ops.moves.length - 1];
const lastLine1 = ops.lines[ops.lines.length - 1];
const midX1 = (lastMove1[0] + lastLine1[0]) / 2;
const midY1 = (lastMove1[1] + lastLine1[1]) / 2;
if (Math.abs(midX1 - 120) > 0.01 || Math.abs(midY1 - 140) > 0.01) {{
  throw new Error(`death_pos X drawn at wrong coordinates: (${{midX1}}, ${{midY1}})`);
}}

// Case 2: death_t < path[0][0] without death_pos -> falls back to path[0]
ops.strokes.length = 0;
ops.arcs.length = 0;
ops.moves.length = 0;
ops.lines.length = 0;
const rounds2 = [{{
  side: "CT", rtype: "Buy", round_id: 2,
  death_t: 6.0,
  path: [[15, 50, 20], [25, 50, 20]],
  grenades: []
}}];
const player2 = new ReplayPlayer(canvas, {{
  radar: "/maps/de_mirage/radar.png",
  transform: {{ pos_x: 0, pos_y: 100, scale: 1 }},
  rounds: rounds2,
  side: "CT",
  rtype: "Buy"
}});
player2.imgReady = true;
player2.drawAt(20);
if (ops.arcs.length !== 0) {{
  throw new Error(`fallback pre-window death drew a live dot: ${{JSON.stringify(ops.arcs)}}`);
}}
if (ops.strokes.length !== 1) {{
  throw new Error("fallback pre-window death did not draw X");
}}
const lastMove2 = ops.moves[ops.moves.length - 1];
const lastLine2 = ops.lines[ops.lines.length - 1];
const midX2 = (lastMove2[0] + lastLine2[0]) / 2;
const midY2 = (lastMove2[1] + lastLine2[1]) / 2;
if (Math.abs(midX2 - 50) > 0.01 || Math.abs(midY2 - 80) > 0.01) {{
  throw new Error(`path[0] fallback X drawn at wrong coordinates: (${{midX2}}, ${{midY2}})`);
}}
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout



def test_custom_time_window_helpers_playback_bounds_and_summary():
    script = f"""
const storage = new Map();
global.localStorage = {{
  getItem(k) {{ return storage.has(k) ? storage.get(k) : null; }},
  setItem(k, v) {{ storage.set(k, v); }}
}};
const {{
  normalizeWindow, playbackElapsedDelta, currentGameTime,
  setActivePlaybackWindow, setConfiguredWindow, updateSettingsSummary,
  registerReplayView, handleGlobalKeydown, wireControls,
  setAnalysisMode, setPlatform, loadPrefs
}} = require({json.dumps(os.path.abspath(APP_JS))});

function el(id = "", overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    id, hidden: false, value: "", textContent: "", disabled: false, readOnly: false,
    children: [], dataset: {{}}, attributes: {{}}, listeners: {{}}, style: {{ setProperty(n, v) {{ this[n] = v; }} }},
    classList: {{
      toggle(n, en) {{ if (en) classes.add(n); else classes.delete(n); }},
      contains(n) {{ return classes.has(n); }}
    }},
    setAttribute(n, v) {{ this.attributes[n] = String(v); }},
    addEventListener(n, h) {{ this.listeners[n] = h; }},
    appendChild(c) {{ this.children.push(c); }},
    replaceChildren(...nodes) {{ this.children = nodes; }},
    click() {{ if (this.listeners.click) this.listeners.click(); }}
  }}, overrides);
}}

const presets = [
  el("p1", {{ dataset: {{ windowPreset: "0-20", windowStart: "0", windowEnd: "20" }} }}),
  el("p2", {{ dataset: {{ windowPreset: "0-40", windowStart: "0", windowEnd: "40" }} }}),
  el("p3", {{ dataset: {{ windowPreset: "15-45", windowStart: "15", windowEnd: "45" }} }}),
  el("p4", {{ dataset: {{ windowPreset: "0-90", windowStart: "0", windowEnd: "90" }} }}),
];
const elements = {{
  "#depth": el("depth", {{ value: "6" }}),
  "#window-start": el("window-start", {{ value: "0" }}),
  "#window-end": el("window-end", {{ value: "20" }}),
  "#window-error": el("window-error", {{ hidden: true }}),
  "#settings-summary": el("settings-summary"),
  "#view-switcher": el("view-switcher"),
  "#view-toolbar": el("view-toolbar"),
  "#empty-state": el("empty-state"),
  "#global-controls": el("global-controls", {{ hidden: true }}),
  "#scrub": el("scrub", {{ value: "0" }}),
  "#timelbl": el("timelbl"),
  "#playpause": el("playpause"),
  "#status": el("status"),
  "#failed": el("failed"),
  "#run": el("run"),
}};
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(sel) {{ return elements[sel] || null; }},
  querySelectorAll(sel) {{
    if (sel === "[data-window-preset]") return presets;
    return [];
  }},
  addEventListener() {{}},
  createElement(tag) {{ return el(tag); }}
}};
global.fetch = async (url) => {{
  if (url === "/api/status") {{
    return {{ ok: true, status: 200, async json() {{ return {{ status: "idle", platform: "localdemos", results: [], failed: [] }}; }} }};
  }}
  throw new Error(`unexpected URL: ${{url}}`);
}};

// 1. normalizeWindow validation
if (!normalizeWindow(0, 20).ok) throw new Error("default [0, 20] failed");
if (!normalizeWindow(15, 45).ok) throw new Error("[15, 45] failed");
if (normalizeWindow(-1, 20).ok) throw new Error("negative start accepted");
if (normalizeWindow(20, 20).ok) throw new Error("zero span accepted");
if (normalizeWindow(30, 10).ok) throw new Error("start > end accepted");
if (normalizeWindow(0, 116).ok) throw new Error("end > 115 accepted");
if (normalizeWindow("abc", 20).ok) throw new Error("NaN start accepted");

// 2. playbackElapsedDelta backward compatibility + custom spans
const defaultDeltas = [1, 2, 4].map(s => playbackElapsedDelta(1, s));
if (JSON.stringify(defaultDeltas) !== "[0.5,1,2]") {{
  throw new Error(`default deltas broken: ${{JSON.stringify(defaultDeltas)}}`);
}}
const custom40 = playbackElapsedDelta(1, 2, 0, 40);
if (Math.abs(custom40 - 0.5) > 1e-9) {{
  throw new Error(`expected 0.5 for [0,40] @ 2x, got ${{custom40}}`);
}}
const custom15_45 = playbackElapsedDelta(1, 2, 15, 45);
if (Math.abs(custom15_45 - (2 / 3)) > 1e-9) {{
  throw new Error(`expected 2/3 for [15,45] @ 2x, got ${{custom15_45}}`);
}}

// 3. Settings summary & persistence across 5E and localdemos
wireControls();
setAnalysisMode("fast");
setConfiguredWindow(0, 20, {{ persist: true }});
if (elements["#settings-summary"].textContent !== "6 场 · 0–20s · 快速") {{
  throw new Error(`unexpected 5E summary: ${{elements["#settings-summary"].textContent}}`);
}}
presets[2].listeners.click();
if (elements["#window-start"].value !== "15" || elements["#window-end"].value !== "45") {{
  throw new Error("preset 15-45 did not update inputs");
}}
if (elements["#settings-summary"].textContent !== "6 场 · 15–45s · 快速") {{
  throw new Error(`unexpected updated 5E summary: ${{elements["#settings-summary"].textContent}}`);
}}
const saved = loadPrefs();
if (saved.windowStartS !== 15 || saved.windowEndS !== 45) {{
  throw new Error(`window prefs not persisted: ${{JSON.stringify(saved)}}`);
}}

// 4. Active playback window, currentGameTime, timelbl, and ArrowLeft/ArrowRight clamping
const drawn = [];
registerReplayView("buy-all", "常规局（全员）", el("buy-all"), {{ drawAt(t) {{ drawn.push(t); }} }}, "#5d86ff");
setActivePlaybackWindow(15, 45);
if (Math.abs(currentGameTime() - 15) > 1e-9) {{
  throw new Error(`expected start gameTime 15, got ${{currentGameTime()}}`);
}}
if (elements["#timelbl"].textContent !== "15.0s / 15–45s") {{
  throw new Error(`wrong custom timelbl: ${{elements["#timelbl"].textContent}}`);
}}
handleGlobalKeydown({{ key: "ArrowLeft", target: {{ tagName: "BODY" }}, preventDefault() {{}} }});
if (Math.abs(currentGameTime() - 15) > 1e-9) {{
  throw new Error(`ArrowLeft went below activeWindowStart: ${{currentGameTime()}}`);
}}
handleGlobalKeydown({{ key: "ArrowRight", target: {{ tagName: "BODY" }}, preventDefault() {{}} }});
if (Math.abs(currentGameTime() - 16) > 1e-9 || elements["#timelbl"].textContent !== "16.0s / 15–45s") {{
  throw new Error(`ArrowRight did not advance to 16: ${{currentGameTime()}} / ${{elements["#timelbl"].textContent}}`);
}}
elements["#scrub"].listeners.input({{ target: {{ value: "1000" }} }});
if (Math.abs(currentGameTime() - 45) > 1e-9) {{
  throw new Error(`scrub 1000 did not reach 45s: ${{currentGameTime()}}`);
}}
handleGlobalKeydown({{ key: "ArrowRight", target: {{ tagName: "BODY" }}, preventDefault() {{}} }});
if (Math.abs(currentGameTime() - 45) > 1e-9) {{
  throw new Error(`ArrowRight exceeded activeWindowEnd: ${{currentGameTime()}}`);
}}

(async () => {{
  await setPlatform("localdemos");
  if (elements["#settings-summary"].textContent !== "15–45s") {{
    throw new Error(`unexpected localdemos summary: ${{elements["#settings-summary"].textContent}}`);
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout



def test_local_demos_platform_selection_run_gating_and_colors():
    script = f"""
global.setTimeout = () => 0;
global.clearTimeout = () => {{}};
const {{
  PLAYER_COLORS, wireControls, setPlatform, prepSupportedForActivePlatform,
  applyLocalDemoInspectResponse, selectLocalDemoPlayers,
  clearLocalDemoSession, runAnalysis, getLocalDemoState, setConfiguredWindow
}} = require({json.dumps(os.path.abspath(APP_JS))});

if (!Array.isArray(PLAYER_COLORS) || PLAYER_COLORS.length < 10) {{
  throw new Error(`expected >= 10 PLAYER_COLORS, got ${{PLAYER_COLORS && PLAYER_COLORS.length}}`);
}}
if (new Set(PLAYER_COLORS).size !== PLAYER_COLORS.length) {{
  throw new Error("PLAYER_COLORS contains duplicate entries");
}}

function el(id = "", overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    id, hidden: false, value: "", checked: false, disabled: false, textContent: "",
    title: "", className: "", children: [], dataset: {{}}, attributes: {{}}, listeners: {{}},
    style: {{ setProperty(n, v) {{ this[n] = v; }} }},
    classList: {{
      toggle(n, en) {{ if (en) classes.add(n); else classes.delete(n); }},
      contains(n) {{ return classes.has(n); }}
    }},
    setAttribute(n, v) {{ this.attributes[n] = String(v); }},
    addEventListener(n, h) {{ this.listeners[n] = h; }},
    append(...nodes) {{ for (const c of nodes) this.children.push(c); }},
    appendChild(c) {{ this.children.push(c); }},
    replaceChildren(...nodes) {{ this.children = nodes; }},
    get childElementCount() {{ return this.children.length; }}
  }}, overrides);
}}

const platformBtns = [
  el("platform-5e", {{ dataset: {{ platform: "5e" }} }}),
  el("platform-perfectworld", {{ dataset: {{ platform: "perfectworld" }} }}),
  el("platform-local-demos", {{ dataset: {{ platform: "localdemos" }} }}),
];
const fiveEOnly = [el("mode-group")];
const elements = {{
  ".scout-mode-picker": el("scout-mode-picker"),
  "#manual-form-section": el("manual-form-section"),
  "#depth-field": el("depth-field"),
  "#settings-clients-group": el("settings-clients-group"),
  "#local-demo-controls": el("local-demo-controls", {{ hidden: true }}),
  "#local-demo-dropzone": el("local-demo-dropzone"),
  "#local-demo-files": el("local-demo-files"),
  "#local-demo-status": el("local-demo-status", {{ hidden: true }}),
  "#local-demo-session-box": el("local-demo-session-box", {{ hidden: true }}),
  "#local-demo-map": el("local-demo-map", {{ hidden: true }}),
  "#local-demo-file-list": el("local-demo-file-list"),
  "#local-demo-players": el("local-demo-players"),
  "#local-demo-clear": el("local-demo-clear"),
  "#local-demo-select-all": el("local-demo-select-all"),
  "#local-demo-select-common": el("local-demo-select-common"),
  "#local-demo-select-none": el("local-demo-select-none"),
  "#prep-panel": el("prep-panel", {{ hidden: true }}),
  "#empty-state": el("empty-state"),
  "#empty-title": el("empty-title"),
  "#empty-hint": el("empty-hint"),
  "#run": el("run"),
  "#status": el("status"),
  "#failed": el("failed"),
  "#settings-summary": el("settings-summary"),
}};
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(sel) {{ return elements[sel] || null; }},
  querySelectorAll(sel) {{
    if (sel === "[data-platform]") return platformBtns;
    if (sel === "[data-five-e-only]") return fiveEOnly;
    return [];
  }},
  addEventListener() {{}},
  createElement(tag) {{ return el(tag); }}
}};

const requests = [];
global.fetch = async (url, options = {{}}) => {{
  requests.push([url, options]);
  if (url === "/api/status") {{
    return {{
      ok: true, status: 200,
      async json() {{
        return {{
          status: "done", platform: "5e", message: "5E stale",
          results: [{{ username: "Stale5E", domain: "stale_5e" }}],
          failed: [{{ username: "StaleFail", reason: "nope" }}]
        }};
      }}
    }};
  }}
  if (url === "/api/local-demos/analyze") {{
    return {{ ok: true, status: 200, async json() {{ return {{ status: "started" }}; }} }};
  }}
  if (url.startsWith("/api/local-demos/session/")) {{
    return {{ ok: true, status: 200, async json() {{ return {{ deleted: true }}; }} }};
  }}
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  wireControls();
  await setPlatform("localdemos");
  if (prepSupportedForActivePlatform()) {{
    throw new Error("prepSupportedForActivePlatform must be false for localdemos");
  }}
  if (elements["#local-demo-controls"].hidden) {{
    throw new Error("#local-demo-controls stayed hidden on localdemos platform");
  }}
  if (!elements[".scout-mode-picker"].hidden || !elements["#manual-form-section"].hidden ||
      !fiveEOnly[0].hidden || !elements["#depth-field"].hidden ||
      !elements["#settings-clients-group"].hidden) {{
    throw new Error("5E/PW controls were not hidden on localdemos platform");
  }}
  if (!elements["#run"].disabled) {{
    throw new Error("#run must be disabled before uploading local demos");
  }}
  if (elements["#failed"].children.length !== 0) {{
    throw new Error("stale 5E failures bled into localdemos tab");
  }}

  applyLocalDemoInspectResponse({{
    session_id: "sess_abc123",
    map: "de_dust2",
    files: [
      {{ name: "match1.dem", size_bytes: 157286400 }},
      {{ name: "match2.dem", size_bytes: 209715200 }}
    ],
    players: [
      {{ steamid: "76561198000000001", username: "CommonA", appearances: 2 }},
      {{ steamid: "76561198000000002", username: "CommonB", appearances: 2 }},
      {{ steamid: "76561198000000003", username: "OnceOnly", appearances: 1 }}
    ]
  }});
  if (elements["#local-demo-session-box"].hidden || elements["#local-demo-map"].hidden) {{
    throw new Error("session box or map badge stayed hidden after inspect");
  }}
  if (elements["#local-demo-file-list"].children.length !== 2) {{
    throw new Error("file list did not render 2 files");
  }}
  const state = getLocalDemoState();
  if (JSON.stringify(state.selected.sort()) !== JSON.stringify(["76561198000000001", "76561198000000002"])) {{
    throw new Error(`common players were not default-selected: ${{JSON.stringify(state.selected)}}`);
  }}
  if (elements["#run"].disabled) {{
    throw new Error("#run stayed disabled with valid session and checked players");
  }}

  selectLocalDemoPlayers("none");
  if (!elements["#run"].disabled || getLocalDemoState().selected.length !== 0) {{
    throw new Error("select none did not clear selection and disable #run");
  }}
  selectLocalDemoPlayers("all");
  if (elements["#run"].disabled || getLocalDemoState().selected.length !== 3) {{
    throw new Error("select all did not select all 3 players");
  }}
  selectLocalDemoPlayers("common");
  if (getLocalDemoState().selected.length !== 2) {{
    throw new Error("select common did not select 2 common players");
  }}

  setConfiguredWindow(15, 45);
  await runAnalysis();
  const analyzeReq = requests.find(r => r[0] === "/api/local-demos/analyze");
  if (!analyzeReq) throw new Error("POST /api/local-demos/analyze was not called");
  if (!analyzeReq[1].headers || analyzeReq[1].headers["X-CS-Scout-Request"] !== "1") {{
    throw new Error("missing X-CS-Scout-Request header on local-demos analyze");
  }}
  const analyzeBody = JSON.parse(analyzeReq[1].body);
  if (analyzeBody.session_id !== "sess_abc123" ||
      analyzeBody.window_start_s !== 15 || analyzeBody.window_end_s !== 45 ||
      analyzeBody.steamids.length !== 2) {{
    throw new Error(`wrong local-demos analyze body: ${{analyzeReq[1].body}}`);
  }}
  if (getLocalDemoState().sessionId !== "sess_abc123") {{
    throw new Error("local demo session was cleared prematurely after analyze");
  }}

  await clearLocalDemoSession();
  const deleteReq = requests.find(r => r[0] === "/api/local-demos/session/sess_abc123");
  if (!deleteReq || deleteReq[1].method !== "DELETE" ||
      deleteReq[1].headers["X-CS-Scout-Request"] !== "1") {{
    throw new Error("clearLocalDemoSession did not send authenticated DELETE");
  }}
  if (getLocalDemoState().sessionId !== "" || !elements["#run"].disabled) {{
    throw new Error("clearLocalDemoSession did not reset state and disable #run");
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout



def test_local_demos_multimap_selector_and_round_count_sort():
    script = f"""
global.setTimeout = () => 0;
global.clearTimeout = () => {{}};
const {{
  wireControls, setPlatform, applyLocalDemoInspectResponse,
  selectLocalDemoMap, runAnalysis, getLocalDemoState
}} = require({json.dumps(os.path.abspath(APP_JS))});

function el(id = "", overrides = {{}}) {{
  const classes = new Set();
  return Object.assign({{
    id, hidden: false, value: "", checked: false, disabled: false, textContent: "",
    title: "", className: "", children: [], dataset: {{}}, attributes: {{}}, listeners: {{}},
    style: {{ setProperty(n, v) {{ this[n] = v; }} }},
    classList: {{
      toggle(n, en) {{ if (en) classes.add(n); else classes.delete(n); }},
      contains(n) {{ return classes.has(n); }}
    }},
    setAttribute(n, v) {{ this.attributes[n] = String(v); }},
    addEventListener(n, h) {{ this.listeners[n] = h; }},
    append(...nodes) {{ for (const c of nodes) this.children.push(c); }},
    appendChild(c) {{ this.children.push(c); }},
    replaceChildren(...nodes) {{ this.children = nodes; }},
    get childElementCount() {{ return this.children.length; }}
  }}, overrides);
}}

const elements = {{
  "#local-demo-controls": el("local-demo-controls", {{ hidden: true }}),
  "#local-demo-status": el("local-demo-status", {{ hidden: true }}),
  "#local-demo-session-box": el("local-demo-session-box", {{ hidden: true }}),
  "#local-demo-map": el("local-demo-map", {{ hidden: true }}),
  "#local-demo-map-select": el("local-demo-map-select", {{ hidden: true }}),
  "#local-demo-file-list": el("local-demo-file-list"),
  "#local-demo-players": el("local-demo-players"),
  "#local-demo-clear": el("local-demo-clear"),
  "#local-demo-select-all": el("local-demo-select-all"),
  "#local-demo-select-common": el("local-demo-select-common"),
  "#local-demo-select-none": el("local-demo-select-none"),
  "#run": el("run"),
  "#status": el("status"),
  "#failed": el("failed"),
  "#settings-summary": el("settings-summary"),
}};
global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(sel) {{ return elements[sel] || null; }},
  querySelectorAll() {{ return []; }},
  addEventListener() {{}},
  createElement(tag) {{ return el(tag); }}
}};

const requests = [];
global.fetch = async (url, options = {{}}) => {{
  requests.push([url, options]);
  if (url === "/api/status") {{
    return {{ ok: true, status: 200, async json() {{ return {{ status: "idle", platform: "localdemos", results: [], failed: [] }}; }} }};
  }}
  if (url === "/api/local-demos/analyze") {{
    return {{ ok: true, status: 200, async json() {{ return {{ status: "started" }}; }} }};
  }}
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  wireControls();
  await setPlatform("localdemos");

  // Multi-map inspect response with intentionally unsorted players to test defensive sorting
  applyLocalDemoInspectResponse({{
    session_id: "sess_multi",
    map: "de_dust2",
    total_files: 3,
    maps: [
      {{
        map: "de_dust2",
        files: [
          {{ name: "d2_a.dem", size_bytes: 150000000, rounds: 24 }},
          {{ name: "d2_b.dem", size_bytes: 160000000, rounds: 20 }}
        ],
        players: [
          {{ steamid: "p_low", username: "LowRounds", rounds: 18, appearances: 1 }},
          {{ steamid: "p_top", username: "TopRounds", rounds: 44, appearances: 2 }},
          {{ steamid: "p_mid", username: "MidRounds", rounds: 30, appearances: 2 }}
        ]
      }},
      {{
        map: "de_mirage",
        files: [
          {{ name: "mir_1.dem", size_bytes: 170000000, rounds: 22 }}
        ],
        players: [
          {{ steamid: "m_b", username: "MirB", rounds: 10, appearances: 1 }},
          {{ steamid: "m_a", username: "MirA", rounds: 22, appearances: 1 }}
        ]
      }}
    ]
  }});

  if (!elements["#local-demo-map"].hidden || elements["#local-demo-map-select"].hidden) {{
    throw new Error("multi-map inspect should show #local-demo-map-select and hide #local-demo-map");
  }}
  if (elements["#local-demo-map-select"].children.length !== 2) {{
    throw new Error("expected 2 map options in #local-demo-map-select");
  }}
  const d2Order = getLocalDemoState().players.map(p => p.username);
  if (JSON.stringify(d2Order) !== JSON.stringify(["TopRounds", "MidRounds", "LowRounds"])) {{
    throw new Error(`dust2 players not sorted by rounds desc: ${{JSON.stringify(d2Order)}}`);
  }}
  const firstBadge = elements["#local-demo-players"].children[0].children[2].textContent;
  if (firstBadge !== "44 局 · 2/2") {{
    throw new Error(`wrong multi-demo round badge: ${{firstBadge}}`);
  }}

  // Switch to de_mirage via select change event
  elements["#local-demo-map-select"].value = "de_mirage";
  elements["#local-demo-map-select"].listeners.change({{ target: elements["#local-demo-map-select"] }});
  if (getLocalDemoState().map !== "de_mirage") {{
    throw new Error("map select change did not switch active map to de_mirage");
  }}
  if (elements["#local-demo-file-list"].children.length !== 1) {{
    throw new Error("switching map did not update file list");
  }}
  const mirOrder = getLocalDemoState().players.map(p => p.username);
  if (JSON.stringify(mirOrder) !== JSON.stringify(["MirA", "MirB"])) {{
    throw new Error(`mirage players not sorted by rounds desc: ${{JSON.stringify(mirOrder)}}`);
  }}
  const mirBadge = elements["#local-demo-players"].children[0].children[2].textContent;
  if (mirBadge !== "22 局") {{
    throw new Error(`wrong single-demo round badge: ${{mirBadge}}`);
  }}

  // Analyze posts selected map alongside session_id & steamids
  await runAnalysis();
  const analyzeReq = requests.find(r => r[0] === "/api/local-demos/analyze");
  if (!analyzeReq) throw new Error("POST /api/local-demos/analyze not called");
  const body = JSON.parse(analyzeReq[1].body);
  if (body.session_id !== "sess_multi" || body.map !== "de_mirage" || body.steamids.length !== 2) {{
    throw new Error(`wrong multi-map analyze payload: ${{analyzeReq[1].body}}`);
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_fivee_connection_guide_retry_and_status_dedup():
    script = f"""
const {{ wireControls, poll }} = require({json.dumps(os.path.abspath(APP_JS))});

function el(id, extra = {{}}) {{
  const classes = new Set();
  return {{
    id, value: "", textContent: "", hidden: false, disabled: false, checked: false,
    dataset: {{}}, listeners: {{}}, attributes: {{}}, children: [],
    classList: {{
      toggle(name, enabled) {{ if (enabled) classes.add(name); else classes.delete(name); }},
      contains(name) {{ return classes.has(name); }}
    }},
    setAttribute(name, value) {{ this.attributes[name] = String(value); }},
    addEventListener(name, handler) {{ this.listeners[name] = handler; }},
    replaceChildren(...items) {{ this.children = items; }},
    ...extra
  }};
}}

const elements = {{
  "#depth": el("depth", {{ value: "6" }}),
  "#run": el("run"),
  "#status": el("status"),
  "#failed": el("failed"),
  "#fivee-component": el("fivee-component", {{ hidden: true }}),
  "#fivee-component-status": el("fivee-component-status"),
  "#fivee-select-executable": el("fivee-select-executable"),
  "#connection-guide": el("connection-guide", {{ hidden: true }}),
  "#connection-guide-text": el("connection-guide-text"),
  "#connection-guide-retry": el("connection-guide-retry", {{ hidden: true }}),
  "#connection-guide-manual": el("connection-guide-manual"),
  "#empty-title": el("empty-title")
}};

global.document = {{
  activeElement: null,
  body: {{ dataset: {{ localAnalysis: "true" }} }},
  querySelector(selector) {{ return elements[selector] || null; }},
  querySelectorAll() {{ return []; }},
  createElement() {{ return el(); }},
  addEventListener() {{}}
}};

let statusPayload = {{
  platform: "fivee",
  phase: "manual",
  connection_code: "launch_cancelled",
  message: "未确认 5E 管理员权限，可重试启动或切换手动模式",
  manual_fallback: true,
  needs_executable: false,
  executable_found: true,
  mode: "fast",
  max_demos: 6
}};
const configCalls = [];
global.fetch = async (url, options = {{}}) => {{
  if (url === "/api/5e/status") {{
    return {{ ok: true, status: 200, async json() {{ return statusPayload; }} }};
  }}
  if (url === "/api/5e/config") {{
    const body = JSON.parse(options.body);
    configCalls.push(body);
    return {{ ok: true, status: 200, async json() {{ return {{ ...body, busy: false }}; }} }};
  }}
  throw new Error(`unexpected URL: ${{url}}`);
}};

(async () => {{
  wireControls();
  await poll(0);
  if (!elements["#fivee-component"].hidden) {{
    throw new Error("#fivee-component should stay hidden when needs_executable is false");
  }}
  if (elements["#connection-guide"].hidden) {{
    throw new Error("#connection-guide should be visible on launch_cancelled");
  }}
  if (elements["#connection-guide-retry"].hidden) {{
    throw new Error("#connection-guide-retry should be visible on launch_cancelled");
  }}
  if (elements["#status"].textContent === elements["#connection-guide-text"].textContent) {{
    throw new Error("footer #status should not duplicate the full #connection-guide banner text");
  }}
  if (elements["#status"].textContent !== "未确认 5E 启动权限") {{
    throw new Error(`unexpected concise status: ${{elements["#status"].textContent}}`);
  }}

  // Clicking retry sends retry_launch: true
  statusPayload = {{
    ...statusPayload,
    phase: "connecting",
    connection_code: "launching",
    message: "正在启动 5E，请确认 Windows 权限提示…",
    manual_fallback: false
  }};
  elements["#connection-guide-retry"].listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  if (configCalls.length !== 1 || configCalls[0].retry_launch !== true) {{
    throw new Error(`retry button should POST retry_launch=true: ${{JSON.stringify(configCalls)}}`);
  }}

  // Running client without CDP shows running-client message and hides retry button
  statusPayload = {{
    ...statusPayload,
    phase: "manual",
    connection_code: "client_running_without_cdp",
    message: "5E 已启动但未开放自动侦察，请完全退出 5E；CS-Scout 随后会自动启动它",
    manual_fallback: true,
    needs_executable: false
  }};
  await poll(0);
  if (elements["#connection-guide"].hidden) {{
    throw new Error("#connection-guide should be visible on client_running_without_cdp");
  }}
  if (!elements["#connection-guide-retry"].hidden) {{
    throw new Error("#connection-guide-retry should be hidden when 5E is already running");
  }}
  if (!elements["#connection-guide-text"].textContent.includes("完全退出 5E")) {{
    throw new Error(`unexpected running-client guide text: ${{elements["#connection-guide-text"].textContent}}`);
  }}
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout


