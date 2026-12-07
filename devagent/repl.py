"""交互模式：输入框常驻在终端最底部，对话内容打印在它上方。布局参考 opencode：

    ┃  输入内容…                                   ← 深色底的输入框，左边一条主色竖条
    ┃  chat · gemini-3.8-flash                     ← 框内第二行：协议和模型
     ⠋ 思考中 3s · ctrl+c 中断              上下文 2.7k · 目录   ← 框下状态行

- 用 prompt_toolkit 的 Application，但不开全屏：打印过的内容留在终端自己的滚动区，鼠标滚轮、选中复制照常可用。
- Agent 在后台线程里跑，主线程一直负责输入框，所以模型思考时也能看计时、中断、提前打下一句。
- 后台线程的打印经过 patch_stdout 转发，出现在输入框上方，不会把输入框冲乱。
"""
import ctypes
import threading
import time
from contextlib import contextmanager

from prompt_toolkit.application import Application
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window, WindowAlign
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import AfterInput, AppendAutoSuggestion, ConditionalProcessor
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from rich.text import Text

from devagent import clipboard, ui
from devagent.commands import COMMANDS, run_command
from devagent.config import HOME_DIR

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
EXIT_WINDOW = 2.0  # 两次 Ctrl+C 间隔在这个秒数内才退出，防止误触

STYLE = Style.from_dict({
    "box": f"bg:{ui.BG_ELEMENT} {ui.TEXT}",
    "bar": f"bg:{ui.BG_ELEMENT} {ui.PRIMARY}",
    "bar.ask": f"bg:{ui.BG_ELEMENT} {ui.ORANGE}",
    "meta": f"bg:{ui.BG_ELEMENT} {ui.MUTED}",
    "meta.mode": f"bg:{ui.BG_ELEMENT} {ui.PRIMARY} bold",
    "placeholder": f"bg:{ui.BG_ELEMENT} {ui.BORDER}",
    "auto-suggestion": ui.BORDER,
    "status": ui.MUTED,
    "status.key": f"{ui.TEXT} bold",
    "status.busy": ui.PRIMARY,
    "status.warn": f"{ui.ORANGE} bold",
    "panel": ui.MUTED,
    "panel.name": f"{ui.CYAN} bold",
    "panel.label": ui.BORDER,
    "focus.bar": f"bg:{ui.BG_ELEMENT} {ui.CYAN} bold",
    "completion-menu": f"bg:{ui.BG_PANEL} {ui.TEXT}",
    "completion-menu.completion.current": f"bg:{ui.BG_ELEMENT} {ui.PRIMARY} bold",
    "completion-menu.meta.completion": f"bg:{ui.BG_PANEL} {ui.MUTED}",
    "completion-menu.meta.completion.current": f"bg:{ui.BG_ELEMENT} {ui.TEXT}",
    "scrollbar.background": f"bg:{ui.BG_PANEL}",
    "scrollbar.button": f"bg:{ui.BORDER}",
})


class CommandCompleter(Completer):
    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text:
            for name, (_, desc) in COMMANDS.items():
                if name.startswith(text):
                    yield Completion(name, start_position=-len(text), display_meta=desc)


