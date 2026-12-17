#!/usr/bin/env python3
"""AllWrite v1.0.0 - 本地智能笔记工作台与定时提醒工具（仅使用 Python 标准库）。

用法:
  python reminder.py           启动 AllWrite 桌面工作台（托盘常驻 + 定时技能 + 浏览器App模式/pywebview）
  python reminder.py --now     在命令行查看今日日程与模型建议
  python reminder.py --popup   立即弹出置顶提醒窗口
  python reminder.py --daemon  仅启动后台定时轮询（不打开工作台窗口）

Windows 任务计划程序（schtasks）开机自启命令示例（无黑框，托盘常驻）:
  schtasks /create /tn "AllWrite" /tr "pythonw.exe \"<AllWrite目录>\\reminder.py\" --no-window" /sc onlogon /rl highest /f
"""

from __future__ import annotations

import argparse
import datetime as dt
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse
import webbrowser

import schedule_core as core
import plugins_core
import prd_review_core
from tray_win import WindowsTray

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
UI_HTML_PATH = RESOURCE_DIR / "ui.html"
ICON_PATH = RESOURCE_DIR / "allwrite.ico"
DEFAULT_PORT = 18421
BACKEND_BUILD = "1.0.0"


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def format_schedule_plain_text(ws: dict[str, Any]) -> str:
    lines: list[str] = [f"📅 今日日程（{ws['today_cn']}）"]
    if ws["today_items"]:
        for item in ws["today_items"]:
            mark = "x" if item["done"] else " "
            t = f"{item['time_str']} " if item["time_str"] else ""
            lines.append(f"  - [{mark}] {t}{item['content']}")
    else:
        lines.append("  （今日暂无待办记录）")

    if ws["overdue_items"]:
        lines.append("")
        lines.append(f"⚠️ 跨天未完成遗留（{len(ws['overdue_items'])} 项）")
        for item in ws["overdue_items"]:
            t = f"{item['time_str']} " if item["time_str"] else ""
            lines.append(f"  - [ ] ({item['date_str']}) {t}{item['content']}")
    return "\n".join(lines)


