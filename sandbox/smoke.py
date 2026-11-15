#!/usr/bin/env python3
"""Offline, task-level checks for every advertised CTF category."""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def run(*args: str, timeout: int = 120, cwd: Path | None = None) -> str:
    proc = subprocess.run(args, text=True, capture_output=True, timeout=timeout, cwd=cwd, check=False)
    if proc.returncode:
        raise RuntimeError(f"{' '.join(args)} exited {proc.returncode}: {proc.stderr[-1600:]}")
    return proc.stdout + proc.stderr


def check_web_and_osint(root: Path) -> dict:
    from playwright.sync_api import sync_playwright

    assert run("node", "-e", "process.stdout.write(String(6*7))").strip() == "42"
    assert run("node", "-p", "process.versions.node").strip().startswith("22.")
    assert run("php", "-r", "echo 6*7;").strip() == "42"
    assert "feroxbuster" in run("feroxbuster", "--version").lower()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            page = b"<html><body><div id='flag'></div><script>document.getElementById('flag').textContent='CTF{browser-js}'</script></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    screenshot = root / "browser.png"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            assert page.locator("#flag").inner_text() == "CTF{browser-js}"
            page.screenshot(path=str(screenshot))
            browser.close()
        assert screenshot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        server.shutdown()
        server.server_close()
    return {"web": "Node/PHP execution, feroxbuster and JavaScript DOM screenshot", "osint": "headless Chromium"}


def compile_elf(root: Path) -> Path:
    source = root / "fixture.c"
    source.write_text('#include <stdio.h>\nint main(void) { puts("CTF{elf}"); return 0; }\n')
    for bits in (32, 64):
        binary = root / f"fixture{bits}"
        run("gcc", f"-m{bits}", "-g", "-O0", str(source), "-o", str(binary))
        assert "CTF{elf}" in run(str(binary))
        debug = run("gdb", "-nx", "-batch", "-ex", f"file {binary}",
                    "-ex", "break main", "-ex", "run", "-ex", "disassemble main")
        assert "main" in debug and "Breakpoint" in debug
    for qemu in ("qemu-arm", "qemu-mips"):
        assert "usage" in run(qemu, "-h").lower()
    gef = run("gdb", "-q", "-batch", "-ex", "gef version")
    assert "gef" in gef.lower() and "undefined command" not in gef.lower()
    assert "ropper" in run("ropper", "--version").lower()
    assert "gdbserver" in run("gdbserver", "--version").lower()
    return root / "fixture64"


def check_reverse(binary: Path, root: Path) -> str:
    import pefile

    wat = root / "smoke.wat"
    wasm = root / "smoke.wasm"
    wat.write_text('(module (func (export "answer") (result i32) i32.const 42))', encoding="utf-8")
    run("wat2wasm", str(wat), "-o", str(wasm))
    assert 'export "answer"' in run("wasm2wat", str(wasm))
    run("wasm-objdump", "-h", str(wasm))
    assert '21.' in run("java", "-version")
    assert '21.' in run("javac", "-version")
    pe_fixture = Path("/opt/ghidra/docs/GhidraClass/ExerciseFiles/WinhelloCPP/WinHelloCPP.exe")
    pe = pefile.PE(str(pe_fixture), fast_load=True)
    assert pe.DOS_HEADER.e_magic == 0x5A4D
    assert pe.FILE_HEADER.NumberOfSections > 0
    # analyzeHeadless exports decompiled C through Ghidra's bundled script.
    script_dir = root / "ghidra_scripts"
    script_dir.mkdir()
    (script_dir / "DecompileFixture.java").write_text(
        'import ghidra.app.script.GhidraScript;\n'
        'import ghidra.app.decompiler.DecompInterface;\n'
        'import ghidra.app.decompiler.DecompileResults;\n'
        'public class DecompileFixture extends GhidraScript {\n'
        '  public void run() throws Exception {\n'
        '    DecompInterface d = new DecompInterface();\n'
        '    d.openProgram(currentProgram);\n'
        '    var f = getGlobalFunctions("main").get(0);\n'
        '    DecompileResults r = d.decompileFunction(f, 60, monitor);\n'
        '    if (!r.decompileCompleted()) throw new Exception("decompilation failed");\n'
        '    println(r.getDecompiledFunction().getC());\n'
        '    d.dispose();\n'
        '  }\n'
        '}\n', encoding="utf-8")
    project_dir = root / "ghidra_project"
    project_dir.mkdir()
    output = run("ghidra-headless", str(project_dir), "smoke", "-import", str(binary),
                 "-scriptPath", str(script_dir), "-postScript", "DecompileFixture.java",
                 "-deleteProject", timeout=300)
    if "puts(" not in output and "CTF{elf}" not in output:
        raise RuntimeError("Ghidra did not output decompiled main(): " + output[-1000:])
    return "WABT round trip; Ghidra headless decompiled an amd64 ELF; pefile parsed a Windows PE"


