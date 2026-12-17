# AllWrite v1.0.0

极简、离线优先的 **Obsidian + Typora 风格本地智能笔记工作台**。  
纯 **Python 3 标准库 + 原生 HTML/CSS/JS** 实现，运行时无需 `pip install` 任何第三方依赖（无 LangChain / 无外网遥测），全部笔记与 AI 请求仅在本地与你配置的模型接口间流转。

---

## 核心特性

- **Obsidian 风格三栏工作台 + 分屏多标签**：
  - 左侧笔记库支持嵌套折叠目录、搜索、右键新建/重命名/删除、拖拽移动、图片直看、多目录切换；
  - 支持同窗口多标签页、**左右分屏同时查看/编辑两个 Markdown 文件**、以及独立新窗口打开；
  - 中间上方周一~周日手风琴式计划看板（点击放大、单击划线完成、双击编辑），收起后正文自动铺满全屏。
- **Typora 风格单文件专注模式**：
  - 点击顶部「📄 打开单文件」，或直接用命令行 `python reminder.py "笔记路径.md"` / 将 `.md` 关联到打包后的 `.exe`，即可隐藏边栏极简写作。
- **多目录 `.allwrite/` 独立隔离**：
  - 每个打开的笔记文件夹下自动维护各自的 `.allwrite/`（独立保存周计划、聊天记录、定时技能、Token 统计与本地索引），切换文件夹互不冲突。
- **省 Token 本地智能体「管家」**：
  - 默认仅依据当前所在文件夹或 `@指定文件/目录` 回答，绝不拿无关文件凑数；
  - 大目录自动启用本地 Markdown 分块 + BM25 检索与零 Token 文件卡片，支持查看每条对话的 Token 消耗；
  - **一键秒跳原文依据**：点击管家回复中的 `[S1]` 角标或底部来源胶囊（支持 `◫` 右侧分屏对照），自动滚动定位到对应文档的精确行并紫光高亮提示；
  - 支持公司内网自部署模型（自动绕过系统代理）与 DeepSeek 等 OpenAI 兼容接口、多模态识图插图、只读/读写权限切换、定时技能以及 Obsidian 兼容插件市场。

---

## 快速开始

### 方式一：源码直接运行（Windows，需 Python 3.10+）

1. 双击 **`打开AllWrite.bat`** 启动桌面工作台（关闭窗口后常驻 Windows 系统托盘）。
2. 首次使用可复制 `config.example.json` 为 `config.json`，或直接在软件左下角 **「⚙️ 设置 → API 配置」** 中填写你的模型接口地址与 Key，然后点击「选择文件夹」打开你的 Markdown 笔记目录。

### 方式二：打包为单文件绿色 EXE

双击 **`一键打包EXE.bat`**（会自动生成图标并调用 `PyInstaller`），完成后在 `dist/` 下生成单文件绿色版 `AllWrite-1.0.0.exe`，可复制到任意目录直接运行。

---

## 文件说明

| 文件 | 说明 |
|---|---|
| `打开AllWrite.bat` | 一键无黑框启动桌面工作台（托盘常驻） |
| `reminder.py` | 主程序（本地 HTTP/SSE 服务、单文件直开、系统托盘、定时调度与提醒弹窗） |
| `schedule_core.py` | 笔记解析、`.allwrite/` 多目录隔离、周计划、定时技能与模型流式对话 |
| `retrieval_core.py` | 本地零 Token Markdown 分块、BM25 检索与文件卡片提取 |
| `plugins_core.py` | Obsidian `.obsidian/plugins` 兼容插件市场 |
| `tray_win.py` | Windows 原生系统托盘（纯 `ctypes` Win32 API） |
| `ui.html` | 单文件工作台前端（深色/浅色主题、无外部 CDN） |
| `config.example.json` | 脱敏示例配置（运行时首次保存会自动生成本地 `config.json`） |
| `build_exe.py` / `一键打包EXE.bat` | 图标转换与 PyInstaller 单文件 EXE 打包脚本 |

---

## Windows 开机自启（可选）

在 CMD / PowerShell 中将 `<AllWrite目录>` 替换为你的实际路径后执行一次即可：

```cmd
schtasks /create /tn "AllWrite" /tr "pythonw.exe \"<AllWrite目录>\reminder.py\" --no-window" /sc onlogon /rl highest /f
```
