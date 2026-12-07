"""自举自救：改自己之前拍快照，改完自检（子进程 import 一遍），起不来就用上一份验证过的快照恢复。

参考的三个实现：
- opencode / Cline：每一步模型调用前后各拍一次快照，`/undo` 能连文件一起回；
- Aider：每次改动前自动提交，改坏了 `git reset --hard`；
- 这三个都没有解决"改坏了重启起不来"——所以这里加一层**启动自检 + 自动回滚**。

为什么能在会话里救回来：Python 的模块在进程启动时就 import 完了，之后改文件不会影响正在跑的进程。
所以"改坏"只会影响**下一次启动**；当前会话可以照常用 /rollback 把文件恢复，再重启就没事了。
真正危险的是"改坏了还重启"，这时由 boot.py 在 import 之前检查并自动恢复。

快照只覆盖 devagent 包本身（能弄坏启动的就是它）。用户写的扩展出错时 load_extensions 已经会跳过。
"""
import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from devagent.config import HOME_DIR

PKG_DIR = Path(__file__).resolve().parent     # 被快照的目录：devagent/
REPO_DIR = PKG_DIR.parent                     # 给自检子进程用的 sys.path
STORE = HOME_DIR / "snapshots"
GOOD = STORE / "last_good.json"               # 上一份"自检通过"的快照 id
MAX_KEEP = 20                                 # 最多保留多少份，超出删最旧的

IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")


# ---------- 快照 ----------

def _digest(folder):
    """目录内容指纹：用来判断"源码变没变"，一样就没必要再存一份。"""
    h = hashlib.sha256()
    for f in sorted(folder.rglob("*.py")):
        h.update(f.relative_to(folder).as_posix().encode())
        h.update(f.read_bytes())
    return h.hexdigest()


def create(tag="task"):
    """拍一份快照，返回 id。tag 只是给人看的（task / good / manual）。"""
    STORE.mkdir(parents=True, exist_ok=True)
    digest = _digest(PKG_DIR)
    sid = f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}"
    path = STORE / sid
    if path.exists():  # 同一秒拍两次，加个后缀
        sid += f"-{int(time.time() * 1000) % 1000}"
        path = STORE / sid
    shutil.copytree(PKG_DIR, path / "devagent", ignore=IGNORE)
    meta = {"id": sid, "tag": tag, "digest": digest, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "files": len(list((path / "devagent").rglob("*.py")))}
    (path / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    _prune()
    return meta


def _prune():
    folders = sorted(p for p in STORE.glob("*/") if (p / "meta.json").is_file())
    for folder in folders[:-MAX_KEEP]:
        shutil.rmtree(folder, ignore_errors=True)


def restore(sid):
    """把快照里的源码覆盖回来，并删掉快照之后新增的 .py（新文件也可能是坏的）。
    只动 devagent 包目录，不碰工作区其他文件，也不碰 git。"""
    src = STORE / sid / "devagent"
    if not src.is_dir():
        raise FileNotFoundError(f"没有快照 {sid}")
    known = {p.relative_to(src) for p in src.rglob("*.py")}
    for rel in known:
        dst = PKG_DIR / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / rel, dst)
    for f in PKG_DIR.rglob("*.py"):
        if f.relative_to(PKG_DIR) not in known:
            f.unlink()
    return sid


def list_all(n=10):
    folders = sorted((p for p in STORE.glob("*/") if (p / "meta.json").is_file()), reverse=True)
    out = []
    for folder in folders[:n]:
        try:
            out.append(json.loads((folder / "meta.json").read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


# ---------- 已验证标记 ----------

def last_good():
    try:
        return json.loads(GOOD.read_text(encoding="utf-8"))["id"]
    except Exception:
        return None


def mark_good():
    """当前源码自检通过：存成一份"已验证"快照，并把指针指过来。源码没变就不重复存。"""
    digest = _digest(PKG_DIR)
    previous = last_good()
    if previous:
        meta_file = STORE / previous / "meta.json"
        try:
            if json.loads(meta_file.read_text(encoding="utf-8")).get("digest") == digest:
                return previous
        except Exception:
            pass
    meta = create("good")
    GOOD.write_text(json.dumps({"id": meta["id"], "digest": meta["digest"]}, ensure_ascii=False), encoding="utf-8")
    return meta["id"]


# ---------- 自检 ----------

CHECK_CODE = (
    "import sys; sys.path.insert(0, {root!r});"
    "import devagent.agent, devagent.cli, devagent.repl, devagent.swarm, devagent.subagents;"
    "import devagent.providers, devagent.clipboard, devagent.snapshot, devagent.boot, devagent.commands;"
    "from devagent.prompt import build_system_prompt;"
    "from devagent.config import load_config;"
    "print('ok')"
)


def self_check(timeout=30):
    """在独立子进程里 import 一遍所有模块，模拟一次"启动"。返回 (ok, 输出)。

    用子进程是因为：当前进程已经 import 过旧模块，在进程里 import 只会拿到缓存，
    测不出"改完的文件能不能启动"。加 -I 保证不会捡到当前目录里的同名文件。"""
    code = CHECK_CODE.format(root=str(REPO_DIR))
    try:
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, cwd=str(REPO_DIR))
    except Exception as e:
        return False, repr(e)
    output = (r.stdout + r.stderr).strip()
    return r.returncode == 0 and output.endswith("ok"), output


# ---------- 每个任务前后 ----------

class Guard:
    """挂在 cli.run_one 上的守门人：任务前拍快照，任务后自检，坏了就回滚到任务前的状态。"""

    def __init__(self, ui_module):
        self.ui = ui_module
        self.before = None
        self.before_digest = None

    def task_started(self):
        try:
            self.before_digest = _digest(PKG_DIR)
            self.before = create("task")["id"]
        except Exception as e:
            self.before = None
            self.ui.info(f"[快照失败，本次改动无法自动回滚] {e!r}")

    def task_finished(self):
        ok, detail = self_check()
        if ok:
            mark_good()
            return True
        changed = self.before_digest is not None and _digest(PKG_DIR) != self.before_digest
        if self.before and changed:
            try:
                restore(self.before)
                self.ui.error("改动后自检失败，已自动回滚到本次任务开始前的源码（当前进程不受影响）")
            except Exception as e:
                self.ui.error(f"自检失败，自动回滚也失败了：{e!r}")
        if not changed:
            self.ui.error("源码在本次任务中没有变化，所以没有回滚（问题不在这份改动上）")
        self.ui.error("自检输出：\n" + "\n".join(detail.splitlines()[-15:]))
        return False