class Repl:
    def __init__(self, agent, run_one):
        self.agent, self.run_one = agent, run_one
        self.worker = None          # 正在跑任务的后台线程
        self.worker_done = None     # 上面那个线程结束时置位。判断忙不忙看它，不看 is_alive（原因见 start_task）
        self.busy_since = None      # 不为 None 时，状态行显示转圈和计时
        self.pending_ask = None     # 扩展在等用户回答 y/N 时：(Event, 存答案的 dict)
        self.last_ctrl_c = 0.0      # 上一次在空闲时按 Ctrl+C 的时间，用来判断"连按两次退出"
        self.focus = None           # 不为 None 时，输入的文字发给这个后台子 Agent（/agent <名字> 进入）
        self.wake_rounds = 0        # 自动续轮次数，防止子 Agent 反复汇报把终端刷爆
        self.waking = False         # 观察线程正在唤醒主 Agent，防止同一份汇报唤醒两次
        self.start_lock = threading.Lock()  # 观察线程和用户可能同时发起新任务，串行化
        agent.repl = self           # 斜杠命令（/agents、/agent）要读焦点状态
        self.stream = agent.stream_sink  # ui.Stream：正在生成的回答显示在输入框上方

        # 历史文件写不进去时 append_to_history 会抛异常，输入框就不会清空；不依赖入口是否建过目录
        HOME_DIR.mkdir(parents=True, exist_ok=True)
        self.buffer = Buffer(multiline=True, history=FileHistory(str(HOME_DIR / "history")),
                             completer=CommandCompleter(), complete_while_typing=True,
                             auto_suggest=AutoSuggestFromHistory(), accept_handler=self.on_accept)
        self.app = Application(layout=self.build_layout(), key_bindings=merge_key_bindings([load_key_bindings(), self.keys()]),
                               style=STYLE, full_screen=False, refresh_interval=0.15, erase_when_done=True)

        # 交互模式下，转圈和确认都改走输入框；rich 的 Live 和 input() 会和输入框抢终端
        ui.thinking = self.thinking
        ui.confirm = self.ask

    def busy(self):
        return self.worker_done is not None and not self.worker_done.is_set()

    # ---------- 布局 ----------

    def build_layout(self):
        def with_bar(content):
            bar = FormattedTextControl(lambda: [("class:bar.ask" if self.pending_ask else "class:bar", "┃ ")])
            return VSplit([Window(bar, width=3, dont_extend_width=True, style="class:box"), content])

        # 没输入内容时，在光标后面显示灰色提示（和 PromptSession 的 placeholder 一样的做法）
        placeholder = ConditionalProcessor(AfterInput(lambda: self.placeholder_text(), style="class:placeholder"),
                                           filter=Condition(lambda: not self.buffer.text))
        input_row = Window(BufferControl(self.buffer, input_processors=[placeholder, AppendAutoSuggestion()]),
                           height=Dimension(min=1, max=10), wrap_lines=True, dont_extend_height=True, style="class:box")
        blank = lambda: Window(height=1, style="class:box")
        box = HSplit([
            with_bar(blank()),
            with_bar(input_row),
            with_bar(Window(FormattedTextControl(self.meta_text), height=1, style="class:box")),
            with_bar(blank()),
        ])
        # 补全菜单排在输入框上方（而不是浮在光标下面），不会挡住状态行
        menu = ConditionalContainer(CompletionsMenu(max_height=8), filter=Condition(lambda: self.buffer.complete_state is not None))
        panel = ConditionalContainer(Window(FormattedTextControl(self.panel_text), height=Dimension(min=1, max=4)),
                                     filter=Condition(self.has_agents))
        status = VSplit([Window(FormattedTextControl(self.status_left), height=1),
                         Window(FormattedTextControl(self.status_right), height=1, align=WindowAlign.RIGHT)])
        # 正在生成的回答（见 ui.Stream）：生成完才打印到滚动区，生成中显示在这里
        live = ConditionalContainer(Window(FormattedTextControl(self.live_text), dont_extend_height=True),
                                    filter=Condition(lambda: self.stream is not None and self.stream.active))
        return Layout(HSplit([menu, live, panel, box, status]), focused_element=input_row)

    def live_text(self):
        width = self.app.output.get_size().columns - 1
        return ANSI(self.stream.live(width))

    def has_agents(self):
        return bool(self.agent.subagents and self.agent.subagents.active())

    def panel_text(self):
        """输入框上方常驻的小面板：运行中的子 Agent 一行一个，显示步数、耗时和正在执行的命令。"""
        rows = []
        active = self.agent.subagents.active()
        for s in active[:3]:
            frame = SPINNER[int(time.monotonic() * 10) % len(SPINNER)]
            rows.append(("class:panel", f"  {frame} "))
            rows.append(("class:panel.name", f"{s.name} "))
            rows.append(("class:panel", f"{s.step_text()} · {s.elapsed():.0f}s"))
            if s.last_action:
                rows.append(("class:panel", f" · {s.last_action[:52]}"))
            rows.append(("class:panel", chr(10)))
        extra = len(active) - 3
        if extra > 0:
            rows.append(("class:panel", f"  … 还有 {extra} 个（/agents 查看）" + chr(10)))
        return rows

    def placeholder_text(self):
        if self.focus is not None:
            if self.focus.status in ("完成", "出错", "已终止"):
                return f"子 Agent {self.focus.name} 已{self.focus.status}，/back 返回主 Agent"
            return f"发给子 Agent {self.focus.name}（/back 返回主 Agent）"
        if self.pending_ask:
            return "输入 y 确认，其他任意内容拒绝"
        if self.busy():
            return "可以先输入下一句，任务结束后再发送"
        return '问点什么，例如 "当前目录有哪些文件"'

    def meta_text(self):
        a = self.agent
        rows = [("class:meta.mode", a.config["api"]), ("class:meta", f" · {a.config['model']}")]
        if a.config.get("effort"):
            rows.append(("class:meta", f" · {a.config['effort']}"))
        if self.focus is not None:
            rows += [("class:meta", " · "), ("class:focus.bar", f" ⇢ {self.focus.name} ")]
        return rows

    def status_left(self):
        if self.time_to_exit():
            return [("class:status.warn", " 再按一次 Ctrl+C 退出")]
        if self.busy_since is not None:
            frame = SPINNER[int(time.monotonic() * 10) % len(SPINNER)]
            return [("class:status.busy", f" {frame} 思考中 {time.monotonic() - self.busy_since:.0f}s"),
                    ("class:status", " · "), ("class:status.key", "ctrl+c"), ("class:status", " 中断")]
        if self.busy():
            return [("class:status.busy", " ● 执行命令中"), ("class:status", " · "), ("class:status.key", "ctrl+c"),
                    ("class:status", " 中断")]
        if self.has_agents():
            n = len(self.agent.subagents.active())
            return [("class:status.busy", f" ● 子 Agent {n} 个运行中"), ("class:status", " · "),
                    ("class:status.key", "/agents"), ("class:status", " 查看 · "),
                    ("class:status.key", "/kill all"), ("class:status", " 终止")]
        return [("class:status", " "), ("class:status.key", "enter"), ("class:status", " 发送 · "),
                ("class:status.key", "\\ enter"), ("class:status", " 换行 · "),
                ("class:status.key", "/"), ("class:status", " 命令")]

    def status_right(self):
        return [("class:status", f"上下文 {ui.k(self.agent.context_tokens)} · {self.agent.cwd.name or self.agent.cwd} ")]

    def time_to_exit(self):
        return time.monotonic() - self.last_ctrl_c < EXIT_WINDOW

    # ---------- 按键 ----------

    def keys(self):
        kb = KeyBindings()

        @kb.add("enter")
        def _(event):
            buffer = event.current_buffer
            # 补全菜单开着时，回车是"选中"（没用方向键挑过就选第一项），不是发送
            state = buffer.complete_state
            if state and state.completions:
                buffer.apply_completion(state.current_completion or state.completions[0])
            # 行尾的 \ 加回车表示换行，方便输入多行任务
            elif buffer.document.text_before_cursor.endswith("\\"):
                buffer.delete_before_cursor()
                buffer.insert_text("\n")
            else:
                buffer.validate_and_handle()

        @kb.add("c-c")
        def _(event):
            # 优先级：拒绝确认 > 中断任务 > 清空输入框 > 连按两次退出
            if self.pending_ask:
                self.answer_ask("n")
            elif self.busy():
                self.interrupt()
            elif self.buffer.text:
                self.buffer.reset()
            elif self.time_to_exit():
                event.app.exit()
            else:
                self.last_ctrl_c = time.monotonic()

        @kb.add("escape", "v")
        def _(event):
            """Alt+V：把剪贴板里的图片粘进输入框。存成临时 PNG，插入 [image: 路径]，
            发送时 agent.parse_user_content 会读成图片块，三种协议各自翻译。"""
            path = clipboard.image_from_clipboard()
            if not path:
                ui.error("剪贴板里没有图片（或没有安装 Pillow）")
                return
            event.current_buffer.insert_text(f"[image: {path}] ")
            ui.info(f"已粘贴图片：{path}")

        @kb.add("c-o")
        def _(event):
            ui.show_thinking()  # 上一次的完整思考内容

        @kb.add("c-d")
        def _(event):
            if not self.buffer.text:
                event.app.exit()

        return kb

    # ---------- 输入处理 ----------

    def on_accept(self, buffer):
        text = buffer.text.strip()
        if self.pending_ask:
            self.answer_ask(text)
        elif not text:
            pass
        elif self.focus is not None and not text.startswith("/"):
            # 进入子 Agent 的"对话窗口"后，普通文字直接发给它，主 Agent 不参与
            sub = self.focus
            if sub.send(text):
                ui.info(f"已发给 {sub.name}（下一步生效）：{text}", label="")
            else:
                ui.error(f"{sub.name} 已经结束（{sub.status}），/back 返回主 Agent")
                self.focus = None
            self.app.invalidate()
        elif self.busy():
            return True  # 任务还没结束，保留输入框里的内容，不用重打
        elif text.startswith("/"):
            ui.user(text)
            try:
                run_command(self.agent, text)
            except SystemExit:
                self.app.exit()
            except Exception as e:
                ui.error(f"命令出错：{e!r}")
        else:
            ui.user(text)
            self.start_task(text)
        return False  # 清空输入框

    def start_task(self, text):
        """在后台线程里跑一个任务。结束标记用 Event 而不是 Thread.is_alive()：
        这个线程是在 join(0.1)（见 agent.wait_interruptibly）里被 Ctrl+C 打断的，
        CPython 的线程状态锁会留下错误结果，之后 is_alive() 可能对着还在跑的线程返回 False。"""
        done = threading.Event()
        with self.start_lock:
            if self.busy():
                return  # 观察线程和用户撞车时，让先到的那一轮跑；剩下的一句话在输入框里等
            self.worker_done = done

        def target():
            try:
                self.run_rounds(text)
            finally:
                done.set()

        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()

    def run_rounds(self, text):
        """跑一轮任务；如果后台子 Agent 的汇报在回合结束后才到，自动续一轮交回模型。
        更晚到的汇报由 watch 观察线程负责唤醒（对应 Antigravity 的 Stop Hook 防丢失唤醒）。"""
        self.wake_rounds = 0
        current = text
        while True:
            self.run_one(self.agent, current)
            if self.agent.max_steps is not None or not self.agent.pending_reports():
                return
            if self.wake_rounds >= 8:
                ui.info("子 Agent 还有未送达的汇报，直接输入任意内容继续")
                return
            self.wake_rounds += 1
            ui.info("收到后台子 Agent 汇报，自动继续本轮", label="")
            current = None  # 不追加用户消息，只投递汇报

    def watch(self):
        """常驻观察线程：主 Agent 空闲时，后台子 Agent 的汇报一到就自动开一轮。

        没有它会出现"丢失唤醒"：主 Agent 的回合结束时 worker 还在跑，汇报落进收件箱，
        但没有任何人叫醒父会话，用户得随便说一句话才能看到结果。
        （Antigravity 用 Stop Hook 在休眠前复查黑板；我们这边没有休眠，改成空闲时轮询内存里的收件箱。）"""
        while True:
            time.sleep(0.4)
            subs = self.agent.subagents
            if not subs or not subs.has_pending() or self.waking or self.busy():
                continue
            self.waking = True
            try:
                if not self.busy() and subs.has_pending():
                    ui.info("后台子 Agent 汇报到了，自动继续本轮", label="")
                    self.start_task(None)
            finally:
                self.waking = False
            time.sleep(0.4)  # 让刚启动的任务先占住 busy，别在同一份汇报上再唤醒一次

    def interrupt(self):
        """往后台线程里抛 KeyboardInterrupt。它要等线程回到 Python 代码时才生效，
        所以模型请求、bash 命令、MCP 调用都改成了每 0.1 秒醒一次的等法（见 agent.wait_interruptibly）。"""
        ident = self.worker.ident if self.worker is not None else None
        if ident is None:
            return
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), ctypes.py_object(KeyboardInterrupt))
        ui.info("正在中断…" + ("（后台子 Agent 仍在运行，/kill all 可全部终止）" if self.has_agents() else ""))

    # ---------- 给 ui 用的两个钩子（在后台线程里被调用） ----------

    @contextmanager
    def thinking(self):
        self.busy_since = time.monotonic()
        try:
            yield
        finally:
            self.busy_since = None
            self.app.invalidate()

    def ask(self, question):
        """扩展（如危险命令确认）要用户回答 y/N：把问题打印出来，等用户在输入框里回答。
        一次只问一个（ui.CONFIRM_LOCK）：swarm 的多个 worker 可能同时要确认，两个提示会抢同一行输入。
        每 0.1 秒回一次 Python，Ctrl+C 塞进来的 KeyboardInterrupt 才能马上生效。"""
        with ui.CONFIRM_LOCK:
            ui.console.print(Text(f"\n{' ' * ui.INDENT}{question} [y/N]", f"bold {ui.ORANGE}"))
            done, box = threading.Event(), {}
            pending = (done, box)
            self.pending_ask = pending
            self.app.invalidate()
            try:
                while not done.wait(0.1):
                    pass
            finally:
                if self.pending_ask is pending:
                    self.pending_ask = None
            return box.get("answer", False)

    def answer_ask(self, text):
        done, box = self.pending_ask
        self.pending_ask = None
        box["answer"] = text.strip().lower() == "y"
        done.set()

    def run(self):
        threading.Thread(target=self.watch, daemon=True, name="subagent-watch").start()
        with patch_stdout(raw=True):
            self.app.run()
