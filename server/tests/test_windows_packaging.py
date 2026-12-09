"""Regression tests for Windows EXE packaging, PyInstaller spec, and CI workflow."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import struct
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[2]
WINDOWS_DIR = REPO_ROOT / "windows"
EXPECTED_MAPS = (
    "de_ancient",
    "de_anubis",
    "de_dust2",
    "de_inferno",
    "de_mirage",
    "de_nuke",
    "de_overpass",
    "de_train",
)
EXPECTED_ICONS = (
    "flash.svg",
    "flashbang.svg",
    "he.svg",
    "hegrenade.svg",
    "incgrenade.svg",
    "inferno.svg",
    "map_smoke.svg",
    "molotov.svg",
    "molotov_bottle.svg",
    "smoke.svg",
    "smokegrenade.svg",
)


def test_obsolete_windows_scripts_removed():
    for name in (
        "Install-CS-Scout.cmd",
        "Install-CS-Scout.ps1",
        "Start-CS-Scout.cmd",
        "Start-CS-Scout.ps1",
        "Windows-Privilege.ps1",
    ):
        assert not (WINDOWS_DIR / name).exists(), f"Obsolete script still exists: {name}"


def test_windows_exe_packaging_assets_exist():
    for name in (
        "launcher.py",
        "tray.py",
        "cs-scout.spec",
        "cs-scout.ico",
        "requirements-build.txt",
        "Build-Windows-Release.ps1",
        "Verify-Windows-Package.ps1",
        "Collect-Diagnostics.ps1",
        "Collect-Diagnostics.cmd",
        "README-PLAYER-ZH.md",
    ):
        path = WINDOWS_DIR / name
        assert path.is_file(), f"Missing Windows packaging file: {name}"
        assert path.stat().st_size > 0, f"Empty Windows packaging file: {name}"

    ico_bytes = (WINDOWS_DIR / "cs-scout.ico").read_bytes()
    reserved, image_type, count = struct.unpack_from("<HHH", ico_bytes, 0)
    assert reserved == 0
    assert image_type == 1
    assert count >= 5
    dims = {
        (ico_bytes[6 + i * 16] or 256, ico_bytes[7 + i * 16] or 256)
        for i in range(count)
    }
    for expected_dim in ((16, 16), (32, 32), (48, 48), (64, 64), (256, 256)):
        assert expected_dim in dims, f"ICO missing size {expected_dim}"

    build_reqs = (WINDOWS_DIR / "requirements-build.txt").read_text(encoding="utf-8")
    req_lines = [
        line.strip()
        for line in build_reqs.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert any(line.startswith("pyinstaller==") for line in req_lines)
    assert all("pillow" not in line.casefold() for line in req_lines)


def test_cs_scout_spec_asset_and_hiddenimport_contracts():
    spec_text = (WINDOWS_DIR / "cs-scout.spec").read_text(encoding="utf-8")
    tree = ast.parse(spec_text, filename="cs-scout.spec")

    assert "exclude_binaries=True" in spec_text
    assert "COLLECT(" in spec_text
    assert "console=False" in spec_text
    assert 'name="CS-Scout"' in spec_text or "name='CS-Scout'" in spec_text
    assert "cs-scout.ico" in spec_text

    hiddenimports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "hiddenimports":
                    assert isinstance(node.value, ast.List)
                    for elt in node.value.elts:
                        assert isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        hiddenimports.add(elt.value)

    for server_file in (REPO_ROOT / "server").glob("*.py"):
        if server_file.name == "setup_maps.py":
            continue
        assert server_file.stem in hiddenimports, f"Missing server hiddenimport: {server_file.stem}"

    for pwa_file in (REPO_ROOT / "perfectworld_experiment").glob("*.py"):
        mod_name = (
            "perfectworld_experiment"
            if pwa_file.name == "__init__.py"
            else f"perfectworld_experiment.{pwa_file.stem}"
        )
        assert mod_name in hiddenimports, f"Missing PW hiddenimport: {mod_name}"

    for required_import in (
        "tray",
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
    ):
        assert required_import in hiddenimports

    for token in ("_polars_runtime_32", "collect_submodules", "copy_metadata"):
        assert token in spec_text, f"cs-scout.spec missing Polars runtime hook token: {token}"

    for required_data in (
        "VERSION",
        "server/templates",
        "server/static",
        "server/data/maps",
        "radar/icons",
        "PwaSwapBridge.exe",
        "PwaSwapBridge.cs",
        "windows/cs-scout.ico",
    ):
        assert required_data.replace("/", os.sep) in spec_text or required_data in spec_text or all(
            part in spec_text for part in required_data.split("/")
        )

    for rel_path in (
        "VERSION",
        "server/templates/index.html",
        "server/static/logo.webp",
        "perfectworld_experiment/native/PwaSwapBridge.cs",
        "windows/cs-scout.ico",
    ):
        assert (REPO_ROOT / rel_path).is_file(), f"Bundled source missing: {rel_path}"

    for icon_name in EXPECTED_ICONS:
        assert (REPO_ROOT / "radar" / "icons" / icon_name).is_file()


def test_build_and_verify_scripts_contracts():
    build_text = (WINDOWS_DIR / "Build-Windows-Release.ps1").read_text(encoding="utf-8")
    verify_text = (WINDOWS_DIR / "Verify-Windows-Package.ps1").read_text(encoding="utf-8")

    for map_name in EXPECTED_MAPS:
        assert map_name in build_text
        assert map_name in verify_text
    for icon_name in EXPECTED_ICONS:
        assert icon_name in build_text

    for required in (
        "PwaSwapBridge.exe",
        "cs-scout.spec",
        "README-PLAYER-ZH.md",
        "LICENSE",
        "SECURITY.md",
        "THIRD_PARTY_NOTICES.md",
        "CS_SCOUT_HEADLESS_SMOKE",
        "/readyz",
        "/api/maps",
        "/api/status",
        "/api/5e/status",
        "/api/local/shutdown",
        "Publish-ArtifactSet",
        "SHA256SUMS.txt",
    ):
        assert required in build_text

    assert "Verify-Windows-Package.ps1" in verify_text
    assert "CS_SCOUT_HEADLESS_SMOKE" in verify_text
    assert "Shell_NotifyIconW" in verify_text
    assert "_polars_runtime" in build_text
    assert "_polars_runtime" in verify_text
    assert "verify_parser_runtime" in verify_text


def test_ci_workflow_has_test_matrix_and_windows_exe_job():
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    for expected in (
        "ubuntu-24.04",
        "windows-latest",
        '"3.11"',
        '"3.12"',
        "build-windows-exe:",
        "windows/requirements-build.txt",
        "server/requirements-runtime.txt",
        "perfectworld_experiment/requirements.txt",
        "Verify-Windows-Package.ps1",
        "Build-Windows-Release.ps1",
        "actions/upload-artifact",
        "dist/CS-Scout-Windows-x64-v*.zip",
        "dist/SHA256SUMS.txt",
    ):
        assert expected in ci_text


def test_tray_module_imports_cleanly_on_any_platform():
    code = (
        "import sys; "
        "sys.platform = 'linux'; "
        f"sys.path.insert(0, {str(WINDOWS_DIR)!r}); "
        "import tray; "
        "assert tray.format_tooltip('2.5.0-alpha.4') == 'CS-Scout v2.5.0-alpha.4'; "
        "ctrl = tray.TrayController(version='2.5.0-alpha.4'); "
        "ctrl.stop()"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
