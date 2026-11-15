from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "sandbox" / "tool-manifest.json"
CHECKER = ROOT / "sandbox" / "ctf-tools-check.py"


def _checker():
    spec = importlib.util.spec_from_file_location("ctf_tools_check", CHECKER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manifest_has_all_supported_categories_and_exact_targets():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["target_architecture"] == "x86_64"
    assert set(manifest["categories"]) == {
        "web", "pwn", "reverse", "crypto", "forensics", "stego",
        "misc", "mobile", "osint", "blockchain",
    }
    for category, tools in manifest["categories"].items():
        assert tools, category
        for tool in tools:
            assert tool["name"] and tool["use"]
            assert bool(tool.get("command")) != bool(tool.get("module"))
    assert "podman" not in MANIFEST.read_text(encoding="utf-8").lower()


def test_manifest_advertises_extended_ctf_tools():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    names = {tool["name"] for tools in manifest["categories"].values() for tool in tools}
    assert {
        "GEF", "gdbserver", "ropper", "one_gadget", "seccomp-tools", "socat",
        "zip2john", "rar2john", "bkcrack", "Node.js 22", "PHP CLI", "feroxbuster",
        "OutGuess", "OpenCV", "pcapfix", "YARA", "qpdf", "pdfid", "pdf-parser",
        "QEMU system x86", "QEMU system ARM", "QEMU system MIPS", "Go", "Rust", "Cargo",
        "ripgrep", "wat2wasm", "wasm2wat", "wasm-objdump",
    } <= names


def test_missing_tool_fails_json_check_and_cannot_write_reference(tmp_path, monkeypatch, capsys):
    checker = _checker()
    manifest_path = tmp_path / "tools.json"
    manifest_path.write_text(json.dumps({
        "target_architecture": "x86_64",
        "categories": {"web": [{"name": "absent", "command": "ctf-never-installed", "use": "test"}]},
    }), encoding="utf-8")
    monkeypatch.setattr(checker.platform, "machine", lambda: "x86_64")
    output = tmp_path / "tools.txt"
    code = checker.main(["--json", "--manifest", str(manifest_path), "--write-reference", str(output)])
    assert code == 1
    assert not output.exists()
    status = json.loads(capsys.readouterr().out)
    assert status["categories"]["web"][0]["available"] is False


def test_reference_comes_from_same_manifest(tmp_path, monkeypatch):
    checker = _checker()
    manifest_path = tmp_path / "tools.json"
    manifest_path.write_text(json.dumps({
        "target_architecture": "x86_64",
        "categories": {"web": [{"name": "Python", "command": "python", "use": "scripts"}]},
    }), encoding="utf-8")
    monkeypatch.setattr(checker.platform, "machine", lambda: "x86_64")
    output = tmp_path / "tools.txt"
    assert checker.main(["--manifest", str(manifest_path), "--write-reference", str(output)]) == 0
    assert "Python: python — scripts" in output.read_text(encoding="utf-8")


def test_reference_shows_isolated_module_interpreter():
    checker = _checker()
    reference = checker.render_reference({
        "target_architecture": "x86_64",
        "categories": {"mobile": [{"name": "Qiling", "module": "qiling",
                                    "interpreter": "/opt/qiling-venv/bin/python", "use": "emulation"}]},
    })
    assert "/opt/qiling-venv/bin/python import qiling" in reference


def test_wrong_architecture_fails_check(tmp_path, monkeypatch, capsys):
    checker = _checker()
    manifest_path = tmp_path / "tools.json"
    manifest_path.write_text(json.dumps({
        "target_architecture": "x86_64",
        "categories": {"web": [{"name": "Python", "command": "python", "use": "scripts"}]},
    }), encoding="utf-8")
    monkeypatch.setattr(checker.platform, "machine", lambda: "aarch64")
    assert checker.main(["--json", "--manifest", str(manifest_path)]) == 1
    assert json.loads(capsys.readouterr().out)["architecture"] == "aarch64"


def test_mobile_device_check_requires_adb_and_frida(monkeypatch, capsys):
    import sys

    spec = importlib.util.spec_from_file_location("mobile_device_check", ROOT / "sandbox/mobile-device-check.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    def probe(args):
        calls.append(args)
        return {"ok": args[0] == "adb", "output": "device" if args[0] == "adb" else "not connected"}

    monkeypatch.setattr(module, "probe", probe)
    monkeypatch.setattr(sys, "argv", ["mobile-device-check", "--serial", "test-device"])
    assert module.main() == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert calls == [["adb", "-s", "test-device", "get-state"], ["frida-ps", "-D", "test-device"]]


def test_optional_missing_tools_do_not_fail_or_disappear_from_reference(tmp_path, monkeypatch):
    import sys

    checker = _checker()
    monkeypatch.setattr(checker.platform, "machine", lambda: "x86_64")
    manifest = {
        "target_architecture": "x86_64",
        "categories": {"misc": [
            {"name": "Python", "command": sys.executable, "use": "scripts"},
            {"name": "Optional", "command": "ctf-never-installed", "required": False, "use": "test"},
        ]},
    }
    status = checker.check_tools(manifest)
    assert status["ok"] is True
    assert status["categories"]["misc"][1]["reason"] == "command_not_found"
    assert "Optional: ctf-never-installed — test [optional; unavailable]" in checker.render_reference(manifest, status)


def test_module_diagnostics_identify_interpreter_and_import_failure(tmp_path, monkeypatch):
    import sys

    checker = _checker()
    monkeypatch.setattr(checker.platform, "machine", lambda: "x86_64")
    missing_interpreter = str(tmp_path / "missing-python")
    manifest = {
        "target_architecture": "x86_64",
        "categories": {"mobile": [
            {"name": "Missing Python", "module": "os", "interpreter": missing_interpreter, "use": "test"},
            {"name": "Missing module", "module": "ctf_missing_module_12345", "interpreter": sys.executable, "use": "test"},
        ]},
    }
    status = checker.check_tools(manifest)
    first, second = status["categories"]["mobile"]
    assert first["interpreter"] == missing_interpreter
    assert first["reason"] == "interpreter_not_found"
    assert second["interpreter"] == sys.executable
    assert second["reason"] == "import_failed"
    assert status["ok"] is False


def test_command_probe_detects_failure_even_when_executable_exists(monkeypatch):
    import sys

    checker = _checker()
    monkeypatch.setattr(checker.platform, "machine", lambda: "x86_64")
    manifest = {
        "target_architecture": "x86_64",
        "categories": {"reverse": [{
            "name": "broken", "command": sys.executable,
            "probe_args": ["-c", "raise SystemExit(7)"], "use": "test",
        }]},
    }
    result = checker.check_tools(manifest)
    assert result["ok"] is False
    assert result["categories"]["reverse"][0]["reason"] == "probe_failed"


def test_category_check_reports_limited_scope(tmp_path, monkeypatch, capsys):
    import sys

    checker = _checker()
    monkeypatch.setattr(checker.platform, "machine", lambda: "x86_64")
    manifest_path = tmp_path / "tools.json"
    manifest_path.write_text(json.dumps({
        "target_architecture": "x86_64",
        "categories": {
            "misc": [{"name": "Python", "command": sys.executable, "use": "test"}],
            "reverse": [{"name": "Missing", "command": "ctf-never-installed", "use": "test"}],
        },
    }), encoding="utf-8")
    assert checker.main(["--json", "--manifest", str(manifest_path), "--category", "misc"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["scope"] == {"complete": False, "categories": ["misc"]}
    assert list(status["categories"]) == ["misc"]
