"""Obsidian 兼容插件市场与本地插件管理模块（纯 Python 标准库）。

兼容 Obsidian 标准目录结构:
  <schedule_dir>/.obsidian/plugins/<plugin-id>/manifest.json
  <schedule_dir>/.obsidian/plugins/<plugin-id>/main.js
  <schedule_dir>/.obsidian/community-plugins.json
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

PLUGIN_CATALOG: list[dict[str, Any]] = [
    {
        "id": "obsidian-word-count",
        "name": "Word Count 字数统计",
        "version": "1.2.0",
        "author": "Obsidian Community",
        "category": "效率",
        "tags": ["字数", "统计", "写作", "阅读时间"],
        "description": "在正文底栏实时统计当前笔记的中文字符数、词数、行数与预计阅读时长。",
        "workbench_feature": "word_count",
    },
    {
        "id": "templater-obsidian",
        "name": "Templater 日报模板引擎",
        "version": "2.4.0",
        "author": "SilentVoid13",
        "category": "模板",
        "tags": ["模板", "日报", "周报", "会议纪要", "表格"],
        "description": "在正文工具栏增加「插入模板」菜单，一键插入标准日报、周报、会议纪要或 Markdown 表格。",
        "workbench_feature": "templater",
    },
    {
        "id": "obsidian-outliner",
        "name": "Outliner 文档大纲",
        "version": "1.8.0",
        "author": "vslinko",
        "category": "导航",
        "tags": ["大纲", "目录", "TOC", "标题跳转"],
        "description": "自动提取当前笔记中的所有 #~###### 标题，在文档栏提供一键大纲导航快速跳转。",
        "workbench_feature": "outliner",
    },
    {
        "id": "obsidian-pomodoro",
        "name": "Pomodoro 专注番茄钟",
        "version": "1.1.0",
        "author": "Obsidian Community",
        "category": "专注",
        "tags": ["番茄钟", "倒计时", "专注", "时间管理"],
        "description": "在顶部栏集成 25 分钟专注番茄钟（开始/暂停/重置），时间到自动提醒休息。",
        "workbench_feature": "pomodoro",
    },
    {
        "id": "obsidian-tasks-plugin",
        "name": "Tasks 全库待办汇总",
        "version": "7.5.0",
        "author": "Schemar",
        "category": "任务",
        "tags": ["待办", "任务", "checkbox", "汇总"],
        "description": "一键扫描并弹窗汇总整个文件夹中所有未完成的 - [ ] 任务项，支持点击直达对应笔记。",
        "workbench_feature": "tasks",
    },
    {
        "id": "dataview",
        "name": "Dataview 笔记库统计",
        "version": "0.5.67",
        "author": "blacksmithgu",
        "category": "数据",
        "tags": ["统计", "看板", "标签", "知识库"],
        "description": "一键查看当前笔记库的总文件数、总字数、标签分布与活跃笔记概览。",
        "workbench_feature": "dataview",
    },
    {
        "id": "obsidian-markdown-table-editor",
        "name": "Advanced Tables 表格助手",
        "version": "0.21.0",
        "author": "tgrosinger",
        "category": "编辑",
        "tags": ["表格", "table", "markdown", "排版"],
        "description": "在正文工具栏提供「+ 插入表格」快捷按钮，一键生成标准 Markdown 表格并支持实时编辑。",
        "workbench_feature": "tables",
    },
    {
        "id": "obsidian-callout-manager",
        "name": "Callout 提示框助手",
        "version": "1.4.0",
        "author": "eth-p",
        "category": "样式",
        "tags": ["callout", "高亮", "提示框", "美化"],
        "description": "在正文工具栏提供一键插入 Obsidian 风格 > [!note] / > [!tip] / > [!warning] 提示框。",
        "workbench_feature": "callouts",
    },
]

CATALOG_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in PLUGIN_CATALOG}


def _obsidian_dir(schedule_dir: str | Path) -> Path:
    return Path(schedule_dir).expanduser().resolve() / ".obsidian"


def _plugins_dir(schedule_dir: str | Path) -> Path:
    return _obsidian_dir(schedule_dir) / "plugins"


def _community_plugins_file(schedule_dir: str | Path) -> Path:
    return _obsidian_dir(schedule_dir) / "community-plugins.json"


def _load_enabled_ids(schedule_dir: str | Path) -> list[str]:
    cfg_file = _community_plugins_file(schedule_dir)
    if not cfg_file.exists():
        return []
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x) for x in data if str(x).strip()]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _save_enabled_ids(schedule_dir: str | Path, ids: list[str]) -> None:
    cfg_file = _community_plugins_file(schedule_dir)
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    deduped = list(dict.fromkeys(ids))
    cfg_file.write_text(json.dumps(deduped, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def list_plugins(schedule_dir: str | Path) -> dict[str, Any]:
    plugins_root = _plugins_dir(schedule_dir)
    enabled_set = set(_load_enabled_ids(schedule_dir))

    installed_manifests: dict[str, dict[str, Any]] = {}
    if plugins_root.exists() and plugins_root.is_dir():
        for manifest_path in plugins_root.glob("*/manifest.json"):
            try:
                m = json.loads(manifest_path.read_text(encoding="utf-8"))
                pid = str(m.get("id") or manifest_path.parent.name).strip()
                if pid:
                    installed_manifests[pid] = m
            except (OSError, json.JSONDecodeError):
                continue

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    for entry in PLUGIN_CATALOG:
        pid = entry["id"]
        seen.add(pid)
        is_installed = pid in installed_manifests
        items.append(
            {
                **entry,
                "installed": is_installed,
                "enabled": is_installed and (pid in enabled_set),
                "source": "catalog",
            }
        )

    # 同时展示用户 Obsidian 库中原本就已安装的第三方插件
    for pid, m in installed_manifests.items():
        if pid in seen:
            continue
        items.append(
            {
                "id": pid,
                "name": str(m.get("name") or pid),
                "version": str(m.get("version") or "1.0.0"),
                "author": str(m.get("author") or "Obsidian Vault"),
                "category": "已存在",
                "tags": ["obsidian"],
                "description": str(m.get("description") or "检测到你 Obsidian 笔记库中已安装的本地插件。"),
                "workbench_feature": "",
                "installed": True,
                "enabled": pid in enabled_set,
                "source": "vault",
            }
        )

    return {
        "plugins_dir": str(plugins_root),
        "plugins": items,
        "enabled_ids": sorted(enabled_set),
    }


def install_plugin(schedule_dir: str | Path, plugin_id: str) -> dict[str, Any]:
    pid = plugin_id.strip()
    if pid not in CATALOG_BY_ID:
        raise ValueError(f"未在插件市场中找到插件: {pid}")

    meta = CATALOG_BY_ID[pid]
    plugin_dir = _plugins_dir(schedule_dir) / pid
    plugin_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "id": meta["id"],
        "name": meta["name"],
        "version": meta["version"],
        "minAppVersion": "1.0.0",
        "description": meta["description"],
        "author": meta["author"],
        "isDesktopOnly": False,
    }
    (plugin_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    main_js = (
        f"// Local Workbench & Obsidian Compatible Plugin: {meta['name']}\n"
        f"module.exports = {{ id: {json.dumps(meta['id'])}, feature: {json.dumps(meta['workbench_feature'])} }};\n"
    )
    (plugin_dir / "main.js").write_text(main_js, encoding="utf-8")
    (plugin_dir / "styles.css").write_text(f"/* {meta['name']} styles */\n", encoding="utf-8")

    enabled = _load_enabled_ids(schedule_dir)
    if pid not in enabled:
        enabled.append(pid)
        _save_enabled_ids(schedule_dir, enabled)

    return {"ok": True, "plugin": {**meta, "installed": True, "enabled": True}, **list_plugins(schedule_dir)}


def toggle_plugin(schedule_dir: str | Path, plugin_id: str, enabled: bool) -> dict[str, Any]:
    pid = plugin_id.strip()
    current = _load_enabled_ids(schedule_dir)
    if enabled:
        if pid not in current:
            current.append(pid)
    else:
        current = [x for x in current if x != pid]
    _save_enabled_ids(schedule_dir, current)
    return {"ok": True, **list_plugins(schedule_dir)}


def uninstall_plugin(schedule_dir: str | Path, plugin_id: str) -> dict[str, Any]:
    pid = plugin_id.strip()
    if not pid or "/" in pid or "\\" in pid or ".." in pid:
        raise ValueError("非法插件 ID")
    current = [x for x in _load_enabled_ids(schedule_dir) if x != pid]
    _save_enabled_ids(schedule_dir, current)
    plugin_dir = _plugins_dir(schedule_dir) / pid
    if plugin_dir.exists() and plugin_dir.is_dir():
        shutil.rmtree(plugin_dir)
    return {"ok": True, **list_plugins(schedule_dir)}


def format_catalog_for_butler(schedule_dir: str | Path) -> str:
    data = list_plugins(schedule_dir)
    lines: list[str] = []
    for p in data["plugins"]:
        status = "已安装" if p["installed"] else "未安装"
        lines.append(f"- id={p['id']} | 名称={p['name']} | 状态={status} | 说明={p['description']}")
    return "\n".join(lines)
