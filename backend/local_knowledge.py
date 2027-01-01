"""Curated, immutable local Markdown knowledge snapshots and review inbox."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Mapping
from contextlib import closing, contextmanager
from pathlib import Path

import yaml

from backend.external_knowledge import ExternalKnowledge, _connect_readonly, _digest, _words
from backend.knowledge import _clean_text

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL_KNOWLEDGE_DIR = REPO_ROOT / "knowledge" / "local"
LOCAL_KNOWLEDGE_INDEX_DIR = REPO_ROOT / ".runtime" / "knowledge-local"
KNOWLEDGE_INBOX_DIR = REPO_ROOT / "knowledge" / "inbox"
LOCAL_INDEX_VERSION = 2
MAX_LOCAL_MARKDOWN_BYTES = 5 * 1024 * 1024
LOCAL_SOURCE = "local-curated"
LOCAL_ID_PREFIX = "local:"

_SENSITIVE = re.compile(
    r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>()]+|"
    r"\bbearer\s+\S+|"
    r"\b(?:[a-z0-9_.-]*(?:authorization|cookie|session(?:id)?|api[_-]?key|"
    r"access[_-]?key|password|passwd|secret|token)|flag|answer|candidate)\s*[:=]\s*(?:(?:bearer|token|basic)\s+)?[^\s,;]+|"
    r"\b(?:[\w.-]+)?\{[^\r\n{}]{1,512}\}|\bsk-[A-Za-z0-9_-]{12,}"
)


def normalized_keywords(query: str) -> str:
    """Stable, bounded query metadata for de-duplication and trace events."""
    return " ".join(_words(_SENSITIVE.sub(" ", query))[:32])[:240]


def redact_draft_text(value: object, *, known_flag: str = "") -> str:
    text = str(value or "")
    if known_flag:
        text = text.replace(known_flag, "[redacted]")
    text = _SENSITIVE.sub("[redacted]", text)
    return _clean_text(text, known_flag=known_flag)


def _is_link(path: Path) -> bool:
    """Include Windows junctions, which are not reported by is_symlink()."""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


@contextmanager
def _index_lock(root: Path):
    """Serialize index publication and draft approval across processes."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".index.lock").open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + 30
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for local knowledge index lock") from exc
                time.sleep(0.1)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class LocalKnowledge(ExternalKnowledge):
    """Reuse the upstream FTS5 schema and ranking over a separate local source."""

    def __init__(self, root: str | Path = LOCAL_KNOWLEDGE_INDEX_DIR, snapshot_id: str = "") -> None:
        super().__init__(root, snapshot_id)

    @classmethod
    def index(cls, source_dir: str | Path = LOCAL_KNOWLEDGE_DIR,
              root: str | Path = LOCAL_KNOWLEDGE_INDEX_DIR) -> dict:
        root = Path(root).resolve()
        with _index_lock(root):
            return cls._index_locked(source_dir, root)

    @classmethod
    def _index_locked(cls, source_dir: str | Path, root: str | Path) -> dict:
        if _is_link(Path(source_dir)):
            raise ValueError("Local knowledge directory must not be a symlink or junction")
        source = Path(source_dir).resolve()
        root = Path(root).resolve()
        if not source.is_dir():
            raise ValueError(f"Local knowledge directory does not exist: {source}")
        files: list[tuple[str, Path, bytes]] = []
        skipped: list[tuple[str, str]] = []
        for path in sorted(source.rglob("*")):
            if not path.is_file() and not _is_link(path):
                continue
            rel = path.relative_to(source).as_posix()
            if _is_link(path) or any(_is_link(part) for part in path.parents if part != source):
                skipped.append((rel, "symbolic link ignored"))
                continue
            if path.suffix.lower() != ".md":
                skipped.append((rel, "non-Markdown file ignored"))
                continue
            raw = path.read_bytes()
            if len(raw) > MAX_LOCAL_MARKDOWN_BYTES or b"\0" in raw[:4096]:
                skipped.append((rel, "oversized or binary Markdown ignored"))
                continue
            try:
                raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                skipped.append((rel, "non-UTF-8 Markdown ignored"))
                continue
            files.append((rel, path, raw))
        digest = hashlib.sha256()
        digest.update(f"local-index-v{LOCAL_INDEX_VERSION}\n".encode())
        for rel, _, raw in files:
            digest.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(raw).digest())
        for rel, reason in sorted(skipped):
            digest.update(b"\0diagnostic\0" + rel.encode("utf-8") + b"\0" + reason.encode("utf-8"))
        snapshot_id = f"local-v{LOCAL_INDEX_VERSION}-{digest.hexdigest()[:24]}"
        target = root / "snapshots" / snapshot_id
        root.mkdir(parents=True, exist_ok=True)
        if not (target / "index.sqlite3").is_file():
            building = root / (".building-" + uuid.uuid4().hex)
            staged = building / "source"
            try:
                staged.mkdir(parents=True)
                for rel, _, raw in files:
                    out = staged / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(raw)
                cls._build(staged, building / "index.sqlite3", cls(root, "disabled"))
                if skipped:
                    db = sqlite3.connect(building / "index.sqlite3")
                    try:
                        db.executemany("INSERT INTO diagnostics VALUES (?, ?)", skipped)
                        db.commit()
                    finally:
                        db.close()
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and not (target / "index.sqlite3").is_file():
                    shutil.rmtree(target, ignore_errors=True)
                if not target.exists():
                    building.rename(target)
            finally:
                if building.exists():
                    shutil.rmtree(building)
        manifest = {"snapshot_id": snapshot_id, "index_version": LOCAL_INDEX_VERSION,
                    "source": LOCAL_SOURCE, "indexed_at": time.time()}
        temporary = root / (".current-" + uuid.uuid4().hex + ".json")
        temporary.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        temporary.replace(root / "current.json")
        return manifest

    def search(self, query: str, *, category: str = "", kind: str = "", limit: int = 5,
               expand: bool = True) -> list[dict]:
        out = []
        statuses: dict[str, str] = {}
        for hit in super().search(query, category=category, kind=kind, limit=limit, expand=expand):
            raw_id = hit["document_id"]
            if raw_id not in statuses:
                statuses[raw_id] = self._verification_status(raw_id)
            out.append({**hit, "document_id": LOCAL_ID_PREFIX + hit["document_id"],
                        "path": "knowledge/local/" + hit["path"],
                        "source": LOCAL_SOURCE, "source_url": "",
                        "verification_status": statuses[raw_id]})
        return out

    def _verification_status(self, document_id: str) -> str:
        """Read reviewed status from the hashed source copy in this snapshot."""
        if self.snapshot is None:
            return "unknown"
        with closing(_connect_readonly(self.snapshot / "index.sqlite3")) as db:
            doc = self._document(db, document_id)
            raw = (self.snapshot / "source" / doc["path"]).read_bytes()
            if _digest(raw) != doc["sha256"]:
                raise ValueError("Knowledge snapshot file hash mismatch")
        content = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        if not content.startswith("---\n") or "\n---\n" not in content[4:]:
            return "unknown"
        try:
            metadata = yaml.safe_load(content.split("\n---\n", 1)[0].removeprefix("---\n"))
        except yaml.YAMLError:
            return "unknown"
        status = metadata.get("verification_status") if isinstance(metadata, dict) else None
        return status if status in {"pending", "verified"} else "unknown"

    def read(self, document_id: str, *, start_line: int = 1, line_count: int = 120,
             char_offset: int = 0) -> dict:
        if not document_id.startswith(LOCAL_ID_PREFIX):
            raise ValueError("Not a local knowledge document ID")
        result = super().read(document_id.removeprefix(LOCAL_ID_PREFIX), start_line=start_line,
                              line_count=line_count, char_offset=char_offset)
        status = self._verification_status(document_id.removeprefix(LOCAL_ID_PREFIX))
        related = [{**item, "document_id": LOCAL_ID_PREFIX + item["document_id"],
                    "path": "knowledge/local/" + item["path"], "source": LOCAL_SOURCE}
                   for item in result["related_files"]]
        result.update(document_id=document_id, path="knowledge/local/" + result["path"],
                      source=LOCAL_SOURCE, verification_status=status, related_files=related)
        return result


