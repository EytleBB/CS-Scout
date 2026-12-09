# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone CS-Scout Windows onedir distribution."""

from pathlib import Path

spec_dir = Path(SPECPATH).resolve()
repo_root = spec_dir.parent

datas = [
    (str(repo_root / "VERSION"), "."),
    (str(repo_root / "server" / "templates"), "server/templates"),
    (str(repo_root / "server" / "static" / "app.js"), "server/static"),
    (str(repo_root / "server" / "static" / "logo.webp"), "server/static"),
    (str(repo_root / "server" / "static" / "prep.js"), "server/static"),
    (str(repo_root / "server" / "static" / "replay.js"), "server/static"),
    (str(repo_root / "server" / "static" / "style.css"), "server/static"),
    (str(repo_root / "server" / "data" / "maps"), "server/data/maps"),
    (str(repo_root / "radar" / "icons"), "radar/icons"),
    (
        str(repo_root / "perfectworld_experiment" / "native" / "bin" / "PwaSwapBridge.exe"),
        "perfectworld_experiment/native/bin",
    ),
    (
        str(repo_root / "perfectworld_experiment" / "native" / "PwaSwapBridge.cs"),
        "perfectworld_experiment/native",
    ),
    (str(repo_root / "windows" / "cs-scout.ico"), "windows"),
]

hiddenimports = [
    "tray",
    "api_client",
    "combat",
    "config",
    "fivee_capture",
    "fivee_monitor",
    "fivee_prep",
    "local_demo_pipeline",
    "maps",
    "parse",
    "pipeline",
    "player_json",
    "web_server",
    "perfectworld_experiment",
    "perfectworld_experiment.auto_scout",
    "perfectworld_experiment.current_match",
    "perfectworld_experiment.demo_io",
    "perfectworld_experiment.ipc_cache",
    "perfectworld_experiment.native_signer",
    "perfectworld_experiment.pipeline",
    "perfectworld_experiment.player_stats",
    "perfectworld_experiment.prep_panel",
    "perfectworld_experiment.pwa_auth",
    "perfectworld_experiment.pwa_client",
    "perfectworld_experiment.pwa_protocol",
    "perfectworld_experiment.pwa_web_api",
    "perfectworld_experiment.run",
    "perfectworld_experiment.watch_stage",
    "perfectworld_experiment.web_server",
    "demoparser2",
    "polars",
    "cryptography",
    "websocket",
    "flask",
    "pandas",
    "numpy",
    "werkzeug",
    "requests",
    "urllib3",
]

import importlib.util
from PyInstaller.utils.hooks import (
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

polars_datas = []
polars_binaries = []
polars_hiddenimports = []

try:
    polars_datas.extend(copy_metadata("polars"))
except Exception:
    pass
if importlib.util.find_spec("polars") is not None:
    polars_binaries.extend(collect_dynamic_libs("polars"))

for runtime_pkg, dist_name in (
    ("_polars_runtime_32", "polars-runtime-32"),
    ("_polars_runtime_64", "polars-runtime-64"),
    ("_polars_runtime_compat", "polars-runtime-compat"),
):
    if importlib.util.find_spec(runtime_pkg) is not None:
        polars_hiddenimports.extend(collect_submodules(runtime_pkg))
        polars_binaries.extend(collect_dynamic_libs(runtime_pkg))
        try:
            polars_datas.extend(copy_metadata(dist_name))
        except Exception:
            pass

a = Analysis(
    [str(repo_root / "windows" / "launcher.py")],
    pathex=[str(repo_root), str(repo_root / "server"), str(repo_root / "windows")],
    binaries=polars_binaries,
    datas=datas + polars_datas,
    hiddenimports=hiddenimports + polars_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "awpy"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CS-Scout",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(repo_root / "windows" / "cs-scout.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CS-Scout",
)
