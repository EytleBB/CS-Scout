"""Real-time diagnostic monitor for live 5E testing.

Watches CS-Scout's local server, 5E CDP targets, pre-match 10-player stats,
and automatic Demo download/parsing progress, while recording a sanitized
timeline log and JSONL trace for post-mortem debugging if any step fails.

Usage (from repo root):
  1. Monitor an already-running local CS-Scout server:
       python tools/watch_5e_live.py

  2. Launch local CS-Scout AND monitor it in one terminal:
       python tools/watch_5e_live.py --launch

  3. Tail an existing server log file alongside API polling:
       python tools/watch_5e_live.py --log-file path/to/server.log
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "server"

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]{8,}")
_STEAM_ID_RE = re.compile(r"^765\d{14}$")
_NOISY_POLL_LOG_RE = re.compile(
    r'"GET /(?:readyz|api/5e/status|api/prep/current(?:\?[^"]*)?) HTTP/1\.1" 200\b'
)


def is_noisy_poll_log(line: str) -> bool:
    return "[werkzeug]" in line and bool(_NOISY_POLL_LOG_RE.search(line))


def sanitize_text(value: object) -> str:
    text = str(value or "")
    text = _BEARER_RE.sub("Bearer <REDACTED>", text)
    text = _JWT_RE.sub("<REDACTED_JWT>", text)
    return text


def sanitize_url(url: object) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return "<invalid-url>"
    if not parts.scheme or not parts.netloc:
        return sanitize_text(url.split("?", 1)[0].split("#", 1)[0])
    # Strip query string and fragment to avoid logging tokens in URL params.
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def default_diagnostics_dir() -> Path:
    local_app_data = os.getenv("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "CS-Scout" / "diagnostics"
    return Path.home() / "AppData" / "Local" / "CS-Scout" / "diagnostics"


def fmt_num(value: object, digits: int = 2) -> str:
    if value is None or isinstance(value, bool):
        return "-"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def fmt_pct(value: object) -> str:
    if value is None or isinstance(value, bool):
        return "-"
    try:
        return f"{round(float(value) * 100)}%"
    except (TypeError, ValueError):
        return "-"


def summarize_captured_payload(item: dict[str, Any]) -> dict[str, Any]:
    req = item.get("request_body")
    resp = item.get("response_body")
    req_uuids = 0
    if isinstance(req, dict):
        for key in ("uuids", "user"):
            if isinstance(req.get(key), list):
                req_uuids = len(req[key])
                break
    resp_code = resp.get("code") if isinstance(resp, dict) else None
    resp_data = resp.get("data") if isinstance(resp, dict) else None
    if isinstance(resp_data, dict):
        data_size = len(resp_data)
    elif isinstance(resp_data, list):
        data_size = len(resp_data)
    else:
        data_size = 0
    return {
        "kind": str(item.get("kind") or ""),
        "url": sanitize_url(item.get("url")),
        "match_code": str(item.get("match_code") or ""),
        "req_uuids": req_uuids,
        "resp_code": resp_code,
        "data_size": data_size,
        "captured_at": item.get("captured_at"),
    }


def summarize_prep(prep: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    teams = prep.get("teams") if isinstance(prep.get("teams"), list) else []
    players = [
        player
        for team in teams
        if isinstance(team, dict)
        for player in (team.get("players") or [])
        if isinstance(player, dict)
    ]
    total = len(players)
    metric_counts = {
        "nickname": sum(1 for p in players if p.get("nickname")),
        "steam_id": sum(1 for p in players if _STEAM_ID_RE.match(str(p.get("steam_id") or ""))),
        "elo": sum(1 for p in players if p.get("score") is not None),
        "recent_rating": sum(1 for p in players if p.get("recent_rating") is not None),
        "season_rating": sum(1 for p in players if p.get("season_rating") is not None),
        "kd": sum(1 for p in players if p.get("kd") is not None),
        "adr": sum(1 for p in players if p.get("adpr") is not None),
        "rws": sum(1 for p in players if p.get("we_avg") is not None),
        "map_win_rate": sum(1 for p in players if p.get("map_win_rate") is not None),
        "recent_win_rate": sum(1 for p in players if p.get("recent_win_rate") is not None),
        "recent_results": sum(1 for p in players if p.get("recent_results")),
    }
    summary = {
        "available": bool(prep.get("available")),
        "source": prep.get("source"),
        "fresh": prep.get("fresh"),
        "match_id": prep.get("match_id"),
        "map": prep.get("map"),
        "own_side": prep.get("own_side"),
        "total_players": total,
        "with_stats": (prep.get("stats_coverage") or {}).get("with_stats", 0),
        "metrics": metric_counts,
    }

    lines = [
        f"  [PREP] match={prep.get('match_id') or '-'} map={prep.get('map') or '未知'} "
        f"own_side={prep.get('own_side')} fresh={prep.get('fresh')} "
        f"coverage={summary['with_stats']}/{total}",
        "  [PREP 字段覆盖] " + " ".join(f"{k}={v}/{total}" for k, v in metric_counts.items()),
    ]
    for team in teams:
        if not isinstance(team, dict):
            continue
        label = team.get("label") or f"side-{team.get('side')}"
        agg = team.get("aggregates") or {}
        lines.append(
            f"    -- 队伍 side={team.get('side')} ({label}) "
            f"avgELO={fmt_num(agg.get('avg_score'), 0)} "
            f"avgR={fmt_num(agg.get('avg_season_rating') or agg.get('avg_recent_rating'))} "
            f"avgKD={fmt_num(agg.get('avg_kd'))} "
            f"avgADR={fmt_num(agg.get('avg_adpr'), 1)} "
            f"avgRWS={fmt_num(agg.get('avg_rws'))} "
            f"mapWR={fmt_pct(agg.get('map_win_rate'))} "
            f"recentWR={fmt_pct(agg.get('avg_recent_win_rate'))}"
        )
        for p in team.get("players") or []:
            if not isinstance(p, dict):
                continue
            party = f" [{p['party_size']}黑]" if (p.get("party_size") or 1) >= 2 else ""
            recent_form = "".join(
                "W" if r == "win" else ("L" if r == "lose" else "D")
                for r in (p.get("recent_results") or [])[:5]
            ) or "-"
            lines.append(
                f"       {(p.get('nickname') or '未知'):<16} "
                f"SID={str(p.get('steam_id') or '-'):<17}{party} "
                f"ELO={str(p.get('score') if p.get('score') is not None else '-'):<5} "
                f"近R={fmt_num(p.get('recent_rating')):<5} "
                f"赛R={fmt_num(p.get('season_rating')):<5} "
                f"KD={fmt_num(p.get('kd')):<5} "
                f"ADR={fmt_num(p.get('adpr'), 1):<5} "
                f"RWS={fmt_num(p.get('we_avg')):<5} "
                f"图胜={fmt_pct(p.get('map_win_rate'))}({p.get('map_total') if p.get('map_total') is not None else '-'}) "
                f"近胜={fmt_pct(p.get('recent_win_rate'))}[{recent_form}]"
            )
    return summary, lines


class LiveFiveEMonitor:
    """Polls local CS-Scout + CDP endpoints and records sanitized diagnostic events."""

    def __init__(
        self,
        *,
        base_url: str,
        cdp_port: int,
        interval: float,
        diag_dir: Path,
        log_file: Path | None = None,
        verbose_http: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cdp_port = int(cdp_port)
        self.interval = max(0.3, float(interval))
        self.diag_dir = diag_dir
        self.diag_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.text_log_path = self.diag_dir / f"5e-live-{stamp}.log"
        self.jsonl_path = self.diag_dir / f"5e-live-{stamp}.jsonl"
        self.external_log_file = log_file
        self.verbose_http = bool(verbose_http)

        self._session = requests.Session()
        # Loopback-only monitor must never route 127.0.0.1 through a system HTTP proxy.
        self._session.trust_env = False
        self._stop = threading.Event()
        self._write_lock = threading.Lock()
        self._text_handle = self.text_log_path.open("a", encoding="utf-8", buffering=1)
        self._jsonl_handle = self.jsonl_path.open("a", encoding="utf-8", buffering=1)

        self._last_server_ok: bool | None = None
        self._last_ready: dict[str, Any] | None = None
        self._last_cdp_sig: Any = None
        self._last_state_sig: Any = None
        self._last_capture_sig: Any = None
        self._seen_capture_keys: set[tuple[Any, ...]] = set()
        self._last_prep_sig: str = ""
        self._last_analysis_sig: Any = None
        self._last_progress_by_idx: dict[int, tuple[Any, Any, Any]] = {}
        self._checked_domains: dict[str, dict[str, Any]] = {}
        self._last_failed_sig: str = ""

        self.milestones: dict[str, dict[str, Any]] = {
            "1_server_ready": {"status": "PENDING", "detail": "等待本地服务响应 /readyz"},
            "2_cdp_connected": {"status": "PENDING", "detail": "等待 5E CDP 端口连接"},
            "3_match_detected": {"status": "PENDING", "detail": "等待 5E 匹配成功"},
            "4_roster_and_map": {"status": "PENDING", "detail": "等待 10 人名单与地图确认"},
            "5_prep_stats": {"status": "PENDING", "detail": "等待 10 人赛前数据 (ELO/Rating/KD/胜率)"},
            "6_demo_analysis": {"status": "PENDING", "detail": "等待自动/手动下载解析 5 名对手 Demo"},
            "7_replay_payloads": {"status": "PENDING", "detail": "等待验证对手开局轨迹回放 JSON"},
        }

    def close(self) -> None:
        self._stop.set()
        with self._write_lock:
            for handle in (self._text_handle, self._jsonl_handle):
                try:
                    handle.close()
                except OSError:
                    pass

    def emit(self, tag: str, message: str, *, event: dict[str, Any] | None = None) -> None:
        now = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        clean_msg = sanitize_text(message)
        line = f"[{now}] [{tag}] {clean_msg}"
        with self._write_lock:
            print(line, flush=True)
            self._text_handle.write(line + "\n")
            if event is not None:
                record = {
                    "ts": time.time(),
                    "time": now,
                    "tag": tag,
                    "message": clean_msg,
                    "data": event,
                }
                self._jsonl_handle.write(
                    sanitize_text(json.dumps(record, ensure_ascii=False)) + "\n"
                )

    def _set_milestone(self, key: str, status: str, detail: str) -> None:
        current = self.milestones.get(key)
        if current and current["status"] == status and current["detail"] == detail:
            return
        self.milestones[key] = {"status": status, "detail": detail}

    def _get_json(self, url: str, *, timeout: float = 2.0) -> tuple[int | None, Any, str]:
        try:
            resp = self._session.get(url, timeout=timeout)
            try:
                body = resp.json()
            except ValueError:
                body = resp.text[:300]
            return resp.status_code, body, ""
        except Exception as exc:
            return None, None, f"{type(exc).__name__}: {exc}"

    def _poll_readyz(self) -> bool:
        code, body, err = self._get_json(f"{self.base_url}/readyz")
        if code is None:
            if self._last_server_ok is not False:
                self._last_server_ok = False
                self.emit("SERVER", f"无法连接 {self.base_url} ({err})", event={"error": err})
                self._set_milestone("1_server_ready", "FAIL", f"无法连接 {self.base_url}")
            return False
        if self._last_server_ok is not True:
            self._last_server_ok = True
            self.emit("SERVER", f"已连接本地服务 {self.base_url}")
        if body != self._last_ready:
            self._last_ready = body
            if code == 200 and isinstance(body, dict) and body.get("status") == "ready":
                self.emit("READYZ", f"服务就绪: {body.get('checks')}", event={"readyz": body})
                self._set_milestone("1_server_ready", "PASS", "服务与 8 张地图资源就绪")
            else:
                self.emit("READYZ", f"服务未就绪 HTTP {code}: {body}", event={"code": code, "body": body})
                self._set_milestone("1_server_ready", "FAIL", f"HTTP {code}: {body}")
        return True

    def _poll_cdp_targets(self, cdp_port: int) -> None:
        code, body, err = self._get_json(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.2)
        if code != 200 or not isinstance(body, list):
            sig = ("down", cdp_port, code, err.split(":", 1)[0])
            if sig != self._last_cdp_sig:
                self._last_cdp_sig = sig
                self.emit(
                    "CDP",
                    f"127.0.0.1:{cdp_port}/json/list 未监听或不可读 ({err or f'HTTP {code}'})",
                    event={"port": cdp_port, "listening": False},
                )
            return

        targets = []
        for item in body:
            if not isinstance(item, dict):
                continue
            targets.append({
                "type": str(item.get("type") or ""),
                "url": sanitize_url(item.get("url")),
                "has_ws": bool(item.get("webSocketDebuggerUrl")),
            })
        sig = ("up", cdp_port, tuple((t["type"], t["url"], t["has_ws"]) for t in targets))
        if sig != self._last_cdp_sig:
            self._last_cdp_sig = sig
            page_urls = [t["url"] for t in targets if t["type"] in {"page", "webview"} and t["url"]]
            self.emit(
                "CDP",
                f"127.0.0.1:{cdp_port} 已监听，目标 {len(targets)} 个；页面={page_urls or ['(无)']}",
                event={"port": cdp_port, "targets": targets},
            )

    def _poll_fivee_status(self) -> None:
        code, status, err = self._get_json(f"{self.base_url}/api/5e/status")
        if code != 200 or not isinstance(status, dict):
            self.emit(
                "5E-API",
                f"读取 /api/5e/status 失败 (HTTP {code}): {err or status}",
                event={"code": code, "error": err},
            )
            return

        reported_port = status.get("cdp_port")
        if isinstance(reported_port, int) and 1 <= reported_port <= 65535:
            self.cdp_port = reported_port
        self._poll_cdp_targets(self.cdp_port)

        phase = str(status.get("phase") or "")
        conn_code = str(status.get("connection_code") or "")
        message = str(status.get("message") or "")
        last_error = str(status.get("last_error") or "")
        match_id = status.get("current_match_id")
        map_name = status.get("map")
        needs_map = bool(status.get("needs_map"))
        targets = status.get("targets") if isinstance(status.get("targets"), list) else []
        team_options = status.get("team_options") if isinstance(status.get("team_options"), list) else []

        state_sig = (
            phase,
            conn_code,
            message,
            last_error,
            status.get("cdp_listening"),
            status.get("client_running"),
            status.get("auto_analyze"),
            status.get("max_demos"),
            status.get("mode"),
            match_id,
            map_name,
            needs_map,
            status.get("identity_confirmed"),
            status.get("identity_source"),
            len(targets),
            len(team_options),
        )
        if state_sig != self._last_state_sig:
            self._last_state_sig = state_sig
            self.emit(
                "5E-STATE",
                f"phase={phase} conn={conn_code} cdp={status.get('cdp_listening')} "
                f"client={status.get('client_running')} auto={status.get('auto_analyze')} "
                f"depth={status.get('max_demos')} mode={status.get('mode')} "
                f"match={match_id or '-'} map={map_name or '-'} "
                f"id_src={status.get('identity_source') or '-'} targets={len(targets)} "
                f"msg={message}" + (f" | err={last_error}" if last_error else ""),
                event={
                    "phase": phase,
                    "connection_code": conn_code,
                    "cdp_listening": status.get("cdp_listening"),
                    "client_running": status.get("client_running"),
                    "auto_analyze": status.get("auto_analyze"),
                    "max_demos": status.get("max_demos"),
                    "mode": status.get("mode"),
                    "match_id": match_id,
                    "map": map_name,
                    "needs_map": needs_map,
                    "identity_confirmed": status.get("identity_confirmed"),
                    "identity_source": status.get("identity_source"),
                    "message": message,
                    "last_error": last_error,
                    "targets": [
                        {
                            "username": t.get("username"),
                            "domain": t.get("domain"),
                            "steamid": t.get("steamid"),
                        }
                        for t in targets
                        if isinstance(t, dict)
                    ],
                },
            )
            if targets:
                names = ", ".join(
                    f"{t.get('username')}({t.get('domain')}/{t.get('steamid')})"
                    for t in targets
                    if isinstance(t, dict)
                )
                self.emit("TARGETS", f"已锁定 5 名对手: {names}")
            elif team_options:
                self.emit("TEAM-PICK", "无法自动确认本人，请在页面左侧点击『这是我的队伍』")

        # Update milestones 2, 3, 4.
        if conn_code == "connected" or status.get("cdp_listening"):
            self._set_milestone("2_cdp_connected", "PASS", f"5E CDP 端口 {self.cdp_port} 已连接监听")
        elif conn_code in {"client_running_without_cdp", "launch_failed", "launch_timeout", "websocket_failed"}:
            self._set_milestone("2_cdp_connected", "FAIL", f"{conn_code}: {message}")

        if match_id:
            self._set_milestone("3_match_detected", "PASS", f"已捕获对局 match_id={match_id}")
        if phase in {"awaiting_confirmation", "analyzing", "ready"} and len(targets) == 5:
            if map_name:
                self._set_milestone(
                    "4_roster_and_map",
                    "PASS",
                    f"10 人名单与地图 {map_name} 已确认（本人来源: {status.get('identity_source')}）",
                )
            else:
                self._set_milestone("4_roster_and_map", "WARN", "已识别 10 人名单，但未自动读出地图（needs_map=True）")
        elif phase == "awaiting_team_selection":
            self._set_milestone("4_roster_and_map", "WARN", "已识别 10 人，等待用户在界面选择本方队伍")
        elif phase == "error":
            self._set_milestone("4_roster_and_map", "FAIL", message)

        # Capture stats & newly captured payloads.
        capture = status.get("capture")
        if isinstance(capture, dict) and capture != self._last_capture_sig:
            self._last_capture_sig = dict(capture)
            warn = " [WATCHDOG WARNING: 多次网络请求均未命中白名单!]" if capture.get("watchdog_warning") else ""
            self.emit(
                "CAPTURE",
                f"captured={capture.get('captured', 0)} ignored={capture.get('ignored', 0)} "
                f"failed={capture.get('failed', 0)} pending={capture.get('pending', 0)} "
                f"aborted={capture.get('aborted', 0)}{warn}",
                event={"capture": capture},
            )
        captured_payloads = status.get("captured_payloads")
        if isinstance(captured_payloads, list):
            for raw in captured_payloads:
                if not isinstance(raw, dict):
                    continue
                summary = summarize_captured_payload(raw)
                dedup_key = (
                    summary["kind"],
                    summary["url"],
                    summary["captured_at"],
                    summary["req_uuids"],
                    summary["data_size"],
                )
                if dedup_key in self._seen_capture_keys:
                    continue
                self._seen_capture_keys.add(dedup_key)
                self.emit(
                    "HTTP-CAP",
                    f"kind={summary['kind']} uuids={summary['req_uuids']} "
                    f"code={summary['resp_code']} items={summary['data_size']} "
                    f"url={summary['url']}"
                    + (f" match={summary['match_code']}" if summary["match_code"] else ""),
                    event=summary,
                )

        # Pre-match 10-player panel.
        prep = status.get("prep")
        if not isinstance(prep, dict):
            p_code, p_body, _ = self._get_json(f"{self.base_url}/api/prep/current?platform=5e")
            if p_code == 200 and isinstance(p_body, dict):
                prep = p_body
        if isinstance(prep, dict) and prep.get("available"):
            prep_summary, prep_lines = summarize_prep(prep)
            prep_sig = json.dumps(prep_summary, sort_keys=True, ensure_ascii=False)
            if prep_sig != self._last_prep_sig:
                self._last_prep_sig = prep_sig
                self.emit("PREP", "\n".join(prep_lines), event={"prep_summary": prep_summary})
                metrics = prep_summary["metrics"]
                total = prep_summary["total_players"]
                has_core = metrics["nickname"] == total and (
                    metrics["elo"] > 0 or metrics["season_rating"] > 0 or metrics["recent_rating"] > 0
                )
                if has_core and metrics["kd"] > 0 and metrics["recent_win_rate"] > 0:
                    self._set_milestone(
                        "5_prep_stats",
                        "PASS",
                        f"10 人数据就绪 (ELO={metrics['elo']}/{total}, "
                        f"R={max(metrics['recent_rating'], metrics['season_rating'])}/{total}, "
                        f"KD={metrics['kd']}/{total}, 近胜={metrics['recent_win_rate']}/{total})",
                    )
                elif has_core:
                    self._set_milestone(
                        "5_prep_stats",
                        "WARN",
                        f"基础数据已出，部分字段仍在补全或缺失 "
                        f"(KD={metrics['kd']}/{total}, 近胜={metrics['recent_win_rate']}/{total})",
                    )
                else:
                    self._set_milestone("5_prep_stats", "WARN", "已建面板，等待平台统计字段补全")

        # Analysis progress & results.
        analysis = status.get("analysis")
        if isinstance(analysis, dict):
            self._handle_analysis(analysis)

    def _handle_analysis(self, analysis: dict[str, Any]) -> None:
        a_status = str(analysis.get("status") or "")
        a_msg = str(analysis.get("message") or "")
        a_map = str(analysis.get("map") or "")
        a_mode = str(analysis.get("mode") or "")
        a_depth = analysis.get("max_demos")
        results = analysis.get("results") if isinstance(analysis.get("results"), list) else []
        failed = analysis.get("failed") if isinstance(analysis.get("failed"), list) else []
        progress = analysis.get("progress") if isinstance(analysis.get("progress"), list) else []

        sig = (a_status, a_msg, a_map, a_mode, a_depth, len(results), len(failed))
        if sig != self._last_analysis_sig:
            self._last_analysis_sig = sig
            self.emit(
                "ANALYSIS",
                f"status={a_status} map={a_map} mode={a_mode} max_demos={a_depth} "
                f"ok={len(results)}/{analysis.get('total_players', 0)} failed={len(failed)} | {a_msg}",
                event={
                    "status": a_status,
                    "map": a_map,
                    "mode": a_mode,
                    "max_demos": a_depth,
                    "ok": len(results),
                    "failed": len(failed),
                    "message": a_msg,
                },
            )

        for item in progress:
            if not isinstance(item, dict):
                continue
            idx = int(item.get("index", -1))
            psig = (item.get("id"), item.get("step"), item.get("msg"))
            if self._last_progress_by_idx.get(idx) != psig:
                self._last_progress_by_idx[idx] = psig
                self.emit(
                    "DEMO-STEP",
                    f"[{idx + 1}/{item.get('total', '?')}] {item.get('id')} "
                    f"(step {item.get('step')}): {item.get('msg')}",
                )

        failed_sig = json.dumps(failed, sort_keys=True, ensure_ascii=False)
        if failed and failed_sig != self._last_failed_sig:
            self._last_failed_sig = failed_sig
            for entry in failed:
                if isinstance(entry, dict):
                    self.emit(
                        "DEMO-FAIL",
                        f"{entry.get('username')}: {entry.get('reason')}",
                        event=entry,
                    )

        for res in results:
            if not isinstance(res, dict):
                continue
            domain = str(res.get("domain") or "")
            if not domain or domain in self._checked_domains:
                continue
            self._verify_player_replay(domain, res)

        if a_status == "running":
            self._set_milestone(
                "6_demo_analysis",
                "RUNNING",
                f"下载/解析进行中: {len(results)}/{analysis.get('total_players', 0)} ({a_msg})",
            )
        elif a_status == "done":
            if results:
                self._set_milestone(
                    "6_demo_analysis",
                    "PASS" if not failed else "WARN",
                    f"完成 {len(results)} 位，失败 {len(failed)} 位 ({a_msg})",
                )
            else:
                self._set_milestone("6_demo_analysis", "FAIL", f"0 位成功，失败 {len(failed)} 位 ({a_msg})")
        elif a_status in {"error", "cancelled"}:
            self._set_milestone("6_demo_analysis", "FAIL", f"{a_status}: {a_msg}")

    def _verify_player_replay(self, domain: str, summary: dict[str, Any]) -> None:
        code, payload, err = self._get_json(f"{self.base_url}/api/player/{domain}", timeout=4.0)
        if code != 200 or not isinstance(payload, dict):
            info = {"ok": False, "code": code, "error": err}
            self._checked_domains[domain] = info
            self.emit("REPLAY-ERR", f"读取 /api/player/{domain} 失败: HTTP {code} {err}", event=info)
            self._set_milestone("7_replay_payloads", "FAIL", f"{domain} 回放 JSON 无法读取")
            return

        rounds = payload.get("rounds") if isinstance(payload.get("rounds"), list) else []
        pistol = sum(1 for r in rounds if isinstance(r, dict) and r.get("rtype") == "Pistol")
        buy = sum(1 for r in rounds if isinstance(r, dict) and r.get("rtype") == "Buy")
        ct = sum(1 for r in rounds if isinstance(r, dict) and r.get("side") == "CT")
        t_side = sum(1 for r in rounds if isinstance(r, dict) and r.get("side") == "T")
        combat = payload.get("combat_stats") if isinstance(payload.get("combat_stats"), dict) else {}
        valid = bool(payload.get("radar") and payload.get("transform") and rounds)
        info = {
            "ok": valid,
            "username": payload.get("username") or summary.get("username"),
            "demos_found": summary.get("demos_found"),
            "rounds": len(rounds),
            "pistol": pistol,
            "buy": buy,
            "ct": ct,
            "t": t_side,
            "kd": combat.get("kd"),
            "awp_rate": combat.get("awp_rate"),
        }
        self._checked_domains[domain] = info
        self.emit(
            "REPLAY-OK" if valid else "REPLAY-WARN",
            f"{info['username']} ({domain}): demos={info['demos_found']} "
            f"rounds={len(rounds)} (Pistol={pistol}, Buy={buy}, CT={ct}, T={t_side}) "
            f"demo_KD={info['kd']} AWP={info['awp_rate']}%",
            event=info,
        )
        ok_count = sum(1 for v in self._checked_domains.values() if v.get("ok"))
        self._set_milestone(
            "7_replay_payloads",
            "PASS" if ok_count == len(self._checked_domains) and ok_count > 0 else "WARN",
            f"已验证 {ok_count}/{len(self._checked_domains)} 位对手开局轨迹回放 JSON 完整",
        )

    def _start_log_tailer(self, path: Path) -> None:
        def tail_loop() -> None:
            pos = 0
            announced_missing = False
            while not self._stop.is_set():
                if not path.is_file():
                    if not announced_missing:
                        announced_missing = True
                        self.emit("LOG-TAIL", f"等待日志文件生成: {path}")
                    self._stop.wait(0.5)
                    continue
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as handle:
                        handle.seek(pos)
                        while not self._stop.is_set():
                            line = handle.readline()
                            if not line:
                                pos = handle.tell()
                                break
                            stripped = line.rstrip("\r\n")
                            if stripped and (self.verbose_http or not is_noisy_poll_log(stripped)):
                                self.emit("SRV-LOG", stripped)
                except OSError:
                    pass
                self._stop.wait(0.3)

        threading.Thread(target=tail_loop, name="tail-server-log", daemon=True).start()

    def print_summary(self) -> None:
        lines = [
            "",
            "=" * 72,
            "5E 实测诊断汇总（如遇失败请把下方日志路径发给助手）",
            "=" * 72,
        ]
        for key, info in self.milestones.items():
            lines.append(f"  [{info['status']:<7}] {key:<18} -> {info['detail']}")
        lines.append("-" * 72)
        lines.append(f"  文本日志: {self.text_log_path}")
        lines.append(f"  结构日志: {self.jsonl_path}")
        lines.append("=" * 72)
        text = "\n".join(lines)
        with self._write_lock:
            print(text, flush=True)
            self._text_handle.write(text + "\n")

    def run(self, *, duration: float = 0.0) -> None:
        self.emit(
            "START",
            f"开始监听 CS-Scout ({self.base_url}) 与 5E CDP (端口 {self.cdp_port})；"
            f"按 Ctrl+C 结束并输出诊断汇总",
        )
        self.emit("LOG-FILE", f"日志写入: {self.text_log_path}")
        if self.external_log_file is not None:
            self._start_log_tailer(self.external_log_file)

        deadline = (time.monotonic() + duration) if duration > 0 else 0.0
        try:
            while not self._stop.is_set():
                if self._poll_readyz():
                    self._poll_fivee_status()
                else:
                    self._poll_cdp_targets(self.cdp_port)
                if deadline and time.monotonic() >= deadline:
                    break
                self._stop.wait(self.interval)
        except KeyboardInterrupt:
            pass
        finally:
            self.print_summary()


def launch_local_server(
    *,
    port: int,
    cdp_port: int,
    auto_analyze: bool,
    monitor: LiveFiveEMonitor,
) -> subprocess.Popen[str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    parts = [
        str(REPO_ROOT),
        str(SERVER_DIR),
        str(REPO_ROOT / ".venv" / "Lib" / "site-packages"),
    ]
    if existing_pp:
        parts.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["CS_SCOUT_LOCAL_MODE"] = "1"
    env["CS_SCOUT_HOST"] = "127.0.0.1"
    env["CS_SCOUT_PORT"] = str(port)
    env["CS_SCOUT_5E_CDP_PORT"] = str(cdp_port)
    env["CS_SCOUT_5E_AUTO_ANALYZE"] = "1" if auto_analyze else "0"

    proc = subprocess.Popen(
        [sys.executable, str(SERVER_DIR / "web_server.py")],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    def stream_output() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.rstrip("\r\n")
            if text and (monitor.verbose_http or not is_noisy_poll_log(text)):
                monitor.emit("SRV-LOG", text)

    threading.Thread(target=stream_output, name="server-stdout", daemon=True).start()
    return proc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Real-time diagnostic monitor for live 5E testing."
    )
    parser.add_argument("--port", type=int, default=5000, help="Local CS-Scout HTTP port (default: 5000)")
    parser.add_argument("--cdp-port", type=int, default=9222, help="Initial 5E CDP port (default: 9222)")
    parser.add_argument("--interval", type=float, default=1.0, help="Polling interval seconds (default: 1.0)")
    parser.add_argument("--duration", type=float, default=0.0, help="Auto-stop after N seconds (0 = until Ctrl+C)")
    parser.add_argument("--launch", action="store_true", help="Also launch server/web_server.py and stream its logs")
    parser.add_argument(
        "--no-auto-analyze",
        action="store_true",
        help="When used with --launch, start with CS_SCOUT_5E_AUTO_ANALYZE=0",
    )
    parser.add_argument("--log-file", type=str, default="", help="Optional existing server log file to tail")
    parser.add_argument("--diag-dir", type=str, default="", help="Directory to save diagnostic logs")
    parser.add_argument("--verbose-http", action="store_true", help="Also print routine 200 polling HTTP access logs")
    args = parser.parse_args(argv)

    diag_dir = Path(args.diag_dir).expanduser().resolve() if args.diag_dir else default_diagnostics_dir()
    log_file = Path(args.log_file).expanduser().resolve() if args.log_file else None
    monitor = LiveFiveEMonitor(
        base_url=f"http://127.0.0.1:{args.port}",
        cdp_port=args.cdp_port,
        interval=args.interval,
        diag_dir=diag_dir,
        log_file=log_file,
        verbose_http=args.verbose_http,
    )

    server_proc: subprocess.Popen[str] | None = None

    def handle_signal(_signum, _frame) -> None:
        monitor._stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_signal)

    try:
        if args.launch:
            monitor.emit("LAUNCH", f"正在启动本地 CS-Scout 服务 (http://127.0.0.1:{args.port}) …")
            server_proc = launch_local_server(
                port=args.port,
                cdp_port=args.cdp_port,
                auto_analyze=not args.no_auto_analyze,
                monitor=monitor,
            )
            monitor.emit("HINT", f"请在浏览器打开 http://127.0.0.1:{args.port} ，然后开始 5E 匹配测试")
        monitor.run(duration=args.duration)
    finally:
        if server_proc is not None and server_proc.poll() is None:
            monitor.emit("LAUNCH", "正在关闭本地 CS-Scout 服务…")
            server_proc.terminate()
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()
        monitor.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
