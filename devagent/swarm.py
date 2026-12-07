"""Swarm 模式：把任务拆给多个后台子 Agent 并行做。

派发默认是**后台**的（和 opencode / Crush 一致）：swarm 立刻返回，子 Agent 继续跑，
完成时汇报自动塞回主 Agent 的对话里。主 Agent 随时可以：

    agent_status          看所有子 Agent 在做什么
    agent_send(name, ...) 给某个子 Agent 追加指示（下一步生效，不打断裂在跑的那一步）
    agent_kill(name)      强制终止（也可以 kill all）

人在终端里也有同样的入口：/agents 列出，/agent <名字> 进入它的对话窗口，/kill <名字|all> 终止。

线程和中断的三个细节：
- 确认提示：几个 worker 可能同时要求确认，终端只有一个。所有确认都走 ui.CONFIRM_LOCK，排队一个一个问。
- Ctrl+C：主 Agent 被中断时，后台子 Agent **不停**（和 opencode 一样），它们跑完照常汇报；
  要一起停就 /kill all。
- 步数：子 Agent 和主 Agent 用同一个上限（交互模式不限，无人值守 90 步），不再固定 30。

前台模式（wait=true）只给无人值守用：单任务 / 管道里没有输入框，没法在后台接管，
只能阻塞等完拿看板。
"""
from devagent import ui
from devagent.subagents import format_report

MAX_WORKERS = 8          # 一次最多几个 worker，防止模型一口气开几十个把网关打爆

SWARM_TOOL = {
    "name": "swarm",
    "description": ("派发后台子 Agent 并行干活。立刻返回，不阻塞；每个 worker 完成时，汇报会自动出现在对话里。"
                    "之后可以用 agent_status 看进度、agent_send 追加指示、agent_kill 终止。"),
    "parameters": {
        "type": "object",
        "properties": {
            "workers": {
                "type": "array",
                "description": "要并行跑的 worker，每项有 name（短名字，用于看板和后续指令）和 brief（任务说明）",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "worker 的名字，例如 auth-reader，必须唯一"},
                        "brief": {"type": "string", "description": "这个 worker 负责什么、要交什么、怎样算完成"},
                    },
                    "required": ["name", "brief"],
                },
            },
            "verifier": {
                "type": "string",
                "description": ("可选。所有 worker 完成后，由一个检查者按这段说明检查它们的汇报，"
                                "例如要交叉验证的结论、要对照的验收标准"),
            },
            "wait": {
                "type": "boolean",
                "description": "可选。true 表示阻塞等所有 worker 结束再返回（无人值守时自动为 true）",
            },
        },
        "required": ["workers"],
    },
}

STATUS_TOOL = {
    "name": "agent_status",
    "description": "查看后台子 Agent 的状态：谁在跑、跑到第几步、正在执行什么命令、谁已经结束。",
    "parameters": {"type": "object", "properties": {}},
}

SEND_TOOL = {
    "name": "agent_send",
    "description": ("给一个后台子 Agent 追加指示（纠偏、补要求）。它在下一步开始时收到，正在跑的那一步不会被打断。"
                    "已经结束的子 Agent 收不到，会返回失败。"),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "子 Agent 的名字"},
            "message": {"type": "string", "description": "要追加的指示，写清要它改什么"},
        },
        "required": ["name", "message"],
    },
}

KILL_TOOL = {
    "name": "agent_kill",
    "description": "强制终止一个后台子 Agent（name 写 all 表示全部终止）。终止后它会回一条已终止的汇报。",
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "子 Agent 的名字，或 all"},
            "reason": {"type": "string", "description": "可选。终止原因，会写进汇报"},
        },
        "required": ["name"],
    },
}

PROMPT_SECTION = """# Swarm 模式（可以开后台子 Agent 并行干活）
你现在有 swarm 工具，它开着。用法：
- 什么时候该拆：任务里有几个互不依赖的部分（同时读几个模块、同时调研几种方案、分别写不同文件），
  或者每个部分都很耗步数。有先后依赖的步骤不要拆，自己顺序做。一个文件只交给一个 worker，避免互相覆盖。
- brief 怎么写：写清楚负责什么、要读/改哪些文件、要交出什么（具体文件路径或结论格式）、怎样算完成。
  worker 看不到你的对话，brief 里必须自带全部背景，不要用"上面说的"这类指代。
- 派发是后台的：swarm 立刻返回 worker 名字，它们跑完会把汇报自动发给你。**不要睡眠、不要轮询**，
  你可以继续做不冲突的活，或者简单告诉用户派了什么就结束这一轮。
- 中途管理：agent_status 看进度；发现某个 worker 跑偏了用 agent_send 追加指示（下一步生效）；
  南辕北辙又救不回来的用 agent_kill 终止。
- 可选 verifier：所有 worker 完成后由一个检查者核对汇报，结论会随看板一起回来。
- 无人值守（单任务、管道输入）时会自动变成前台等待，直接返回看板，不需要你处理汇报。"""

WORKER_SECTION = """# 你是子 Agent
你由主 Agent 派发，只负责下面这一件事。你看不到主 Agent 的对话，也不要开新的子 Agent。
干活方式和其他任务一样：用 bash 一步步做，做完用文字给出汇报（改了什么、验证结果、还没做什么）。
主 Agent 可能在你工作的过程中发来追加指示，收到后以最新的指示为准。"""