def check_crypto() -> str:
    output = run("sage", "-c", "M=matrix(ZZ,[[4,1],[1,3]]); print(M.LLL())", timeout=120)
    assert "[" in output and "]" in output
    from fpylll import LLL, IntegerMatrix

    matrix = IntegerMatrix.from_matrix([[4, 1], [1, 3]])
    LLL.reduction(matrix)
    assert matrix.nrows == 2
    assert "usage" in run("RsaCtfTool", "--help").lower()
    assert "usage" in run("cado-nfs", "--help", timeout=120).lower()
    assert "usage" in run("flatter", "-h").lower()
    return "SageMath/fpylll LLL; RSA, CADO-NFS and flatter entry points"


def check_forensics(root: Path) -> str:
    from pypdf import PdfWriter
    from scapy.all import IP, TCP, Raw, wrpcap

    pcap = root / "fixture.pcap"
    wrpcap(str(pcap), [IP(dst="198.51.100.1") / TCP(dport=80) / Raw(load=b"CTF{pcap}")])
    output = run("tshark", "-r", str(pcap), "-Y", "tcp", "-T", "fields", "-e", "tcp.payload")
    assert b"CTF{pcap}".hex() in output
    rule = root / "sample.yar"
    rule.write_text('rule sample { strings: $x = "test-marker" condition: $x }\n')
    sample = root / "sample.bin"
    sample.write_text("test-marker")
    assert "sample" in run("yara", str(rule), str(sample))
    pdf = root / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    with pdf.open("wb") as stream:
        writer.write(stream)
    assert "no syntax or stream encoding errors" in run("qpdf", "--check", str(pdf)).lower()
    assert "%PDF" in run("pdfid.py", str(pdf))
    return "Scapy/tshark PCAP, YARA and PDF structure"


def check_stego(root: Path) -> str:
    import cv2
    from PIL import Image

    payload = b"CTF{png-lsb}\x00"
    bits = [int(bit) for byte in payload for bit in f"{byte:08b}"]
    image = Image.new("RGB", (16, 16), (128, 128, 128))
    pixels = image.load()
    for index, bit in enumerate(bits):
        x, y = index % 16, index // 16
        pixels[x, y] = (128 | bit, 128, 128)
    png = root / "lsb.png"
    image.save(png)
    assert cv2.imread(str(png)).shape == (16, 16, 3)
    run("pngcheck", str(png))
    output = run("zsteg", "-E", "b1,r,lsb,xy", str(png))
    assert "CTF{png-lsb}" in output
    jpeg = root / "cover.jpg"
    pixels = random.Random(0).randbytes(256 * 256 * 3)
    Image.frombytes("RGB", (256, 256), pixels).save(jpeg, quality=90)
    message = root / "message.txt"
    message.write_text("outguess-test")
    stego = root / "stego.jpg"
    recovered = root / "recovered.txt"
    run("outguess", "-s", "1", "-i", "1", "-k", "testpass", "-d", str(message), str(jpeg), str(stego))
    run("outguess", "-k", "testpass", "-r", str(stego), str(recovered))
    assert recovered.read_bytes() == message.read_bytes()
    return "PNG LSB extraction, OpenCV and OutGuess JPEG round trip"


