#!/usr/bin/env python3
"""AllWrite v1.0.0 图标转换与单文件 EXE 打包脚本。"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

APP_DIR = Path(__file__).resolve().parent
ICON_CANDIDATES = [
    APP_DIR / "allwrite_icon_src.png",
    APP_DIR / "allwrite_icon_src.jpg",
]
ICO_PATH = APP_DIR / "allwrite.ico"
EXE_NAME = "AllWrite-1.0.0"


def build_ico() -> Path:
    if ICO_PATH.exists() and ICO_PATH.stat().st_size > 1024:
        print(f"[1/3] 检测到已有图标: {ICO_PATH}")
        return ICO_PATH

    src = next((p for p in ICON_CANDIDATES if p.exists()), None)
    if src is None:
        raise FileNotFoundError("未找到原始图标图片，请确认图标文件存在。")

    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("正在安装 Pillow 用于生成多分辨率 .ico 图标...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "pillow"])
        from PIL import Image, ImageDraw

    print(f"[1/3] 正在转换图标: {src.name} -> {ICO_PATH.name}")
    img = Image.open(src).convert("RGBA")
    w, h = img.size
    pixels = img.load()

    # 自动检测外圈纯色背景（支持深色背景或浅色/白色背景），裁掉外圈留白
    corner_samples = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    bg_is_light = sum(r + g + b for r, g, b, _ in corner_samples) / 4 > 540
    min_x, min_y, max_x, max_y = w, h, 0, 0
    for y in range(h):
        for x in range(w):
            r, g, b, _ = pixels[x, y]
            is_fg = (r + g + b < 660) if bg_is_light else (r + g + b > 75)
            if is_fg:
                if x < min_x:
                    min_x = x
                if y < min_y:
                    min_y = y
                if x > max_x:
                    max_x = x
                if y > max_y:
                    max_y = y

    if max_x > min_x and max_y > min_y:
        # 向内微缩 2% 彻底去掉边缘抗锯齿白边
        pad_x = max(2, int((max_x - min_x) * 0.02))
        pad_y = max(2, int((max_y - min_y) * 0.02))
        min_x = min(w - 1, min_x + pad_x)
        max_x = max(min_x + 1, max_x - pad_x)
        min_y = min(h - 1, min_y + pad_y)
        max_y = max(min_y + 1, max_y - pad_y)
        bw = max_x - min_x + 1
        bh = max_y - min_y + 1
        side = min(bw, bh)
        cx = (min_x + max_x) // 2
        cy = (min_y + max_y) // 2
        left = max(0, cx - side // 2)
        top = max(0, cy - side // 2)
        right = min(w, left + side)
        bottom = min(h, top + side)
        img = img.crop((left, top, right, bottom))

    # 统一缩放至 512x512 并应用抗锯齿圆角透明蒙版
    size = 512
    img = img.resize((size, size), Image.Resampling.LANCZOS)

    scale = 4
    mask_large = Image.new("L", (size * scale, size * scale), 0)
    draw = ImageDraw.Draw(mask_large)
    radius = int(size * scale * 0.22)
    draw.rounded_rectangle(
        (0, 0, size * scale - 1, size * scale - 1),
        radius=radius,
        fill=255,
    )
    mask = mask_large.resize((size, size), Image.Resampling.LANCZOS)
    img.putalpha(mask)

    ico_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img.save(ICO_PATH, format="ICO", sizes=ico_sizes)
    print(f"      图标已生成: {ICO_PATH} ({ICO_PATH.stat().st_size:,} bytes)")
    return ICO_PATH


def ensure_pyinstaller() -> None:
    print("[2/3] 检查 PyInstaller...")
    res = subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--version"],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        print(f"      已安装 PyInstaller {res.stdout.strip()}")
        return
    print("      未检测到 PyInstaller，正在自动安装...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pyinstaller"])


def build_exe() -> Path:
    print(f"[3/3] 正在打包单文件绿色版 {EXE_NAME}.exe ...")
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconsole",
        "--onefile",
        "--clean",
        "--name",
        EXE_NAME,
        "--icon",
        str(ICO_PATH),
        "--add-data",
        f"{APP_DIR / 'ui.html'};.",
        "--add-data",
        f"{APP_DIR / 'prd_review.css'};.",
        "--add-data",
        f"{APP_DIR / 'prd_review.js'};.",
        "--add-data",
        f"{ICO_PATH};.",
        "--hidden-import",
        "retrieval_core",
        "--hidden-import",
        "schedule_core",
        "--hidden-import",
        "plugins_core",
        "--hidden-import",
        "prd_review_core",
        "--hidden-import",
        "tray_win",
        "--hidden-import",
        "webview",
        "--collect-all",
        "webview",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "pythonnet",
        str(APP_DIR / "reminder.py"),
    ]
    subprocess.check_call(cmd, cwd=str(APP_DIR))
    out_exe = APP_DIR / "dist" / f"{EXE_NAME}.exe"
    if not out_exe.exists():
        raise FileNotFoundError(f"打包完成但未找到输出文件: {out_exe}")
    print(f"\n✅ 打包成功！绿色单文件位置:\n   {out_exe} ({out_exe.stat().st_size / (1024 * 1024):.2f} MB)")
    return out_exe


def main() -> int:
    build_ico()
    ensure_pyinstaller()
    build_exe()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