def show_popup_window(schedule_text: str, advice_text: str, now_dt: dt.datetime) -> None:
    import tkinter as tk
    from tkinter import scrolledtext

    root = tk.Tk()
    root.title(f"AllWrite 提醒 - {now_dt.strftime('%H:%M')}")
    if ICON_PATH.exists():
        try:
            root.iconbitmap(str(ICON_PATH))
        except Exception:
            pass
    root.attributes("-topmost", True)
    root.configure(bg="#161b22")

    width, height = 580, 520
    screen_w = root.winfo_screenwidth()
    screen_h = root.winfo_screenheight()
    pos_x = max((screen_w - width) // 2, 0)
    pos_y = max((screen_h - height) // 3, 0)
    root.geometry(f"{width}x{height}+{pos_x}+{pos_y}")
    root.minsize(460, 400)

    header = tk.Frame(root, bg="#0d1117", padx=16, pady=12)
    header.pack(fill="x")
    tk.Label(
        header,
        text=f"AllWrite 提醒  ·  {now_dt.strftime('%Y-%m-%d %H:%M')}",
        bg="#0d1117",
        fg="#e6edf3",
        font=("Microsoft YaHei UI", 11, "bold"),
        anchor="w",
    ).pack(fill="x")

    body = tk.Frame(root, bg="#161b22", padx=16, pady=12)
    body.pack(fill="both", expand=True)

    text_box = scrolledtext.ScrolledText(
        body,
        wrap="word",
        font=("Microsoft YaHei UI", 10),
        bg="#0d1117",
        fg="#e6edf3",
        insertbackground="#e6edf3",
        relief="solid",
        bd=1,
        padx=12,
        pady=10,
    )
    text_box.pack(fill="both", expand=True)
    text_box.insert("1.0", f"{schedule_text}\n\n{'─' * 42}\n\n🤖 精简提醒\n{advice_text}\n")
    text_box.configure(state="disabled")

    footer = tk.Frame(root, bg="#161b22", padx=16, pady=(0, 14))
    footer.pack(fill="x")
    ack_btn = tk.Button(
        footer,
        text="知道了",
        command=root.destroy,
        bg="#2563eb",
        fg="#ffffff",
        activebackground="#1d4ed8",
        activeforeground="#ffffff",
        relief="flat",
        font=("Microsoft YaHei UI", 10, "bold"),
        padx=24,
        pady=6,
        cursor="hand2",
    )
    ack_btn.pack(side="right")

    root.bind("<Escape>", lambda _event: root.destroy())
    root.bind("<Return>", lambda _event: root.destroy())
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    root.lift()
    root.focus_force()
    ack_btn.focus_set()
    root.mainloop()


def pick_folder_dialog(initial_dir: str) -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askdirectory(
            parent=root,
            initialdir=initial_dir if Path(initial_dir).exists() else str(BASE_DIR),
            title="选择本地日程 Markdown 文件夹",
        )
    finally:
        root.destroy()
    return selected or ""


def pick_file_dialog(initial_dir: str) -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askopenfilename(
            parent=root,
            initialdir=initial_dir if Path(initial_dir).exists() else str(BASE_DIR),
            title="打开单个 Markdown 文件（Typora 专注模式）",
            filetypes=[("Markdown / 文本文件", "*.md *.markdown *.txt"), ("所有文件", "*.*")],
        )
    finally:
        root.destroy()
    return selected or ""


def trigger_popup_now(config_path: Path = core.DEFAULT_CONFIG_PATH) -> None:
    now_dt = dt.datetime.now()
    config = core.load_config(config_path)
    ws = core.scan_workspace(config["schedule_dir"], target_date=now_dt.date())
    advice = core.fetch_structured_advice(config, ws["today_items"], ws["overdue_items"], now_dt)
    schedule_text = format_schedule_plain_text(ws)
    advice_text = core.format_advice_plain_text(advice)
    show_popup_window(schedule_text, advice_text, now_dt)


def find_app_browser() -> str | None:
    candidates = [
        shutil.which("msedge"),
        shutil.which("chrome"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def open_browser_app_window(url: str) -> None:
    browser_exe = find_app_browser()
    if browser_exe:
        subprocess.Popen(
            [browser_exe, f"--app={url}", "--window-size=1360,840"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        webbrowser.open(url)


class WorkbenchHandler(BaseHTTPRequestHandler):
    config_path: Path = core.DEFAULT_CONFIG_PATH

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        try:
            if parsed.path in ("/", "/index.html"):
                html_bytes = UI_HTML_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if parsed.path == "/favicon.ico":
                if ICON_PATH.exists():
                    ico_bytes = ICON_PATH.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/x-icon")
                    self.send_header("Content-Length", str(len(ico_bytes)))
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.write(ico_bytes)
                else:
                    self.send_response(HTTPStatus.NO_CONTENT)
                    self.end_headers()
                return

            if parsed.path in ("/static/prd_review.css", "/static/prd_review.js"):
                fname = parsed.path.split("/")[-1]
                asset_path = RESOURCE_DIR / fname
                if not asset_path.exists():
                    self._send_json({"error": f"静态资源不存在: {fname}"}, status=HTTPStatus.NOT_FOUND)
                    return
                raw_bytes = asset_path.read_bytes()
                ctype = "text/css; charset=utf-8" if fname.endswith(".css") else "application/javascript; charset=utf-8"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw_bytes)
                return

            if parsed.path == "/api/prd/review":
                qs = parse_qs(parsed.query)
                file_rel = qs.get("file", [""])[0]
                if not file_rel:
                    self._send_json({"error": "缺少 file 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                cfg = core.load_config(self.config_path)
                self._send_json(prd_review_core.get_prd_review(cfg["schedule_dir"], file_rel))
                return

            if parsed.path == "/api/config":
                self._send_json({**core.load_config(self.config_path), "backend_build": BACKEND_BUILD})
                return

            if parsed.path == "/api/workspace":
                qs = parse_qs(parsed.query)
                selected_file = qs.get("file", ["__ALL__"])[0]
                date_param = qs.get("date", [""])[0].strip()
                target_date = dt.date.fromisoformat(date_param) if date_param else None
                cfg = core.load_config(self.config_path)
                ws = core.scan_workspace(
                    cfg["schedule_dir"],
                    selected_file=selected_file,
                    target_date=target_date,
                )
                self._send_json(ws)
                return

            if parsed.path == "/api/file":
                qs = parse_qs(parsed.query)
                file_rel = qs.get("file", [""])[0]
                if not file_rel:
                    self._send_json({"error": "缺少 file 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                cfg = core.load_config(self.config_path)
                self._send_json(core.read_markdown_file(cfg["schedule_dir"], file_rel))
                return

            if parsed.path == "/api/abs-file":
                qs = parse_qs(parsed.query)
                abs_path = qs.get("path", [""])[0].strip()
                if not abs_path:
                    self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                p = Path(abs_path).expanduser().resolve()
                if not p.exists() or not p.is_file():
                    self._send_json({"error": f"文件不存在: {abs_path}"}, status=HTTPStatus.NOT_FOUND)
                    return
                if p.suffix.lower() not in (".md", ".markdown", ".txt"):
                    self._send_json({"error": "仅支持打开 .md / .markdown / .txt 文件"}, status=HTTPStatus.BAD_REQUEST)
                    return
                with core.FILE_LOCK:
                    content = p.read_text(encoding="utf-8", errors="replace")
                self._send_json({"abs_path": str(p), "name": p.name, "content": content})
                return

            if parsed.path == "/api/weekboard":
                cfg = core.load_config(self.config_path)
                board_path = core.get_vault_week_board_path(cfg["schedule_dir"])
                self._send_json({"board": core.load_week_board(board_path)})
                return

            if parsed.path == "/api/tasks":
                cfg = core.load_config(self.config_path)
                tasks_path = core.get_vault_tasks_path(cfg["schedule_dir"])
                self._send_json({"tasks": core.load_scheduled_tasks(tasks_path)})
                return

            if parsed.path == "/api/vaults":
                self._send_json(core.list_vaults(self.config_path))
                return

            if parsed.path == "/api/chat/history":
                cfg = core.load_config(self.config_path)
                hp = core.get_vault_chat_history_path(cfg["schedule_dir"])
                self._send_json({
                    "history": core.load_chat_history(hp),
                    "usage": core.get_token_usage_summary(cfg["schedule_dir"]),
                    "data_dir": str(core.get_vault_data_dir(cfg["schedule_dir"])),
                })
                return

            if parsed.path == "/api/usage":
                cfg = core.load_config(self.config_path)
                self._send_json(core.get_token_usage_summary(cfg["schedule_dir"]))
                return

            if parsed.path == "/api/plugins":
                cfg = core.load_config(self.config_path)
                self._send_json(plugins_core.list_plugins(cfg["schedule_dir"]))
                return

            if parsed.path == "/api/asset":
                qs = parse_qs(parsed.query)
                rel = qs.get("path", [""])[0].strip()
                from_file = qs.get("from", [""])[0].strip() or None
                if not rel:
                    self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                cfg = core.load_config(self.config_path)
                target = core.resolve_vault_asset(cfg["schedule_dir"], rel, from_file=from_file)
                if not target:
                    self._send_json({"error": "资源不存在"}, status=HTTPStatus.NOT_FOUND)
                    return
                ext = target.suffix.lower()
                mime_map = {
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".gif": "image/gif",
                    ".webp": "image/webp",
                    ".svg": "image/svg+xml",
                    ".bmp": "image/bmp",
                }
                content_type = mime_map.get(ext, "application/octet-stream")
                raw = target.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(raw)
                return

            self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            body = self._read_json_body()
            cfg = core.load_config(self.config_path)

            if parsed.path in ("/static/prd_review.css", "/static/prd_review.js"):
                fname = parsed.path.split("/")[-1]
                asset_path = RESOURCE_DIR / fname
                if not asset_path.exists():
                    self._send_json({"error": f"静态资源不存在: {fname}"}, status=HTTPStatus.NOT_FOUND)
                    return
                raw_bytes = asset_path.read_bytes()
                ctype = "text/css; charset=utf-8" if fname.endswith(".css") else "application/javascript; charset=utf-8"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw_bytes)
                return

            if parsed.path == "/api/prd/review":
                qs = parse_qs(parsed.query)
                file_rel = qs.get("file", [""])[0]
                if not file_rel:
                    self._send_json({"error": "缺少 file 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                cfg = core.load_config(self.config_path)
                self._send_json(prd_review_core.get_prd_review(cfg["schedule_dir"], file_rel))
                return

            if parsed.path == "/api/config":
                updated = core.save_config(body, self.config_path)
                self._send_json({**updated, "backend_build": BACKEND_BUILD})
                return

            if parsed.path == "/api/toggle":
                res = core.toggle_todo(
                    cfg["schedule_dir"],
                    str(body.get("file_rel", "")),
                    int(body.get("line_no", 0)),
                    bool(body.get("done", False)),
                )
                self._send_json(res)
                return

            if parsed.path == "/api/add":
                date_param = str(body.get("date", "")).strip()
                target_date = dt.date.fromisoformat(date_param) if date_param else None
                res = core.add_today_todo(
                    cfg["schedule_dir"],
                    str(body.get("content", "")),
                    time_str=str(body.get("time_str", "")),
                    selected_file=str(body.get("file", "__ALL__")),
                    target_date=target_date,
                )
                self._send_json(res)
                return

            if parsed.path == "/api/file":
                res = core.save_markdown_file(
                    cfg["schedule_dir"],
                    str(body.get("file_rel", "")),
                    str(body.get("content", "")),
                )
                self._send_json(res)
                return

            if parsed.path == "/api/file/create":
                res = core.create_markdown_file(
                    cfg["schedule_dir"],
                    str(body.get("file_rel", "")),
                    str(body.get("content", "")),
                )
                self._send_json(res)
                return

            if parsed.path == "/api/asset/upload":
                data_url = str(body.get("data_url", "")).strip()
                saved = core._save_data_url_image(cfg["schedule_dir"], data_url)
                if not saved:
                    raise ValueError("无效的图片数据")
                self._send_json({"ok": True, "path": saved})
                return

            if parsed.path == "/api/fs":
                action = str(body.get("action", "")).strip()
                if action == "mkdir":
                    res = core.create_folder(cfg["schedule_dir"], str(body.get("path", "")))
                elif action == "rename":
                    res = core.rename_entry(
                        cfg["schedule_dir"],
                        str(body.get("old_rel", "")),
                        str(body.get("new_name", "")),
                    )
                elif action == "delete":
                    res = core.delete_entry(cfg["schedule_dir"], str(body.get("path", "")))
                elif action == "move":
                    res = core.move_entry(
                        cfg["schedule_dir"],
                        str(body.get("src_rel", "")),
                        str(body.get("dest_folder", "")),
                    )
                else:
                    raise ValueError(f"未知文件操作: {action}")
                self._send_json(res)
                return

            if parsed.path == "/api/chat/preview":
                current_file = body.get("current_file")
                query = str(body.get("query", "") or "")
                mentioned_paths = body.get("mentioned_paths")
                if not isinstance(mentioned_paths, list):
                    mentioned_paths = None
                scope_override = body.get("scope_override")
                res = core.preview_chat_scope(
                    cfg,
                    cfg["schedule_dir"],
                    current_file=str(current_file) if current_file else None,
                    query=query,
                    mentioned_paths=mentioned_paths,
                    scope_override=str(scope_override) if scope_override else None,
                )
                self._send_json(res)
                return

            if parsed.path == "/api/chat":
                messages = body.get("messages", [])
                if not isinstance(messages, list):
                    messages = []
                current_file = body.get("current_file")
                allow_write = bool(body.get("allow_file_write", cfg.get("butler_write_enabled", False)))
                mentioned_paths = body.get("mentioned_paths")
                if not isinstance(mentioned_paths, list):
                    mentioned_paths = None
                scope_override = body.get("scope_override")
                board_path = core.get_vault_week_board_path(cfg["schedule_dir"])
                res = core.chat_with_vault(
                    cfg,
                    cfg["schedule_dir"],
                    messages,
                    current_file=str(current_file) if current_file else None,
                    allow_file_write=allow_write,
                    board_path=board_path,
                    mentioned_paths=mentioned_paths,
                    scope_override=str(scope_override) if scope_override else None,
                )
                self._send_json(res)
                return

            if parsed.path == "/api/chat/stream":
                messages = body.get("messages", [])
                if not isinstance(messages, list):
                    messages = []
                current_file = body.get("current_file")
                allow_write = bool(body.get("allow_file_write", cfg.get("butler_write_enabled", False)))
                mentioned_paths = body.get("mentioned_paths")
                if not isinstance(mentioned_paths, list):
                    mentioned_paths = None
                scope_override = body.get("scope_override")
                board_path = core.get_vault_week_board_path(cfg["schedule_dir"])
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                for event in core.stream_chat_with_vault(
                    cfg,
                    cfg["schedule_dir"],
                    messages,
                    current_file=str(current_file) if current_file else None,
                    allow_file_write=allow_write,
                    board_path=board_path,
                    mentioned_paths=mentioned_paths,
                    scope_override=str(scope_override) if scope_override else None,
                ):
                    chunk = f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                return

            if parsed.path == "/api/weekboard":
                action = str(body.get("action", "")).strip()
                date_str = str(body.get("date", "")).strip()
                board_path = core.get_vault_week_board_path(cfg["schedule_dir"])
                if action == "add":
                    res = core.add_week_item(date_str, str(body.get("text", "")), board_path=board_path)
                elif action == "update":
                    res = core.update_week_item(
                        date_str, str(body.get("id", "")), str(body.get("text", "")), board_path=board_path
                    )
                elif action == "delete":
                    res = core.delete_week_item(date_str, str(body.get("id", "")), board_path=board_path)
                elif action == "toggle":
                    done_val = body.get("done")
                    res = core.toggle_week_item(
                        date_str,
                        str(body.get("id", "")),
                        None if done_val is None else bool(done_val),
                        board_path=board_path,
                    )
                else:
                    raise ValueError(f"未知操作: {action}")
                self._send_json(res)
                return

            if parsed.path == "/api/plugins":
                action = str(body.get("action", "")).strip()
                pid = str(body.get("id", "")).strip()
                if action == "install":
                    res = plugins_core.install_plugin(cfg["schedule_dir"], pid)
                elif action == "toggle":
                    res = plugins_core.toggle_plugin(
                        cfg["schedule_dir"], pid, bool(body.get("enabled", True))
                    )
                elif action == "uninstall":
                    res = plugins_core.uninstall_plugin(cfg["schedule_dir"], pid)
                else:
                    raise ValueError(f"未知插件操作: {action}")
                self._send_json(res)
                return

            if parsed.path == "/api/tasks":
                action = str(body.get("action", "")).strip()
                tasks_path = core.get_vault_tasks_path(cfg["schedule_dir"])
                board_path = core.get_vault_week_board_path(cfg["schedule_dir"])
                if action == "save":
                    res = core.upsert_scheduled_task(body, tasks_path=tasks_path)
                elif action == "toggle":
                    res = core.toggle_scheduled_task(
                        str(body.get("id", "")), bool(body.get("enabled", True)), tasks_path=tasks_path
                    )
                elif action == "delete":
                    res = core.delete_scheduled_task(str(body.get("id", "")), tasks_path=tasks_path)
                elif action == "run":
                    res = core.execute_scheduled_task(
                        cfg, str(body.get("id", "")), tasks_path=tasks_path, board_path=board_path
                    )
                else:
                    raise ValueError(f"未知定时任务操作: {action}")
                self._send_json(res)
                return

            if parsed.path == "/api/chat/history":
                action = str(body.get("action", "")).strip()
                hp = core.get_vault_chat_history_path(cfg["schedule_dir"])
                if action == "append":
                    recs = body.get("records", [])
                    updated = core.append_chat_records(recs if isinstance(recs, list) else [], hp)
                    self._send_json({"ok": True, "history": updated})
                elif action == "delete":
                    updated = core.delete_chat_record(str(body.get("id", "")), hp)
                    self._send_json({"ok": True, "history": updated})
                elif action == "clear":
                    updated = core.clear_chat_history(hp)
                    self._send_json({"ok": True, "history": updated})
                else:
                    raise ValueError(f"未知聊天记录操作: {action}")
                return

            if parsed.path == "/api/allwrite/clear":
                target = str(body.get("target", "")).strip()
                if target == "chat":
                    core.clear_chat_history(core.get_vault_chat_history_path(cfg["schedule_dir"]))
                elif target == "weekboard":
                    core.save_week_board({}, core.get_vault_week_board_path(cfg["schedule_dir"]))
                elif target == "tasks":
                    core.save_scheduled_tasks([], core.get_vault_tasks_path(cfg["schedule_dir"]))
                elif target == "usage":
                    core.clear_token_usage(cfg["schedule_dir"])
                else:
                    raise ValueError(f"未知清理目标: {target}")
                self._send_json({"ok": True, "target": target})
                return

            if parsed.path == "/api/pick-folder":
                chosen = pick_folder_dialog(cfg["schedule_dir"])
                if not chosen:
                    self._send_json({"cancelled": True})
                    return
                res = core.switch_vault_dir(chosen, self.config_path)
                self._send_json({"cancelled": False, "schedule_dir": res["current_dir"], "vaults": res["vaults"]})
                return

            if parsed.path == "/api/pick-file":
                chosen = pick_file_dialog(cfg["schedule_dir"])
                if not chosen:
                    self._send_json({"cancelled": True})
                    return
                self._send_json({"cancelled": False, "abs_path": str(Path(chosen).resolve())})
                return

            if parsed.path == "/api/abs-file":
                abs_path = str(body.get("abs_path", "")).strip()
                content = str(body.get("content", ""))
                if not abs_path:
                    raise ValueError("缺少 abs_path 参数")
                p = Path(abs_path).expanduser().resolve()
                if not p.exists() or not p.is_file():
                    raise FileNotFoundError(f"文件不存在: {abs_path}")
                if p.suffix.lower() not in (".md", ".markdown", ".txt"):
                    raise ValueError("仅支持保存 .md / .markdown / .txt 文件")
                with core.FILE_LOCK:
                    p.write_text(content, encoding="utf-8")
                self._send_json({"ok": True, "abs_path": str(p), "length": len(content)})
                return

            if parsed.path == "/api/open-window":
                file_rel = str(body.get("file_rel", "")).strip()
                abs_path = str(body.get("abs_path", "")).strip()
                standalone = bool(body.get("standalone", bool(abs_path)))
                port = self.server.server_address[1]
                params: list[str] = []
                if standalone:
                    params.append("standalone=1")
                if abs_path:
                    params.append(f"abs={quote(abs_path)}")
                elif file_rel:
                    params.append(f"file={quote(file_rel)}")
                qstr = ("?" + "&".join(params)) if params else ""
                open_browser_app_window(f"http://127.0.0.1:{port}/{qstr}")
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/vaults":
                action = str(body.get("action", "")).strip()
                target_dir = str(body.get("path", "")).strip()
                if action == "switch":
                    res = core.switch_vault_dir(target_dir, self.config_path)
                elif action == "remove":
                    res = core.remove_recent_vault(target_dir, self.config_path)
                else:
                    raise ValueError(f"未知仓库操作: {action}")
                self._send_json(res)
                return

            if parsed.path == "/api/advice":
                selected_file = str(body.get("file", "__ALL__"))
                ws = core.scan_workspace(cfg["schedule_dir"], selected_file=selected_file)
                advice = core.fetch_structured_advice(cfg, ws["today_items"], ws["overdue_items"])
                self._send_json(advice)
                return

            if parsed.path == "/api/test-connection":
                test_cfg = {**cfg, **body}
                self._send_json(core.test_llm_connection(test_cfg))
                return

            if parsed.path == "/api/prd/block":
                file_rel = str(body.get("file_rel", "")).strip()
                block_id = str(body.get("block_id", "")).strip()
                status_val = body.get("status")
                note_val = body.get("note")
                if not file_rel or not block_id:
                    raise ValueError("缺少 file_rel 或 block_id 参数")
                res = prd_review_core.update_prd_block(
                    cfg["schedule_dir"],
                    file_rel,
                    block_id,
                    status=str(status_val) if status_val is not None else None,
                    note=str(note_val) if note_val is not None else None,
                )
                self._send_json(res)
                return

            if parsed.path == "/api/prd/analyze":
                file_rel = str(body.get("file_rel", "")).strip()
                if not file_rel:
                    raise ValueError("缺少 file_rel 参数")
                res = prd_review_core.analyze_prd_review(cfg, cfg["schedule_dir"], file_rel)
                self._send_json(res)
                return

            if parsed.path == "/api/popup":
                threading.Thread(
                    target=trigger_popup_now,
                    args=(self.config_path,),
                    daemon=True,
                ).start()
                self._send_json({"ok": True})
                return

            self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)


def _run_scheduled_task_background(config_path: Path, vault_dir: str, task_id: str) -> None:
    try:
        cfg = core.load_config(config_path)
        tasks_path = core.get_vault_tasks_path(vault_dir)
        board_path = core.get_vault_week_board_path(vault_dir)
        out = core.execute_scheduled_task(
            cfg,
            task_id,
            schedule_dir=vault_dir,
            tasks_path=tasks_path,
            board_path=board_path,
            record_to_chat=True,
        )
        task = out.get("task") or {}
        res = out.get("result") or {}
        if task.get("notify_popup"):
            now_dt = dt.datetime.now()
            changes = (res.get("actions_applied") or []) + (res.get("file_actions_applied") or [])
            header = f"⏰ 管家定时技能已完成：{task.get('name', task_id)}"
            if changes:
                header += "\n\n已自动执行：\n" + "\n".join(f"  - {c}" for c in changes)
            body = res.get("reply") if res.get("ok") else f"执行失败：{res.get('error', '')}"
            show_popup_window(header, str(body or ""), now_dt)
    except Exception:
        pass


def start_scheduler_thread(
    stop_event: threading.Event,
    config_path: Path = core.DEFAULT_CONFIG_PATH,
) -> threading.Thread:
    def loop() -> None:
        triggered_reminders: set[tuple[str, str]] = set()
        triggered_tasks: set[tuple[str, str, str, str]] = set()
        while not stop_event.is_set():
            now_dt = dt.datetime.now()
            today_key = now_dt.date().isoformat()
            hhmm = now_dt.strftime("%H:%M")

            try:
                cfg = core.load_config(config_path)
            except Exception:
                stop_event.wait(5)
                continue

            reminder_times = {
                core.normalize_time_str(str(t).strip())
                for t in cfg.get("reminder_times", [])
                if str(t).strip()
            }
            triggered_reminders = {item for item in triggered_reminders if item[0] == today_key}
            triggered_tasks = {item for item in triggered_tasks if item[0] == today_key}

            if hhmm in reminder_times and (today_key, hhmm) not in triggered_reminders:
                triggered_reminders.add((today_key, hhmm))
                threading.Thread(target=trigger_popup_now, args=(config_path,), daemon=True).start()

            # 扫描所有已记录的笔记目录，各目录的 .allwrite/scheduled_tasks.json 独立按点触发
            vault_dirs = list(dict.fromkeys([cfg["schedule_dir"], *cfg.get("recent_dirs", [])]))
            for vdir in vault_dirs:
                try:
                    vp = Path(vdir)
                    if not vp.exists() or not vp.is_dir():
                        continue
                    tasks_path = core.get_vault_tasks_path(vdir)
                    if not tasks_path.exists():
                        continue
                    for task in core.load_scheduled_tasks(tasks_path):
                        tid = str(task.get("id", ""))
                        key = (today_key, vdir, tid, hhmm)
                        if tid and core.task_matches_now(task, now_dt) and key not in triggered_tasks:
                            triggered_tasks.add(key)
                            threading.Thread(
                                target=_run_scheduled_task_background,
                                args=(config_path, vdir, tid),
                                daemon=True,
                            ).start()
                except Exception:
                    continue

            stop_event.wait(5)

    thread = threading.Thread(target=loop, name="ReminderSchedulerThread", daemon=True)
    thread.start()
    return thread


class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False


def create_server(config_path: Path) -> ThreadingHTTPServer:
    class BoundHandler(WorkbenchHandler):
        pass

    BoundHandler.config_path = config_path
    try:
        return LocalHTTPServer(("127.0.0.1", DEFAULT_PORT), BoundHandler)
    except OSError:
        return LocalHTTPServer(("127.0.0.1", 0), BoundHandler)


def _kill_process_on_port(port: int) -> None:
    """清理占用指定本地端口的旧版 AllWrite 残留进程（如 pythonw.exe 僵尸进程）。"""
    no_win = 0x08000000 if os.name == "nt" else 0
    try:
        res = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            creationflags=no_win,
        )
    except Exception:
        return

    my_pid = os.getpid()
    pids: set[int] = set()
    port_suffix = f":{port}"
    for line in (res.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        local_addr, state_col, pid_str = parts[1], parts[3].upper(), parts[-1]
        if local_addr.endswith(port_suffix) and state_col == "LISTENING":
            try:
                pid = int(pid_str)
                if pid > 0 and pid != my_pid:
                    pids.add(pid)
            except ValueError:
                continue

    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                creationflags=no_win,
            )
        except Exception:
            pass


def _check_or_replace_existing_instance(port: int, force_restart: bool = False) -> bool:
    """若端口已有最新后台则返回 True 直接复用；若是旧版残留僵尸进程或要求重启，则自动清理并返回 False。"""
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=1.2) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
    except Exception:
        return False

    if not force_restart and isinstance(data, dict) and data.get("backend_build") == BACKEND_BUILD:
        return True

    # 发现旧版后台或强制重启：自动清理端口占用并等待释放
    _kill_process_on_port(port)
    for _ in range(20):
        time.sleep(0.15)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=0.4):
                pass
        except Exception:
            break
    return False


def run_workbench(
    config_path: Path,
    open_window: bool = True,
    force_restart: bool = False,
    target_file: str | None = None,
) -> None:
    initial_query = ""
    if target_file:
        tf_path = Path(target_file).expanduser().resolve()
        if tf_path.exists() and tf_path.is_file():
            initial_query = f"?standalone=1&abs={quote(str(tf_path))}"

    if _check_or_replace_existing_instance(DEFAULT_PORT, force_restart=force_restart):
        if open_window:
            open_browser_app_window(f"http://127.0.0.1:{DEFAULT_PORT}/{initial_query}")
        return

    server = create_server(config_path)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}"
    launch_url = f"{url}/{initial_query}"
    stop_event = threading.Event()
    shutdown_once = threading.Lock()
    has_shutdown = False

    server_thread = threading.Thread(target=server.serve_forever, name="WorkbenchHTTP", daemon=True)
    server_thread.start()
    start_scheduler_thread(stop_event, config_path)

    def shutdown(hard_exit: bool = False) -> None:
        nonlocal has_shutdown
        with shutdown_once:
            if has_shutdown:
                if hard_exit:
                    os._exit(0)
                return
            has_shutdown = True
        stop_event.set()
        try:
            server.server_close()
        except Exception:
            pass
        if hard_exit:
            os._exit(0)

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AllWrite.Desktop.1.0")
        except Exception:
            pass

    main_webview_ref: list[Any] = []

    def _on_tray_open() -> None:
        if main_webview_ref:
            try:
                win = main_webview_ref[0]
                win.restore()
                win.show()
                return
            except Exception:
                pass
        open_browser_app_window(url)

    tray = WindowsTray(
        tooltip="AllWrite v1.0.0（点击打开）",
        on_open=_on_tray_open,
        on_popup=lambda: trigger_popup_now(config_path),
        on_exit=lambda: shutdown(hard_exit=True),
        icon_path=str(ICON_PATH) if ICON_PATH.exists() else None,
    )
    tray.start()

    print(f"AllWrite v1.0.0 (build {BACKEND_BUILD}) 已启动: {url}")

    try:
        import webview  # type: ignore
    except ImportError:
        webview = None

    try:
        if webview is not None and open_window:
            win = webview.create_window(
                "AllWrite · 本地智能笔记工作台",
                launch_url,
                width=1360,
                height=840,
                min_size=(960, 620),
                text_select=True,
                zoomable=True,
            )
            if win is not None:
                main_webview_ref.append(win)
            webview_storage = BASE_DIR / ".allwrite_webview"
            webview_storage.mkdir(parents=True, exist_ok=True)

            def _apply_native_win_icon() -> None:
                """确保 Windows 原生窗口标题栏与任务栏均加载 allwrite.ico。"""
                if os.name != "nt" or not ICON_PATH.exists():
                    return
                try:
                    import ctypes
                    time.sleep(0.35)
                    user32 = ctypes.windll.user32
                    hwnd = user32.FindWindowW(None, "AllWrite · 本地智能笔记工作台")
                    if not hwnd:
                        return
                    IMAGE_ICON = 1
                    LR_LOADFROMFILE = 0x00000010
                    WM_SETICON = 0x0080
                    hicon_big = user32.LoadImageW(None, str(ICON_PATH), IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
                    hicon_small = user32.LoadImageW(None, str(ICON_PATH), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
                    if hicon_big:
                        user32.SendMessageW(hwnd, WM_SETICON, 1, hicon_big)
                    if hicon_small:
                        user32.SendMessageW(hwnd, WM_SETICON, 0, hicon_small)
                except Exception:
                    pass

            threading.Thread(target=_apply_native_win_icon, daemon=True).start()
            webview.start(
                gui="edgechromium",
                private_mode=False,
                storage_path=str(webview_storage),
                icon=str(ICON_PATH) if ICON_PATH.exists() else None,
            )
            shutdown()
        else:
            if open_window:
                open_browser_app_window(launch_url)
            while not stop_event.is_set():
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        tray.stop()
        shutdown()


def run_now(config_path: Path) -> None:
    now_dt = dt.datetime.now()
    cfg = core.load_config(config_path)
    ws = core.scan_workspace(cfg["schedule_dir"], target_date=now_dt.date())
    advice = core.fetch_structured_advice(cfg, ws["today_items"], ws["overdue_items"], now_dt)
    print(format_schedule_plain_text(ws))
    print("\n" + "─" * 40 + "\n")
    print("🤖 模型建议")
    print(core.format_advice_plain_text(advice))


def run_daemon(config_path: Path) -> None:
    stop_event = threading.Event()
    start_scheduler_thread(stop_event, config_path)
    print("日程提醒后台轮询已启动（按 Ctrl+C 退出）...")
    try:
        while not stop_event.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        stop_event.set()
        print("\n已退出。")


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="极简本地日程工作台与提醒工具")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--now", action="store_true", help="在命令行查看今日日程与模型建议")
    group.add_argument("--popup", action="store_true", help="立即弹出置顶提醒窗口")
    group.add_argument("--daemon", action="store_true", help="仅后台轮询并定时弹窗")
    group.add_argument("--no-window", action="store_true", help="仅启动工作台服务与托盘，不自动打开窗口")
    parser.add_argument("target_file", nargs="?", default=None, help="直接以 Typora 极简模式打开指定 .md 文件")
    parser.add_argument("--restart", action="store_true", help="自动结束旧后台进程并重启工作台")
    parser.add_argument("--config", type=Path, default=core.DEFAULT_CONFIG_PATH, help="配置文件路径")
    args = parser.parse_args()

    if args.now:
        run_now(args.config)
    elif args.popup:
        trigger_popup_now(args.config)
    elif args.daemon:
        run_daemon(args.config)
    else:
        run_workbench(
            args.config,
            open_window=not args.no_window,
            force_restart=args.restart,
            target_file=args.target_file,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
