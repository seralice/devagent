"""会话持久化：每个会话一个目录，对话内容和元信息都写盘，`/resume` 可以把之前的对话拉回来。

存储布局放在 ~/.devagent/sessions/ 下：

    <id>/
        meta.json      id、创建 / 更新时间、目录、协议、模型、首条用户消息、条数、用量
        messages.json  内部消息格式的完整历史（就是 providers.py 里那种，换协议也能读）

写盘策略：每一步（模型回复、工具结果）结束后整份覆盖，先写 .tmp 再 os.replace，
被 kill -9 也不会留下半个文件。会话本身不大（几十到几百 KB），整份重写比追加日志简单。

为什么要显式 id、`/clear` 为什么必须新开一个：第二轮自举评测里会话功能被打回，就是因为
`/clear` 只是清空内存继续写同一个文件，旧对话被新对话覆盖了。现在每个会话有自己的 id，
`/clear` 换 id，旧文件原样不动。
"""
import json
import os
import random
import re
import string
import time
from pathlib import Path

from devagent.config import HOME_DIR

SESSIONS_DIR = HOME_DIR / "sessions"
MAX_KEEP = 200          # 最多保留多少个会话，超出删最旧的
TITLE_CHARS = 40        # 首条用户消息截多长当标题


def _safe_id(sid):
    """id 会被拼进路径，只允许字母数字和短横线，防止 ../ 跑出目录。"""
    return bool(re.fullmatch(r"[A-Za-z0-9-]{4,64}", sid or ""))


def new_id():
    """时间戳 + 4 位随机后缀：可按时间排序，同一秒连开两个也不撞。"""
    tail = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{tail}"


def title_of(messages):
    """拿第一条用户消息当标题；图片块显示成 [图片]。"""
    for m in messages:
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            text = content
        else:
            text = " ".join(b.get("text", "[图片]") for b in content)
        text = " ".join(text.split())
        if text:
            return text[:TITLE_CHARS] + ("…" if len(text) > TITLE_CHARS else "")
    return "（空会话）"


class Session:
    """一个会话。messages 是内部格式的列表，和 Agent.messages 是同一个东西（恢复时直接赋值）。"""

    def __init__(self, sid, folder, meta, messages=None):
        self.id = sid
        self.folder = folder
        self.meta = meta
        self.messages = messages or []

    @property
    def path(self):
        return self.folder / "messages.json"

    def summary(self):
        return (f"{self.id}  {self.meta.get('updated', '')}  {self.meta.get('count', 0)} 条  "
                f"{self.meta.get('title', '')}")

    def save(self, messages, usage=None, context_tokens=0, api=None, model=None):
        """整份覆盖：先写临时文件再替换，进程中途被杀也不会留下坏 JSON。"""
        self.messages = messages
        self.folder.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, json.dumps(messages, ensure_ascii=False))
        meta = dict(self.meta)
        meta.update({"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "count": len(messages),
                     "title": title_of(messages), "usage": usage or {}, "context_tokens": context_tokens})
        if api:
            meta["api"] = api
        if model:
            meta["model"] = model
        self.meta = meta
        _atomic_write(self.folder / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2))


def _atomic_write(path, text):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)  # Windows 上 os.replace 也是原子的（同盘）


def create(cwd, api=None, model=None):
    sid = new_id()
    folder = SESSIONS_DIR / sid
    meta = {"id": sid, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "cwd": str(cwd),
            "api": api, "model": model, "title": "（空会话）", "count": 0, "usage": {}}
    session = Session(sid, folder, meta)
    session.save([], {}, 0, api, model)
    return session


def load(sid):
    """按 id 或唯一前缀读一个会话；不存在返回 None。"""
    folder = _find_folder(sid)
    if folder is None:
        return None
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        messages = json.loads((folder / "messages.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    return Session(folder.name, folder, meta, messages)


def _find_folder(sid):
    # 只允许字母数字和短横线，既防路径穿越，也防通配符
    if not re.fullmatch(r"[A-Za-z0-9-]{2,64}", sid or ""):
        return None
    exact = SESSIONS_DIR / sid
    if exact.is_dir():
        return exact
    # 前缀匹配：/resume 2026120 这种写法；必须唯一，避免撞到不想要的会话
    matches = [p for p in SESSIONS_DIR.glob(f"{sid}*") if p.is_dir() and _safe_id(p.name)]
    return matches[0] if len(matches) == 1 else None


def list_recent(n=15):
    """最近更新的会话（读 meta 就够了，不碰 messages）。坏掉的目录跳过。"""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for folder in SESSIONS_DIR.iterdir():
        if not folder.is_dir() or not _safe_id(folder.name):
            continue
        try:
            meta_file = folder / "meta.json"
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            # updated 只精确到秒，同一秒内连开两场会排不出先后；用文件 mtime 做次级排序
            meta["_mtime"] = meta_file.stat().st_mtime
        except Exception:
            continue
        items.append(meta)
    items.sort(key=lambda m: (m.get("updated", ""), m["_mtime"]), reverse=True)
    for meta in items:
        meta.pop("_mtime", None)
    return items[:n]


def prune(max_keep=MAX_KEEP):
    """只删有 meta 的旧目录，一次只清超出部分。"""
    items = list_recent(n=10 ** 6)
    for meta in items[max_keep:]:
        if _safe_id(meta.get("id", "")):
            folder = SESSIONS_DIR / meta["id"]
            for f in folder.glob("*"):
                f.unlink(missing_ok=True)
            folder.rmdir()
