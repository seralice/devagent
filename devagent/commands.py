"""斜杠命令：以 / 开头的输入不发给模型，由这里处理。每个命令是一个函数 fn(agent, arg)，arg 是命令后面的文字。"""
from devagent import snapshot, ui
from devagent.subagents import RUNNING, WAITING
from devagent.prompt import build_system_prompt
from devagent.providers import PROVIDERS


# ↓ 示范：每个命令是一个函数 (agent, arg)，arg 是命令后面的文字

def cmd_help(agent, arg):
    for name, (_, desc) in COMMANDS.items():
        ui.plain(f"{name:<10}{desc}")


def cmd_system(agent, arg):
    ui.plain(build_system_prompt(agent.cwd))


def cmd_exit(agent, arg):
    raise SystemExit


# 切换模型 / 协议、查看用量、清空上下文

def cmd_model(agent, arg):
    # 不带参数时显示当前协议和模型，否则切换模型
    if not arg:
        ui.info(f"当前协议为: {agent.config['api']} 当前模型为: {agent.config['model']}")
    else:
        agent.switch_model(model = arg)
        ui.info(f"切换成功! 当前协议为: {agent.config['api']} 当前模型为: {agent.config['model']}")



def cmd_api(agent, arg):
    # 切换协议，保留历史（内部消息格式与协议无关）
    if arg not in PROVIDERS:
        ui.error(f"不支持的协议，请在 {' / '.join(PROVIDERS)} 中选择")
    else:
        agent.switch_model(api=arg)
        ui.info(f"已切换协议为：{arg}")


def cmd_usage(agent, arg):
    u = agent.usage
    ui.info(f"输入: {ui.k(u['input'])} | 输出: {ui.k(u['output'])} | 缓存读: {ui.k(u['cache_read'])}")


def cmd_clear(agent, arg):
    agent.messages.clear()
    agent.context_tokens = 0
    ui.info("已清空对话历史")


# 运行时开关：/plan、/swarm。不带参数时切换，on / off 显式设置

def _toggle(arg):
    """只认 on / off；不认识的写法返回 None。"""
    return {"on": True, "off": False}.get(arg.strip().lower())


def cmd_plan(agent, arg):
    want = _toggle(arg) if arg else (not agent.plan_mode)
    if want is None:
        ui.error("用法：/plan on | /plan off（不带参数则切换）")
        return
    agent.plan_mode = want
    if want:
        ui.info("计划模式：已开启（只调研不改文件，bash 只放行只读命令）")
    else:
        ui.info("计划模式：已关闭（命令恢复正常执行）")


def cmd_swarm(agent, arg):
    want = _toggle(arg) if arg else (not agent.swarm_mode)
    if want is None:
        ui.error("用法：/swarm on | /swarm off（不带参数则切换）")
        return
    agent.swarm_mode = want
    if want:
        ui.info("Swarm 模式：已开启（模型可以派发后台子 Agent；/agents 查看，/kill 终止）")
    else:
        ui.info("Swarm 模式：已关闭（swarm 工具已从工具列表移除）")


# 后台子 Agent：查看、进入、追加指示、终止

def cmd_agents(agent, arg):
    subs = agent.subagents.items if agent.subagents else []
    if not subs:
        ui.info("还没有派发过子 Agent（先 /swarm on，再让它把任务拆开）")
        return
    for s in subs:
        ui.plain(s.summary())
    ui.plain("/agent <名字> 查看详情并进入它的对话窗口；/kill <名字|all> 终止")


def cmd_agent(agent, arg):
    name = arg.strip()
    if not name:
        ui.error("用法：/agent <名字>")
        return
    sub = agent.subagents.get(name) if agent.subagents else None
    if sub is None:
        ui.error(f"没有名叫 {name} 的子 Agent，/agents 查看")
        return
    ui.plain(sub.view())
    repl = getattr(agent, "repl", None)
    if repl is None:
        ui.info("当前模式不支持进入子 Agent（只在交互模式下可以）")
    elif sub.status in (WAITING, RUNNING):
        repl.focus = sub
        ui.info(f"已进入 {sub.name} 的对话窗口：直接输入文字会发给它（下一步生效），/back 返回主 Agent")
    else:
        ui.info(f"{sub.name} 已经结束（{sub.status}），不能追加指示")


