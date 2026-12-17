"""本地日程核心解析、双向同步与内网 AI 调用模块（仅使用 Python 标准库）。"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import hashlib
import ipaddress
import json
import re
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import plugins_core
import retrieval_core

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_WEEK_BOARD_PATH = BASE_DIR / "week_board.json"
DEFAULT_TASKS_PATH = BASE_DIR / "scheduled_tasks.json"

WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
HEADING_RE = re.compile(r"^##\s*(\d{4}-\d{2}-\d{2})(?:\s+(.*))?$")
TODO_RE = re.compile(r"^(\s*-\s*\[)([ xX])(\]\s*)(?:(\d{1,2}:\d{2})\s+)?(.+?)\s*$")
IGNORED_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "allwrite"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}
BUTLER_DOC_EXTS = {".md", ".markdown", ".txt", ".docx"}

FILE_LOCK = threading.Lock()


@dataclasses.dataclass
class TodoEntry:
    file_rel: str
    file_path: str
    line_no: int
    date_str: str
    heading: str
    time_str: str
    content: str
    done: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_rel": self.file_rel,
            "file_path": self.file_path,
            "line_no": self.line_no,
            "date_str": self.date_str,
            "heading": self.heading,
            "time_str": self.time_str,
            "content": self.content,
            "done": self.done,
        }

    def format_line(self) -> str:
        mark = "x" if self.done else " "
        time_part = f"{self.time_str} " if self.time_str else ""
        return f"- [{mark}] {time_part}{self.content}"


def format_cn_date(d: dt.date) -> str:
    return f"{d.isoformat()} {WEEKDAY_CN[d.weekday()]}"


def normalize_time_str(raw_time: str | None) -> str:
    if not raw_time:
        return ""
    cleaned = raw_time.strip().replace("：", ":")
    match = re.match(r"^(\d{1,2}):(\d{2})$", cleaned)
    if not match:
        return cleaned
    hour, minute = int(match.group(1)), int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return cleaned


def _ensure_models_list(cfg: dict[str, Any]) -> dict[str, Any]:
    models = cfg.get("models")
    if not isinstance(models, list) or not models:
        models = [
            {
                "id": "default",
                "name": str(cfg.get("model_name") or "默认模型"),
                "base_url": str(cfg.get("base_url") or ""),
                "api_key": str(cfg.get("api_key") or ""),
                "model_name": str(cfg.get("model_name") or ""),
            }
        ]
        cfg["models"] = models
    active_id = str(cfg.get("active_model_id") or "")
    active = next((m for m in models if str(m.get("id")) == active_id), None)
    if not active:
        active = models[0]
        cfg["active_model_id"] = str(active.get("id") or "default")
    cfg["base_url"] = str(active.get("base_url") or "")
    cfg["api_key"] = str(active.get("api_key") or "")
    cfg["model_name"] = str(active.get("model_name") or "")
    return cfg


def normalize_dir_path(dir_path: str | Path) -> str:
    return str(Path(dir_path).expanduser().resolve()).replace("\\", "/")


def get_vault_data_dir(schedule_dir: str | Path) -> Path:
    root = Path(schedule_dir).expanduser().resolve()
    dot_dir = root / ".allwrite"
    legacy_dir = root / "allwrite"
    if not dot_dir.exists() and legacy_dir.exists() and legacy_dir.is_dir():
        try:
            legacy_dir.rename(dot_dir)
        except OSError:
            pass
    return dot_dir


def get_vault_chat_history_path(schedule_dir: str | Path) -> Path:
    return get_vault_data_dir(schedule_dir) / "chat_history.json"


def get_vault_usage_path(schedule_dir: str | Path) -> Path:
    return get_vault_data_dir(schedule_dir) / "usage.json"


def get_vault_cards_path(schedule_dir: str | Path) -> Path:
    return get_vault_data_dir(schedule_dir) / "cards.json"


def get_vault_week_board_path(schedule_dir: str | Path) -> Path:
    vault_board = get_vault_data_dir(schedule_dir) / "week_board.json"
    if not vault_board.exists() and DEFAULT_WEEK_BOARD_PATH.exists():
        # 首次平滑迁移旧版全局周计划到当前目录的 allwrite 备份目录
        try:
            cfg = load_config()
            if normalize_dir_path(cfg.get("schedule_dir", "")) == normalize_dir_path(schedule_dir):
                vault_board.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(DEFAULT_WEEK_BOARD_PATH, vault_board)
        except Exception:
            pass
    return vault_board


def get_vault_tasks_path(schedule_dir: str | Path) -> Path:
    vault_tasks = get_vault_data_dir(schedule_dir) / "scheduled_tasks.json"
    if not vault_tasks.exists() and DEFAULT_TASKS_PATH.exists():
        try:
            cfg = load_config()
            if normalize_dir_path(cfg.get("schedule_dir", "")) == normalize_dir_path(schedule_dir):
                vault_tasks.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(DEFAULT_TASKS_PATH, vault_tasks)
        except Exception:
            pass
    return vault_tasks


def _ensure_recent_dirs(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = cfg.get("recent_dirs")
    seen: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            s = str(item).strip()
            if s:
                norm = normalize_dir_path(s)
                if norm not in seen:
                    seen.append(norm)
    current = str(cfg.get("schedule_dir") or "").strip()
    if current:
        norm_cur = normalize_dir_path(current)
        cfg["schedule_dir"] = norm_cur
        if norm_cur in seen:
            seen.remove(norm_cur)
        seen.insert(0, norm_cur)
    cfg["recent_dirs"] = seen[:20]
    return cfg


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "schedule_dir": str(BASE_DIR),
        "recent_dirs": [],
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key": "YOUR_INTRANET_API_KEY",
        "model_name": "qwen2.5-7b-instruct",
        "reminder_times": ["08:45", "14:15"],
        "request_timeout": 20,
        "poll_interval_seconds": 20,
        "theme": "dark",
        "butler_write_enabled": False,
        "max_context_chars": 8000,
        "default_chat_scope": "folder",
        "max_output_tokens": 4096,
        "active_model_id": "default",
        "models": [],
    }
    if not config_path.exists():
        return _ensure_recent_dirs(_ensure_models_list(defaults))
    with FILE_LOCK:
        with config_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("config.json 顶层必须是 JSON 对象")
    merged = {**defaults, **data}
    if not merged.get("schedule_dir"):
        merged["schedule_dir"] = str(BASE_DIR)
    if not isinstance(merged.get("reminder_times"), list):
        merged["reminder_times"] = defaults["reminder_times"]
    return _ensure_recent_dirs(_ensure_models_list(merged))


def save_config(new_fields: dict[str, Any], config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    current = load_config(config_path)
    for key, value in new_fields.items():
        if key == "reminder_times" and isinstance(value, list):
            cleaned = []
            for item in value:
                norm = normalize_time_str(str(item))
                if re.match(r"^\d{2}:\d{2}$", norm) and norm not in cleaned:
                    cleaned.append(norm)
            current[key] = sorted(cleaned)
        else:
            current[key] = value

    # 若仅传入了顶层 base_url/api_key/model_name（未传 models），同步更新当前激活模型
    if "models" not in new_fields and any(k in new_fields for k in ("base_url", "api_key", "model_name")):
        active_id = str(current.get("active_model_id") or "")
        for m in current.get("models", []):
            if str(m.get("id")) == active_id:
                if "base_url" in new_fields:
                    m["base_url"] = str(new_fields["base_url"])
                if "api_key" in new_fields:
                    m["api_key"] = str(new_fields["api_key"])
                if "model_name" in new_fields:
                    m["model_name"] = str(new_fields["model_name"])
                    if not m.get("name"):
                        m["name"] = m["model_name"]
                break

    current = _ensure_recent_dirs(_ensure_models_list(current))
    with FILE_LOCK:
        with config_path.open("w", encoding="utf-8") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
            f.write("\n")
    return current


def list_vaults(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    cfg = load_config(config_path)
    current_dir = normalize_dir_path(cfg["schedule_dir"])
    vaults: list[dict[str, Any]] = []
    for d in cfg.get("recent_dirs", []):
        p = Path(d)
        vaults.append(
            {
                "path": d,
                "name": p.name or d,
                "exists": p.exists() and p.is_dir(),
                "active": d == current_dir,
            }
        )
    return {"current_dir": current_dir, "vaults": vaults}


def switch_vault_dir(target_dir: str, config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    p = Path(target_dir).expanduser().resolve()
    if not p.exists() or not p.is_dir():
        raise FileNotFoundError(f"文件夹不存在: {target_dir}")
    norm = normalize_dir_path(p)
    save_config({"schedule_dir": norm}, config_path)
    # 确保该目录下的 allwrite 隔离目录初始化
    get_vault_data_dir(norm).mkdir(parents=True, exist_ok=True)
    return {"ok": True, **list_vaults(config_path)}


def remove_recent_vault(target_dir: str, config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    cfg = load_config(config_path)
    norm = normalize_dir_path(target_dir)
    if norm == normalize_dir_path(cfg["schedule_dir"]):
        raise ValueError("不能从历史中移除当前正在使用的目录")
    remaining = [d for d in cfg.get("recent_dirs", []) if d != norm]
    save_config({"recent_dirs": remaining}, config_path)
    return {"ok": True, **list_vaults(config_path)}


def parse_markdown_file(file_path: Path, root_dir: Path) -> tuple[list[TodoEntry], list[str]]:
    rel_path = str(file_path.relative_to(root_dir)).replace("\\", "/")
    entries: list[TodoEntry] = []
    dates_found: list[str] = []

    current_date_str = ""
    current_heading = ""
    with file_path.open("r", encoding="utf-8", errors="replace") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.rstrip("\r\n")
            h_match = HEADING_RE.match(line.strip())
            if h_match:
                date_str = h_match.group(1)
                try:
                    dt.date.fromisoformat(date_str)
                except ValueError:
                    current_date_str = ""
                    current_heading = ""
                    continue
                current_date_str = date_str
                suffix = (h_match.group(2) or "").strip()
                current_heading = f"{date_str} {suffix}".strip()
                if date_str not in dates_found:
                    dates_found.append(date_str)
                continue

            if not current_date_str:
                continue

            t_match = TODO_RE.match(line)
            if not t_match:
                continue

            done = t_match.group(2).lower() == "x"
            time_str = normalize_time_str(t_match.group(4))
            content = t_match.group(5).strip()
            entries.append(
                TodoEntry(
                    file_rel=rel_path,
                    file_path=str(file_path),
                    line_no=line_no,
                    date_str=current_date_str,
                    heading=current_heading,
                    time_str=time_str,
                    content=content,
                    done=done,
                )
            )
    return entries, dates_found


def iter_folders(root_dir: Path) -> list[str]:
    if not root_dir.exists() or not root_dir.is_dir():
        return []
    folders: list[str] = []
    for path in root_dir.rglob("*"):
        if not path.is_dir():
            continue
        rel_parts = path.relative_to(root_dir).parts
        if any(part.startswith(".") or part in IGNORED_DIRS for part in rel_parts):
            continue
        folders.append(str(path.relative_to(root_dir)).replace("\\", "/"))
    return sorted(folders, key=lambda s: s.lower())


def iter_markdown_files(root_dir: Path) -> list[Path]:
    if not root_dir.exists() or not root_dir.is_dir():
        return []
    app_readme = (BASE_DIR / "README.md").resolve()
    md_files: list[Path] = []
    for path in root_dir.rglob("*.md"):
        if any(part.startswith(".") or part in IGNORED_DIRS for part in path.relative_to(root_dir).parts):
            continue
        try:
            if path.resolve() == app_readme:
                continue
        except OSError:
            pass
        md_files.append(path)
    return sorted(md_files, key=lambda p: str(p.relative_to(root_dir)).lower())


def iter_butler_doc_files(root_dir: Path) -> list[Path]:
    """扫描管家可读的全部本地文档（.md / .markdown / .txt / .docx，自动跳过 Word 临时锁文件 ~$）。"""
    if not root_dir.exists() or not root_dir.is_dir():
        return []
    app_readme = (BASE_DIR / "README.md").resolve()
    docs: list[Path] = []
    for path in root_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.name.startswith("~$"):
            continue
        if path.suffix.lower() not in BUTLER_DOC_EXTS:
            continue
        rel_parts = path.relative_to(root_dir).parts
        if any(part.startswith(".") or part in IGNORED_DIRS for part in rel_parts):
            continue
        try:
            if path.resolve() == app_readme:
                continue
        except OSError:
            pass
        docs.append(path)
    return sorted(docs, key=lambda p: str(p.relative_to(root_dir)).lower())


def _extract_docx_text(docx_path: Path) -> str:
    """纯 Python 标准库（zipfile + ElementTree）提取 .docx Word 文档正文与表格文本。"""
    try:
        with zipfile.ZipFile(docx_path, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            xml_bytes = zf.read("word/document.xml")
    except Exception:
        return ""

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs: list[str] = []
    for elem in root.iter():
        if elem.tag == f"{w_ns}p":
            texts = [t.text for t in elem.iter(f"{w_ns}t") if t.text]
            if texts:
                line = "".join(texts).strip()
                if line:
                    paragraphs.append(line)
    return "\n".join(paragraphs)


def iter_image_files(root_dir: Path) -> list[Path]:
    if not root_dir.exists() or not root_dir.is_dir():
        return []
    imgs: list[Path] = []
    for path in root_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in IMAGE_EXTS:
            continue
        if any(part.startswith(".") or part in IGNORED_DIRS for part in path.relative_to(root_dir).parts):
            continue
        imgs.append(path)
    return sorted(imgs, key=lambda p: str(p.relative_to(root_dir)).lower())


def resolve_vault_asset(
    schedule_dir: str | Path,
    raw_ref: str,
    from_file: str | None = None,
) -> Path | None:
    """按 Obsidian 规则解析相对路径、../路径、assets/ 路径或全库同名图片。"""
    from urllib.parse import unquote

    cleaned = unquote(raw_ref.strip()).replace("\\", "/")
    if not cleaned:
        return None
    root_dir = Path(schedule_dir).expanduser().resolve()

    candidates: list[Path] = []
    if from_file:
        from_path = (root_dir / from_file).resolve()
        if root_dir in from_path.parents or from_path == root_dir:
            candidates.append((from_path.parent / cleaned).resolve())

    stripped = cleaned.lstrip("/")
    while stripped.startswith("../"):
        stripped = stripped[3:]
    candidates.append((root_dir / stripped).resolve())
    candidates.append((root_dir / "assets" / Path(stripped).name).resolve())

    for cand in candidates:
        if (root_dir in cand.parents) and cand.exists() and cand.is_file():
            return cand

    # Obsidian 同名图片全库匹配（如 ![[Pasted image 20261210.png]]）
    target_name = Path(stripped).name.lower()
    if target_name:
        for img_path in iter_image_files(root_dir):
            if img_path.name.lower() == target_name:
                return img_path
    return None


def scan_workspace(
    schedule_dir: str | Path,
    selected_file: str | None = None,
    target_date: dt.date | None = None,
) -> dict[str, Any]:
    root_dir = Path(schedule_dir).expanduser()
    today = target_date or dt.date.today()
    today_str = today.isoformat()

    md_files = iter_markdown_files(root_dir)
    file_summaries: list[dict[str, Any]] = []
    all_entries: list[TodoEntry] = []

    for md_path in md_files:
        rel = str(md_path.relative_to(root_dir)).replace("\\", "/")
        entries, dates_found = parse_markdown_file(md_path, root_dir)
        pending_count = sum(1 for e in entries if not e.done)
        today_count = sum(1 for e in entries if e.date_str == today_str)
        file_summaries.append(
            {
                "file_rel": rel,
                "name": md_path.name,
                "kind": "md",
                "total": len(entries),
                "pending": pending_count,
                "today_count": today_count,
                "latest_date": max(dates_found) if dates_found else "",
            }
        )
        if not selected_file or selected_file == "__ALL__" or selected_file == rel:
            all_entries.extend(entries)

    for img_path in iter_image_files(root_dir):
        rel = str(img_path.relative_to(root_dir)).replace("\\", "/")
        file_summaries.append(
            {
                "file_rel": rel,
                "name": img_path.name,
                "kind": "image",
                "total": 0,
                "pending": 0,
                "today_count": 0,
                "latest_date": "",
            }
        )

    extra_docs: list[str] = []
    for doc_path in iter_butler_doc_files(root_dir):
        if doc_path.suffix.lower() != ".md":
            extra_docs.append(str(doc_path.relative_to(root_dir)).replace("\\", "/"))

    file_summaries.sort(key=lambda item: (item["latest_date"], item["file_rel"]), reverse=True)

    today_items: list[TodoEntry] = []
    overdue_items: list[TodoEntry] = []
    future_items: list[TodoEntry] = []

    for entry in all_entries:
        if entry.date_str == today_str:
            today_items.append(entry)
        elif entry.date_str < today_str:
            if not entry.done:
                overdue_items.append(entry)
        else:
            future_items.append(entry)

    today_items.sort(key=lambda e: (e.done, e.time_str or "99:99", e.file_rel, e.line_no))
    overdue_items.sort(key=lambda e: (e.date_str, e.time_str or "99:99"), reverse=True)
    future_items.sort(key=lambda e: (e.date_str, e.time_str or "99:99", e.file_rel, e.line_no))

    return {
        "schedule_dir": str(root_dir),
        "today_str": today_str,
        "today_cn": format_cn_date(today),
        "selected_file": selected_file or "__ALL__",
        "folders": iter_folders(root_dir),
        "files": file_summaries,
        "extra_docs": extra_docs,
        "today_items": [e.to_dict() for e in today_items],
        "overdue_items": [e.to_dict() for e in overdue_items],
        "future_items": [e.to_dict() for e in future_items],
        "stats": {
            "today_total": len(today_items),
            "today_done": sum(1 for e in today_items if e.done),
            "overdue_count": len(overdue_items),
            "future_count": len(future_items),
        },
    }


def toggle_todo(schedule_dir: str | Path, file_rel: str, line_no: int, done: bool) -> dict[str, Any]:
    root_dir = Path(schedule_dir).expanduser().resolve()
    target_path = (root_dir / file_rel).resolve()
    if root_dir not in target_path.parents and target_path != root_dir:
        raise ValueError("非法文件路径")
    if not target_path.exists():
        raise FileNotFoundError(f"文件不存在: {file_rel}")

    with FILE_LOCK:
        raw_text = target_path.read_text(encoding="utf-8")
        lines = raw_text.splitlines(keepends=True)
        idx = line_no - 1
        if idx < 0 or idx >= len(lines):
            raise IndexError(f"行号越界: {line_no}")

        line = lines[idx]
        line_ending = ""
        if line.endswith("\r\n"):
            line_ending = "\r\n"
            body = line[:-2]
        elif line.endswith("\n"):
            line_ending = "\n"
            body = line[:-1]
        else:
            body = line

        match = TODO_RE.match(body)
        if not match:
            raise ValueError(f"第 {line_no} 行不是有效的待办项")

        mark = "x" if done else " "
        time_part = f"{match.group(4)} " if match.group(4) else ""
        updated_body = f"{match.group(1)}{mark}{match.group(3)}{time_part}{match.group(5).strip()}"
        lines[idx] = updated_body + line_ending
        target_path.write_text("".join(lines), encoding="utf-8")

    return {"ok": True, "file_rel": file_rel, "line_no": line_no, "done": done}


def add_today_todo(
    schedule_dir: str | Path,
    content: str,
    time_str: str = "",
    selected_file: str | None = None,
    target_date: dt.date | None = None,
) -> dict[str, Any]:
    cleaned_content = content.strip()
    if not cleaned_content:
        raise ValueError("待办内容不能为空")

    root_dir = Path(schedule_dir).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    today = target_date or dt.date.today()
    today_str = today.isoformat()
    today_heading = f"## {format_cn_date(today)}"

    if selected_file and selected_file != "__ALL__":
        target_path = (root_dir / selected_file).resolve()
        if root_dir not in target_path.parents and target_path != root_dir:
            raise ValueError("非法文件路径")
    else:
        target_path = root_dir / "schedule.md"

    norm_time = normalize_time_str(time_str)
    todo_line = f"- [ ] {norm_time} {cleaned_content}" if norm_time else f"- [ ] {cleaned_content}"

    with FILE_LOCK:
        if not target_path.exists():
            target_path.write_text(f"{today_heading}\n{todo_line}\n", encoding="utf-8")
            return {"ok": True, "file_rel": str(target_path.relative_to(root_dir)).replace("\\", "/")}

        raw_text = target_path.read_text(encoding="utf-8")
        newline = "\r\n" if "\r\n" in raw_text else "\n"
        lines = raw_text.splitlines()

        today_start = None
        next_heading_idx = None
        for idx, line in enumerate(lines):
            h_match = HEADING_RE.match(line.strip())
            if not h_match:
                continue
            if h_match.group(1) == today_str:
                today_start = idx
            elif today_start is not None:
                next_heading_idx = idx
                break

        if today_start is not None:
            insert_at = next_heading_idx if next_heading_idx is not None else len(lines)
            while insert_at > today_start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, todo_line)
        else:
            # 若今日标题不存在，尽量插在未来日期标题之前，否则追加到末尾
            future_idx = None
            for idx, line in enumerate(lines):
                h_match = HEADING_RE.match(line.strip())
                if h_match and h_match.group(1) > today_str:
                    future_idx = idx
                    break
            if future_idx is not None:
                lines.insert(future_idx, "")
                lines.insert(future_idx, todo_line)
                lines.insert(future_idx, today_heading)
            else:
                if lines and lines[-1].strip():
                    lines.append("")
                lines.append(today_heading)
                lines.append(todo_line)

        target_path.write_text(newline.join(lines) + newline, encoding="utf-8")

    return {"ok": True, "file_rel": str(target_path.relative_to(root_dir)).replace("\\", "/")}


def read_markdown_file(schedule_dir: str | Path, file_rel: str) -> dict[str, Any]:
    root_dir = Path(schedule_dir).expanduser().resolve()
    target_path = (root_dir / file_rel).resolve()
    if root_dir not in target_path.parents and target_path != root_dir:
        raise ValueError("非法文件路径")
    if not target_path.exists() or not target_path.is_file():
        raise FileNotFoundError(f"文件不存在: {file_rel}")
    with FILE_LOCK:
        content = target_path.read_text(encoding="utf-8", errors="replace")
    return {"file_rel": file_rel, "content": content}


def save_markdown_file(schedule_dir: str | Path, file_rel: str, content: str) -> dict[str, Any]:
    root_dir = Path(schedule_dir).expanduser().resolve()
    target_path = (root_dir / file_rel).resolve()
    if root_dir not in target_path.parents and target_path != root_dir:
        raise ValueError("非法文件路径")
    if not target_path.exists() or not target_path.is_file():
        raise FileNotFoundError(f"文件不存在: {file_rel}")
    with FILE_LOCK:
        target_path.write_text(content, encoding="utf-8")
    return {"ok": True, "file_rel": file_rel, "length": len(content)}


def create_markdown_file(
    schedule_dir: str | Path, file_rel: str, initial_content: str = ""
) -> dict[str, Any]:
    cleaned = file_rel.strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("文件名不能为空")
    if not cleaned.lower().endswith(".md"):
        cleaned += ".md"
    root_dir = Path(schedule_dir).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=True)
    target_path = (root_dir / cleaned).resolve()
    if root_dir not in target_path.parents and target_path != root_dir:
        raise ValueError("非法文件路径")
    with FILE_LOCK:
        if not target_path.exists():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(initial_content, encoding="utf-8")
    rel = str(target_path.relative_to(root_dir)).replace("\\", "/")
    return {"ok": True, "file_rel": rel}


def _safe_resolve_inside(schedule_dir: str | Path, rel_path: str) -> tuple[Path, Path]:
    cleaned = rel_path.strip().replace("\\", "/").strip("/")
    if not cleaned:
        raise ValueError("路径不能为空")
    root_dir = Path(schedule_dir).expanduser().resolve()
    target = (root_dir / cleaned).resolve()
    if root_dir not in target.parents:
        raise ValueError("非法路径：不允许越出当前文件夹")
    return root_dir, target


def create_folder(schedule_dir: str | Path, folder_rel: str) -> dict[str, Any]:
    root_dir, target = _safe_resolve_inside(schedule_dir, folder_rel)
    with FILE_LOCK:
        target.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "folder_rel": str(target.relative_to(root_dir)).replace("\\", "/")}


def rename_entry(schedule_dir: str | Path, old_rel: str, new_name: str) -> dict[str, Any]:
    cleaned_name = new_name.strip().replace("\\", "/")
    if not cleaned_name or "/" in cleaned_name or cleaned_name in (".", ".."):
        raise ValueError("新名称无效（不能包含斜杠或为空）")
    root_dir, old_path = _safe_resolve_inside(schedule_dir, old_rel)
    if not old_path.exists():
        raise FileNotFoundError(f"目标不存在: {old_rel}")
    if old_path.is_file() and old_path.suffix.lower() == ".md" and not cleaned_name.lower().endswith(".md"):
        cleaned_name += ".md"
    new_path = (old_path.parent / cleaned_name).resolve()
    if root_dir not in new_path.parents:
        raise ValueError("非法目标路径")
    if new_path.exists() and new_path != old_path:
        raise FileExistsError(f"目标名称已存在: {cleaned_name}")
    with FILE_LOCK:
        old_path.rename(new_path)
    old_rel_norm = str(old_path.relative_to(root_dir)).replace("\\", "/")
    new_rel_norm = str(new_path.relative_to(root_dir)).replace("\\", "/")
    is_dir = new_path.is_dir()
    try:
        import prd_review_core
        prd_review_core.migrate_review_sidecar(root_dir, old_rel_norm, new_rel_norm, is_dir=is_dir)
    except Exception:
        pass
    return {
        "ok": True,
        "old_rel": old_rel_norm,
        "new_rel": new_rel_norm,
        "is_dir": is_dir,
    }


def delete_entry(schedule_dir: str | Path, target_rel: str) -> dict[str, Any]:
    root_dir, target = _safe_resolve_inside(schedule_dir, target_rel)
    if not target.exists():
        raise FileNotFoundError(f"目标不存在: {target_rel}")
    is_dir = target.is_dir()
    with FILE_LOCK:
        if is_dir:
            shutil.rmtree(target)
        else:
            target.unlink()
    return {"ok": True, "deleted_rel": str(target.relative_to(root_dir)).replace("\\", "/"), "is_dir": is_dir}


def move_entry(schedule_dir: str | Path, src_rel: str, dest_folder_rel: str = "") -> dict[str, Any]:
    root_dir, src_path = _safe_resolve_inside(schedule_dir, src_rel)
    if not src_path.exists():
        raise FileNotFoundError(f"源文件或文件夹不存在: {src_rel}")

    cleaned_dest = dest_folder_rel.strip().replace("\\", "/").strip("/")
    if not cleaned_dest:
        dest_dir = root_dir
    else:
        _, dest_dir = _safe_resolve_inside(schedule_dir, cleaned_dest)
        if not dest_dir.exists() or not dest_dir.is_dir():
            raise FileNotFoundError(f"目标文件夹不存在: {dest_folder_rel}")

    if src_path.is_dir() and (dest_dir == src_path or src_path in dest_dir.parents):
        raise ValueError("不能将文件夹移动到自身或其子文件夹内")

    dest_path = (dest_dir / src_path.name).resolve()
    if dest_path == src_path:
        rel = str(src_path.relative_to(root_dir)).replace("\\", "/")
        return {"ok": True, "old_rel": rel, "new_rel": rel, "is_dir": src_path.is_dir(), "unchanged": True}
    if dest_path.exists():
        raise FileExistsError(f"目标位置已存在同名项: {src_path.name}")

    is_dir = src_path.is_dir()
    with FILE_LOCK:
        shutil.move(str(src_path), str(dest_path))

    old_rel_norm = str(src_path.relative_to(root_dir)).replace("\\", "/")
    new_rel_norm = str(dest_path.relative_to(root_dir)).replace("\\", "/")
    try:
        import prd_review_core
        prd_review_core.migrate_review_sidecar(root_dir, old_rel_norm, new_rel_norm, is_dir=is_dir)
    except Exception:
        pass

    return {
        "ok": True,
        "old_rel": old_rel_norm,
        "new_rel": new_rel_norm,
        "is_dir": is_dir,
    }


_VAULT_TEXT_CACHE: dict[str, tuple[int, int, str, str]] = {}
_QUERY_STOPWORDS = {
    "请问", "帮我", "帮忙", "一下", "什么", "哪些", "怎么", "如何", "可以", "能否", "是否",
    "这个", "那个", "这些", "那些", "我们", "你们", "他们", "自己", "当前", "目前", "现在",
    "文件夹", "目录", "笔记", "文档", "文件", "里面", "关于", "以及", "或者", "但是", "因为",
    "所以", "如果", "需要", "想要", "总结", "整理", "查看", "读取", "分析", "介绍", "内容",
    "问题", "一下", "一下吧", "给我", "告诉我", "有没有", "有哪些", "还有",
}


def _read_cached_md(md_path: Path) -> tuple[str, str] | None:
    """按 (路径, mtime_ns, size) 内存缓存文档文本（支持 .md / .txt / .docx），让千级文档检索保持毫秒级。"""
    try:
        st = md_path.stat()
    except OSError:
        return None
    key = str(md_path)
    cached = _VAULT_TEXT_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2], cached[3]
    try:
        if md_path.suffix.lower() == ".docx":
            content = _extract_docx_text(md_path).strip()
        else:
            content = md_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    lower = content.lower()
    if len(_VAULT_TEXT_CACHE) > 6000:
        _VAULT_TEXT_CACHE.clear()
    _VAULT_TEXT_CACHE[key] = (st.st_mtime_ns, st.st_size, content, lower)
    return content, lower


def _extract_query_terms(query: str) -> list[str]:
    """零依赖中英文关键词提取（支持编号 #691、版本号 v2.3、英文词与中文短语/二元组）。"""
    text = (query or "").strip()
    if not text:
        return []
    # 去掉 @mention 路径部分，避免路径字符干扰正文检索
    cleaned = re.sub(r'@"[^"]+"|@[^\s，。！？；：、]+', " ", text)
    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip().lower()
        if not t or t in seen or t in _QUERY_STOPWORDS:
            return
        if len(t) < 2 and not t.startswith("#"):
            return
        seen.add(t)
        terms.append(t)

    # 1. 英文/数字/编号/版本号（如 #691, v2.3, 671, deepseek）
    for m in re.finditer(r"#[0-9a-zA-Z_-]+|[a-zA-Z0-9][a-zA-Z0-9._-]{1,}", cleaned):
        _add(m.group(0))

    # 2. 中文连续片段：优先保留整段短语（<=8字），再切 2~3 字特征词
    for m in re.finditer(r"[\u4e00-\u9fff]{2,}", cleaned):
        seg = m.group(0)
        if seg in _QUERY_STOPWORDS:
            continue
        if len(seg) <= 8:
            _add(seg)
        if len(seg) >= 3:
            for i in range(len(seg) - 1):
                bg = seg[i : i + 2]
                if bg not in _QUERY_STOPWORDS:
                    _add(bg)
            if len(seg) <= 10:
                for i in range(len(seg) - 2):
                    tg = seg[i : i + 3]
                    if tg not in _QUERY_STOPWORDS:
                        _add(tg)

    return terms[:28]


