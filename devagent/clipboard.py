"""从系统剪贴板取图片，存成临时 PNG，返回路径（拿不到返回 None）。

给 Alt+V 用：粘贴的是图片就插入 `[image: 路径]`，发送时由 agent.parse_user_content 读成图片块，
三种协议各自翻译（providers.to_*_content）。只支持"剪贴板里是图片"的情况，
复制的是文件时 Windows 上会拿到文件名列表，也顺手支持。
"""
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

TMP_DIR = Path(tempfile.gettempdir()) / "devagent-paste"


def _target():
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    return TMP_DIR / f"paste-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000}.png"


def _from_pillow():
    """Windows / macOS：Pillow 的 ImageGrab 直接读剪贴板。没装 Pillow 就跳过。"""
    try:
        from PIL import ImageGrab
    except ImportError:
        return None
    try:
        data = ImageGrab.grabclipboard()
    except Exception:
        return None
    if data is None:
        return None
    if isinstance(data, list):  # 复制的是文件
        for name in data:
            p = Path(name)
            if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"} and p.is_file():
                return str(p)
        return None
    path = _target()
    try:
        data.save(path, "PNG")
    except Exception:
        return None
    return str(path)


def _from_powershell():
    """没有 Pillow 时的 Windows 兜底。PowerShell 的 Clipboard 需要 STA 线程。"""
    path = _target()
    script = ("Add-Type -AssemblyName System.Windows.Forms;"
              "$img=[System.Windows.Forms.Clipboard]::GetImage();"
              f"if($img){{$img.Save('{path}',[System.Drawing.Imaging.ImageFormat]::Png)}}")
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return None
    try:
        subprocess.run([ps, "-NoProfile", "-STA", "-Command", script], capture_output=True, timeout=10)
    except Exception:
        return None
    return str(path) if path.is_file() else None


def _from_linux():
    """Linux：优先 wl-paste（Wayland），退回 xclip。两者都可能没装。"""
    for cmd in (["wl-paste", "--type", "image/png"], ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"]):
        if not shutil.which(cmd[0]):
            continue
        path = _target()
        try:
            with open(path, "wb") as f:
                subprocess.run(cmd, stdout=f, timeout=10, check=True)
        except Exception:
            path.unlink(missing_ok=True)
            continue
        return str(path) if path.stat().st_size else None
    return None


def image_from_clipboard():
    """按平台取图，取不到返回 None。"""
    import sys

    if sys.platform.startswith("win"):
        return _from_pillow() or _from_powershell()
    if sys.platform == "darwin":
        return _from_pillow()
    return _from_linux()
