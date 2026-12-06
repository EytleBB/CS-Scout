"""Regression tests for Windows release allowlists and staged package imports."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[2]
WINDOWS_DIR = REPO_ROOT / "windows"


def _extract_ps_array(script_text: str, var_name: str) -> list[str]:
    pattern = rf"\${re.escape(var_name)}\s*=\s*@\((.*?)\)"
    match = re.search(pattern, script_text, re.DOTALL)
    assert match is not None, f"Could not find ${var_name} allowlist"
    return re.findall(r'"([^"]+)"', match.group(1))


def test_windows_allowlists_stay_in_sync():
    build_text = (WINDOWS_DIR / "Build-Windows-Release.ps1").read_text(encoding="utf-8")
    install_text = (WINDOWS_DIR / "Install-CS-Scout.ps1").read_text(encoding="utf-8")
    verify_text = (WINDOWS_DIR / "Verify-Windows-Package.ps1").read_text(encoding="utf-8")

    build_files = {item.replace("\\", "/") for item in _extract_ps_array(build_text, "requiredFiles")}

    install_server = {
        f"server/{name}" for name in _extract_ps_array(install_text, "runtimePython")
    }
    verify_server = {
        f"server/{name}" for name in _extract_ps_array(verify_text, "runtimePython")
    }
    assert install_server == verify_server
    assert install_server <= build_files

    install_pwa = {item.replace("\\", "/") for item in _extract_ps_array(install_text, "perfectWorldRuntime")}
    verify_pwa = {item.replace("\\", "/") for item in _extract_ps_array(verify_text, "perfectWorldRuntime")}
    assert install_pwa == verify_pwa
    assert install_pwa <= build_files

    for required in (
        "VERSION",
        "server/static/style.css",
        "perfectworld_experiment/ipc_cache.py",
        "perfectworld_experiment/pwa_auth.py",
        "perfectworld_experiment/pwa_web_api.py",
        "perfectworld_experiment/watch_stage.py",
        "server/fivee_prep.py",
    ):
        assert required in build_files


def test_staged_windows_allowlist_imports_without_repo_root(tmp_path: Path):
    """Copy only allowlisted release files into an isolated dir and import all entrypoints."""
    build_text = (WINDOWS_DIR / "Build-Windows-Release.ps1").read_text(encoding="utf-8")
    required_files = _extract_ps_array(build_text, "requiredFiles")

    staged = tmp_path / "staged"
    for rel in required_files:
        norm = rel.replace("\\", "/")
        src = REPO_ROOT / norm
        assert src.is_file(), f"Allowlisted file missing from workspace: {norm}"
        dst = staged / norm
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    code = (
        "import os, sys\n"
        "staged = os.path.abspath(sys.argv[1])\n"
        "server_dir = os.path.join(staged, 'server')\n"
        "repo_root = os.path.abspath(sys.argv[2])\n"
        "repo_server = os.path.join(repo_root, 'server')\n"
        "excluded = {repo_root, repo_server, os.path.abspath(os.getcwd())}\n"
        "kept = [p for p in sys.path if p and os.path.abspath(p) not in excluded]\n"
        "sys.path = [staged, server_dir] + kept\n"
        "import web_server, fivee_monitor, fivee_prep\n"
        "import perfectworld_experiment.web_server\n"
        "import perfectworld_experiment.ipc_cache\n"
        "import perfectworld_experiment.pwa_auth\n"
        "import perfectworld_experiment.pwa_web_api\n"
        "import perfectworld_experiment.watch_stage\n"
        "import perfectworld_experiment.pipeline\n"
        "import perfectworld_experiment.auto_scout\n"
        "import perfectworld_experiment.prep_panel\n"
        "import perfectworld_experiment.player_stats\n"
        "import perfectworld_experiment.pwa_client\n"
        "import perfectworld_experiment.pwa_protocol\n"
        "import perfectworld_experiment.current_match\n"
        "import perfectworld_experiment.demo_io\n"
        "import perfectworld_experiment.native_signer\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [
            p
            for p in sys.path
            if p and os.path.abspath(p) not in {str(REPO_ROOT), str(REPO_ROOT / "server")}
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(staged), str(REPO_ROOT)],
        cwd=str(staged),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