def _extract_mentioned_paths(
    query: str,
    explicit_mentions: list[str] | None,
    all_rels: list[str],
) -> set[str]:
    """解析用户通过 @文件 / @文件夹 点名的目标，返回匹配到的相对文件路径集合。"""
    raw_targets: list[str] = []
    if explicit_mentions:
        for item in explicit_mentions:
            s = str(item).strip().replace("\\", "/").lstrip("@").strip('"').strip("'").strip("/")
            if s:
                raw_targets.append(s)

    if query:
        for m in re.finditer(r'@"([^"]+)"|@([^\s，。！？；：、,;:()（）\[\]]+)', query):
            tok = (m.group(1) or m.group(2) or "").strip().replace("\\", "/").strip("/")
            if tok:
                raw_targets.append(tok)

    if not raw_targets:
        return set()

    matched: set[str] = set()
    rel_lower_map = [(rel, rel.lower(), [seg for seg in rel.lower().split("/") if seg]) for rel in all_rels]
    for target in raw_targets:
        t_low = target.lower()
        t_md = t_low if t_low.endswith(".md") else t_low + ".md"
        hit_for_target: list[str] = []
        for rel, r_low, segs in rel_lower_map:
            if (
                r_low == t_low
                or r_low == t_md
                or r_low.startswith(t_low + "/")
                or r_low.endswith("/" + t_low)
                or r_low.endswith("/" + t_md)
                or any(seg == t_low or seg == t_md for seg in segs)
            ):
                hit_for_target.append(rel)
        # 若精确路径没命中，支持目录名/文件名开头前缀或子串匹配（例如手输 @637 匹配 "637 投标文件..."）
        if not hit_for_target and len(t_low) >= 2:
            for rel, r_low, segs in rel_lower_map:
                if any(seg.startswith(t_low) or t_low in seg for seg in segs):
                    hit_for_target.append(rel)
        matched.update(hit_for_target)
    return matched


