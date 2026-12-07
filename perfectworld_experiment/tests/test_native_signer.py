import json
from pathlib import Path
import struct

import pytest

from perfectworld_experiment import native_signer


def _write_pe(path: Path, machine: int = native_signer.X86_PE_MACHINE) -> None:
    payload = bytearray(0x86)
    payload[:2] = b"MZ"
    struct.pack_into("<I", payload, 0x3C, 0x80)
    payload[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", payload, 0x84, machine)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def test_candidate_dll_accepts_install_plugin_or_exact_dll(tmp_path):
    root = tmp_path / "perfectworldarena"
    expected = (root / "plugin" / "PvpAlive.dll").resolve()

    assert native_signer._candidate_dll(root) == expected
    assert native_signer._candidate_dll(root / "plugin") == expected
    assert native_signer._candidate_dll(expected) == expected


def test_read_pe_machine_rejects_malformed_file(tmp_path):
    malformed = tmp_path / "PvpAlive.dll"
    malformed.write_bytes(b"not a PE")

    try:
        native_signer._read_pe_machine(malformed)
    except ValueError as exc:
        assert "DOS" in str(exc)
    else:
        raise AssertionError("malformed DLL was accepted")


def test_validate_dll_accepts_only_x86_official_signed_export(monkeypatch, tmp_path):
    dll = tmp_path / "client" / "plugin" / "PvpAlive.dll"
    _write_pe(dll)
    monkeypatch.setattr(
        native_signer,
        "_authenticode_info",
        lambda _path: ("Valid", "CN=完美世界征奇（上海）多媒体科技有限公司"),
    )
    monkeypatch.setattr(native_signer, "_probe_swap_data_export", lambda _path: (True, ""))

    result = native_signer._validate_dll(dll, "selected")

    assert result == {
        "ready": True,
        "code": "ready",
        "message": "完美平台组件已就绪",
        "path": str(dll),
        "source": "selected",
    }


def test_validate_dll_distinguishes_bad_signature_architecture_and_export(
    monkeypatch, tmp_path
):
    dll = tmp_path / "client" / "plugin" / "PvpAlive.dll"
    _write_pe(dll, machine=0x8664)
    wrong_arch = native_signer._validate_dll(dll, "selected")
    assert wrong_arch["code"] == "incompatible_version"

    _write_pe(dll)
    monkeypatch.setattr(native_signer, "_authenticode_info", lambda _path: ("NotSigned", ""))
    bad_signature = native_signer._validate_dll(dll, "selected")
    assert bad_signature["code"] == "invalid_signature"

    monkeypatch.setattr(
        native_signer,
        "_authenticode_info",
        lambda _path: ("Valid", "CN=Perfect World Co., Ltd."),
    )
    monkeypatch.setattr(
        native_signer,
        "_probe_swap_data_export",
        lambda _path: (False, "missing swapData"),
    )
    missing_export = native_signer._validate_dll(dll, "selected")
    assert missing_export["code"] == "incompatible_version"
    assert missing_export["detail"] == "missing swapData"


def test_environment_override_is_authoritative(monkeypatch, tmp_path):
    dll = tmp_path / "client" / "plugin" / "PvpAlive.dll"
    captured = []
    monkeypatch.setenv("CS_SCOUT_PWA_DLL", str(dll))
    monkeypatch.setattr(
        native_signer,
        "_validate_dll",
        lambda path, source: captured.append((path, source)) or native_signer._status(
            False, "not_found", "未找到完美平台组件", path=path, source=source
        ),
    )
    native_signer.invalidate_status_cache()

    result = native_signer.get_dll_status(force=True)

    assert result["code"] == "not_found"
    assert captured == [(dll.resolve(), "environment")]


def test_configure_install_directory_persists_only_valid_selection(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "state" / "pwa-install.json"
    root = tmp_path / "portable-client"
    dll = (root / "plugin" / "PvpAlive.dll").resolve()
    monkeypatch.setenv("CS_SCOUT_PWA_CONFIG", str(config_path))
    monkeypatch.delenv("CS_SCOUT_PWA_DLL", raising=False)
    monkeypatch.setattr(
        native_signer,
        "_validate_dll",
        lambda path, source: native_signer._status(
            True, "ready", "完美平台组件已就绪", path=path, source=source
        ),
    )

    result = native_signer.configure_install_directory(root)

    assert result["ready"] is True
    assert json.loads(config_path.read_text(encoding="utf-8")) == {
        "install_dir": str(root.resolve())
    }
    assert native_signer.get_dll_status()["path"] == str(dll)


def test_choose_install_directory_can_be_cancelled(monkeypatch):
    monkeypatch.setattr(native_signer, "_show_directory_picker", lambda: None)
    monkeypatch.setattr(
        native_signer,
        "get_dll_status",
        lambda **_kwargs: native_signer._status(
            False, "not_found", "未找到完美平台组件"
        ),
    )

    result = native_signer.choose_install_directory()

    assert result["selected"] is False
    assert result["cancelled"] is True
    assert result["signer"]["code"] == "not_found"


def test_builtin_signature_matches_sha1_vector_and_is_default(monkeypatch):
    import hashlib

    monkeypatch.delenv("CS_SCOUT_PWA_SIGN_BACKEND", raising=False)
    monkeypatch.setattr(
        native_signer,
        "_generate_dll_signature",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("builtin default must not invoke PvpAlive.dll")
        ),
    )

    sig = native_signer.generate_signature("123456", "1785500000", '{"match_id":"99"}')
    expected_prefix = hashlib.md5(b'1234561785500000{"match_id":"99"}').hexdigest()
    expected = hashlib.sha1(
        f"20000{expected_prefix}{native_signer.SIGN_TAIL64}".encode("utf-8")
    ).hexdigest()
    assert sig == expected
    assert len(sig) == 40


def test_get_dll_status_falls_back_to_builtin_when_no_dll_and_not_forced(monkeypatch):
    monkeypatch.delenv("CS_SCOUT_PWA_DLL", raising=False)
    monkeypatch.delenv("CS_SCOUT_PWA_SIGN_BACKEND", raising=False)
    monkeypatch.setattr(native_signer, "_candidate_paths", lambda: [])
    native_signer.invalidate_status_cache()

    builtin_status = native_signer.get_dll_status(force=True)
    assert builtin_status["ready"] is True
    assert builtin_status["source"] == "builtin"

    monkeypatch.setenv("CS_SCOUT_PWA_SIGN_BACKEND", "dll")
    native_signer.invalidate_status_cache()
    dll_only_status = native_signer.get_dll_status(force=True)
    if native_signer.os.name == "nt":
        assert dll_only_status["ready"] is False
        assert dll_only_status["code"] == "not_found"


def test_ensure_bridge_uses_bundled_binary_when_frozen_without_csc(monkeypatch, tmp_path):
    import sys

    meipass = tmp_path / "bundle"
    bundled_exe = (
        meipass / "perfectworld_experiment" / "native" / "bin" / "PwaSwapBridge.exe"
    )
    bundled_exe.parent.mkdir(parents=True, exist_ok=True)
    bundled_exe.write_bytes(b"MZ-bundled-bridge")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(
        native_signer.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("csc must not run")),
    )

    assert native_signer.ensure_bridge() == bundled_exe


