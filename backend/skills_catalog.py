"""Progressive-disclosure domain playbooks and stuck-keyword extractor for CTF analysis."""

from __future__ import annotations

import re

CTF_SKILL_PLAYBOOKS: dict[str, dict[str, str]] = {
    "web": {
        "title": "Web Application Analysis Playbook",
        "guide": (
            "1. Map endpoints, headers, cookies, robots/sitemap, OpenAPI/GraphQL schemas, and client JS bundles first.\n"
            "2. Check authentication/session token structure (JWT header/claims, signed cookies, role checks) and authorization boundaries.\n"
            "3. Inspect server-side template rendering, query construction, file path resolution, SSRF/redirect handling, and deserialization paths.\n"
            "4. Verify every hypothesis with minimal reproducible HTTP requests and inspect exact status codes and response bodies."
        ),
    },
    "pwn": {
        "title": "Binary Service & Memory Analysis Playbook",
        "guide": (
            "1. Start with `file`, `checksec`, `ldd`, `strings`, and disassembly of `main`/input handlers.\n"
            "2. Identify binary mitigations (NX, PIE, Canary, RELRO, seccomp filters via `seccomp-tools`) and libc version.\n"
            "3. Use persistent `pty_start` with `gdb` to confirm offsets, stack/heap layout, and register states deterministically.\n"
            "4. Keep scripts under `/challenge/workspace/` and test locally first before validating against the target service."
        ),
    },
    "reverse": {
        "title": "Reverse Engineering & Decompilation Playbook",
        "guide": (
            "1. Run `file`, `strings`, `readelf`/`objdump`, and check packing/obfuscation indicators (UPX, PyInstaller, .NET, WebAssembly, Go, Rust).\n"
            "2. If MCP analysis tools (`list_analysis_tools` / `search_analysis_tools`) are available (IDA/JADX/REA), inspect key symbols and xrefs first.\n"
            "3. Extract validation logic, custom alphabets, lookup tables, or state machines; model constraints with `z3` or clean Python inversion scripts.\n"
            "4. Validate candidate solutions against the target binary locally to confirm exact acceptance."
        ),
    },
    "crypto": {
        "title": "Cryptography & Mathematical Analysis Playbook",
        "guide": (
            "1. Read the full source script carefully to identify primitive types (RSA, ECC, AES modes, PRNG/LCG/MT19937, hash length extension, lattice).\n"
            "2. Check parameter sizes, reused nonces/keys, small exponents, partial leakage, padding oracles, and linear/modular relations.\n"
            "3. Prototype mathematical inversions in Python (`sympy`, `gmpy2`, `pycryptodome`, `z3`, `sage` if installed) and self-test on toy keys first.\n"
            "4. Cross-check recovered plaintext encoding (hex, UTF-8, base64, big-endian bytes)."
        ),
    },
    "forensics": {
        "title": "Forensics, Traffic & Artifact Analysis Playbook",
        "guide": (
            "1. Identify container/file formats (`file`, `binwalk`, `exiftool`, `tshark`, `volatility`/filesystem tools) before carving.\n"
            "2. For PCAPs: inspect protocol hierarchy, HTTP/DNS/TCP streams, TLS keylogs, and transferred objects with `tshark`.\n"
            "3. For images/audio/archives: check headers/magic bytes, metadata, trailing data, LSB planes, and password/plaintext clues.\n"
            "4. Save extracted artifacts to `/challenge/workspace/` and verify hashes/timestamps."
        ),
    },
    "misc": {
        "title": "Miscellaneous & Multi-Stage Puzzle Playbook",
        "guide": (
            "1. Inspect every file in `/challenge/distfiles/` (`file`, `ls -la`, `strings`, hex header) so hidden files or extensions are not missed.\n"
            "2. Check layered encodings (base64/32/85, hex, rot, compression, QR/barcodes, esoteric languages, git history).\n"
            "3. Automate repetitive decoding or search steps with short Python scripts and verify intermediate outputs."
        ),
    },
    "mobile": {
        "title": "Android / Mobile Application Analysis Playbook",
        "guide": (
            "1. Inspect `AndroidManifest.xml`, exported components, resources, and `lib/` native `.so` files.\n"
            "2. Use JADX MCP or `apktool`/decompiled Java/Smali to trace entry points, JNI bindings, and verification routines.\n"
            "3. Correlate Java-layer wrappers with native binary checks before building a standalone verification script."
        ),
    },
}

_STUCK_KEYWORD_RULES: tuple[tuple[str, str], ...] = (
    (r"\b(?:postgresql|postgres|pgsql|pg_roles)\b", "PostgreSQL"),
    (r"\b(?:mysql|mariadb)\b", "MySQL"),
    (r"\b(?:sqlite|sqlite3)\b", "SQLite"),
    (r"\b(?:sql|sqli|union select)\b|SQL注入", "SQL injection"),
    (r"\b(?:ssti|jinja2|twig|freemarker)\b", "SSTI template"),
    (r"\b(?:jwt|jwk|rs256|hs256)\b", "JWT"),
    (r"\b(?:ssrf|gopher|redirect)\b", "SSRF"),
    (r"\b(?:pickle|yaml|snakeyaml|deserializ)\b", "deserialization"),
    (r"\b(?:rsa|coppersmith|wiener|crt|hastad)\b", "RSA"),
    (r"\b(?:ecc|ecdsa|secp256|elliptic)\b", "ECC"),
    (r"\b(?:lcg|mt19937|mersenne|prng)\b", "PRNG"),
    (r"\b(?:heap|tcache|fastbin|unsorted bin|house of)\b", "heap"),
    (r"\b(?:rop|ret2libc|sigreturn|srop|pie|canary)\b", "ROP binary"),
    (r"\b(?:pcap|tshark|wireshark)\b", "PCAP forensics"),
    (r"\b(?:apk|smali|jni|android|dex)\b", "Android JNI"),
    (r"\b(?:wasm|webassembly)\b", "WebAssembly"),
    (r"\b(?:elf|ghidra|ida|angr|z3)\b", "reverse z3"),
)


def load_skill_playbook(domain: str) -> dict[str, object]:
    """Return a concise domain playbook on demand (progressive disclosure)."""
    key = (domain or "").strip().lower()
    aliases = {
        "rev": "reverse",
        "re": "reverse",
        "binary": "pwn",
        "stego": "forensics",
        "android": "mobile",
        "apk": "mobile",
    }
    key = aliases.get(key, key)
    if key in CTF_SKILL_PLAYBOOKS:
        entry = CTF_SKILL_PLAYBOOKS[key]
        return {"ok": True, "domain": key, "title": entry["title"], "playbook": entry["guide"]}
    return {
        "ok": False,
        "available_domains": sorted(CTF_SKILL_PLAYBOOKS.keys()),
        "error": f"Unknown domain {domain!r}; choose from {', '.join(sorted(CTF_SKILL_PLAYBOOKS.keys()))}",
    }


def extract_stuck_keywords(text: str) -> str:
    """Extract concise technical search keywords from recent tool output for Auto-RAG when stuck."""
    if not text:
        return ""
    found: list[str] = []
    for pattern, term in _STUCK_KEYWORD_RULES:
        if re.search(pattern, text, re.IGNORECASE) and term not in found:
            found.append(term)
        if len(found) >= 4:
            break
    return " ".join(found)
