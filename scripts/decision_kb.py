#!/usr/bin/env python3
"""Local storage and compact retrieval for the Decision Knowledge Base plugin."""

from __future__ import annotations

import argparse
from array import array
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from datetime import date as Date
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


PLUGIN_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR_NAME = ".decision-kb"
INDEX_NAME = "index.sqlite3"
SCHEMA_VERSION = 1
SCRIPT_VERSION = "0.1.0"
INDEX_SCHEMA_VERSION = 2
SEMANTIC_MODEL = "BAAI/bge-small-zh-v1.5"
SEMANTIC_PACKAGE = "fastembed==0.8.0"
SEMANTIC_DIMENSION = 512
SEMANTIC_CONFIDENCE_THRESHOLD = 0.72
SEMANTIC_RRF_K = 1

SECTION_NAMES = {
    "决策摘要": "summary",
    "背景": "context",
    "最终决策": "decision_text",
    "理由与权衡": "rationale",
}

ALLOWED_INPUT_FIELDS = {
    "id",
    "title",
    "date",
    "status",
    "scope",
    "summary",
    "context",
    "decision",
    "alternatives",
    "rationale",
    "consequences",
    "risks",
    "revisit_triggers",
    "revisit_date",
    "owner",
    "stakeholders",
    "tags",
    "evidence",
}

STOP_TERMS = {
    "the",
    "and",
    "or",
    "with",
    "about",
    "what",
    "which",
    "this",
    "that",
    "我们",
    "这个",
    "那个",
    "相关",
    "决策",
    "历史",
    "什么",
    "是否",
    "怎么",
    "如何",
}


class DecisionKBError(Exception):
    """An actionable, user-facing error."""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _print_json(value: Any) -> None:
    print(_compact_json(value))