def pin_local_snapshot(run_id: str, root: str | Path = LOCAL_KNOWLEDGE_INDEX_DIR) -> str:
    """Only call for a new run; absent manifests on resumed runs mean legacy behavior."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", run_id):
        raise ValueError("Invalid run ID for local knowledge snapshot")
    root = Path(root).resolve()
    path = root / "runs" / (run_id + ".json")
    if path.exists():
        return str(json.loads(path.read_text(encoding="utf-8"))["snapshot_id"])
    snapshot_id = LocalKnowledge(root).snapshot_id
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps({"run_id": run_id, "snapshot_id": snapshot_id,
                                     "created_at": time.time()}), encoding="utf-8")
    temporary.replace(path)
    return snapshot_id


def local_snapshot_for_run(run_id: str, root: str | Path = LOCAL_KNOWLEDGE_INDEX_DIR) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", run_id):
        return ""
    path = Path(root).resolve() / "runs" / (run_id + ".json")
    if not path.is_file():
        return ""
    return str(json.loads(path.read_text(encoding="utf-8"))["snapshot_id"])


def write_verified_draft(meta, result, confirmation_source: str, *, run_id: str = "",
                         inbox_dir: str | Path | None = None) -> Path | None:
    """Create a review draft from a verified outcome without a model call."""
    if confirmation_source not in {"platform_confirmed", "independent_quorum"}:
        return None
    if confirmation_source == "independent_quorum" and (
        getattr(result, "status", "") != "verified" or len(set(getattr(result, "verified_by", ()))) < 2
    ):
        return None
    flag = str(getattr(result, "flag", "") or "")
    if not flag:
        return None
    summary = redact_draft_text(getattr(result, "findings_summary", ""), known_flag=flag)
    steps = [redact_draft_text(step, known_flag=flag)
             for step in getattr(result, "solution_steps", ())[:12]]
    steps = [step for step in steps if step]
    if len(summary) < 24 and not steps:
        return None
    title = redact_draft_text(getattr(meta, "name", "Unknown"), known_flag=flag)[:120]
    slug = re.sub(r"[^a-z0-9-]+", "-", title.lower()).strip("-")[:50] or "verified-method"
    key = _digest((run_id + "\0" + title + "\0" + summary).encode("utf-8"))[:12]
    path = Path(inbox_dir or KNOWLEDGE_INBOX_DIR) / f"{slug}-{key}.md"
    if path.exists():
        return path
    body = ["---", f"title: {json.dumps(title, ensure_ascii=False)}",
            f"source_challenge: {json.dumps(title, ensure_ascii=False)}",
            f"confirmation_source: {confirmation_source}", "verification_status: verified",
            f"run_id: {json.dumps(run_id)}", "---", "", f"# {title}", "",
            "## 可复用方法", "", summary or "参见下列验证步骤。", ""]
    if steps:
        body.extend(["## 验证步骤", ""])
        body.extend(f"{index}. {step}" for index, step in enumerate(steps, 1))
        body.append("")
    content = "\n".join(body)
    if _SENSITIVE.search(content):
        raise ValueError("Draft still contains sensitive material")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def distill_writeup_to_inbox(
    challenge_meta: dict | object,
    sections: Mapping[str, object],
    confirmation_source: str,
    *,
    flag: str = "",
    run_id: str = "",
    inbox_dir: str | Path | None = None,
) -> Path | None:
    """Distill a completed verified/confirmed writeup into a strictly redacted knowledge/inbox draft."""
    if confirmation_source not in {"platform_confirmed", "independent_quorum", "locally_verified"}:
        return None
    if isinstance(challenge_meta, dict):
        raw_name = str(challenge_meta.get("name") or "Unknown")
        raw_cat = str(challenge_meta.get("category") or "")
    else:
        raw_name = str(getattr(challenge_meta, "name", "Unknown") or "Unknown")
        raw_cat = str(getattr(challenge_meta, "category", "") or "")

    def _scrub(val: object) -> str:
        txt = redact_draft_text(val, known_flag=flag)
        for _ in range(6):
            if not _SENSITIVE.search(txt):
                break
            txt = _SENSITIVE.sub("[redacted]", txt)
        return txt.strip()

    principle = _scrub(sections.get("principle") or "")
    raw_steps = sections.get("steps")
    steps = [_scrub(s) for s in (raw_steps if isinstance(raw_steps, (list, tuple)) else ())[:12]]
    steps = [s for s in steps if s]
    raw_env = sections.get("environment")
    env_items = [_scrub(e) for e in (raw_env if isinstance(raw_env, (list, tuple)) else ())[:10]]
    env_items = [e for e in env_items if e]
    exp_usage = _scrub(sections.get("exp_usage") or "")

    if not principle and not steps:
        return None
    if "已有 Flag 记录，但缺少可审计的解题过程" in principle:
        return None

    clean_title = _scrub(raw_name)[:120] or "Verified Challenge"
    clean_cat = _scrub(raw_cat)[:40]
    slug_base = f"{clean_cat}-{clean_title}" if clean_cat else clean_title
    slug = re.sub(r"[^a-z0-9\u4e00-\u9fff-]+", "-", slug_base.lower()).strip("-")[:50] or "distilled-method"
    key = _digest((run_id + "\0" + clean_title + "\0" + principle).encode("utf-8"))[:12]
    target_inbox = Path(inbox_dir or KNOWLEDGE_INBOX_DIR)
    path = target_inbox / f"{slug}-{key}.md"
    if path.exists():
        return path

    v_status = "verified" if confirmation_source in {"platform_confirmed", "independent_quorum"} else "pending"
    fm_lines = [
        "---",
        f"title: {json.dumps(clean_title, ensure_ascii=False)}",
        f"source_challenge: {json.dumps(clean_title, ensure_ascii=False)}",
    ]
    if clean_cat:
        fm_lines.append(f"category: {json.dumps(clean_cat, ensure_ascii=False)}")
    fm_lines.extend(
        [
            f"confirmation_source: {confirmation_source}",
            f"verification_status: {v_status}",
            f"run_id: {json.dumps(_scrub(run_id), ensure_ascii=False)}",
            "---",
            "",
            f"# {clean_title}" + (f" ({clean_cat})" if clean_cat else ""),
            "",
            "## 漏洞原理与攻击切入点",
            "",
            principle or "参见下方可复用复现步骤。",
            "",
        ]
    )
    if env_items:
        fm_lines.extend(["## 关键环境与特征指纹", ""])
        fm_lines.extend(f"- {item}" for item in env_items)
        fm_lines.append("")
    if steps:
        fm_lines.extend(["## 可复用求解步骤", ""])
        fm_lines.extend(f"{idx}. {step}" for idx, step in enumerate(steps, 1))
        fm_lines.append("")
    if exp_usage:
        fm_lines.extend(["## 自动化复现要点", "", exp_usage, ""])

    content = "\n".join(fm_lines)
    if _SENSITIVE.search(content):
        content = _SENSITIVE.sub("[redacted]", content)
    if _SENSITIVE.search(content):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def approve_draft(draft: str | Path, *, inbox_dir: str | Path = KNOWLEDGE_INBOX_DIR,
                  source_dir: str | Path = LOCAL_KNOWLEDGE_DIR,
                  index_root: str | Path = LOCAL_KNOWLEDGE_INDEX_DIR,
                  allow_operator_review: bool = False) -> dict:
    inbox = Path(inbox_dir).resolve()
    candidate = Path(draft)
    if candidate.is_absolute():
        raw_path = candidate
    else:
        cwd_candidate = Path.cwd() / candidate
        try:
            cwd_candidate.resolve(strict=False).relative_to(inbox)
            raw_path = cwd_candidate
        except ValueError:
            raw_path = inbox / candidate
    path = raw_path.resolve()
    try:
        rel = path.relative_to(inbox)
        if raw_path.is_absolute():
            # Keep raw_path un-resolved relative to inbox so symlink components remain detectable
            try:
                raw_rel = raw_path.relative_to(inbox)
            except ValueError:
                raw_rel = raw_path.parent.resolve().relative_to(inbox) / raw_path.name
        else:
            raw_rel = raw_path.relative_to(inbox)
    except ValueError as exc:
        raise ValueError("Draft must be inside knowledge/inbox") from exc
    if _is_link(raw_path) or any(_is_link(inbox.joinpath(*raw_rel.parts[:index]))
           for index in range(1, len(raw_rel.parts) + 1)) or (
        path.suffix.lower() != ".md" or not path.is_file()
    ):
        raise ValueError("Draft must be a regular Markdown file in knowledge/inbox")
    raw = path.read_bytes()
    if len(raw) > MAX_LOCAL_MARKDOWN_BYTES or b"\0" in raw[:4096]:
        raise ValueError("Draft exceeds the Markdown size limit or contains binary data")
    content = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if _SENSITIVE.search(content):
        raise ValueError("Draft contains a flag, URL, credential, or session value")
    if not content.startswith("---\n") or "\n---\n" not in content[4:]:
        if not allow_operator_review:
            raise ValueError("Draft is missing review metadata")
        fm_dict: dict = {
            "source_challenge": "operator_curated",
            "confirmation_source": "operator_reviewed",
            "verification_status": "verified",
        }
        rewritten_content: str | None = (
            "---\n" + yaml.safe_dump(fm_dict, allow_unicode=True, sort_keys=False).strip() + "\n---\n\n" + content
        )
    else:
        fm_raw, body_rest = content.split("\n---\n", 1)
        try:
            metadata = yaml.safe_load(fm_raw.removeprefix("---\n"))
        except yaml.YAMLError as exc:
            raise ValueError(f"Draft has invalid YAML frontmatter: {exc}") from exc
        strict_ok = (
            isinstance(metadata, dict)
            and metadata.get("verification_status") == "verified"
            and metadata.get("confirmation_source") in {"platform_confirmed", "independent_quorum"}
            and bool(metadata.get("source_challenge"))
        )
        rewritten_content = None
        if not strict_ok:
            if not allow_operator_review or not isinstance(metadata, dict):
                raise ValueError("Draft lacks confirmed source and verification metadata")
            updated_meta = dict(metadata)
            updated_meta["verification_status"] = "verified"
            if updated_meta.get("confirmation_source") not in {"platform_confirmed", "independent_quorum"}:
                updated_meta["confirmation_source"] = "operator_reviewed"
            if not updated_meta.get("source_challenge"):
                updated_meta["source_challenge"] = "operator_curated"
            rewritten_content = (
                "---\n"
                + yaml.safe_dump(updated_meta, allow_unicode=True, sort_keys=False).strip()
                + "\n---\n"
                + body_rest
            )
    if _is_link(Path(source_dir)):
        raise ValueError("Local knowledge directory must not be a symlink or junction")
    source = Path(source_dir).resolve()
    destination = source / rel
    with _index_lock(Path(index_root).resolve()):
        if any(_is_link(source.joinpath(*rel.parts[:index]))
               for index in range(1, len(rel.parts) + 1)):
            raise ValueError("Curated document destination must not contain a symlink or junction")
        if destination.exists() or _is_link(destination):
            raise ValueError(f"Curated document already exists: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if rewritten_content is not None:
            destination.write_text(rewritten_content, encoding="utf-8")
        else:
            shutil.copy2(path, destination)
        try:
            manifest = LocalKnowledge._index_locked(source, index_root)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        path.unlink(missing_ok=True)
    return {"path": destination.as_posix(), "snapshot_id": manifest["snapshot_id"]}