def _extract_relevant_excerpt(
    content: str,
    content_lower: str,
    terms: list[str],
    max_len: int,
) -> str:
    """对命中的长文档抽取「开头概览 + 关键词命中上下文窗口」，避免单篇长文吃光上下文。"""
    if len(content) <= max_len:
        return content
    if not terms:
        return content[:max_len] + "\n...（内容过长已截断）"

    head_budget = min(560, max_len // 4)
    windows: list[tuple[int, int]] = [(0, head_budget)]
    hit_positions: list[int] = []

    for term in terms:
        start_pos = head_budget
        found_for_term = 0
        while found_for_term < 3:
            idx = content_lower.find(term, start_pos)
            if idx == -1:
                break
            hit_positions.append(idx)
            start_pos = idx + max(len(term), 1)
            found_for_term += 1

    hit_positions.sort()
    radius = 240
    for pos in hit_positions:
        w_start = max(0, pos - radius)
        w_end = min(len(content), pos + radius)
        if windows and w_start <= windows[-1][1] + 60:
            windows[-1] = (windows[-1][0], max(windows[-1][1], w_end))
        else:
            windows.append((w_start, w_end))

    parts: list[str] = []
    used = 0
    for idx, (ws, we) in enumerate(windows):
        seg = content[ws:we].strip()
        if not seg:
            continue
        prefix = "" if idx == 0 else "\n...（省略无关段落）...\n"
        if used + len(prefix) + len(seg) > max_len:
            remain = max_len - used - len(prefix)
            if remain > 120:
                parts.append(prefix + seg[:remain] + "...")
            break
        parts.append(prefix + seg)
        used += len(prefix) + len(seg)

    if len(parts) <= 1 and len(content) > max_len:
        return content[:max_len] + "\n...（内容过长已截断）"
    return "".join(parts)


def record_token_usage(schedule_dir: str | Path, usage: dict[str, Any], model_name: str = "") -> dict[str, Any]:
    """按天记录本目录的 Token 消耗量到 .allwrite/usage.json。"""
    usage_path = get_vault_usage_path(schedule_dir)
    today = dt.date.today().isoformat()
    month = today[:7]
    with FILE_LOCK:
        data: dict[str, Any] = {"daily": {}, "total_requests": 0, "total_tokens": 0}
        if usage_path.exists():
            try:
                loaded = json.loads(usage_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                pass
        daily = data.setdefault("daily", {})
        day_rec = daily.setdefault(
            today,
            {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cache_hit_tokens": 0},
        )
        pt = int(usage.get("prompt_tokens", 0) or 0)
        ct = int(usage.get("completion_tokens", 0) or 0)
        tt = int(usage.get("total_tokens", pt + ct) or (pt + ct))
        ch = int(usage.get("cache_hit_tokens", 0) or 0)

        day_rec["requests"] = int(day_rec.get("requests", 0)) + 1
        day_rec["prompt_tokens"] = int(day_rec.get("prompt_tokens", 0)) + pt
        day_rec["completion_tokens"] = int(day_rec.get("completion_tokens", 0)) + ct
        day_rec["total_tokens"] = int(day_rec.get("total_tokens", 0)) + tt
        day_rec["cache_hit_tokens"] = int(day_rec.get("cache_hit_tokens", 0)) + ch

        data["total_requests"] = int(data.get("total_requests", 0)) + 1
        data["total_tokens"] = int(data.get("total_tokens", 0)) + tt
        if model_name:
            data["last_model"] = model_name

        usage_path.parent.mkdir(parents=True, exist_ok=True)
        usage_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    return get_token_usage_summary(schedule_dir)


def get_token_usage_summary(schedule_dir: str | Path) -> dict[str, Any]:
    usage_path = get_vault_usage_path(schedule_dir)
    today = dt.date.today().isoformat()
    month = today[:7]
    empty_day = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cache_hit_tokens": 0}
    if not usage_path.exists():
        return {"today": empty_day, "month": dict(empty_day), "total_tokens": 0, "total_requests": 0}
    try:
        data = json.loads(usage_path.read_text(encoding="utf-8"))
    except Exception:
        return {"today": empty_day, "month": dict(empty_day), "total_tokens": 0, "total_requests": 0}

    daily = data.get("daily") or {}
    today_rec = {**empty_day, **(daily.get(today) or {})}
    month_rec = dict(empty_day)
    for day_str, rec in daily.items():
        if isinstance(day_str, str) and day_str.startswith(month) and isinstance(rec, dict):
            for k in month_rec:
                month_rec[k] += int(rec.get(k, 0) or 0)
    return {
        "today": today_rec,
        "month": month_rec,
        "total_tokens": int(data.get("total_tokens", 0) or 0),
        "total_requests": int(data.get("total_requests", 0) or 0),
    }


def clear_token_usage(schedule_dir: str | Path) -> None:
    usage_path = get_vault_usage_path(schedule_dir)
    if usage_path.exists():
        with FILE_LOCK:
            usage_path.unlink(missing_ok=True)


def resolve_chat_scope(
    schedule_dir: str | Path,
    current_file: str | None = None,
    query: str = "",
    mentioned_paths: list[str] | None = None,
    scope_override: str | None = None,
    default_scope: str = "folder",
    priority_folder: str | None = None,
) -> tuple[list[tuple[Path, str]], str, str, int]:
    """确定本次问答的唯一依据范围。优先级：@指定 > 手动指定范围 > 默认范围（当前文件所在文件夹）。
    返回: (scoped_entries[(Path, rel)], scope_mode, scope_label, total_vault_files)
    """
    root_dir = Path(schedule_dir).expanduser().resolve()
    all_docs = iter_butler_doc_files(root_dir)
    total_vault = len(all_docs)
    if not all_docs:
        return [], "empty", "当前目录暂无文档", 0

    all_entries = [(p, str(p.relative_to(root_dir)).replace("\\", "/")) for p in all_docs]
    all_rels = [rel for _, rel in all_entries]

    # 1. @ 指定文件或文件夹（最高优先级）
    mentioned_set = _extract_mentioned_paths(query, mentioned_paths, all_rels)
    if mentioned_set or mentioned_paths:
        scoped = [(p, rel) for p, rel in all_entries if rel in mentioned_set]
        if mentioned_paths:
            label_raw = "、".join(str(x).lstrip("@").strip('"').strip("/") for x in mentioned_paths[:2])
        else:
            label_raw = f"{len(scoped)} 篇指定文件"
        return scoped, "mention", f"@{label_raw}", total_vault

    # 2. 定时任务绑定目录或外部传入的 scope_override (e.g. "file", "folder", "vault", "folder:640")
    effective_scope = (scope_override or "").strip() or (
        f"folder:{priority_folder.strip().strip('/')}" if priority_folder else default_scope or "folder"
    )

    if effective_scope == "file" and current_file:
        scoped = [(p, rel) for p, rel in all_entries if rel == current_file]
        if scoped:
            return scoped, "file", Path(current_file).name, total_vault

    if effective_scope.startswith("folder:"):
        target_dir = effective_scope.split(":", 1)[1].strip().replace("\\", "/").strip("/")
        if target_dir:
            prefix = target_dir + "/"
            scoped = [(p, rel) for p, rel in all_entries if rel.startswith(prefix) or rel == target_dir]
            return scoped, "folder", f"{target_dir}/", total_vault

    if effective_scope == "folder":
        if current_file and "/" in current_file:
            cur_dir = current_file.rsplit("/", 1)[0]
            prefix = cur_dir + "/"
            scoped = [(p, rel) for p, rel in all_entries if rel.startswith(prefix)]
            return scoped, "folder", f"{cur_dir}/", total_vault
        if current_file:
            scoped = [(p, rel) for p, rel in all_entries if rel == current_file]
            if scoped:
                return scoped, "file", Path(current_file).name, total_vault

    return all_entries, "vault", f"全库 ({total_vault} 篇)", total_vault


def _build_cards_for_scope(
    schedule_dir: str | Path,
    scoped_entries: list[tuple[Path, str]],
    max_chars: int,
) -> tuple[str, int, list[str]]:
    """用本地文件卡片组装大文件夹概览（不花任何 Token），带 .allwrite/cards.json 缓存。"""
    cards_path = get_vault_cards_path(schedule_dir)
    cache = retrieval_core.load_cards_cache(cards_path)
    dirty = False
    lines: list[str] = []
    used = 0
    included = 0
    included_rels: list[str] = []

    for p, rel in scoped_entries:
        try:
            st = p.stat()
        except OSError:
            continue
        cached_item = cache.get(rel)
        if (
            isinstance(cached_item, dict)
            and cached_item.get("mtime_ns") == st.st_mtime_ns
            and cached_item.get("size") == st.st_size
            and isinstance(cached_item.get("card"), str)
        ):
            card = cached_item["card"]
        else:
            raw = _read_cached_md(p)
            if raw is None:
                continue
            card = retrieval_core.extract_file_card(raw[0], rel)
            cache[rel] = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "card": card}
            dirty = True

        if used + len(card) + 2 > max_chars and included > 0:
            break
        lines.append(card)
        used += len(card) + 2
        included += 1
        included_rels.append(rel)

    if dirty:
        retrieval_core.save_cards_cache(cache, cards_path)

    return "\n\n".join(lines), included, included_rels


def build_scoped_context(
    schedule_dir: str | Path,
    current_file: str | None = None,
    priority_folder: str | None = None,
    max_chars: int = 8000,
    query: str = "",
    mentioned_paths: list[str] | None = None,
    scope_override: str | None = None,
    default_scope: str = "folder",
    intent: str = "qa",
    forced_read_files: list[str] | None = None,
) -> tuple[str, int, int, int, dict[str, Any]]:
    """按「先定范围，再精准取材，绝不凑数」构建发送给模型的最小高纯度上下文。"""
    max_chars = max(2500, min(int(max_chars or 8000), 120000))
    scoped_entries, scope_mode, scope_label, total_vault = resolve_chat_scope(
        schedule_dir,
        current_file=current_file,
        query=query,
        mentioned_paths=mentioned_paths,
        scope_override=scope_override,
        default_scope=default_scope,
        priority_folder=priority_folder,
    )

    if not scoped_entries:
        hint = (
            f"（指定范围 {scope_label} 内未找到可读文档，请确认路径或检查目录中是否有 .md/.txt/.docx 文件）"
        )
        return hint, 0, total_vault, len(hint), {
            "mode": scope_mode,
            "scope_label": scope_label,
            "scope_total": 0,
            "sources": [],
            "used_cards": False,
        }

    # 闲聊或纯周计划/插件意图且未 @ 文件时，不需要塞入大段笔记全文
    if intent in ("schedule", "plugin") and scope_mode != "mention" and not forced_read_files:
        brief = f"（当前作用域：{scope_label}，共 {len(scoped_entries)} 篇文档；本次为周计划/插件操作，未加载正文以节省 Token）"
        return brief, 0, total_vault, len(brief), {
            "mode": scope_mode,
            "scope_label": scope_label,
            "scope_total": len(scoped_entries),
            "sources": [],
            "used_cards": False,
        }

    # 如果模型通过 <<<READ_FILES>>> 明确请求展开某几篇全文
    if forced_read_files:
        wanted = set(forced_read_files[:3])
        forced_entries = [(p, rel) for p, rel in scoped_entries if rel in wanted]
        if forced_entries:
            blocks: list[str] = []
            sources: list[dict[str, Any]] = []
            used = 0
            per_cap = max(1800, max_chars // len(forced_entries))
            for idx, (p, rel) in enumerate(forced_entries, 1):
                raw = _read_cached_md(p)
                if raw is None:
                    continue
                body = raw[0][:per_cap]
                if len(raw[0]) > per_cap:
                    body += "\n...（超长已截断）"
                tag = f"S{idx}"
                blocks.append(f"[{tag}] 文件: {rel}\n{body}")
                sources.append({"tag": tag, "file_rel": rel, "heading": "全文"})
                used += len(blocks[-1])
            text = "\n\n".join(blocks)
            return text, len(sources), total_vault, used, {
                "mode": scope_mode,
                "scope_label": scope_label,
                "scope_total": len(scoped_entries),
                "sources": sources,
                "used_cards": False,
            }

    # 计算范围内总字数，决定直接发全文、文件卡片还是 BM25 段落检索
    docs_loaded: list[tuple[Path, str, str, list[dict[str, Any]]]] = []
    total_scope_chars = 0
    for p, rel in scoped_entries:
        cached = retrieval_core.get_cached_doc_chunks(p, rel, _read_cached_md)
        if cached is None:
            continue
        content, chunks = cached
        docs_loaded.append((p, rel, content, chunks))
        total_scope_chars += len(content)

    # 情况 A：范围内总字数 <= 上限，直接全量精确发送（按章节标号，点击 [S1] 可秒跳对应段落）
    if total_scope_chars <= max_chars and len(docs_loaded) <= 12:
        blocks = []
        sources = []
        used = 0
        s_idx = 0
        for _p, rel, content, chunks in docs_loaded:
            if chunks and len(chunks) <= 20:
                for ch in chunks:
                    s_idx += 1
                    tag = f"S{s_idx}"
                    block = f"[{tag}] 文件: {rel} › {ch['heading']}\n{ch['text']}"
                    blocks.append(block)
                    first_line = next((ln.strip() for ln in ch["text"].splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
                    sources.append({
                        "tag": tag,
                        "file_rel": rel,
                        "heading": ch["heading"],
                        "line_no": int(ch.get("start_line", 0)),
                        "end_line": int(ch.get("end_line", ch.get("start_line", 0))),
                        "snippet": first_line[:90],
                    })
                    used += len(block)
            else:
                s_idx += 1
                tag = f"S{s_idx}"
                block = f"[{tag}] 文件: {rel}\n{content or '（空文件）'}"
                blocks.append(block)
                first_line = next((ln.strip() for ln in (content or "").splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
                total_lines = max(0, len((content or "").splitlines()) - 1)
                sources.append({
                    "tag": tag,
                    "file_rel": rel,
                    "heading": "全文",
                    "line_no": 0,
                    "end_line": total_lines,
                    "snippet": first_line[:90],
                })
                used += len(block)
        text = "\n\n".join(blocks)
        return text, len(docs_loaded), total_vault, used, {
            "mode": scope_mode,
            "scope_label": scope_label,
            "scope_total": len(scoped_entries),
            "sources": sources,
            "used_cards": False,
        }

    # 情况 B：总结意图且范围内文档多/字数超限 -> 使用零 Token 本地文件卡片
    if intent == "summary":
        cards_text, card_cnt, card_rels = _build_cards_for_scope(schedule_dir, scoped_entries, max_chars)
        sources = [{"tag": f"S{i+1}", "file_rel": rel, "heading": "文档卡片"} for i, rel in enumerate(card_rels[:12])]
        header = (
            f"【范围 {scope_label} 文档卡片概览（共 {len(scoped_entries)} 篇，已载入 {card_cnt} 篇卡片）】\n"
            "若某几篇卡片信息不足以回答细节，可在回复末尾附带 <<<READ_FILES>>> [\"相对路径1\"] <<<END_READ_FILES>>>（最多3篇）按需展开全文。"
        )
        text = f"{header}\n\n{cards_text}"
        return text, card_cnt, total_vault, len(text), {
            "mode": scope_mode,
            "scope_label": scope_label,
            "scope_total": len(scoped_entries),
            "sources": sources,
            "used_cards": True,
        }

    # 情况 C：具体问答 -> 范围内 Markdown 分块 + BM25 精准检索（绝不凑数）
    all_chunks = [ch for (_p, _rel, _c, chunks) in docs_loaded for ch in chunks]
    picked, search_meta = retrieval_core.search_chunks_bm25(
        query,
        all_chunks,
        current_file=current_file,
        max_chunks=8,
        max_chars=max_chars,
    )

    if not picked:
        # 若只有当前打开的文件且提问较泛（无明确关键词），给出当前文件前 2500 字；否则明确告知未命中，不硬塞无关文件
        if current_file and scope_mode in ("file", "folder"):
            cur_doc = next((d for d in docs_loaded if d[1] == current_file), None)
            if cur_doc and len(retrieval_core.extract_query_terms(query)) <= 1:
                body = cur_doc[2][: min(2600, max_chars)]
                text = f"[S1] 文件: {cur_doc[1]} › 开头概览\n{body}"
                return text, 1, total_vault, len(text), {
                    "mode": scope_mode,
                    "scope_label": scope_label,
                    "scope_total": len(scoped_entries),
                    "sources": [{"tag": "S1", "file_rel": cur_doc[1], "heading": "开头概览"}],
                    "used_cards": False,
                }
        msg = f"（在指定范围「{scope_label}」共 {len(scoped_entries)} 篇文档中，未检索到与提问关键词匹配的内容。请换个关键词或使用 @ 指定具体文件。）"
        return msg, 0, total_vault, len(msg), {
            "mode": scope_mode,
            "scope_label": scope_label,
            "scope_total": len(scoped_entries),
            "sources": [],
            "used_cards": False,
            "low_confidence": True,
        }

    blocks = []
    sources = []
    seen_files: set[str] = set()
    used = 0
    for idx, ch in enumerate(picked, 1):
        tag = f"S{idx}"
        block = f"[{tag}] 文件: {ch['file_rel']} › {ch['heading']}\n{ch['text']}"
        blocks.append(block)
        first_line = next((ln.strip() for ln in ch["text"].splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
        sources.append({
            "tag": tag,
            "file_rel": ch["file_rel"],
            "heading": ch["heading"],
            "line_no": int(ch.get("start_line", 0)),
            "end_line": int(ch.get("end_line", ch.get("start_line", 0))),
            "snippet": first_line[:90],
        })
        seen_files.add(ch["file_rel"])
        used += len(block)

    text = "\n\n".join(blocks)
    return text, len(seen_files), total_vault, used, {
        "mode": scope_mode,
        "scope_label": scope_label,
        "scope_total": len(scoped_entries),
        "matched_chunks": len(picked),
        "sources": sources,
        "used_cards": False,
    }


def preview_chat_scope(
    config: dict[str, Any],
    schedule_dir: str | Path,
    current_file: str | None = None,
    query: str = "",
    mentioned_paths: list[str] | None = None,
    scope_override: str | None = None,
) -> dict[str, Any]:
    """给前端输入框上方「范围条」实时预估将要依据的文件范围与 Token 量。"""
    default_scope = str(config.get("default_chat_scope", "folder") or "folder")
    try:
        max_ctx_chars = int(config.get("max_context_chars", 8000) or 8000)
    except (TypeError, ValueError):
        max_ctx_chars = 8000

    scoped_entries, scope_mode, scope_label, total_vault = resolve_chat_scope(
        schedule_dir,
        current_file=current_file,
        query=query,
        mentioned_paths=mentioned_paths,
        scope_override=scope_override,
        default_scope=default_scope,
    )
    total_chars = 0
    for p, _rel in scoped_entries[:80]:
        raw = _read_cached_md(p)
        if raw:
            total_chars += len(raw[0])
    capped_chars = min(total_chars, max_ctx_chars) + 600
    est_tokens = max(200, int(capped_chars * 0.65))
    return {
        "scope_mode": scope_mode,
        "scope_label": scope_label,
        "scope_files": len(scoped_entries),
        "total_vault": total_vault,
        "max_context_chars": max_ctx_chars,
        "estimated_tokens": est_tokens,
    }


def build_vault_context(
    schedule_dir: str | Path,
    current_file: str | None = None,
    priority_folder: str | None = None,
    max_chars: int = 8000,
) -> tuple[str, int, int, int]:
    vault_text, included, total_files, used_chars, _meta = build_scoped_context(
        schedule_dir,
        current_file=current_file,
        priority_folder=priority_folder,
        max_chars=max_chars,
        intent="summary",
    )
    return (vault_text, included, total_files, used_chars)


ACTION_BLOCK_RE = re.compile(
    r"<<<WEEKBOARD_ACTIONS>>>\s*(?:```(?:json)?\s*)?([\s\S]*?)(?:\s*```)?\s*<<<END_ACTIONS>>>",
    re.IGNORECASE,
)
PLUGIN_BLOCK_RE = re.compile(
    r"<<<PLUGIN_RECOMMENDATIONS>>>\s*(?:```(?:json)?\s*)?([\s\S]*?)(?:\s*```)?\s*<<<END_PLUGINS>>>",
    re.IGNORECASE,
)
FILE_ACTION_BLOCK_RE = re.compile(
    r"<<<FILE_ACTIONS>>>\s*(?:```(?:json)?\s*)?([\s\S]*?)(?:\s*```)?\s*<<<END_FILE_ACTIONS>>>",
    re.IGNORECASE,
)


def _parse_json_actions_loose(raw_text: str) -> list[dict[str, Any]]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return [data]
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    except json.JSONDecodeError:
        pass
    objs: list[dict[str, Any]] = []
    for m in re.finditer(r"\{[\s\S]*?\}", cleaned):
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and "action" in obj:
                objs.append(obj)
        except json.JSONDecodeError:
            continue
    return objs


def _apply_file_actions_from_reply(
    reply_text: str,
    schedule_dir: str | Path,
    allow_file_write: bool,
    current_file: str | None = None,
) -> tuple[str, list[str], list[str]]:
    matches = list(FILE_ACTION_BLOCK_RE.finditer(reply_text))
    loose_tail = None
    if not matches:
        m_open = re.search(r"<<<FILE_ACTIONS>>>([\s\S]+)$", reply_text, re.IGNORECASE)
        if m_open:
            loose_tail = m_open.group(1)
            clean_reply = reply_text[: m_open.start()].strip()
        else:
            return reply_text, [], []
    else:
        clean_reply = FILE_ACTION_BLOCK_RE.sub("", reply_text).strip()

    if not allow_file_write:
        return clean_reply, [], []

    applied: list[str] = []
    touched_files: list[str] = []
    raw_blocks = [m.group(1) for m in matches] if matches else ([loose_tail] if loose_tail else [])

    for raw_blk in raw_blocks:
        actions = _parse_json_actions_loose(raw_blk)
        for act in actions:
            op = str(act.get("action", "")).strip().lower()
            rel_path = str(act.get("path", "")).strip().replace("\\", "/").strip("/")
            if not rel_path and current_file and op != "mkdir":
                rel_path = current_file
            if not rel_path:
                continue
            if current_file and op in ("replace_text", "insert_after", "append_file", "write_file"):
                root_check = Path(schedule_dir).expanduser().resolve()
                if not (root_check / rel_path).exists() and Path(current_file).name.lower() == Path(rel_path).name.lower():
                    rel_path = current_file
            try:
                if op == "mkdir":
                    res = create_folder(schedule_dir, rel_path)
                    applied.append(f"新建文件夹: {res['folder_rel']}")
                elif op in ("write_file", "create_file"):
                    if not rel_path.lower().endswith(".md") and not rel_path.lower().endswith(".txt"):
                        rel_path += ".md"
                    root_dir, target = _safe_resolve_inside(schedule_dir, rel_path)
                    content = str(act.get("content", ""))
                    with FILE_LOCK:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(content, encoding="utf-8")
                    norm_rel = str(target.relative_to(root_dir)).replace("\\", "/")
                    applied.append(f"写入文件: {norm_rel}")
                    if norm_rel not in touched_files:
                        touched_files.append(norm_rel)
                elif op == "replace_text":
                    if not rel_path.lower().endswith(".md") and not rel_path.lower().endswith(".txt"):
                        rel_path += ".md"
                    root_dir, target = _safe_resolve_inside(schedule_dir, rel_path)
                    if not target.exists():
                        continue
                    old_text = str(act.get("old_text", ""))
                    new_text = str(act.get("new_text", ""))
                    if not old_text:
                        continue
                    with FILE_LOCK:
                        existing = target.read_text(encoding="utf-8", errors="replace")
                        if old_text in existing:
                            updated = existing.replace(old_text, new_text, 1)
                        else:
                            norm_existing = existing.replace("\r\n", "\n")
                            norm_old = old_text.replace("\r\n", "\n").strip()
                            if norm_old and norm_old in norm_existing:
                                updated = norm_existing.replace(norm_old, new_text, 1)
                            else:
                                applied.append(f"未匹配到原文片段（未修改）: {rel_path}")
                                continue
                        target.write_text(updated, encoding="utf-8")
                    norm_rel = str(target.relative_to(root_dir)).replace("\\", "/")
                    applied.append(f"局部修改: {norm_rel}")
                    if norm_rel not in touched_files:
                        touched_files.append(norm_rel)
                elif op == "insert_after":
                    if not rel_path.lower().endswith(".md") and not rel_path.lower().endswith(".txt"):
                        rel_path += ".md"
                    root_dir, target = _safe_resolve_inside(schedule_dir, rel_path)
                    if not target.exists():
                        continue
                    anchor = str(act.get("anchor_text", "")).strip()
                    addition = str(act.get("content", ""))
                    if not addition:
                        continue
                    with FILE_LOCK:
                        existing = target.read_text(encoding="utf-8", errors="replace")
                        if anchor and anchor in existing:
                            idx_a = existing.find(anchor) + len(anchor)
                            updated = existing[:idx_a] + "\n" + addition + existing[idx_a:]
                        else:
                            sep = "\n" if existing and not existing.endswith("\n") else ""
                            updated = existing + sep + addition
                        target.write_text(updated, encoding="utf-8")
                    norm_rel = str(target.relative_to(root_dir)).replace("\\", "/")
                    applied.append(f"插入内容: {norm_rel}")
                    if norm_rel not in touched_files:
                        touched_files.append(norm_rel)
                elif op == "append_file":
                    if not rel_path.lower().endswith(".md") and not rel_path.lower().endswith(".txt"):
                        rel_path += ".md"
                    root_dir, target = _safe_resolve_inside(schedule_dir, rel_path)
                    addition = str(act.get("content", ""))
                    with FILE_LOCK:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        existing = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
                        sep = "\n" if existing and not existing.endswith("\n") and not addition.startswith("\n") else ""
                        target.write_text(existing + sep + addition, encoding="utf-8")
                    norm_rel = str(target.relative_to(root_dir)).replace("\\", "/")
                    applied.append(f"追加内容: {norm_rel}")
                    if norm_rel not in touched_files:
                        touched_files.append(norm_rel)
            except Exception:
                continue

    if not clean_reply and applied:
        clean_reply = "已按你的要求完成文件操作。"
    return clean_reply, applied, touched_files


def _extract_plugin_recommendations(
    reply_text: str,
    schedule_dir: str | Path,
) -> tuple[str, list[dict[str, Any]]]:
    matches = list(PLUGIN_BLOCK_RE.finditer(reply_text))
    if not matches:
        return reply_text, []

    all_plugins = {p["id"]: p for p in plugins_core.list_plugins(schedule_dir)["plugins"]}
    recommended: list[dict[str, Any]] = []
    seen: set[str] = set()

    for m in matches:
        try:
            ids = json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            continue
        if isinstance(ids, str):
            ids = [ids]
        if not isinstance(ids, list):
            continue
        for pid in ids:
            pid_str = str(pid).strip()
            if pid_str in all_plugins and pid_str not in seen:
                seen.add(pid_str)
                recommended.append(all_plugins[pid_str])

    clean_reply = PLUGIN_BLOCK_RE.sub("", reply_text).strip()
    return clean_reply, recommended


def _format_week_board_context(board: dict[str, list[dict[str, Any]]]) -> str:
    if not board:
        return "（周计划表目前为空）"
    lines: list[str] = []
    for date_str in sorted(board.keys()):
        items = board[date_str]
        if not items:
            continue
        lines.append(f"[{date_str}]")
        for it in items:
            status = "已完成" if it.get("done") else "未完成"
            lines.append(f"  - id={it['id']} | [{status}] {it['text']}")
    return "\n".join(lines) if lines else "（周计划表目前为空）"


def _apply_weekboard_actions_from_reply(
    reply_text: str,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
) -> tuple[str, list[str], dict[str, list[dict[str, str]]]]:
    matches = list(ACTION_BLOCK_RE.finditer(reply_text))
    if not matches:
        return reply_text, [], load_week_board(board_path)

    board = load_week_board(board_path)
    applied: list[str] = []

    for m in matches:
        raw_json = m.group(1).strip()
        try:
            actions = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        if isinstance(actions, dict):
            actions = [actions]
        if not isinstance(actions, list):
            continue

        for act in actions:
            if not isinstance(act, dict):
                continue
            op = str(act.get("action", "")).strip().lower()
            date_str = str(act.get("date", "")).strip()
            try:
                dt.date.fromisoformat(date_str)
            except ValueError:
                continue

            if op == "add":
                text = str(act.get("text", "")).strip()
                if not text:
                    continue
                existing = board.setdefault(date_str, [])
                if any(i["text"].strip() == text for i in existing):
                    continue
                new_item: dict[str, Any] = {"id": uuid.uuid4().hex[:10], "text": text}
                if act.get("done") is True:
                    new_item["done"] = True
                existing.append(new_item)
                applied.append(f"新增 {date_str}: {text}")

            elif op == "update":
                item_id = str(act.get("id", "")).strip()
                text = str(act.get("text", "")).strip()
                old_text = str(act.get("old_text", "")).strip()
                items = board.get(date_str, [])
                target = next((i for i in items if item_id and i["id"] == item_id), None)
                if not target and old_text:
                    target = next((i for i in items if i["text"].strip() == old_text), None)
                if target and text:
                    target["text"] = text
                    applied.append(f"修改 {date_str}: {text}")

            elif op == "delete":
                item_id = str(act.get("id", "")).strip()
                text = str(act.get("text", "")).strip()
                items = board.get(date_str, [])
                before = len(items)
                if item_id:
                    board[date_str] = [i for i in items if i["id"] != item_id]
                elif text:
                    board[date_str] = [i for i in items if i["text"].strip() != text]
                if len(board.get(date_str, [])) < before:
                    applied.append(f"删除 {date_str} 条目")

            elif op == "clear_day":
                if board.get(date_str):
                    board[date_str] = []
                    applied.append(f"清空 {date_str}")

    if applied:
        save_week_board(board, board_path)

    clean_reply = ACTION_BLOCK_RE.sub("", reply_text).strip()
    if not clean_reply and applied:
        clean_reply = "已为你同步更新周计划表。"
    return clean_reply, applied, board


DATA_IMAGE_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)


def _save_data_url_image(schedule_dir: str | Path, data_url: str) -> str | None:
    """将上传的 data:image base64 图片自动落盘到 <schedule_dir>/assets/，返回相对路径。"""
    match = DATA_IMAGE_RE.match(data_url.strip())
    if not match:
        return None
    mime_sub = match.group(1).lower()
    b64_payload = match.group(2).strip()
    ext_map = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "gif": "gif", "webp": "webp"}
    ext = ext_map.get(mime_sub, "png")
    try:
        raw_bytes = base64.b64decode(b64_payload)
    except Exception:
        return None
    if not raw_bytes:
        return None

    digest = hashlib.sha256(raw_bytes).hexdigest()[:8]
    date_tag = dt.date.today().strftime("%Y%m%d")
    rel_path = f"assets/img_{date_tag}_{digest}.{ext}"
    root_dir = Path(schedule_dir).expanduser().resolve()
    target = (root_dir / rel_path).resolve()
    if root_dir not in target.parents:
        return None
    with FILE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(raw_bytes)
    return rel_path


READ_FILES_BLOCK_RE = re.compile(
    r"<<<READ_FILES>>>\s*(?:```(?:json)?\s*)?([\s\S]*?)(?:\s*```)?\s*<<<END_READ_FILES>>>",
    re.IGNORECASE,
)


def _normalize_usage(
    raw_usage: dict[str, Any] | None,
    system_prompt: str,
    clean_history: list[dict[str, Any]],
    reply_text: str,
) -> dict[str, Any]:
    if isinstance(raw_usage, dict) and (
        raw_usage.get("prompt_tokens") is not None or raw_usage.get("total_tokens") is not None
    ):
        pt = int(raw_usage.get("prompt_tokens") or 0)
        ct = int(raw_usage.get("completion_tokens") or 0)
        tt = int(raw_usage.get("total_tokens") or (pt + ct))
        cache_hit = int(
            raw_usage.get("prompt_cache_hit_tokens")
            or (raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens")
            or 0
        )
        return {
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": tt,
            "cache_hit_tokens": cache_hit,
            "estimated": False,
        }

    # 本地估算兜底
    hist_chars = 0
    for m in clean_history:
        c = m.get("content")
        if isinstance(c, str):
            hist_chars += len(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") == "text":
                    hist_chars += len(str(p.get("text", "")))
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    hist_chars += 900
    est_pt = retrieval_core.estimate_tokens(system_prompt) + max(0, int(hist_chars * 0.65))
    est_ct = retrieval_core.estimate_tokens(reply_text)
    return {
        "prompt_tokens": est_pt,
        "completion_tokens": est_ct,
        "total_tokens": est_pt + est_ct,
        "cache_hit_tokens": 0,
        "estimated": True,
    }


def _prepare_butler_context(
    config: dict[str, Any],
    schedule_dir: str | Path,
    messages: list[dict[str, Any]],
    current_file: str | None = None,
    allow_file_write: bool = False,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
    priority_folder: str | None = None,
    mentioned_paths: list[str] | None = None,
    scope_override: str | None = None,
    forced_read_files: list[str] | None = None,
) -> dict[str, Any]:
    user_texts = [
        str(m.get("content", "")).strip()
        for m in messages
        if str(m.get("role", "")).strip() == "user" and str(m.get("content", "")).strip()
    ]
    latest_query = user_texts[-1] if user_texts else ""
    if len(latest_query) < 8 and len(user_texts) >= 2:
        latest_query = f"{user_texts[-2]} {latest_query}"

    intent = retrieval_core.classify_intent(latest_query, allow_file_write=allow_file_write)

    try:
        max_ctx_chars = int(config.get("max_context_chars", 8000) or 8000)
    except (TypeError, ValueError):
        max_ctx_chars = 8000
    default_scope = str(config.get("default_chat_scope", "folder") or "folder")

    vault_text, included, total_files, total_chars, retrieval_meta = build_scoped_context(
        schedule_dir,
        current_file=current_file,
        priority_folder=priority_folder,
        max_chars=max_ctx_chars,
        query=latest_query,
        mentioned_paths=mentioned_paths,
        scope_override=scope_override,
        default_scope=default_scope,
        intent=intent,
        forced_read_files=forced_read_files,
    )

    now_dt = dt.datetime.now()
    today = now_dt.date()
    monday = today - dt.timedelta(days=today.weekday())
    week_calendar = "、".join(
        f"{WEEKDAY_CN[i]}={(monday + dt.timedelta(days=i)).isoformat()}"
        for i in range(7)
    )

    # 固定不变的基础规则放最前（利于 DeepSeek 前缀缓存命中）
    static_parts: list[str] = [
        "你是「管家」，用户的本地笔记与日程助手。",
        "严格准则：1) 回答必须仅依据下方【笔记材料】与【周计划表】的真实内容，引用具体事实时用 [S1]、[S2] 标注来源，严禁编造材料中不存在的信息；若材料中没有相关内容，直接说明“在指定范围内未找到相关内容”。2) 表达精炼直接，使用清晰 Markdown。",
    ]

    # 按意图按需挂载协议，避免每次对话白耗大量说明文字 Token
    if intent == "write" or allow_file_write:
        if allow_file_write:
            static_parts.append(
                "【文件写入已授权】需修改/新增文件或目录时，必须在回复末尾附加动作块（严禁只在正文中口头描述而不输出动作块）：\n"
                "<<<FILE_ACTIONS>>>\n"
                "[\n"
                '  {"action":"replace_text","path":"相对路径","old_text":"原文精确片段","new_text":"替换后内容"},\n'
                '  {"action":"append_file","path":"相对路径","content":"追加内容"},\n'
                '  {"action":"write_file","path":"相对路径","content":"完整内容"},\n'
                '  {"action":"mkdir","path":"子文件夹路径"}\n'
                "]\n"
                "<<<END_FILE_ACTIONS>>>\n"
                "重要：修改已有文件时**强烈优先使用 replace_text**（只输出需要修改的那几行 old_text/new_text，不要重写整篇文件，避免输出超长被截断！）。"
            )
        else:
            static_parts.append("【只读模式】当前未授权写文件；若用户要求新建/改写文件，提示其切换为「读写」模式。")

    need_weekboard = (
        intent in ("schedule", "summary")
        or scope_override == "schedule"
        or any(k in latest_query for k in ("周计划", "本周计划", "下周计划", "上周计划", "计划表", "计划看板"))
    )

    if need_weekboard:
        static_parts.append(
            "【上方周计划看板读写（优先）】当用户要求补充、填充、更新、删改「本周计划 / 周计划 / 上方计划表」时，**必须**在回复末尾输出下方动作块直接写入界面上方的 7 天周计划看板，**严禁**使用 <<<FILE_ACTIONS>>> 新建 `周计划.md` 文件来替代：\n"
            '<<<WEEKBOARD_ACTIONS>>>\n[{"action":"add|update|delete|clear_day","date":"YYYY-MM-DD","id":"可选","text":"4-14字","done":false}]\n<<<END_ACTIONS>>>'
        )

    if intent == "plugin":
        plugin_catalog_text = plugins_core.format_catalog_for_butler(schedule_dir)
        static_parts.append(
            "【Obsidian 插件推荐】需要推荐插件时在末尾附加 id 列表：\n"
            '<<<PLUGIN_RECOMMENDATIONS>>>\n["plugin-id"]\n<<<END_PLUGINS>>>\n'
            f"可用插件：{plugin_catalog_text}"
        )

    # 动态部分放最后：日期 -> 当前文件 -> 周计划 -> 笔记材料
    dynamic_parts: list[str] = [
        f"当前时间：{now_dt.strftime('%Y-%m-%d %H:%M')}（{WEEKDAY_CN[today.weekday()]}）｜本周：{week_calendar}",
        f"当前依据范围：{retrieval_meta.get('scope_label', '-')}",
    ]
    if current_file:
        dynamic_parts.append(f"当前正在打开编辑的文件：{current_file}")
    if need_weekboard:
        current_board = load_week_board(board_path)
        dynamic_parts.append(f"【周计划表】\n{_format_week_board_context(current_board)}")

    dynamic_parts.append(f"【笔记材料】\n{vault_text}")
    system_prompt = "\n\n".join(static_parts + dynamic_parts)

    # 对话历史压缩：仅保留最近 6 条；较早的管家回复截断至 400 字；图片仅在最后一轮发送
    clean_history: list[dict[str, Any]] = []
    recent_msgs = messages[-6:]
    img_msg_indices = [
        i for i, m in enumerate(recent_msgs)
        if str(m.get("role", "")).strip() == "user" and isinstance(m.get("images"), list) and m.get("images")
    ]
    keep_img_indices = set(img_msg_indices[-1:])

    for i, m in enumerate(recent_msgs):
        role = str(m.get("role", "")).strip()
        content = str(m.get("content", "")).strip()
        images = m.get("images") if isinstance(m.get("images"), list) else []
        valid_images = [
            str(u) for u in images
            if isinstance(u, str) and u.startswith("data:image/")
        ][:4]

        if role == "user" and valid_images:
            saved_paths: list[str] = []
            if allow_file_write:
                for img_url in valid_images:
                    saved = _save_data_url_image(schedule_dir, img_url)
                    if saved:
                        saved_paths.append(saved)

            if i in keep_img_indices:
                user_text = content or "请帮我分析这张图片。"
                if saved_paths:
                    paths_str = "、".join(saved_paths)
                    user_text += (
                        f"\n[图片已保存至：{paths_str}；如需写入笔记可用 ![描述](路径) 配合 <<<FILE_ACTIONS>>>]"
                    )
                parts: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
                for img_url in valid_images:
                    parts.append({"type": "image_url", "image_url": {"url": img_url}})
                clean_history.append({"role": "user", "content": parts})
            else:
                note = f"{content}\n（此前附带了 {len(valid_images)} 张图片）".strip()
                clean_history.append({"role": "user", "content": note})
        elif role in ("user", "assistant") and content:
            if role == "assistant" and i < len(recent_msgs) - 2 and len(content) > 400:
                content = content[:400] + "..."
            clean_history.append({"role": role, "content": content})

    return {
        "system_prompt": system_prompt,
        "clean_history": clean_history,
        "included": included,
        "total_files": total_files,
        "total_chars": total_chars,
        "intent": intent,
        "retrieval_meta": retrieval_meta,
    }


def _finalize_butler_reply(
    raw_reply: str,
    schedule_dir: str | Path,
    allow_file_write: bool,
    board_path: Path,
    latency_ms: int,
    included: int,
    total_files: int,
    total_chars: int,
    retrieval_meta: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    intent: str = "qa",
    model_name: str = "",
    current_file: str | None = None,
) -> dict[str, Any]:
    clean_reply = READ_FILES_BLOCK_RE.sub("", raw_reply).strip()
    clean_reply, applied, updated_board = _apply_weekboard_actions_from_reply(
        clean_reply, board_path=board_path
    )
    clean_reply, recommended_plugins = _extract_plugin_recommendations(clean_reply, schedule_dir)
    clean_reply, file_actions, touched_files = _apply_file_actions_from_reply(
        clean_reply, schedule_dir, allow_file_write=allow_file_write, current_file=current_file
    )
    rm = retrieval_meta or {}
    usage_summary = None
    if usage:
        try:
            usage_summary = record_token_usage(schedule_dir, usage, model_name=model_name)
        except Exception:
            usage_summary = None

    return {
        "ok": True,
        "reply": clean_reply or "（模型返回内容为空）",
        "latency_ms": latency_ms,
        "files_loaded": included,
        "total_files": total_files,
        "total_chars": total_chars,
        "intent": intent,
        "retrieval_mode": rm.get("mode", "folder"),
        "scope_label": rm.get("scope_label", ""),
        "scope_total": int(rm.get("scope_total", included)),
        "matched_chunks": int(rm.get("matched_chunks", 0)),
        "used_cards": bool(rm.get("used_cards", False)),
        "sources": rm.get("sources") or [],
        "usage": usage or {},
        "usage_summary": usage_summary,
        "board_updated": bool(applied),
        "actions_applied": applied,
        "board": updated_board if applied else None,
        "recommended_plugins": recommended_plugins,
        "file_actions_applied": file_actions,
        "touched_files": touched_files,
    }


def _extract_read_files_request(raw_reply: str) -> list[str]:
    m = READ_FILES_BLOCK_RE.search(raw_reply or "")
    if not m:
        return []
    try:
        arr = json.loads(m.group(1).strip())
        if isinstance(arr, list):
            return [str(x).strip() for x in arr if str(x).strip()][:3]
    except Exception:
        pass
    return []


def chat_with_vault(
    config: dict[str, Any],
    schedule_dir: str | Path,
    messages: list[dict[str, Any]],
    current_file: str | None = None,
    allow_file_write: bool = False,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
    priority_folder: str | None = None,
    mentioned_paths: list[str] | None = None,
    scope_override: str | None = None,
) -> dict[str, Any]:
    ctx = _prepare_butler_context(
        config,
        schedule_dir,
        messages,
        current_file,
        allow_file_write,
        board_path,
        priority_folder,
        mentioned_paths=mentioned_paths,
        scope_override=scope_override,
    )
    base_url = str(config.get("base_url", "")).strip()
    model_name = str(config.get("model_name", "")).strip()
    api_key = str(config.get("api_key", "")).strip()
    timeout = float(config.get("request_timeout", 30))

    if not base_url or not model_name:
        return {
            "ok": False,
            "error": "未配置内网模型的 base_url 或 model_name",
            "hint": "请点击左下角「设置」填写公司内网 OpenAI 兼容接口信息并测试连接。",
            "files_loaded": ctx["included"],
            "total_files": ctx["total_files"],
            "total_chars": ctx["total_chars"],
        }

    if not ctx["clean_history"]:
        return {
            "ok": False,
            "error": "消息内容不能为空",
            "hint": "",
            "files_loaded": ctx["included"],
            "total_files": ctx["total_files"],
            "total_chars": ctx["total_chars"],
        }

    max_out = max(4096, int(config.get("max_output_tokens", 4096) or 4096))
    url = build_chat_completions_url(base_url)
    payload = {
        "model": model_name,
        "messages": [{"role": "system", "content": ctx["system_prompt"]}, *ctx["clean_history"]],
        "temperature": 0.4,
        "max_tokens": max_out,
    }
    started = time.perf_counter()
    try:
        data, _used_url = _post_chat_completions(base_url, api_key, payload, timeout=max(timeout, 45.0))
        latency_ms = int((time.perf_counter() - started) * 1000)
        raw_reply = _extract_reply_text(data)
        usage = _normalize_usage(data.get("usage"), ctx["system_prompt"], ctx["clean_history"], raw_reply)
        return _finalize_butler_reply(
            raw_reply,
            schedule_dir,
            allow_file_write,
            board_path,
            latency_ms,
            ctx["included"],
            ctx["total_files"],
            ctx["total_chars"],
            retrieval_meta=ctx.get("retrieval_meta"),
            usage=usage,
            intent=ctx.get("intent", "qa"),
            model_name=model_name,
            current_file=current_file,
        )
    except Exception as exc:
        msg, hint = _format_connection_hint(exc, url)
        return {
            "ok": False,
            "error": msg,
            "hint": hint,
            "files_loaded": ctx["included"],
            "total_files": ctx["total_files"],
            "total_chars": ctx["total_chars"],
        }


def stream_chat_with_vault(
    config: dict[str, Any],
    schedule_dir: str | Path,
    messages: list[dict[str, Any]],
    current_file: str | None = None,
    allow_file_write: bool = False,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
    mentioned_paths: list[str] | None = None,
    scope_override: str | None = None,
):
    """流式调用内网/DeepSeek OpenAI 兼容接口，逐段 yield delta 事件，结束时统计真实/估算 Token 并 yield done 事件。"""
    ctx = _prepare_butler_context(
        config,
        schedule_dir,
        messages,
        current_file,
        allow_file_write,
        board_path,
        mentioned_paths=mentioned_paths,
        scope_override=scope_override,
    )
    base_url = str(config.get("base_url", "")).strip()
    model_name = str(config.get("model_name", "")).strip()
    api_key = str(config.get("api_key", "")).strip()
    timeout = max(float(config.get("request_timeout", 30)), 60.0)
    max_out = max(4096, int(config.get("max_output_tokens", 4096) or 4096))

    if not base_url or not model_name:
        yield {
            "type": "error",
            "error": "未配置内网模型的 base_url 或 model_name",
            "hint": "请点击左下角「设置」填写公司内网接口信息。",
        }
        return

    if not ctx["clean_history"]:
        yield {"type": "error", "error": "消息内容不能为空", "hint": ""}
        return

    cleaned_base = base_url.strip().strip('"').strip("'").rstrip("/")
    candidate_urls = [build_chat_completions_url(cleaned_base)]
    if not cleaned_base.endswith("/v1") and not cleaned_base.endswith("/chat/completions"):
        candidate_urls.append(f"{cleaned_base}/v1/chat/completions")

    headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
    clean_key = api_key.strip().strip('"').strip("'")
    if clean_key and clean_key != "YOUR_INTRANET_API_KEY":
        headers["Authorization"] = f"Bearer {clean_key}"

    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [{"role": "system", "content": ctx["system_prompt"]}, *ctx["clean_history"]],
        "temperature": 0.4,
        "max_tokens": max_out,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    started = time.perf_counter()

    resp = None
    used_url = candidate_urls[0]
    try:
        for idx, url in enumerate(candidate_urls):
            used_url = url
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
            try:
                resp = _intranet_urlopen(req, timeout=timeout)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 400 and "stream_options" in payload:
                    # 兼容部分不支持 stream_options 的内网推理服务
                    payload.pop("stream_options", None)
                    retry_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    req2 = urllib.request.Request(url, data=retry_bytes, headers=headers, method="POST")
                    resp = _intranet_urlopen(req2, timeout=timeout)
                    break
                if exc.code == 404 and idx + 1 < len(candidate_urls):
                    continue
                raise

        assert resp is not None
        content_type = str(resp.headers.get("Content-Type", "")).lower()
        full_chunks: list[str] = []
        emitted_len = 0
        suppress_visible = False
        raw_usage: dict[str, Any] | None = None

        if "text/event-stream" in content_type or "stream" in content_type:
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk_obj = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(chunk_obj.get("usage"), dict):
                    raw_usage = chunk_obj["usage"]
                choices = chunk_obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if not isinstance(piece, str) or not piece:
                    continue
                full_chunks.append(piece)

                if not suppress_visible:
                    joined = "".join(full_chunks)
                    marker_idx = joined.find("<<<")
                    if marker_idx != -1:
                        safe_part = joined[emitted_len:marker_idx]
                        if safe_part:
                            yield {"type": "delta", "text": safe_part}
                            emitted_len = marker_idx
                        suppress_visible = True
                    else:
                        safe_end = max(emitted_len, len(joined) - 2)
                        if safe_end > emitted_len:
                            yield {"type": "delta", "text": joined[emitted_len:safe_end]}
                            emitted_len = safe_end
        else:
            raw_body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw_body)
            if isinstance(data.get("usage"), dict):
                raw_usage = data["usage"]
            reply_text = _extract_reply_text(data)
            full_chunks.append(reply_text)
            visible_cut = reply_text.find("<<<")
            visible_text = reply_text[:visible_cut] if visible_cut != -1 else reply_text
            step = 18
            for i in range(0, len(visible_text), step):
                yield {"type": "delta", "text": visible_text[i : i + step]}
                time.sleep(0.015)

        if not suppress_visible:
            joined = "".join(full_chunks)
            if len(joined) > emitted_len:
                yield {"type": "delta", "text": joined[emitted_len:]}

        raw_full = "".join(full_chunks)
        if not raw_full.strip():
            raw_full = "（模型在思考阶段耗尽了输出长度，未生成正文。建议用更具体的指令或再试一次。）"
        usage = _normalize_usage(raw_usage, ctx["system_prompt"], ctx["clean_history"], raw_full)

        # 若摘要卡片模式下模型请求按需展开特定全文，自动执行 1 轮补充检索
        req_files = _extract_read_files_request(raw_full)
        if req_files and ctx.get("retrieval_meta", {}).get("used_cards"):
            ctx2 = _prepare_butler_context(
                config,
                schedule_dir,
                messages,
                current_file,
                allow_file_write,
                board_path,
                mentioned_paths=mentioned_paths,
                scope_override=scope_override,
                forced_read_files=req_files,
            )
            payload2 = {
                "model": model_name,
                "messages": [{"role": "system", "content": ctx2["system_prompt"]}, *ctx2["clean_history"]],
                "temperature": 0.4,
                "max_tokens": max_out,
            }
            try:
                data2, _ = _post_chat_completions(base_url, api_key, payload2, timeout=timeout)
                raw_full2 = _extract_reply_text(data2)
                if raw_full2:
                    usage2 = _normalize_usage(
                        data2.get("usage"), ctx2["system_prompt"], ctx2["clean_history"], raw_full2
                    )
                    usage = {
                        "prompt_tokens": usage["prompt_tokens"] + usage2["prompt_tokens"],
                        "completion_tokens": usage["completion_tokens"] + usage2["completion_tokens"],
                        "total_tokens": usage["total_tokens"] + usage2["total_tokens"],
                        "cache_hit_tokens": usage["cache_hit_tokens"] + usage2["cache_hit_tokens"],
                        "estimated": usage["estimated"] or usage2["estimated"],
                    }
                    raw_full = raw_full2
                    ctx = ctx2
                    yield {"type": "delta", "text": "\n\n---\n" + raw_full2}
            except Exception:
                pass

        latency_ms = int((time.perf_counter() - started) * 1000)
        final_res = _finalize_butler_reply(
            raw_full,
            schedule_dir,
            allow_file_write,
            board_path,
            latency_ms,
            ctx["included"],
            ctx["total_files"],
            ctx["total_chars"],
            retrieval_meta=ctx.get("retrieval_meta"),
            usage=usage,
            intent=ctx.get("intent", "qa"),
            model_name=model_name,
            current_file=current_file,
        )
        yield {"type": "done", **final_res}
    except Exception as exc:
        msg, hint = _format_connection_hint(exc, used_url)
        yield {"type": "error", "error": msg, "hint": hint}
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


def load_week_board(board_path: Path = DEFAULT_WEEK_BOARD_PATH) -> dict[str, list[dict[str, Any]]]:
    if not board_path.exists():
        return {}
    with FILE_LOCK:
        try:
            raw = json.loads(board_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    for k, v in raw.items():
        if isinstance(v, list):
            result[str(k)] = [
                {
                    "id": str(i.get("id", "")),
                    "text": str(i.get("text", "")),
                    "done": bool(i.get("done", False)),
                }
                for i in v
                if isinstance(i, dict) and str(i.get("text", "")).strip()
            ]
    return result


def save_week_board(
    data: dict[str, list[dict[str, Any]]],
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
) -> None:
    with FILE_LOCK:
        board_path.parent.mkdir(parents=True, exist_ok=True)
        board_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def add_week_item(
    date_str: str,
    text: str,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
) -> dict[str, Any]:
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("内容不能为空")
    dt.date.fromisoformat(date_str)
    board = load_week_board(board_path)
    item = {"id": uuid.uuid4().hex[:10], "text": cleaned, "done": False}
    board.setdefault(date_str, []).append(item)
    save_week_board(board, board_path)
    return {"ok": True, "item": item, "items": board[date_str]}


def toggle_week_item(
    date_str: str,
    item_id: str,
    done: bool | None = None,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
) -> dict[str, Any]:
    board = load_week_board(board_path)
    items = board.get(date_str, [])
    for i in items:
        if i["id"] == item_id:
            i["done"] = (not bool(i.get("done", False))) if done is None else bool(done)
            break
    save_week_board(board, board_path)
    return {"ok": True, "items": board.get(date_str, [])}


def update_week_item(
    date_str: str,
    item_id: str,
    text: str,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
) -> dict[str, Any]:
    cleaned = text.strip()
    board = load_week_board(board_path)
    items = board.get(date_str, [])
    if not cleaned:
        board[date_str] = [i for i in items if i["id"] != item_id]
    else:
        for i in items:
            if i["id"] == item_id:
                i["text"] = cleaned
                break
    save_week_board(board, board_path)
    return {"ok": True, "items": board.get(date_str, [])}


def delete_week_item(
    date_str: str,
    item_id: str,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
) -> dict[str, Any]:
    board = load_week_board(board_path)
    if date_str in board:
        board[date_str] = [i for i in board[date_str] if i["id"] != item_id]
        save_week_board(board, board_path)
    return {"ok": True, "items": board.get(date_str, [])}


# ─── 管家定时任务技能（Scheduled Skills）───

FREQ_LABELS = {
    "daily": "每天",
    "weekdays": "工作日",
    "mon": "每周一",
    "tue": "每周二",
    "wed": "每周三",
    "thu": "每周四",
    "fri": "每周五",
    "sat": "每周六",
    "sun": "每周日",
}
FREQ_WEEKDAY_MAP = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _default_scheduled_tasks() -> list[dict[str, Any]]:
    return [
        {
            "id": "preset-week-sync",
            "name": "自动更新本周计划",
            "time": "08:50",
            "frequency": "weekdays",
            "prompt": "请读取文件夹里最近几天的笔记，自动把重要事项补充或更新到本周的周计划表中，并简短汇报变更内容。",
            "allow_file_write": False,
            "notify_popup": True,
            "enabled": False,
            "last_run_at": "",
            "last_status": "",
            "last_summary": "",
        },
        {
            "id": "preset-daily-wrap",
            "name": "晚间整理今日笔记",
            "time": "18:00",
            "frequency": "weekdays",
            "prompt": "请阅读今天对应的笔记与周计划表，梳理今日已完成和未完成项，并把明日待办追加到明日对应笔记或周计划中。",
            "allow_file_write": True,
            "notify_popup": True,
            "enabled": False,
            "last_run_at": "",
            "last_status": "",
            "last_summary": "",
        },
    ]


def load_scheduled_tasks(tasks_path: Path = DEFAULT_TASKS_PATH) -> list[dict[str, Any]]:
    if not tasks_path.exists():
        defaults = _default_scheduled_tasks()
        save_scheduled_tasks(defaults, tasks_path)
        return defaults
    with FILE_LOCK:
        try:
            raw = json.loads(tasks_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
    if not isinstance(raw, list):
        return []
    return [t for t in raw if isinstance(t, dict) and t.get("id")]


def save_scheduled_tasks(tasks: list[dict[str, Any]], tasks_path: Path = DEFAULT_TASKS_PATH) -> None:
    with FILE_LOCK:
        tasks_path.parent.mkdir(parents=True, exist_ok=True)
        tasks_path.write_text(json.dumps(tasks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def upsert_scheduled_task(task_data: dict[str, Any], tasks_path: Path = DEFAULT_TASKS_PATH) -> dict[str, Any]:
    name = str(task_data.get("name", "")).strip()
    prompt = str(task_data.get("prompt", "")).strip()
    norm_time = normalize_time_str(str(task_data.get("time", "")))
    freq = str(task_data.get("frequency", "daily")).strip().lower()
    if freq not in FREQ_LABELS:
        freq = "daily"
    if not name:
        raise ValueError("任务名称不能为空")
    if not prompt:
        raise ValueError("执行指令不能为空")
    if not re.match(r"^\d{2}:\d{2}$", norm_time):
        raise ValueError("触发时间格式必须为 HH:MM（如 08:50）")

    tasks = load_scheduled_tasks(tasks_path)
    task_id = str(task_data.get("id", "")).strip() or f"task-{uuid.uuid4().hex[:8]}"
    existing = next((t for t in tasks if t["id"] == task_id), None)

    record = {
        "id": task_id,
        "name": name,
        "time": norm_time,
        "frequency": freq,
        "target_folder": str(task_data.get("target_folder", "")).strip().replace("\\", "/").strip("/"),
        "prompt": prompt,
        "allow_file_write": bool(task_data.get("allow_file_write", True)),
        "notify_popup": bool(task_data.get("notify_popup", True)),
        "enabled": bool(task_data.get("enabled", True)),
        "last_run_at": existing.get("last_run_at", "") if existing else "",
        "last_status": existing.get("last_status", "") if existing else "",
        "last_summary": existing.get("last_summary", "") if existing else "",
    }
    if existing:
        existing.update(record)
    else:
        tasks.append(record)
    save_scheduled_tasks(tasks, tasks_path)
    return {"ok": True, "task": record, "tasks": tasks}


def toggle_scheduled_task(
    task_id: str,
    enabled: bool,
    tasks_path: Path = DEFAULT_TASKS_PATH,
) -> dict[str, Any]:
    tasks = load_scheduled_tasks(tasks_path)
    for t in tasks:
        if t["id"] == task_id:
            t["enabled"] = bool(enabled)
            break
    save_scheduled_tasks(tasks, tasks_path)
    return {"ok": True, "tasks": tasks}


def delete_scheduled_task(task_id: str, tasks_path: Path = DEFAULT_TASKS_PATH) -> dict[str, Any]:
    tasks = [t for t in load_scheduled_tasks(tasks_path) if t["id"] != task_id]
    save_scheduled_tasks(tasks, tasks_path)
    return {"ok": True, "tasks": tasks}


# ─── 目录独立聊天记录（.allwrite/chat_history.json）───

def load_chat_history(history_path: Path) -> list[dict[str, Any]]:
    if not history_path.exists():
        return []
    with FILE_LOCK:
        try:
            raw = json.loads(history_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, dict) and m.get("role")]


def save_chat_history(records: list[dict[str, Any]], history_path: Path) -> None:
    with FILE_LOCK:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(json.dumps(records[-100:], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def append_chat_records(new_records: list[dict[str, Any]], history_path: Path) -> list[dict[str, Any]]:
    records = load_chat_history(history_path)
    for rec in new_records:
        if not isinstance(rec, dict) or rec.get("role") not in ("user", "assistant"):
            continue
        records.append(
            {
                "id": str(rec.get("id") or f"msg-{uuid.uuid4().hex[:8]}"),
                "role": str(rec["role"]),
                "content": str(rec.get("content") or ""),
                "meta": str(rec.get("meta") or ""),
                "actions_applied": list(rec.get("actions_applied") or []),
                "file_actions_applied": list(rec.get("file_actions_applied") or []),
                "created_at": str(rec.get("created_at") or dt.datetime.now().strftime("%m-%d %H:%M")),
            }
        )
    save_chat_history(records, history_path)
    return records


def delete_chat_record(record_id: str, history_path: Path) -> list[dict[str, Any]]:
    records = [r for r in load_chat_history(history_path) if str(r.get("id")) != record_id]
    save_chat_history(records, history_path)
    return records


def clear_chat_history(history_path: Path) -> list[dict[str, Any]]:
    save_chat_history([], history_path)
    return []


def task_matches_now(task: dict[str, Any], now_dt: dt.datetime) -> bool:
    if not task.get("enabled"):
        return False
    if normalize_time_str(str(task.get("time", ""))) != now_dt.strftime("%H:%M"):
        return False
    freq = str(task.get("frequency", "daily")).lower()
    wd = now_dt.weekday()
    if freq == "daily":
        return True
    if freq == "weekdays":
        return wd < 5
    if freq in FREQ_WEEKDAY_MAP:
        return wd == FREQ_WEEKDAY_MAP[freq]
    return False


def execute_scheduled_task(
    config: dict[str, Any],
    task_id: str,
    schedule_dir: str | Path | None = None,
    tasks_path: Path = DEFAULT_TASKS_PATH,
    board_path: Path = DEFAULT_WEEK_BOARD_PATH,
    record_to_chat: bool = False,
) -> dict[str, Any]:
    tasks = load_scheduled_tasks(tasks_path)
    task = next((t for t in tasks if t["id"] == task_id), None)
    if not task:
        raise FileNotFoundError(f"定时任务不存在: {task_id}")

    vault_dir = str(schedule_dir or config["schedule_dir"])
    target_folder = str(task.get("target_folder", "")).strip().replace("\\", "/").strip("/")
    prompt = task["prompt"]
    if target_folder:
        prompt = (
            f"【绑定操作文件夹：{target_folder}】\n"
            f"请优先参考「{target_folder}」目录下的历史笔记风格，且所有新建/修改 .md 文件默认写入到「{target_folder}/」路径下。\n\n"
            f"任务指令：{prompt}"
        )

    now_str = dt.datetime.now().strftime("%m-%d %H:%M")
    res = chat_with_vault(
        config,
        vault_dir,
        [{"role": "user", "content": prompt}],
        allow_file_write=bool(task.get("allow_file_write", True)),
        board_path=board_path,
        priority_folder=target_folder or None,
    )

    task["last_run_at"] = now_str
    if res.get("ok"):
        task["last_status"] = "ok"
        changes = (res.get("actions_applied") or []) + (res.get("file_actions_applied") or [])
        summary = f"执行成功（{len(changes)} 项更新）" if changes else str(res.get("reply", ""))[:80]
        task["last_summary"] = summary
        if record_to_chat:
            hp = get_vault_chat_history_path(vault_dir)
            append_chat_records(
                [
                    {
                        "role": "assistant",
                        "content": f"**⏰ 定时技能「{task['name']}」自动执行完成**\n\n{res.get('reply', '')}",
                        "meta": f"后台定时触发 · {now_str}",
                        "actions_applied": res.get("actions_applied") or [],
                        "file_actions_applied": res.get("file_actions_applied") or [],
                    }
                ],
                hp,
            )
    else:
        task["last_status"] = "error"
        task["last_summary"] = str(res.get("error", "执行失败"))[:100]

    save_scheduled_tasks(tasks, tasks_path)
    return {"ok": bool(res.get("ok")), "task": task, "tasks": tasks, "result": res}


def build_chat_completions_url(base_url: str) -> str:
    cleaned = base_url.strip().strip('"').strip("'").rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _is_private_or_local_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def _intranet_urlopen(req: urllib.request.Request, timeout: float):
    """内网/本地地址自动绕过系统代理；公网接口（如 DeepSeek）保留系统网络设置。"""
    handlers: list[Any] = []
    if _is_private_or_local_host(req.full_url):
        handlers.append(urllib.request.ProxyHandler({}))
        if req.full_url.lower().startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)


def _post_chat_completions(
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout: float,
) -> tuple[dict[str, Any], str]:
    cleaned_base = base_url.strip().strip('"').strip("'").rstrip("/")
    candidate_urls = [build_chat_completions_url(cleaned_base)]
    if not cleaned_base.endswith("/v1") and not cleaned_base.endswith("/chat/completions"):
        candidate_urls.append(f"{cleaned_base}/v1/chat/completions")

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    clean_key = api_key.strip().strip('"').strip("'")
    if clean_key and clean_key != "YOUR_INTRANET_API_KEY":
        headers["Authorization"] = f"Bearer {clean_key}"

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_exc: Exception | None = None
    last_url = candidate_urls[0]

    for idx, url in enumerate(candidate_urls):
        last_url = url
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        try:
            with _intranet_urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw), url
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 404 and idx + 1 < len(candidate_urls):
                continue
            raise
        except Exception as exc:
            last_exc = exc
            raise

    assert last_exc is not None
    raise last_exc


def _format_connection_hint(exc: Exception, url: str) -> tuple[str, str]:
    text = str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()[:240]
        except Exception:
            detail = ""
        if exc.code == 401:
            return (f"HTTP 401 未授权 ({url})", detail or "请检查 api_key 是否填写正确。")
        if exc.code == 404:
            return (f"HTTP 404 接口不存在 ({url})", detail or "请检查 base_url 路径或模型名称（model_name）是否正确。")
        return (f"HTTP {exc.code} 错误 ({url})", detail or f"服务端返回异常：{text}")
    if "10061" in text or "积极拒绝" in text or "Connection refused" in text:
        return (
            f"无法连接到 {url}（WinError 10061：目标端口未监听或服务未启动）",
            "已自动绕过系统代理直连内网。请确认内网 IP 与端口可访问（如 Ollama 11434、vLLM 8000）。",
        )
    if "timed out" in text.lower() or isinstance(exc, TimeoutError):
        return (f"请求超时 ({url})", "内网服务响应过慢或网络不可达，请检查 VPN/内网路由。")
    return (f"连接失败：{text}", f"请求地址：{url}。请检查 base_url 格式（如 http://10.x.x.x:8000/v1）。")


def _extract_reply_text(data: dict[str, Any]) -> str:
    """兼容标准 content 为 null（如推理模型仅返回 reasoning_content）的 OpenAI 响应。"""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    msg = first.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        reasoning = msg.get("reasoning_content") or msg.get("reasoning")
        if isinstance(reasoning, str) and reasoning.strip():
            return reasoning.strip()
    text = first.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    return ""


def test_llm_connection(config: dict[str, Any]) -> dict[str, Any]:
    base_url = str(config.get("base_url", "")).strip()
    model_name = str(config.get("model_name", "")).strip()
    api_key = str(config.get("api_key", "")).strip()

    if not base_url or not model_name:
        return {
            "ok": False,
            "url": base_url,
            "message": "请先填写 base_url 和 model_name",
            "hint": "示例 base_url: http://127.0.0.1:8000/v1",
        }

    url = build_chat_completions_url(base_url)
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "请回复：连接正常"}],
        "max_tokens": 128,
        "temperature": 0,
    }
    started = time.perf_counter()
    try:
        data, used_url = _post_chat_completions(base_url, api_key, payload, timeout=15)
        latency_ms = int((time.perf_counter() - started) * 1000)
        reply = _extract_reply_text(data)
        return {
            "ok": True,
            "url": used_url,
            "latency_ms": latency_ms,
            "message": f"连接成功（{latency_ms} ms）",
            "hint": f"接口：{used_url} | 回复：{reply[:80]}" if reply else f"接口：{used_url}（已收到有效 JSON 响应）",
        }
    except Exception as exc:
        msg, hint = _format_connection_hint(exc, url)
        return {"ok": False, "url": url, "message": msg, "hint": hint}


def _build_local_fallback_structured(
    today_items: list[dict[str, Any]],
    overdue_items: list[dict[str, Any]],
    now_dt: dt.datetime,
    reason: str,
) -> dict[str, Any]:
    pending_today = [item for item in today_items if not item["done"]]
    combined = overdue_items + pending_today
    top3 = [
        f"{item['time_str'] + ' ' if item['time_str'] else ''}{item['content']}"
        + (f"（{item['date_str']} 遗留）" if item in overdue_items else "")
        for item in combined[:3]
    ]
    if not top3:
        top3 = ["今日与历史待办均已清零，可复盘或规划明日排期。"]

    warnings: list[str] = []
    if overdue_items:
        warnings.append(f"存在 {len(overdue_items)} 项跨天未完成遗留，建议优先清理或重新排期。")
    time_buckets: dict[str, int] = {}
    for item in pending_today:
        if item["time_str"]:
            time_buckets[item["time_str"]] = time_buckets.get(item["time_str"], 0) + 1
    conflicts = [t for t, count in time_buckets.items() if count > 1]
    if conflicts:
        warnings.append(f"今日 {', '.join(conflicts)} 存在多任务时间重叠。")
    if not warnings:
        warnings.append("暂无明显时间冲突或跨天遗留风险。")

    now_hhmm = now_dt.strftime("%H:%M")
    next_item = next(
        (item for item in pending_today if not item["time_str"] or item["time_str"] >= now_hhmm),
        pending_today[0] if pending_today else None,
    )
    if overdue_items:
        first = overdue_items[0]
        first_step = f"先处理跨天遗留：{first['content']}（原定 {first['date_str']}）"
    elif next_item:
        t = f"{next_item['time_str']} " if next_item["time_str"] else ""
        first_step = f"立即推进：{t}{next_item['content']}"
    else:
        first_step = "所有待办已完成，保持当前节奏。"

    return {
        "source": "fallback",
        "error": reason,
        "top3": top3,
        "warnings": warnings,
        "first_step": first_step,
        "generated_at": now_dt.strftime("%H:%M:%S"),
    }


def _parse_ai_response_text(raw: str, now_dt: dt.datetime) -> dict[str, Any]:
    cleaned = raw.strip()
    json_match = re.search(r"\{[\s\S]*\}", cleaned)
    if json_match:
        try:
            obj = json.loads(json_match.group(0))
            top3 = [str(x).strip() for x in obj.get("top3", []) if str(x).strip()][:3]
            warnings = obj.get("warnings", [])
            if isinstance(warnings, str):
                warnings = [warnings.strip()] if warnings.strip() else []
            else:
                warnings = [str(x).strip() for x in warnings if str(x).strip()]
            first_step = str(obj.get("first_step", "")).strip()
            if top3 or first_step:
                return {
                    "source": "ai",
                    "error": "",
                    "top3": top3 or ["暂无"],
                    "warnings": warnings or ["暂无明显冲突或遗留预警。"],
                    "first_step": first_step or "按既定日程推进下一项任务。",
                    "generated_at": now_dt.strftime("%H:%M:%S"),
                }
        except json.JSONDecodeError:
            pass

    return {
        "source": "ai",
        "error": "",
        "top3": [cleaned],
        "warnings": [],
        "first_step": "",
        "raw_text": cleaned,
        "generated_at": now_dt.strftime("%H:%M:%S"),
    }


def fetch_structured_advice(
    config: dict[str, Any],
    today_items: list[dict[str, Any]],
    overdue_items: list[dict[str, Any]],
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    current = now_dt or dt.datetime.now()
    if not today_items and not overdue_items:
        return {
            "source": "local",
            "error": "",
            "top3": ["今日与历史均无待办记录。"],
            "warnings": ["暂无冲突或遗留项。"],
            "first_step": "在中间栏顶部输入框添加第一条今日待办。",
            "generated_at": current.strftime("%H:%M:%S"),
        }

    base_url = str(config.get("base_url", "")).strip()
    model_name = str(config.get("model_name", "")).strip()
    api_key = str(config.get("api_key", "")).strip()
    timeout = float(config.get("request_timeout", 20))

    if not base_url or not model_name:
        return _build_local_fallback_structured(today_items, overdue_items, current, "未配置 base_url 或 model_name")

    today_lines = "\n".join(
        f"- [{'x' if i['done'] else ' '}] {i['time_str'] + ' ' if i['time_str'] else ''}{i['content']}"
        for i in today_items
    ) or "（无）"
    overdue_lines = "\n".join(
        f"- [ ] ({i['date_str']}) {i['time_str'] + ' ' if i['time_str'] else ''}{i['content']}"
        for i in overdue_items
    ) or "（无）"

    system_prompt = (
        "你是一个极简、克制的个人日程助理。请只基于提供的真实日程输出 JSON，"
        "不要编造任务，不要输出多余寒暄。"
    )
    user_prompt = (
        f"当前时间：{current.strftime('%Y-%m-%d %H:%M')}\n\n"
        f"【今日日程】\n{today_lines}\n\n"
        f"【跨天未完成遗留】\n{overdue_lines}\n\n"
        "请严格返回如下 JSON 格式（简短克制的中文）：\n"
        '{"top3": ["重点1", "重点2", "重点3"], "warnings": ["冲突或遗留预警"], "first_step": "当前时段最该立刻做的第一步动作"}'
    )

    url = build_chat_completions_url(base_url)
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
    }
    try:
        data, _used_url = _post_chat_completions(base_url, api_key, payload, timeout=timeout)
        content = _extract_reply_text(data)
        if not content:
            return _build_local_fallback_structured(today_items, overdue_items, current, "模型返回为空")
        return _parse_ai_response_text(content, current)
    except Exception as exc:
        msg, _ = _format_connection_hint(exc, url)
        return _build_local_fallback_structured(today_items, overdue_items, current, msg)


def format_advice_plain_text(advice: dict[str, Any]) -> str:
    if advice.get("raw_text"):
        return str(advice["raw_text"])
    lines: list[str] = []
    if advice.get("source") == "fallback" and advice.get("error"):
        lines.append(f"（{advice['error']}，以下为本地规则摘要）")
        lines.append("")
    lines.append("① 今日核心 Top 3 优先事项：")
    for idx, item in enumerate(advice.get("top3", []), start=1):
        lines.append(f"  {idx}. {item}")
    lines.append("② 时间冲突或遗留项预警：")
    for w in advice.get("warnings", []):
        lines.append(f"  - {w}")
    lines.append("③ 当前时段最该立刻做的第一步动作：")
    lines.append(f"  {advice.get('first_step', '')}")
    return "\n".join(lines)