def _atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _config_path() -> Path:
    override = os.environ.get("DECISION_KB_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    codex_home = os.environ.get("CODEX_HOME")
    base = Path(codex_home).expanduser() if codex_home else Path.home() / ".codex"
    return (base / "state" / "decision-knowledge-base" / "config.json").resolve()


def _default_kb_path() -> Path:
    return (_config_path().parent / "knowledge-base").resolve()


def _load_config() -> dict[str, Any] | None:
    path = _config_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DecisionKBError(f"无法读取绑定配置 {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise DecisionKBError(f"配置格式无效：{path}")
    return data


def _write_config_updates(updates: dict[str, Any]) -> dict[str, Any]:
    payload = dict(_load_config() or {})
    payload.setdefault("version", 1)
    payload.update(updates)
    _atomic_write(_config_path(), json.dumps(payload, ensure_ascii=False, indent=2) + "\n", 0o600)
    return payload


def _write_config(kb_path: Path) -> None:
    _write_config_updates(
        {
            "knowledge_base_path": str(kb_path),
            "bound_at": _now_iso(),
        }
    )


def _bound_path() -> Path:
    config = _load_config()
    if not config or not config.get("knowledge_base_path"):
        raise DecisionKBError(
            "尚未绑定决策知识库。请先选择路径；建议默认路径为 "
            f"{_default_kb_path()}"
        )
    path = Path(str(config["knowledge_base_path"])).expanduser().resolve()
    if not path.exists() or not path.is_dir():
        raise DecisionKBError(f"已绑定的知识库路径不存在或不是目录：{path}")
    return path


def _semantic_defaults() -> dict[str, Any]:
    state_dir = _config_path().parent
    runtime_dir = state_dir / "semantic-runtime"
    return {
        "enabled": False,
        "provider": "fastembed",
        "model": SEMANTIC_MODEL,
        "dimension": SEMANTIC_DIMENSION,
        "python": str(runtime_dir / "bin" / "python"),
        "cache_dir": str(state_dir / "semantic-model-cache"),
    }


def _semantic_settings(config: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = _semantic_defaults()
    source = (config if config is not None else (_load_config() or {})).get("semantic")
    if isinstance(source, dict):
        settings.update(source)
    if os.environ.get("DECISION_KB_SEMANTIC_PYTHON"):
        settings["python"] = os.environ["DECISION_KB_SEMANTIC_PYTHON"]
        settings["enabled"] = True
    if os.environ.get("DECISION_KB_SEMANTIC_MODEL"):
        settings["model"] = os.environ["DECISION_KB_SEMANTIC_MODEL"]
    if os.environ.get("DECISION_KB_SEMANTIC_DIMENSION"):
        settings["dimension"] = int(os.environ["DECISION_KB_SEMANTIC_DIMENSION"])
    if os.environ.get("DECISION_KB_SEMANTIC_CACHE"):
        settings["cache_dir"] = os.environ["DECISION_KB_SEMANTIC_CACHE"]
    return settings


def _semantic_worker_path() -> Path:
    override = os.environ.get("DECISION_KB_SEMANTIC_WORKER")
    if override:
        return Path(override).expanduser().resolve()
    return (PLUGIN_ROOT / "scripts" / "semantic_embedder.py").resolve()


def _semantic_status(config: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = _semantic_settings(config)
    python_path = Path(str(settings["python"])).expanduser()
    worker_path = _semantic_worker_path()
    enabled = bool(settings.get("enabled"))
    configured = enabled and python_path.is_file() and worker_path.is_file()
    return {
        "enabled": enabled,
        "configured": configured,
        "provider": str(settings.get("provider", "fastembed")),
        "model": str(settings.get("model", SEMANTIC_MODEL)),
        "dimension": int(settings.get("dimension", SEMANTIC_DIMENSION)),
        "python": str(python_path),
        "cache_dir": str(Path(str(settings["cache_dir"])).expanduser()),
    }


def _run_process(
    command: list[str], *, description: str, timeout: int = 600
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            command,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise DecisionKBError(f"{description}超时。") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if len(detail) > 1200:
            detail = detail[-1200:]
        raise DecisionKBError(f"{description}失败：{detail or '未知错误'}")
    return result


def _embed_texts(texts: list[str], settings: dict[str, Any]) -> list[list[float]]:
    if not texts:
        return []
    python_path = Path(str(settings["python"])).expanduser()
    worker_path = _semantic_worker_path()
    if not bool(settings.get("enabled")):
        raise DecisionKBError("语义第二通道尚未启用。")
    if not python_path.is_file():
        raise DecisionKBError(f"语义运行时不存在：{python_path}")
    if not worker_path.is_file():
        raise DecisionKBError(f"语义工作脚本不存在：{worker_path}")

    cache_dir = Path(str(settings["cache_dir"])).expanduser().resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="decision-kb-embed-") as temp_dir:
        temp_root = Path(temp_dir)
        input_path = temp_root / "input.json"
        output_path = temp_root / "output.json"
        input_path.write_text(
            json.dumps({"texts": texts}, ensure_ascii=False), encoding="utf-8"
        )
        _run_process(
            [
                str(python_path),
                str(worker_path),
                "--model",
                str(settings.get("model", SEMANTIC_MODEL)),
                "--cache-dir",
                str(cache_dir),
                "--input",
                str(input_path),
                "--output",
                str(output_path),
            ],
            description="语义向量计算",
            timeout=600,
        )
        try:
            payload = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DecisionKBError(f"语义工作脚本返回了无效结果：{exc}") from exc

    vectors = payload.get("vectors") if isinstance(payload, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise DecisionKBError("语义工作脚本返回的向量数量不匹配。")
    normalized: list[list[float]] = []
    expected_dimension = int(settings.get("dimension", SEMANTIC_DIMENSION))
    for raw_vector in vectors:
        if not isinstance(raw_vector, list) or not raw_vector:
            raise DecisionKBError("语义工作脚本返回了空向量。")
        try:
            vector = [float(value) for value in raw_vector]
        except (TypeError, ValueError) as exc:
            raise DecisionKBError("语义工作脚本返回了非数值向量。") from exc
        if expected_dimension and len(vector) != expected_dimension:
            raise DecisionKBError(
                f"语义向量维度不匹配：期望 {expected_dimension}，实际 {len(vector)}。"
            )
        norm = math.sqrt(sum(value * value for value in vector))
        if norm <= 0:
            raise DecisionKBError("语义工作脚本返回了零向量。")
        normalized.append([value / norm for value in vector])
    return normalized


def _normalize_binding_path(raw_path: str) -> Path:
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if path == Path(path.anchor):
        raise DecisionKBError("不能把文件系统根目录绑定为决策知识库。")
    if path.exists() and not path.is_dir():
        raise DecisionKBError(f"目标路径存在但不是目录：{path}")
    return path


def _parse_iso_date(value: str, field: str) -> str:
    try:
        return Date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise DecisionKBError(f"{field} 必须使用 YYYY-MM-DD 格式：{value}") from exc


def _as_string_list(value: Any, field: str) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list):
        items = value
    else:
        raise DecisionKBError(f"{field} 必须是字符串或字符串数组。")
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise DecisionKBError(f"{field} 只能包含字符串。")
        cleaned = " ".join(item.split()).strip()
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def _clean_multiline(value: Any, field: str) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise DecisionKBError(f"{field} 必须是字符串。")
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def _validate_flexible(value: Any, field: str) -> Any:
    if value in (None, "", []):
        return None
    if isinstance(value, str):
        return value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if isinstance(value, list):
        cleaned: list[Any] = []
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    cleaned.append(text)
            elif isinstance(item, dict):
                normalized = {
                    str(key): str(item_value).strip()
                    for key, item_value in item.items()
                    if item_value not in (None, "")
                }
                if normalized:
                    cleaned.append(normalized)
            else:
                raise DecisionKBError(f"{field} 数组只能包含字符串或对象。")
        return cleaned or None
    raise DecisionKBError(f"{field} 必须是字符串或数组。")


def _prepare_payload(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise DecisionKBError("输入 JSON 顶层必须是对象。")
    unknown = sorted(set(raw) - ALLOWED_INPUT_FIELDS)
    if unknown:
        raise DecisionKBError(f"输入包含未知字段：{', '.join(unknown)}")

    title = " ".join(_clean_multiline(raw.get("title"), "title").split())
    decision = _clean_multiline(raw.get("decision"), "decision")
    if not title:
        raise DecisionKBError("title 为必填字段。")
    if not decision:
        raise DecisionKBError("decision 为必填字段。")

    decision_date = str(raw.get("date") or Date.today().isoformat())
    decision_date = _parse_iso_date(decision_date, "date")
    revisit_date = str(raw.get("revisit_date") or "").strip()
    if revisit_date:
        revisit_date = _parse_iso_date(revisit_date, "revisit_date")

    record_id = str(raw.get("id") or f"D-{decision_date.replace('-', '')}-{secrets.token_hex(3)}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,80}", record_id):
        raise DecisionKBError("id 只能包含字母、数字、点、下划线和连字符，长度为 3–81。")

    status = " ".join(str(raw.get("status") or "active").split())
    if not status:
        raise DecisionKBError("status 不能为空。")

    summary = _clean_multiline(raw.get("summary"), "summary")
    if not summary:
        summary = " ".join(decision.split())
        if len(summary) > 180:
            summary = summary[:177].rstrip() + "…"

    return {
        "schema_version": SCHEMA_VERSION,
        "id": record_id,
        "title": title,
        "date": decision_date,
        "status": status,
        "scope": _clean_multiline(raw.get("scope"), "scope"),
        "summary": summary,
        "context": _clean_multiline(raw.get("context"), "context"),
        "decision": decision,
        "alternatives": _validate_flexible(raw.get("alternatives"), "alternatives"),
        "rationale": _clean_multiline(raw.get("rationale"), "rationale"),
        "consequences": _validate_flexible(raw.get("consequences"), "consequences"),
        "risks": _validate_flexible(raw.get("risks"), "risks"),
        "revisit_triggers": _validate_flexible(
            raw.get("revisit_triggers"), "revisit_triggers"
        ),
        "revisit_date": revisit_date,
        "owner": _clean_multiline(raw.get("owner"), "owner"),
        "stakeholders": _as_string_list(raw.get("stakeholders"), "stakeholders"),
        "tags": _as_string_list(raw.get("tags"), "tags"),
        "evidence": _validate_flexible(raw.get("evidence"), "evidence"),
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }


def _render_item(item: Any) -> str:
    if isinstance(item, str):
        return f"- {item}"
    if not isinstance(item, dict):
        return f"- {item}"
    if "option" in item:
        option = item.get("option", "")
        reason = item.get("reason_rejected", "")
        return f"- **{option}**" + (f" — 未采用原因：{reason}" if reason else "")
    if "url" in item:
        url = item.get("url", "")
        title = item.get("title") or url
        return f"- [{title}]({url})"
    parts = [f"{key}：{value}" for key, value in item.items()]
    return "- " + "；".join(parts)


def _render_flexible(value: Any) -> str:
    if value in (None, "", []):
        return ""
    if isinstance(value, str):
        return value
    return "\n".join(_render_item(item) for item in value)


def _render_markdown(record: dict[str, Any]) -> str:
    frontmatter_keys = [
        "schema_version",
        "id",
        "title",
        "date",
        "status",
        "scope",
        "owner",
        "stakeholders",
        "tags",
        "revisit_date",
        "created_at",
        "updated_at",
    ]
    lines = ["---"]
    for key in frontmatter_keys:
        value = record.get(key)
        if value not in (None, "", []):
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.extend(["---", "", f"# {record['title']}", ""])

    sections = [
        ("决策摘要", record["summary"]),
        ("背景", record["context"]),
        ("最终决策", record["decision"]),
        ("理由与权衡", record["rationale"]),
        ("备选方案", _render_flexible(record["alternatives"])),
        ("影响与后续", _render_flexible(record["consequences"])),
        ("风险", _render_flexible(record["risks"])),
        ("复盘条件", _render_flexible(record["revisit_triggers"])),
        ("证据与链接", _render_flexible(record["evidence"])),
    ]
    for heading, body in sections:
        if body:
            lines.extend([f"## {heading}", "", str(body).strip(), ""])
    return "\n".join(lines).rstrip() + "\n"


def _slugify(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title)
    slug = re.sub(r"[^\w\u3400-\u4dbf\u4e00-\u9fff-]+", "-", normalized)
    slug = re.sub(r"[-_]{2,}", "-", slug).strip("-_")
    return (slug[:60].rstrip("-_") or "decision")


def _parse_frontmatter(text: str, path: Path) -> tuple[dict[str, Any], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise DecisionKBError(f"记录缺少 frontmatter：{path}")
    try:
        end = next(index for index in range(1, len(lines)) if lines[index].strip() == "---")
    except StopIteration as exc:
        raise DecisionKBError(f"记录 frontmatter 未闭合：{path}") from exc

    metadata: dict[str, Any] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        if ":" not in line:
            raise DecisionKBError(f"记录 frontmatter 行无效：{path}: {line}")
        key, raw_value = line.split(":", 1)
        try:
            metadata[key.strip()] = json.loads(raw_value.strip())
        except json.JSONDecodeError:
            metadata[key.strip()] = raw_value.strip()
    body = "\n".join(lines[end + 1 :]).strip()
    return metadata, body


def _parse_sections(body: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current = ""
    for line in body.splitlines():
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match:
            current = match.group(1)
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    return {key: "\n".join(value).strip() for key, value in sections.items()}


def _unique(items: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _cjk_and_word_tokens(text: str, *, query: bool = False) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    terms: list[str] = re.findall(r"[a-z0-9]+", normalized)
    for run in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", normalized):
        if len(run) == 1:
            terms.append(run)
        else:
            terms.append(run)
            terms.extend(run[index : index + 2] for index in range(len(run) - 1))
            if len(run) >= 3:
                terms.extend(run[index : index + 3] for index in range(len(run) - 2))
    terms = [term for term in _unique(terms) if term not in STOP_TERMS]
    return terms[:32] if query else terms


def _record_from_file(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DecisionKBError(f"无法读取记录 {path}: {exc}") from exc
    metadata, body = _parse_frontmatter(text, path)
    if not metadata.get("id") or not metadata.get("title"):
        raise DecisionKBError(f"记录缺少 id 或 title：{path}")
    sections = _parse_sections(body)
    tags = metadata.get("tags") if isinstance(metadata.get("tags"), list) else []
    stakeholders = (
        metadata.get("stakeholders")
        if isinstance(metadata.get("stakeholders"), list)
        else []
    )
    record = {
        "id": str(metadata["id"]),
        "title": str(metadata["title"]),
        "decision_date": str(metadata.get("date", "")),
        "status": str(metadata.get("status", "")),
        "scope": str(metadata.get("scope", "")),
        "tags": [str(item) for item in tags],
        "owner": str(metadata.get("owner", "")),
        "stakeholders": [str(item) for item in stakeholders],
        "summary": sections.get("决策摘要", ""),
        "decision_text": sections.get("最终决策", ""),
        "rationale": sections.get("理由与权衡", ""),
        "context": sections.get("背景", ""),
        "content": text,
        "path": str(path.resolve()),
        "mtime_ns": path.stat().st_mtime_ns,
    }
    token_source = "\n".join(
        [
            record["title"],
            record["summary"],
            record["decision_text"],
            record["rationale"],
            record["context"],
            " ".join(record["tags"]),
            record["content"],
        ]
    )
    record["tokens"] = " ".join(_cjk_and_word_tokens(token_source))
    return record


class DecisionIndex:
    def __init__(self, kb_path: Path):
        self.kb_path = kb_path
        self.state_path = kb_path / STATE_DIR_NAME
        self.index_path = self.state_path / INDEX_NAME
        self.state_path.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.index_path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")
        try:
            self.connection.execute("PRAGMA journal_mode = WAL")
        except sqlite3.DatabaseError:
            pass
        self.fts_available = self._ensure_schema()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "DecisionIndex":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def _ensure_schema(self) -> bool:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                decision_date TEXT NOT NULL,
                status TEXT NOT NULL,
                scope TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                owner TEXT NOT NULL,
                stakeholders_json TEXT NOT NULL,
                summary TEXT NOT NULL,
                decision_text TEXT NOT NULL,
                rationale TEXT NOT NULL,
                context TEXT NOT NULL,
                content TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                mtime_ns INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS decisions_date_idx
                ON decisions(decision_date DESC);
            CREATE INDEX IF NOT EXISTS decisions_status_idx
                ON decisions(status);
            CREATE TABLE IF NOT EXISTS semantic_vectors (
                decision_id TEXT NOT NULL,
                model TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                dimension INTEGER NOT NULL,
                vector BLOB NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(decision_id, model)
            );
            CREATE TABLE IF NOT EXISTS semantic_query_vectors (
                query_hash TEXT NOT NULL,
                model TEXT NOT NULL,
                dimension INTEGER NOT NULL,
                vector BLOB NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(query_hash, model)
            );
            """
        )
        fts_available = True
        try:
            self.connection.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS decisions_fts USING fts5(
                    id UNINDEXED,
                    title,
                    summary,
                    decision_text,
                    rationale,
                    context,
                    tags,
                    content,
                    tokens,
                    tokenize = 'unicode61 remove_diacritics 2'
                )
                """
            )
        except sqlite3.OperationalError:
            fts_available = False
        self.connection.execute(f"PRAGMA user_version = {INDEX_SCHEMA_VERSION}")
        self.connection.commit()
        return fts_available

    def _delete_id(self, record_id: str) -> None:
        if self.fts_available:
            self.connection.execute("DELETE FROM decisions_fts WHERE id = ?", (record_id,))
        self.connection.execute(
            "DELETE FROM semantic_vectors WHERE decision_id = ?", (record_id,)
        )
        self.connection.execute("DELETE FROM decisions WHERE id = ?", (record_id,))

    def _upsert(self, record: dict[str, Any]) -> None:
        existing_id = self.connection.execute(
            "SELECT path FROM decisions WHERE id = ?", (record["id"],)
        ).fetchone()
        if existing_id and str(existing_id["path"]) != record["path"]:
            raise DecisionKBError(
                f"发现重复记录 ID {record['id']}："
                f"{existing_id['path']} 与 {record['path']}"
            )

        existing_path = self.connection.execute(
            "SELECT id FROM decisions WHERE path = ?", (record["path"],)
        ).fetchone()
        if existing_path and existing_path["id"] != record["id"]:
            self._delete_id(str(existing_path["id"]))

        self.connection.execute(
            "DELETE FROM semantic_vectors WHERE decision_id = ?", (record["id"],)
        )
        if self.fts_available:
            self.connection.execute("DELETE FROM decisions_fts WHERE id = ?", (record["id"],))
        self.connection.execute(
            """
            INSERT INTO decisions (
                id, title, decision_date, status, scope, tags_json, owner,
                stakeholders_json, summary, decision_text, rationale, context,
                content, path, mtime_ns
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title,
                decision_date=excluded.decision_date,
                status=excluded.status,
                scope=excluded.scope,
                tags_json=excluded.tags_json,
                owner=excluded.owner,
                stakeholders_json=excluded.stakeholders_json,
                summary=excluded.summary,
                decision_text=excluded.decision_text,
                rationale=excluded.rationale,
                context=excluded.context,
                content=excluded.content,
                path=excluded.path,
                mtime_ns=excluded.mtime_ns
            """,
            (
                record["id"],
                record["title"],
                record["decision_date"],
                record["status"],
                record["scope"],
                _compact_json(record["tags"]),
                record["owner"],
                _compact_json(record["stakeholders"]),
                record["summary"],
                record["decision_text"],
                record["rationale"],
                record["context"],
                record["content"],
                record["path"],
                record["mtime_ns"],
            ),
        )
        if self.fts_available:
            self.connection.execute(
                """
                INSERT INTO decisions_fts (
                    id, title, summary, decision_text, rationale, context,
                    tags, content, tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["title"],
                    record["summary"],
                    record["decision_text"],
                    record["rationale"],
                    record["context"],
                    " ".join(record["tags"]),
                    record["content"],
                    record["tokens"],
                ),
            )

    def sync(self) -> dict[str, Any]:
        decisions_path = self.kb_path / "decisions"
        decisions_path.mkdir(parents=True, exist_ok=True)
        disk_files = {
            str(path.resolve()): path
            for path in decisions_path.rglob("*.md")
            if path.is_file()
        }
        indexed = {
            str(row["path"]): int(row["mtime_ns"])
            for row in self.connection.execute("SELECT path, mtime_ns FROM decisions")
        }
        added_or_updated = 0
        warnings: list[str] = []

        for absolute, path in disk_files.items():
            mtime_ns = path.stat().st_mtime_ns
            if indexed.get(absolute) == mtime_ns:
                continue
            try:
                self._upsert(_record_from_file(path))
                added_or_updated += 1
            except DecisionKBError as exc:
                warnings.append(str(exc))
                row = self.connection.execute(
                    "SELECT id FROM decisions WHERE path = ?", (absolute,)
                ).fetchone()
                if row:
                    self._delete_id(str(row["id"]))

        removed = 0
        for absolute in set(indexed) - set(disk_files):
            row = self.connection.execute(
                "SELECT id FROM decisions WHERE path = ?", (absolute,)
            ).fetchone()
            if row:
                self._delete_id(str(row["id"]))
                removed += 1
        self.connection.commit()
        count = int(self.connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0])
        return {
            "record_count": count,
            "indexed": added_or_updated,
            "removed": removed,
            "warnings": warnings,
        }

    def has_id(self, record_id: str) -> bool:
        return (
            self.connection.execute(
                "SELECT 1 FROM decisions WHERE id = ?", (record_id,)
            ).fetchone()
            is not None
        )

    def get(self, record_id: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM decisions WHERE id = ? COLLATE NOCASE", (record_id,)
        ).fetchone()

    def rebuild(self) -> dict[str, Any]:
        if self.fts_available:
            self.connection.execute("DELETE FROM decisions_fts")
        self.connection.execute("DELETE FROM semantic_vectors")
        self.connection.execute("DELETE FROM decisions")
        self.connection.commit()
        return self.sync()

    @staticmethod
    def _row_matches_filters(
        row: sqlite3.Row,
        *,
        tags: list[str],
        status: str,
        from_date: str,
        to_date: str,
    ) -> bool:
        wanted_tags = {tag.casefold() for tag in tags}
        row_tags = {str(tag).casefold() for tag in json.loads(str(row["tags_json"]))}
        if wanted_tags and not wanted_tags.issubset(row_tags):
            return False
        if status and str(row["status"]).casefold() != status.casefold():
            return False
        if from_date and str(row["decision_date"]) < from_date:
            return False
        if to_date and str(row["decision_date"]) > to_date:
            return False
        return True

    def filtered_rows(
        self,
        *,
        tags: list[str],
        status: str,
        from_date: str,
        to_date: str,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        values: list[str] = []
        if status:
            clauses.append("status = ? COLLATE NOCASE")
            values.append(status)
        if from_date:
            clauses.append("decision_date >= ?")
            values.append(from_date)
        if to_date:
            clauses.append("decision_date <= ?")
            values.append(to_date)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.connection.execute(
            f"SELECT * FROM decisions{where} ORDER BY decision_date DESC, id DESC",
            values,
        ).fetchall()
        return [
            row
            for row in rows
            if self._row_matches_filters(
                row,
                tags=tags,
                status="",
                from_date="",
                to_date="",
            )
        ]

    def sparse_search(
        self,
        query: str,
        *,
        tags: list[str],
        status: str,
        from_date: str,
        to_date: str,
        limit: int,
    ) -> tuple[list[sqlite3.Row], str, float, bool]:
        query = query.strip()
        rows: list[sqlite3.Row]
        index_mode = "fts5" if self.fts_available else "sqlite-linear"

        exact = self.get(query) if query else None
        ordered_ids: list[str] = [str(exact["id"])] if exact else []

        if query and self.fts_available:
            terms = _cjk_and_word_tokens(query, query=True)
            if terms:
                expression = " OR ".join(f'"{term}"' for term in terms)
                try:
                    matches = self.connection.execute(
                        """
                        SELECT id,
                               bm25(
                                   decisions_fts,
                                   0.0, 8.0, 4.0, 6.0, 5.0,
                                   2.0, 3.0, 1.0, 2.0
                               ) AS rank
                        FROM decisions_fts
                        WHERE decisions_fts MATCH ?
                        ORDER BY rank
                        LIMIT ?
                        """,
                        (expression, max(500, limit * 50)),
                    ).fetchall()
                    ordered_ids.extend(str(row["id"]) for row in matches)
                except sqlite3.OperationalError:
                    ordered_ids = [str(exact["id"])] if exact else []

        ordered_ids = _unique(ordered_ids)
        if ordered_ids:
            placeholders = ",".join("?" for _ in ordered_ids)
            fetched = self.connection.execute(
                f"SELECT * FROM decisions WHERE id IN ({placeholders})", ordered_ids
            ).fetchall()
            by_id = {str(row["id"]): row for row in fetched}
            rows = [by_id[record_id] for record_id in ordered_ids if record_id in by_id]
        else:
            rows = self.connection.execute(
                "SELECT * FROM decisions ORDER BY decision_date DESC, id DESC"
            ).fetchall()
            if query:
                rows = sorted(
                    rows,
                    key=lambda row: _linear_score(row, query),
                    reverse=True,
                )
                rows = [row for row in rows if _linear_score(row, query) > 0]
                index_mode = "sqlite-linear"

        filtered: list[sqlite3.Row] = []
        for row in rows:
            if not self._row_matches_filters(
                row,
                tags=tags,
                status=status,
                from_date=from_date,
                to_date=to_date,
            ):
                continue
            filtered.append(row)
            if len(filtered) >= limit:
                break
        exact_match = bool(
            exact
            and filtered
            and str(filtered[0]["id"]).casefold() == str(exact["id"]).casefold()
        )
        confidence = _sparse_confidence(filtered[0], query, exact=exact_match) if filtered else 0.0
        return filtered, index_mode, confidence, exact_match

    def semantic_rank(
        self,
        query: str,
        rows: list[sqlite3.Row],
        settings: dict[str, Any],
    ) -> tuple[list[tuple[sqlite3.Row, float]], dict[str, int]]:
        model = str(settings.get("model", SEMANTIC_MODEL))
        dimension = int(settings.get("dimension", SEMANTIC_DIMENSION))
        normalized_query = " ".join(query.split()).casefold()
        query_hash = hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()

        query_vector: list[float] | None = None
        cached_query = self.connection.execute(
            """
            SELECT dimension, vector FROM semantic_query_vectors
            WHERE query_hash = ? AND model = ?
            """,
            (query_hash, model),
        ).fetchone()
        if cached_query and int(cached_query["dimension"]) == dimension:
            query_vector = _vector_from_blob(bytes(cached_query["vector"]), dimension)

        row_vectors: dict[str, list[float]] = {}
        missing: list[tuple[sqlite3.Row, str, str]] = []
        for row in rows:
            record_id = str(row["id"])
            document = _semantic_document(row)
            content_hash = hashlib.sha256(document.encode("utf-8")).hexdigest()
            cached = self.connection.execute(
                """
                SELECT content_hash, dimension, vector FROM semantic_vectors
                WHERE decision_id = ? AND model = ?
                """,
                (record_id, model),
            ).fetchone()
            if (
                cached
                and str(cached["content_hash"]) == content_hash
                and int(cached["dimension"]) == dimension
            ):
                vector = _vector_from_blob(bytes(cached["vector"]), dimension)
                if vector is not None:
                    row_vectors[record_id] = vector
                    continue
            missing.append((row, document, content_hash))

        texts: list[str] = []
        include_query = query_vector is None
        if include_query:
            texts.append(query)
        texts.extend(document for _, document, _ in missing)
        embedded = _embed_texts(texts, settings) if texts else []
        position = 0
        if include_query:
            query_vector = embedded[position]
            position += 1
            self.connection.execute(
                """
                INSERT INTO semantic_query_vectors (
                    query_hash, model, dimension, vector, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(query_hash, model) DO UPDATE SET
                    dimension=excluded.dimension,
                    vector=excluded.vector,
                    updated_at=excluded.updated_at
                """,
                (
                    query_hash,
                    model,
                    dimension,
                    _vector_to_blob(query_vector),
                    _now_iso(),
                ),
            )
        for row, _, content_hash in missing:
            vector = embedded[position]
            position += 1
            record_id = str(row["id"])
            row_vectors[record_id] = vector
            self.connection.execute(
                """
                INSERT INTO semantic_vectors (
                    decision_id, model, content_hash, dimension, vector, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(decision_id, model) DO UPDATE SET
                    content_hash=excluded.content_hash,
                    dimension=excluded.dimension,
                    vector=excluded.vector,
                    updated_at=excluded.updated_at
                """,
                (
                    record_id,
                    model,
                    content_hash,
                    dimension,
                    _vector_to_blob(vector),
                    _now_iso(),
                ),
            )
        if embedded:
            self.connection.commit()

        assert query_vector is not None
        ranked = sorted(
            (
                (row, _dot_product(query_vector, row_vectors[str(row["id"])]))
                for row in rows
                if str(row["id"]) in row_vectors
            ),
            key=lambda item: (item[1], str(item[0]["decision_date"]), str(item[0]["id"])),
            reverse=True,
        )
        return ranked, {
            "document_cache_hits": len(rows) - len(missing),
            "documents_embedded": len(missing),
            "query_cache_hit": 0 if include_query else 1,
        }


def _vector_to_blob(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def _vector_from_blob(blob: bytes, dimension: int) -> list[float] | None:
    values = array("f")
    try:
        values.frombytes(blob)
    except (ValueError, EOFError):
        return None
    if len(values) != dimension:
        return None
    return [float(value) for value in values]


def _dot_product(left: list[float], right: list[float]) -> float:
    return sum(a * b for a, b in zip(left, right))


def _semantic_document(row: sqlite3.Row) -> str:
    tags = "、".join(str(item) for item in json.loads(str(row["tags_json"])))
    fields = [
        f"标题：{row['title']}",
        f"摘要：{row['summary']}",
        f"最终决策：{row['decision_text']}",
        f"理由：{row['rationale']}",
        f"背景：{row['context']}",
        f"范围：{row['scope']}",
        f"标签：{tags}",
    ]
    compact = "\n".join(field for field in fields if not field.endswith("："))
    return compact[:1800]


def _sparse_confidence(
    row: sqlite3.Row, query: str, *, exact: bool = False
) -> float:
    query_normalized = unicodedata.normalize("NFKC", query).casefold().strip()
    if not query_normalized:
        return 1.0
    if exact:
        return 1.0
    fields = {
        "title": unicodedata.normalize("NFKC", str(row["title"])).casefold(),
        "summary": unicodedata.normalize("NFKC", str(row["summary"])).casefold(),
        "decision": unicodedata.normalize(
            "NFKC", str(row["decision_text"])
        ).casefold(),
        "rationale": unicodedata.normalize("NFKC", str(row["rationale"])).casefold(),
        "context": unicodedata.normalize("NFKC", str(row["context"])).casefold(),
    }
    phrase_scores = {
        "title": 0.98,
        "summary": 0.94,
        "decision": 0.92,
        "rationale": 0.86,
        "context": 0.82,
    }
    for name, value in fields.items():
        if query_normalized in value:
            return phrase_scores[name]

    query_terms = set(_cjk_and_word_tokens(query, query=True))
    if not query_terms:
        return 0.0
    title_terms = set(_cjk_and_word_tokens(fields["title"]))
    core_terms = set(
        _cjk_and_word_tokens(
            "\n".join(
                [
                    fields["title"],
                    fields["summary"],
                    fields["decision"],
                    fields["rationale"],
                    fields["context"],
                ]
            )
        )
    )
    title_coverage = len(query_terms & title_terms) / len(query_terms)
    core_coverage = len(query_terms & core_terms) / len(query_terms)
    confidence = max(title_coverage * 0.96, core_coverage * 0.82)
    return min(0.95, confidence)


def _fuse_rankings(
    sparse_rows: list[sqlite3.Row],
    dense_rows: list[tuple[sqlite3.Row, float]],
    *,
    sparse_weight: float,
) -> list[sqlite3.Row]:
    scores: dict[str, float] = {}
    rows_by_id: dict[str, sqlite3.Row] = {}
    for rank, row in enumerate(sparse_rows, start=1):
        record_id = str(row["id"])
        rows_by_id[record_id] = row
        scores[record_id] = scores.get(record_id, 0.0) + sparse_weight / (
            SEMANTIC_RRF_K + rank
        )
    for rank, (row, similarity) in enumerate(dense_rows, start=1):
        record_id = str(row["id"])
        rows_by_id[record_id] = row
        scores[record_id] = scores.get(record_id, 0.0) + 1.0 / (
            SEMANTIC_RRF_K + rank
        )
        scores[record_id] += max(0.0, similarity) * 0.01
    ordered_ids = sorted(
        scores,
        key=lambda record_id: (
            scores[record_id],
            str(rows_by_id[record_id]["decision_date"]),
            record_id,
        ),
        reverse=True,
    )
    return [rows_by_id[record_id] for record_id in ordered_ids]


def _adaptive_search(
    index: DecisionIndex,
    query: str,
    *,
    tags: list[str],
    status: str,
    from_date: str,
    to_date: str,
    limit: int,
    semantic_policy: str,
) -> tuple[list[sqlite3.Row], str, dict[str, Any], list[str]]:
    index.sync()
    sparse_rows, index_mode, sparse_confidence, exact_match = index.sparse_search(
        query,
        tags=tags,
        status=status,
        from_date=from_date,
        to_date=to_date,
        limit=max(100, limit * 25),
    )
    query = query.strip()
    semantic_trigger = ""
    if query and semantic_policy == "always":
        semantic_trigger = "forced"
    elif (
        query
        and semantic_policy == "auto"
        and not exact_match
        and sparse_confidence < SEMANTIC_CONFIDENCE_THRESHOLD
    ):
        semantic_trigger = "no_sparse_hit" if not sparse_rows else "low_sparse_confidence"

    retrieval: dict[str, Any] = {
        "mode": "sparse",
        "sparse_confidence": round(sparse_confidence, 3),
    }
    warnings: list[str] = []
    if semantic_trigger:
        all_rows = index.filtered_rows(
            tags=tags,
            status=status,
            from_date=from_date,
            to_date=to_date,
        )
        if all_rows:
            settings = _semantic_settings()
            try:
                dense_rows, cache_stats = index.semantic_rank(query, all_rows, settings)
                sparse_weight = (
                    0.6
                    if semantic_trigger == "forced"
                    else 0.25
                    * min(1.0, sparse_confidence / SEMANTIC_CONFIDENCE_THRESHOLD)
                )
                sparse_rows = _fuse_rankings(
                    sparse_rows,
                    dense_rows,
                    sparse_weight=sparse_weight,
                )
                retrieval.update(
                    {
                        "mode": "hybrid",
                        "semantic_trigger": semantic_trigger,
                        "model": str(settings.get("model", SEMANTIC_MODEL)),
                        "cache": cache_stats,
                    }
                )
            except DecisionKBError as exc:
                retrieval["semantic_trigger"] = semantic_trigger
                retrieval["semantic_fallback"] = True
                warnings.append(f"语义第二通道不可用，已回退稀疏检索：{exc}")
    return sparse_rows[:limit], index_mode, retrieval, warnings


def _linear_score(row: sqlite3.Row, query: str) -> float:
    normalized_query = unicodedata.normalize("NFKC", query).casefold()
    title = unicodedata.normalize("NFKC", str(row["title"])).casefold()
    summary = unicodedata.normalize("NFKC", str(row["summary"])).casefold()
    decision = unicodedata.normalize("NFKC", str(row["decision_text"])).casefold()
    rationale = unicodedata.normalize("NFKC", str(row["rationale"])).casefold()
    content = unicodedata.normalize("NFKC", str(row["content"])).casefold()
    score = 0.0
    if normalized_query in title:
        score += 60
    if normalized_query in summary:
        score += 30
    if normalized_query in decision:
        score += 25
    if normalized_query in rationale:
        score += 15
    if normalized_query in content:
        score += 5
    query_terms = set(_cjk_and_word_tokens(query, query=True))
    if query_terms:
        weighted = "\n".join([title, title, summary, decision, rationale, content])
        record_terms = set(_cjk_and_word_tokens(weighted))
        score += 3 * len(query_terms & record_terms) / len(query_terms)
    return score


def _shorten(text: str, limit: int = 180) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1].rstrip() + "…"


def _best_excerpt(row: sqlite3.Row, query: str, limit: int = 140) -> str:
    fields = [
        str(row["summary"]),
        str(row["decision_text"]),
        str(row["rationale"]),
        str(row["context"]),
    ]
    if query:
        needle = unicodedata.normalize("NFKC", query).casefold()
        for field in fields:
            haystack = unicodedata.normalize("NFKC", field).casefold()
            index = haystack.find(needle)
            if index >= 0:
                start = max(0, index - 55)
                end = min(len(field), index + len(query) + 70)
                prefix = "…" if start else ""
                suffix = "…" if end < len(field) else ""
                return prefix + _shorten(field[start:end], limit) + suffix
    return _shorten(next((field for field in fields if field), ""), limit)


def _relative_record_path(kb_path: Path, absolute: str) -> str:
    try:
        return str(Path(absolute).relative_to(kb_path))
    except ValueError:
        return absolute


def _result_payload(row: sqlite3.Row, query: str) -> dict[str, Any]:
    return {
        "id": row["id"],
        "date": row["decision_date"],
        "title": row["title"],
        "status": row["status"],
        "tags": json.loads(str(row["tags_json"])),
        "excerpt": _best_excerpt(row, query),
    }


def _cmd_status(args: argparse.Namespace) -> int:
    config = _load_config()
    bound = bool(config and config.get("knowledge_base_path"))
    payload: dict[str, Any] = {
        "bound": bound,
        "config_path": str(_config_path()),
        "default_path": str(_default_kb_path()),
        "semantic": _semantic_status(config),
    }
    if bound and config is not None:
        kb_path = Path(str(config["knowledge_base_path"])).expanduser().resolve()
        payload["knowledge_base_path"] = str(kb_path)
        payload["path_exists"] = kb_path.is_dir()
        if kb_path.is_dir():
            with DecisionIndex(kb_path) as index:
                sync = index.sync()
                payload["record_count"] = sync["record_count"]
                payload["index"] = "fts5" if index.fts_available else "sqlite-linear"
                if sync["warnings"]:
                    payload["warnings"] = sync["warnings"]
    if args.json:
        _print_json(payload)
    elif payload["bound"]:
        print(f"已绑定：{payload['knowledge_base_path']}")
        print(f"记录数：{payload.get('record_count', '未知')}")
        print(f"配置：{payload['config_path']}")
    else:
        print("尚未绑定决策知识库。")
        print(f"建议默认路径：{payload['default_path']}")
        print(f"配置将保存到：{payload['config_path']}")
    return 0


def _cmd_bind(args: argparse.Namespace) -> int:
    kb_path = _normalize_binding_path(args.path)
    old_config = _load_config()
    old_path = (
        str(Path(str(old_config["knowledge_base_path"])).expanduser().resolve())
        if old_config and old_config.get("knowledge_base_path")
        else None
    )
    (kb_path / "decisions").mkdir(parents=True, exist_ok=True)
    with DecisionIndex(kb_path) as index:
        sync = index.sync()
        index_mode = "fts5" if index.fts_available else "sqlite-linear"
    _write_config(kb_path)
    payload = {
        "bound": True,
        "knowledge_base_path": str(kb_path),
        "previous_path": old_path if old_path != str(kb_path) else None,
        "config_path": str(_config_path()),
        "record_count": sync["record_count"],
        "index": index_mode,
    }
    if sync["warnings"]:
        payload["warnings"] = sync["warnings"]
    if args.json:
        _print_json(payload)
    else:
        print(f"已成功绑定：{kb_path}")
        if payload["previous_path"]:
            print(f"原路径仍保留且未迁移：{payload['previous_path']}")
        print(f"配置：{payload['config_path']}")
    return 0


def _cmd_save(args: argparse.Namespace) -> int:
    kb_path = _bound_path()
    input_path = Path(args.input).expanduser().resolve()
    try:
        raw = json.loads(input_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DecisionKBError(f"无法读取输入 JSON {input_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise DecisionKBError(f"输入 JSON 无效 {input_path}: {exc}") from exc
    record = _prepare_payload(raw)

    with DecisionIndex(kb_path) as index:
        index.sync()
        if index.has_id(record["id"]):
            raise DecisionKBError(f"记录 ID 已存在，未覆盖：{record['id']}")
        year, month, _ = record["date"].split("-")
        record_dir = kb_path / "decisions" / year / month
        filename = (
            f"{record['date']}--{_slugify(record['title'])}--{record['id']}.md"
        )
        record_path = record_dir / filename
        if record_path.exists():
            raise DecisionKBError(f"目标文件已存在，未覆盖：{record_path}")
        _atomic_write(record_path, _render_markdown(record))
        parsed = _record_from_file(record_path)
        index._upsert(parsed)
        index.connection.commit()
        index_mode = "fts5" if index.fts_available else "sqlite-linear"

    payload = {
        "saved": True,
        "id": record["id"],
        "title": record["title"],
        "date": record["date"],
        "record_path": str(record_path.resolve()),
        "knowledge_base_path": str(kb_path),
        "index": index_mode,
    }
    if args.json:
        _print_json(payload)
    else:
        print(f"已保存 {record['id']}：{record['title']}")
        print(record_path.resolve())
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    kb_path = _bound_path()
    if args.limit < 1 or args.limit > 50:
        raise DecisionKBError("limit 必须在 1 到 50 之间。")
    from_date = _parse_iso_date(args.from_date, "from-date") if args.from_date else ""
    to_date = _parse_iso_date(args.to_date, "to-date") if args.to_date else ""
    if from_date and to_date and from_date > to_date:
        raise DecisionKBError("from-date 不能晚于 to-date。")

    with DecisionIndex(kb_path) as index:
        rows, index_mode, retrieval, warnings = _adaptive_search(
            index,
            args.query,
            tags=args.tag,
            status=args.status,
            from_date=from_date,
            to_date=to_date,
            limit=args.limit,
            semantic_policy=args.semantic,
        )
    results = [_result_payload(row, args.query) for row in rows]
    payload = {
        "query": args.query,
        "filters": {
            "tags": args.tag,
            "status": args.status or None,
            "from_date": from_date or None,
            "to_date": to_date or None,
        },
        "count": len(results),
        "index": index_mode,
        "retrieval": retrieval,
        "results": results,
    }
    if warnings:
        payload["warnings"] = warnings
    if args.json:
        _print_json(payload)
    elif not results:
        print("没有找到匹配的决策记录。")
    else:
        for item in results:
            tags = ",".join(item["tags"])
            print(
                f"{item['id']} | {item['date']} | {item['title']} | "
                f"{item['status']} | {tags}"
            )
            if item["excerpt"]:
                print(f"  {item['excerpt']}")
        for warning in warnings:
            print(f"警告：{warning}", file=sys.stderr)
    return 0


def _cmd_semantic_status(args: argparse.Namespace) -> int:
    payload = _semantic_status()
    payload["config_path"] = str(_config_path())
    if args.json:
        _print_json(payload)
    else:
        state = "已就绪" if payload["configured"] else "未就绪"
        print(f"语义第二通道：{state}")
        print(f"模型：{payload['model']}")
        print(f"运行时：{payload['python']}")
    return 0


def _cmd_semantic_setup(args: argparse.Namespace) -> int:
    defaults = _semantic_defaults()
    runtime_python = Path(str(defaults["python"])).resolve()
    runtime_dir = runtime_python.parent.parent
    runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    uv_path = shutil.which("uv")
    if not uv_path and Path("/opt/homebrew/bin/uv").is_file():
        uv_path = "/opt/homebrew/bin/uv"
    if not uv_path:
        raise DecisionKBError(
            "未找到 uv，无法创建隔离的语义运行时。请先安装 uv 后重试。"
        )
    if not runtime_python.is_file():
        _run_process(
            [uv_path, "venv", "--python", "3.11", str(runtime_dir)],
            description="创建语义运行时",
            timeout=600,
        )
    _run_process(
        [
            uv_path,
            "pip",
            "install",
            "--python",
            str(runtime_python),
            SEMANTIC_PACKAGE,
        ],
        description="安装轻量语义检索依赖",
        timeout=900,
    )
    settings = {
        **defaults,
        "enabled": True,
        "configured_at": _now_iso(),
    }
    _embed_texts(["决策知识库语义检索初始化"], settings)
    _write_config_updates({"semantic": settings})
    payload = _semantic_status()
    payload["installed"] = True
    payload["config_path"] = str(_config_path())
    if args.json:
        _print_json(payload)
    else:
        print("语义第二通道已安装并启用。")
        print(f"模型：{payload['model']}")
        print(f"运行时：{payload['python']}")
        print(f"模型缓存：{payload['cache_dir']}")
    return 0


def _cmd_semantic_disable(args: argparse.Namespace) -> int:
    settings = _semantic_settings()
    settings["enabled"] = False
    settings["disabled_at"] = _now_iso()
    _write_config_updates({"semantic": settings})
    payload = _semantic_status()
    payload["disabled"] = True
    if args.json:
        _print_json(payload)
    else:
        print("语义第二通道已禁用；运行时和模型缓存仍保留。")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    kb_path = _bound_path()
    with DecisionIndex(kb_path) as index:
        index.sync()
        row = index.get(args.id)
    if row is None:
        raise DecisionKBError(f"没有找到记录 ID：{args.id}")
    if args.json:
        payload = dict(row)
        payload["tags"] = json.loads(str(payload.pop("tags_json")))
        payload["stakeholders"] = json.loads(str(payload.pop("stakeholders_json")))
        payload["record_path"] = payload.pop("path")
        payload.pop("mtime_ns", None)
        _print_json(payload)
    else:
        print(str(row["content"]), end="" if str(row["content"]).endswith("\n") else "\n")
    return 0


def _cmd_reindex(args: argparse.Namespace) -> int:
    kb_path = _bound_path()
    with DecisionIndex(kb_path) as index:
        result = index.rebuild()
        result["index"] = "fts5" if index.fts_available else "sqlite-linear"
    result["knowledge_base_path"] = str(kb_path)
    if args.json:
        _print_json(result)
    else:
        print(f"索引已重建：{result['record_count']} 条记录，模式 {result['index']}")
        for warning in result["warnings"]:
            print(f"警告：{warning}", file=sys.stderr)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Decision Knowledge Base local storage and retrieval"
    )
    parser.add_argument("--version", action="version", version=SCRIPT_VERSION)
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser("status", help="Show binding and index status")
    status.add_argument("--json", action="store_true")
    status.set_defaults(handler=_cmd_status)

    bind = subparsers.add_parser("bind", help="Bind a knowledge-base directory")
    bind.add_argument("path")
    bind.add_argument("--json", action="store_true")
    bind.set_defaults(handler=_cmd_bind)

    save = subparsers.add_parser("save", help="Save one confirmed JSON decision")
    save.add_argument("--input", required=True)
    save.add_argument("--json", action="store_true")
    save.set_defaults(handler=_cmd_save)

    search = subparsers.add_parser("search", help="Search compact decision summaries")
    search.add_argument("query", nargs="?", default="")
    search.add_argument("--tag", action="append", default=[])
    search.add_argument("--status", default="")
    search.add_argument("--from-date", default="")
    search.add_argument("--to-date", default="")
    search.add_argument("--limit", type=int, default=4)
    search.add_argument(
        "--semantic",
        choices=("auto", "always", "never"),
        default="auto",
        help="Use semantic retrieval automatically on weak sparse matches",
    )
    search.add_argument("--json", action="store_true")
    search.set_defaults(handler=_cmd_search)

    semantic = subparsers.add_parser(
        "semantic", help="Manage the optional semantic second channel"
    )
    semantic_subparsers = semantic.add_subparsers(
        dest="semantic_command", required=True
    )
    semantic_status = semantic_subparsers.add_parser("status")
    semantic_status.add_argument("--json", action="store_true")
    semantic_status.set_defaults(handler=_cmd_semantic_status)
    semantic_setup = semantic_subparsers.add_parser("setup")
    semantic_setup.add_argument("--json", action="store_true")
    semantic_setup.set_defaults(handler=_cmd_semantic_setup)
    semantic_disable = semantic_subparsers.add_parser("disable")
    semantic_disable.add_argument("--json", action="store_true")
    semantic_disable.set_defaults(handler=_cmd_semantic_disable)

    show = subparsers.add_parser("show", help="Show one full decision by ID")
    show.add_argument("id")
    show.add_argument("--json", action="store_true")
    show.set_defaults(handler=_cmd_show)

    reindex = subparsers.add_parser("reindex", help="Rebuild the derived search index")
    reindex.add_argument("--json", action="store_true")
    reindex.set_defaults(handler=_cmd_reindex)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except DecisionKBError as exc:
        if getattr(args, "json", False):
            print(_compact_json({"error": str(exc)}), file=sys.stderr)
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.DatabaseError) as exc:
        if getattr(args, "json", False):
            print(_compact_json({"error": f"本地存储失败：{exc}"}), file=sys.stderr)
        else:
            print(f"错误：本地存储失败：{exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