def check_misc(root: Path) -> str:
    from zipfile import ZipFile

    search_fixture = root / "search.txt"
    search_fixture.write_text("other\nctf marker\n", encoding="utf-8")
    assert run("rg", "-n", "^ctf marker$", str(search_fixture)).strip() == "2:ctf marker"
    archive = root / "sample.zip"
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("flag.txt", "CTF{archive}")
    output_dir = root / "archive"
    output_dir.mkdir()
    run("7z", "x", str(archive), f"-o{output_dir}")
    assert (output_dir / "flag.txt").read_text() == "CTF{archive}"
    encrypted = root / "encrypted.zip"
    run("zip", "-j", "-P", "testpass", str(encrypted), str(output_dir / "flag.txt"))
    assert "$pkzip" in run("zip2john", str(encrypted)).lower()
    assert "bkcrack" in run("bkcrack", "--version").lower()
    assert "flag.txt" in run("bkcrack", "-L", str(encrypted))
    assert "chi_sim" in run("tesseract", "--list-langs")
    assert "eng" in run("tesseract", "--list-langs")
    assert "cpu" in run("hashcat", "-I", timeout=120).lower()
    run("john", "--test=0", "--format=raw-md5", timeout=60)
    return "ripgrep, 7z, ZIP hash extraction, bkcrack, English/Chinese OCR and CPU password tools"


def check_mobile(root: Path) -> str:
    from zipfile import ZipFile

    from androguard.core.apk import APK
    from unicorn import UC_ARCH_ARM64, UC_MODE_ARM, Uc
    from unicorn.arm64_const import UC_ARM64_REG_X0

    apk = FIXTURES / "TestActivity.apk"
    if not apk.is_file():
        raise RuntimeError("offline TestActivity.apk fixture missing")
    package = APK(str(apk)).get_package()
    assert package
    jadx_dir = root / "jadx"
    apktool_dir = root / "apktool"
    run("jadx", "-d", str(jadx_dir), str(apk), timeout=180)
    run("apktool", "d", "-f", "-o", str(apktool_dir), str(apk), timeout=180)
    assert (apktool_dir / "AndroidManifest.xml").is_file()
    assert any(jadx_dir.rglob("*.java"))
    dex = root / "classes.dex"
    with ZipFile(apk) as archive:
        dex.write_bytes(archive.read("classes.dex"))
    assert "Class" in run("dexdump", str(dex))
    smali_dir = root / "smali"
    run("baksmali", "disassemble", str(dex), "-o", str(smali_dir))
    roundtrip_dex = root / "roundtrip.dex"
    run("smali", "assemble", str(smali_dir), "-o", str(roundtrip_dex))
    assert roundtrip_dex.read_bytes().startswith(b"dex\n")
    jar = root / "classes.jar"
    run("enjarify", str(dex), "-o", str(jar))
    assert jar.is_file()
    qiling_code = (
        "from qiling import Qiling; from qiling.const import QL_ARCH, QL_OS, QL_VERBOSE; "
        "q=Qiling(code=bytes.fromhex('400580d2'), rootfs='/tmp', archtype=QL_ARCH.ARM64, "
        "ostype=QL_OS.LINUX, verbose=QL_VERBOSE.OFF); q.run(); assert q.arch.regs.x0 == 42"
    )
    run("/opt/qiling-venv/bin/python", "-c", qiling_code)
    # Upstream ARM64 JNI demo also runs a separate executable; test the JNI
    # portion only, leaving the original upstream example unchanged.
    unidbg = Path("/opt/unidbg")
    source = unidbg / "unidbg-android/src/test/java/com/github/unidbg/android/Android64Test.java"
    code = source.read_text(encoding="utf-8")
    executable_call = '        System.err.println("exit code: " + module.callEntry(emulator) + ", backend=" + emulator.getBackend());'
    if executable_call not in code:
        raise RuntimeError("unidbg ARM64 JNI example changed; review the smoke test")
    test_source = root / "Android64Test.java"
    test_source.write_text(code.replace(executable_call, ""), encoding="utf-8")
    classpath = ":".join(str(path) for path in Path("/opt/unidbg-m2/repository").rglob("*.jar"))
    classes = root / "unidbg-classes"
    classes.mkdir()
    java8 = Path("/usr/lib/jvm/java-8-openjdk-amd64/bin")
    run(str(java8 / "javac"), "-cp", classpath, "-d", str(classes), str(test_source), timeout=120)
    jni_output = run(str(java8 / "java"), "-cp", f"{classes}:{classpath}",
                     "com.github.unidbg.android.Android64Test", timeout=120, cwd=unidbg)
    assert "Find native function Java_com_github_unidbg_android_JniTest_testJni" in jni_output
    assert "nestedRunInJava" in jni_output
    rebuilt = root / "rebuilt.apk"
    aligned = root / "aligned.apk"
    signed = root / "signed.apk"
    key = root / "smoke.keystore"
    run("apktool", "b", str(apktool_dir), "-o", str(rebuilt), timeout=180)
    run("zipalign", "-f", "4", str(rebuilt), str(aligned))
    run("keytool", "-genkeypair", "-keystore", str(key), "-storepass", "testpass",
        "-keypass", "testpass", "-alias", "smoke", "-dname", "CN=CTF Smoke Test",
        "-keyalg", "RSA", "-validity", "1", "-noprompt")
    run("apksigner", "sign", "--ks", str(key), "--ks-pass", "pass:testpass",
        "--key-pass", "pass:testpass", "--out", str(signed), str(aligned))
    run("apksigner", "verify", str(signed))
    assert APK(str(signed)).get_package() == package
    # mov x0, #42: exercise ARM64 execution, not only Python import.
    emulator = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
    emulator.mem_map(0x1000, 0x1000)
    emulator.mem_write(0x1000, bytes.fromhex("400580d2"))
    emulator.emu_start(0x1000, 0x1004)
    assert emulator.reg_read(UC_ARM64_REG_X0) == 42
    assert "Android Debug Bridge" in run("adb", "version")
    assert run("frida", "--version").strip()
    return f"{package}: APK/DEX parse and rebuild, signing, ARM64 Unicorn/Qiling and unidbg JNI; ADB/Frida clients"