@pytest.mark.skipif(
    native_signer.os.name != "nt",
    reason="Windows-only frozen bridge compilation",
)
def test_ensure_bridge_compiles_to_localappdata_when_frozen_binary_absent(
    monkeypatch, tmp_path
):
    import sys

    meipass = tmp_path / "bundle"
    bundled_src = meipass / "perfectworld_experiment" / "native" / "PwaSwapBridge.cs"
    bundled_src.parent.mkdir(parents=True, exist_ok=True)
    bundled_src.write_text("// stub bridge", encoding="utf-8")

    fake_csc = tmp_path / "csc.exe"
    fake_csc.write_bytes(b"MZ-csc")
    local_app_data = tmp_path / "LocalAppData"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(native_signer, "CSC", fake_csc)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    expected_out = local_app_data / "CS-Scout" / "bin" / "PwaSwapBridge.exe"
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        out_arg = next(arg[5:] for arg in cmd if str(arg).startswith("/out:"))
        Path(out_arg).parent.mkdir(parents=True, exist_ok=True)
        Path(out_arg).write_bytes(b"MZ-compiled")
        return type("Completed", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(native_signer.subprocess, "run", fake_run)

    result = native_signer.ensure_bridge()
    assert result == expected_out
    assert expected_out.is_file()
    assert len(calls) == 1
    assert str(bundled_src) in calls[0]
    assert f"/out:{expected_out}" in calls[0]
    # Second call reuses the compiled binary without re-running csc.exe.
    assert native_signer.ensure_bridge() == expected_out
    assert len(calls) == 1