def cmd_back(agent, arg):
    repl = getattr(agent, "repl", None)
    if repl is None or repl.focus is None:
        ui.info("当前没有进入任何子 Agent")
        return
    name = repl.focus.name
    repl.focus = None
    ui.info(f"已返回主 Agent（离开 {name}）")


def cmd_send(agent, arg):
    name, _, message = arg.partition(" ")
    if not name or not message.strip():
        ui.error("用法：/send <名字> <指示>")
        return
    sub = agent.subagents.get(name) if agent.subagents else None
    if sub is None:
        ui.error(f"没有名叫 {name} 的子 Agent，/agents 查看")
    elif sub.send(message):
        ui.info(f"已发给 {sub.name}（下一步生效）：{message.strip()}")
    else:
        ui.error(f"{sub.name} 已经结束（{sub.status}），收不到指示")


def cmd_kill(agent, arg):
    name = arg.strip()
    if not name:
        ui.error("用法：/kill <名字|all>")
        return
    if name.lower() == "all":
        n = agent.subagents.kill_all("用户终止") if agent.subagents else 0
        ui.info(f"已终止 {n} 个子 Agent")
        return
    sub = agent.subagents.get(name) if agent.subagents else None
    if sub is None:
        ui.error(f"没有名叫 {name} 的子 Agent，/agents 查看")
    elif sub.kill("用户终止"):
        ui.info(f"正在终止 {sub.name}…（它会在当前步骤结束时停下并回报）")
    else:
        ui.info(f"{sub.name} 已经结束（{sub.status}）")


# 自举自救：快照、回滚

def cmd_snapshot(agent, arg):
    try:
        meta = snapshot.create("manual")
    except Exception as e:
        ui.error(f"快照失败：{e!r}")
        return
    ui.info(f"已快照：{meta['id']}（{meta['files']} 个文件）")


def cmd_rollback(agent, arg):
    target = arg.strip()
    if not target:
        for meta in snapshot.list_all():
            ui.plain(f"{meta['id']}  {meta['created']}  {meta['files']} 个文件  [{meta['tag']}]")
        ui.plain(f"上一份已验证快照：{snapshot.last_good() or '（还没有）'}")
        ui.info("用法：/rollback <id> 恢复（只动 devagent 包，当前进程不受影响，重启后生效）")
        return
    try:
        snapshot.restore(target)
    except Exception as e:
        ui.error(f"恢复失败：{e!r}")
        return
    ui.info(f"已恢复 {target}：当前进程还在用旧模块，重启 devagent 后生效")


# 命令名 → (处理函数, 说明)
COMMANDS = {
    "/help": (cmd_help, "显示所有命令"),
    "/model": (cmd_model, "查看或切换模型，例：/model gpt-4o"),
    "/api": (cmd_api, "切换协议：chat / responses / anthropic"),
    "/usage": (cmd_usage, "查看本次会话的 token 和缓存统计"),
    "/clear": (cmd_clear, "清空对话历史，开始新话题"),
    "/system": (cmd_system, "查看当前的系统提示词"),
    "/plan": (cmd_plan, "计划模式开关：/plan on | /plan off，不带参数则切换"),
    "/swarm": (cmd_swarm, "Swarm 模式开关：/swarm on | /swarm off，不带参数则切换"),
    "/agents": (cmd_agents, "列出所有子 Agent 和进度"),
    "/agent": (cmd_agent, "查看子 Agent 详情并进入它的对话窗口"),
    "/back": (cmd_back, "离开子 Agent 对话窗口，返回主 Agent"),
    "/send": (cmd_send, "给子 Agent 追加指示：/send 名字 指示"),
    "/kill": (cmd_kill, "终止子 Agent：/kill 名字 | /kill all"),
    "/snapshot": (cmd_snapshot, "给 devagent 源码拍一份快照"),
    "/rollback": (cmd_rollback, "列出快照，或 /rollback <id> 恢复"),
    "/exit": (cmd_exit, "退出"),
}


def run_command(agent, line):
    name, _, arg = line.partition(" ")
    if name not in COMMANDS:
        ui.error(f"未知命令 {name}，输入 /help 查看")
        return
    COMMANDS[name][0](agent, arg.strip())