def check_blockchain(root: Path) -> str:
    assert "forge" in run("forge", "--version").lower()
    assert "cast" in run("cast", "--version").lower()
    source = root / "Counter.sol"
    source.write_text("pragma solidity ^0.8.26; contract Counter { uint public n; function inc() public { n++; } }\n")
    output = run("solc", "--bin", str(source), timeout=90)
    assert "Binary:" in output
    analysis = run("slither", str(source), "--solc", "solc",
                   "--print", "contract-summary", timeout=150)
    assert "Counter" in analysis
    node = subprocess.Popen(["anvil", "--host", "127.0.0.1", "--port", "18545", "--silent"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        from web3 import Web3

        rpc = Web3(Web3.HTTPProvider("http://127.0.0.1:18545", request_kwargs={"timeout": 2}))
        for _ in range(50):
            if node.poll() is not None:
                raise RuntimeError(f"anvil exited early: {node.stderr.read()[-1000:]}")
            if rpc.is_connected():
                break
            time.sleep(0.2)
        assert rpc.is_connected()
        assert rpc.eth.chain_id > 0
    finally:
        node.terminate()
        try:
            node.wait(timeout=10)
        except subprocess.TimeoutExpired:
            node.kill()
            node.wait()
    return "solc compilation, Slither analysis and Anvil RPC"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    results: dict[str, dict] = {}

    def check(name: str, func) -> None:
        try:
            detail = func()
            results[name] = {"ok": True, "detail": detail}
        except Exception as exc:
            results[name] = {"ok": False, "error": str(exc)}

    with tempfile.TemporaryDirectory(prefix="ctf-smoke-") as directory:
        root = Path(directory)
        try:
            browser_details = check_web_and_osint(root)
            for category, detail in browser_details.items():
                results[category] = {"ok": True, "detail": detail}
        except Exception as exc:
            for category in ("web", "osint"):
                results[category] = {"ok": False, "error": str(exc)}
        check("pwn", lambda: "amd64/i386 execution and GDB; ARM/MIPS QEMU entry points" if compile_elf(root) else "")
        if (root / "fixture64").exists():
            check("reverse", lambda: check_reverse(root / "fixture64", root))
        else:
            results["reverse"] = {"ok": False, "error": "ELF fixture unavailable"}
        check("crypto", check_crypto)
        check("forensics", lambda: check_forensics(root))
        check("stego", lambda: check_stego(root))
        check("misc", lambda: check_misc(root))
        check("mobile", lambda: check_mobile(root))
        check("blockchain", lambda: check_blockchain(root))
    report = {"ok": all(item["ok"] for item in results.values()), "categories": results}
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        for category, status in results.items():
            print(f"{category}: {status.get('detail') if status['ok'] else status['error']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
