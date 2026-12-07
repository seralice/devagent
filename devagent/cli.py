"""命令行入口：devagent 进入交互模式；devagent "任务" 只执行一个任务就退出。在哪个目录启动，就在哪个目录干活。"""
import sys
import time
from pathlib import Path

from devagent import session as session_store
from devagent import snapshot, ui
from devagent.agent import MAX_STEPS, Agent
from devagent.commands import run_command
from devagent.config import HOME_DIR, load_config

GUARD = None  # main() 里建：任务前拍快照，任务后自检，改坏了自动回滚


def run_one(agent, task):
    """跑一个任务。task 为 None 表示只投递后台子 Agent 的汇报（见 repl.start_task 的自动续轮）。"""
    before, start = dict(agent.usage), time.monotonic()
    if GUARD is not None and task is not None:
        GUARD.task_started()
    try:
        answer = agent.run_task(task)
        if task is not None:
            ui.answer(answer, streamed=agent.last_answer_streamed)
    except KeyboardInterrupt:
        agent.close_dangling_calls()
        ui.error("已中断")
    except Exception as e:
        agent.close_dangling_calls()
        ui.error(f"出错：{e!r}")
    if GUARD is not None and task is not None:
        GUARD.task_finished()
    ui.status({key: agent.usage[key] - before[key] for key in before}, time.monotonic() - start, agent.config["model"])


def main():
    config = load_config()
    if not config["api_key"]:
        sys.exit(f"没有配置 API key：设置环境变量 DEVAGENT_API_KEY，或写进 {HOME_DIR / 'config.json'}")
    for d in ["tools", "extensions"]:
        (HOME_DIR / d).mkdir(parents=True, exist_ok=True)

    global GUARD
    GUARD = snapshot.Guard(ui)

    agent = Agent(config, Path.cwd())
    # 每个进程开一个新会话：/clear 和下次启动都换 id，旧会话不会被覆盖
    agent.session = session_store.create(Path.cwd(), config["api"], config["model"])
    try:
        session_store.prune()
    except Exception:
        pass
    agent.mcp.load_from_config(config.get("mcp_servers", {}))
    agent.load_extensions()
    agent.emit("session_start")

    if len(sys.argv) > 1 or not sys.stdin.isatty():
        agent.max_steps = MAX_STEPS  # 无人值守：没人按 Ctrl+C，要有步数上限
    if len(sys.argv) > 1:
        run_one(agent, " ".join(sys.argv[1:]))
        return

    if sys.stdin.isatty():
        ui.clear()
    ui.banner(agent)
    if sys.stdin.isatty():
        # 交互模式：有人盯着，步数不限；swarm 默认后台派发；主 Agent 的回答流式输出
        agent.interactive = True
        agent.stream_sink = ui.Stream()
        from devagent.repl import Repl
        Repl(agent, run_one).run()
    else:
        read_piped(agent)


def read_piped(agent):
    """输入被管道重定向时（如测试）没有终端，用不了输入框，一行一行读。"""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        ui.user(line)
        if not line.startswith("/"):
            run_one(agent, line)
            continue
        try:
            run_command(agent, line)
        except SystemExit:
            break


if __name__ == "__main__":
    main()