def parse_workers(args):
    workers = args.get("workers")
    if not isinstance(workers, list) or not workers:
        return None, None, "workers 必须是非空数组"
    if len(workers) > MAX_WORKERS:
        return None, None, f"一次最多 {MAX_WORKERS} 个 worker，收到 {len(workers)} 个，请合并一些任务"
    names, briefs = set(), []
    for item in workers:
        if not isinstance(item, dict):
            return None, None, "workers 的每一项必须是 {name, brief} 对象"
        name = str(item.get("name") or "").strip()
        brief = str(item.get("brief") or "").strip()
        if not name or not brief:
            return None, None, "每个 worker 都要有 name 和 brief"
        if name in names:
            return None, None, f"worker 名字重复：{name}"
        names.add(name)
        briefs.append((name, brief))
    verifier = args.get("verifier")
    verifier = verifier.strip() if isinstance(verifier, str) else None
    return briefs, verifier or None, None


def make_child(agent, label, extra_system, max_steps, sub):
    """子 Agent：同一配置、同一目录、全新对话；不能再开子 Agent，不画转圈。
    扩展照常加载（危险命令确认、输出截断、上下文压缩对它同样生效），只是不触发 before_agent_start，
    这样它的系统提示词由这里拼（基础提示词 + worker 说明），不会被别的扩展改乱。"""
    from devagent.agent import Agent

    child = Agent(dict(agent.config), agent.cwd)
    child.is_worker = True
    child.label = label
    child.max_steps = max_steps
    child.system_extra = extra_system
    child.no_hooks = True           # 不触发 before_agent_start，system 由 system_extra 决定
    child.cancel_event = sub.kill_event  # /kill 或 agent_kill 置位后，下一步直接退出
    child.inbox = sub.inbox         # 追加指示直接进它的收件箱
    child.plan_mode = agent.plan_mode    # 主 Agent 在计划模式下时，worker 也只能只读
    child.mcp = agent.mcp           # 共享已启动的 MCP 连接，不重复拉起 Server（请求按 id 分发的，可以并发）
    child.subagents = None          # 不能再开子 Agent
    child.trace_sink = sub.record   # 每一步在做什么，记进侧栏
    child.step_sink = sub.set_step  # 侧栏显示跑到第几步
    child.load_extensions()         # 和主 Agent 一样加载扩展：危险命令确认、输出截断、上下文压缩都要生效
    return child


def spawn(agent, name, brief, extra_system, depends_on=None):
    """派发一个后台子 Agent，步数上限跟着主 Agent（None 表示不限）。"""
    sub = agent.subagents.spawn(name, brief, agent.max_steps, depends_on=depends_on)
    agent.subagents.start(
        sub,
        lambda s: make_child(agent, f"{s.name}", extra_system, s.max_steps, s),
        lambda child, s: child.run_task(s.brief),
    )
    return sub


def run(agent, args):
    """执行一次 swarm 调用。后台模式立刻返回；前台模式等完所有子 Agent 再返回看板。"""
    if agent.subagents is None:
        return "子 Agent 不能再派发子 Agent"
    workers, verifier, error = parse_workers(args)
    if error:
        return f"swarm 参数有误：{error}"

    subs = [spawn(agent, name, brief, WORKER_SECTION) for name, brief in workers]
    total = len(subs)
    ui.info(f"swarm：派出 {total} 个后台 worker" + ("，完成后由 verifier 检查" if verifier else ""))
    for s in subs:
        ui.info(f"{s.name} 已启动，{s.step_text()}", label="")

    if verifier:
        sub = agent.subagents.spawn("verifier", verifier, agent.max_steps, depends_on=subs)
        agent.subagents.start(
            sub,
            lambda s: make_child(agent, "verifier", WORKER_SECTION, s.max_steps, s),
            lambda child, s: run_verifier(child, s, subs, verifier),
        )
        subs.append(sub)

    wait = args.get("wait")
    if wait is None:
        wait = not agent.interactive  # 无人值守（单任务 / 管道）没有输入框接管后台
    if not wait:
        names = "、".join(s.name for s in subs)
        return (f"已派出 {len(subs)} 个后台子 Agent：{names}。\n"
                f"它们完成时汇报会自动发给你；不要睡眠或轮询。可以继续做不冲突的工作，"
                f"或先告诉用户派了什么然后结束这一轮。需要时用 agent_status 看进度、"
                f"agent_send 追加指示、agent_kill 终止。")

    # 前台：阻塞等完（Ctrl+C 时把所有子 Agent 一起停掉）
    try:
        agent.subagents.wait(subs)
    except BaseException:
        agent.subagents.kill_all("主 Agent 被中断")
        raise
    return "\n".join(format_report(s) for s in subs) + "\n"


def run_verifier(child, sub, workers, brief):
    """verifier 等所有 worker 结束后再跑，输入是它们的汇报。"""
    child.note("note", "等待 worker 结束")
    for s in workers:
        while not s.done.is_set():
            s.done.wait(0.1)
    sub.status = "运行中"
    board = "\n\n".join(f"## {s.name}（{s.status}）\n{s.answer or s.error}" for s in workers)
    task = (f"以下是其他 worker 的汇报（共享看板）。请按下面的检查说明核对它们，"
            f"指出问题、遗漏和结论不一致的地方，最后给出你的判断。\n\n"
            f"# 检查说明\n{brief}\n\n{board}")
    return child.run_task(task)
