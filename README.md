# DevAgent

只内置一个 `bash` 工具、能自举扩展的极简命令行 Coding Agent（Python）。设计参考 [Pi](https://github.com/badlogic/pi-mono)。

- **能力自举**：模型需要的新能力，自己写成脚本存进 `tools/`，之后的任务会在系统提示词里看到这些脚本，直接复用。
- **行为自举**：需要改变自身行为时（比如禁止某类命令），模型自己写一个扩展存进 `extensions/`，挂到生命周期钩子上，下一个任务开始时自动加载。

工具和扩展分两级：`~/.devagent/` 下的全局生效，当前目录 `.devagent/` 下的只对当前项目生效。系统提示词要求模型默认写全局，只有规则明显只属于当前项目时才写项目目录；`/extensions` 列出已加载的扩展和它们来自哪一级（内置 / 全局 / 项目）。

## 架构

```
boot.py                 启动器：import 之前先自检，起不来就用上一份已验证快照恢复
      │
cli.py / repl.py        命令行入口；常驻底部输入框，Agent 在后台线程运行，可随时 Ctrl+C 中断
      │
agent.py                agent loop + 事件总线 + 扩展加载 + 工具分发（bash / MCP / swarm）
      │
      ├── providers.py  内部消息格式 ↔ OpenAI Chat / OpenAI Responses / Anthropic Messages
      ├── bash.py       唯一的内置工具：Git Bash / bash，可中断，超时后结束整个进程树
      ├── mcp.py        零依赖的 MCP 客户端（JSON-RPC 2.0 over Stdio）
      ├── prompt.py     系统提示词：环境、已有工具、技能清单、扩展写法、当前目录的 AGENTS.md / CLAUDE.md
      ├── skills.py     读取 ~/.devagent/skills 和 .devagent/skills 下的 SKILL.md（只解析 frontmatter）
      ├── extensions/   内置扩展：危险命令确认、长输出截断、上下文压缩
      ├── plan.py       计划模式的命令白名单检查
      ├── swarm.py      Swarm 模式：派发后台子 Agent + 管理工具
      ├── subagents.py  后台子 Agent 注册表：状态、轨迹、追加指示、强制终止、汇报回收
      ├── snapshot.py   自举自救：任务前后快照 + 子进程自检 + 自动回滚
      ├── session.py    会话落盘：每个会话一个 id，/resume 找回
      ├── clipboard.py  Alt+V 读取剪贴板图片
      └── ui.py         rich 渲染 + 流式输出（思考内容折叠）
```

### 多协议适配

对话历史统一存成内部格式，每种协议各写一个适配器，负责请求转换和 usage 归一化（input / output / cache_read / cache_write）。所以中途用 `/api` 切换协议、用 `/model` 切换模型时，历史不会丢。

Anthropic 协议会手动设置 `cache_control` 断点：静态的系统提示词放在前面，动态内容放在后面。实测一个 14 步的长任务（逐个读 9 个源文件），整体缓存命中率 88%，后半程单步 97%～99%。

### 生命周期钩子

| 事件 | 时机 | 返回值 |
|---|---|---|
| `session_start` | 启动时一次 | — |
| `before_agent_start(system)` | 每个任务开始 | 新的系统提示词 |
| `turn_start(step)` | 每次调用模型前 | — |
| `tool_call(None, call)` | 执行工具前 | 字符串表示拦截，作为拒绝原因返回给模型 |
| `tool_result(output, call)` | 执行工具后 | 新的工具输出 |
| `agent_end(answer)` | 任务结束 | — |

同一事件上的函数按加载顺序链式执行：返回值不是 `None` 就替换掉当前值，再传给下一个。每个任务开始时都会重新加载扩展，所以模型新写的扩展不用重启就能生效。扩展就是一个定义了 `register(agent)` 的 Python 文件：

```python
def register(agent):
    def block_curl(_, call):
        if "curl" in call["args"].get("command", ""):
            return "禁止使用 curl"
    agent.on("tool_call", block_curl)
```

内置的三个扩展都是这样实现的：

- `permission_gate`：危险命令（`rm -rf`、`sudo`、`git push` 等）先请用户确认，拒绝则拦截
- `output_limit`：工具输出超过 4000 字符时截断
- `compact`：上下文超过阈值时，总结较早的消息（保留最近几条原文，切点不落在工具结果上），原文存档到 `.devagent/history/`，摘要里写明存档路径

### Skills（技能）

一个 skill 是 `<目录>/<名字>/SKILL.md`：开头是 `---` 包起来的 frontmatter，至少有 `name` 和 `description`，后面是正文。全局的放 `~/.devagent/skills/`，项目的放当前目录的 `.devagent/skills/`，同名时项目的生效。

```markdown
---
name: release
description: 打版本号、改 CHANGELOG、发测试包
---
# 步骤
1. 改 pyproject.toml 的 version
...
```

系统提示词里只列每个 skill 的 name、description 和 SKILL.md 路径，正文不加载，模型判断任务和某个描述相符时再用 bash 读那个文件。格式不对（没有 frontmatter、缺 name / description）的文件跳过并打一行警告，不影响运行。

### MCP 客户端

`mcp.py` 不依赖第三方库：用子进程管道收发 JSON-RPC 2.0 消息，完成 `initialize` 握手、`tools/list`、`tools/call`。请求按 id 登记，由后台读线程配对响应。多个 Server 的工具合并后交给模型，调用时按工具名路由；工具重名时加上 Server 前缀。

### 可中断

Ctrl+C 通过向工作线程注入 `KeyboardInterrupt` 实现，但线程阻塞在网络或子进程的 C 调用里时收不到。所以模型请求、bash 子进程、MCP 调用都改成了 0.1 秒一次的短超时等待：模型请求放到 daemon 线程里跑，外面循环 `join(0.1)`；子进程用 `communicate(timeout=0.1)`；MCP 用 `event.wait(0.1)`。这样无论在等什么，都能在 1 秒内停下。结束 bash 时，Windows 上用 `taskkill /T` 结束整个进程树，不留残留进程。

## 安装与运行

需要 Python 3.10+。Windows 上需要安装 Git Bash。

```bash
pip install -e .
devagent                     # 交互模式
devagent "统计当前目录下 Python 文件的总行数"   # 单次任务
```

配置优先级：环境变量 > `~/.devagent/config.json` > 默认值。

```bash
export DEVAGENT_API=anthropic          # chat / responses / anthropic
export DEVAGENT_MODEL=claude-sonnet-4-5
export DEVAGENT_BASE_URL=https://api.anthropic.com
export DEVAGENT_API_KEY=...
export DEVAGENT_EFFORT=high             # 可选：none / low / medium / high / xhigh / max
```

思考强度也可以在交互模式里用 `/effort <档位>` 随时调整，`/effort default` 恢复为不发（用模型默认值）。各协议自动映射：chat 发 `reasoning_effort`，responses 发 `reasoning.effort`，anthropic 发 `output_config.effort`（Anthropic 新模型关不掉思考，`none` 按 `low` 发）。网关或模型不认识这个参数（返回 400 / 422）时，自动去掉它重发一次并提示，之后按模型默认值继续。

MCP Server 写在 `~/.devagent/config.json` 里（仓库自带一个示范 Server，提供 `calculate`、`get_system_time` 两个工具）：

```json
{
  "mcp_servers": {
    "demo": { "command": "python", "args": ["-m", "devagent.demo_server"] }
  }
}
```

交互模式下的命令：`/help`、`/model`、`/api`、`/effort`、`/usage`、`/clear`、`/session`、`/resume`、`/system`、`/plan`、`/swarm`、`/agents`、`/agent`、`/back`、`/send`、`/kill`、`/snapshot`、`/rollback`、`/exit`。

### 计划模式

`/plan on`、`/plan off`，只输入 `/plan` 则切换。开启后系统提示词要求模型只调研、最后输出编号计划，
`bash` 只放行只读命令（`ls`、`cat`、`grep`、`rg`、`find`、`git status / diff / log / show` 等），管道、`;`、`&&` 连接的每一段都要在白名单里；
引号外的 `< > ( )`（重定向、进程替换、子 shell）、命令替换、`find -exec`、`rg --pre`、`git --ext-diff` 这类会写文件或执行外部程序的写法一律拦截。
被拦的命令不执行，原因作为工具结果交给模型。

> 白名单只用来防误操作，不是安全边界：shell 语法太多，真要隔离应该用沙箱（只读文件系统、禁网）。

### 后台子 Agent（swarm）

`/swarm on` 之后，主 Agent 多出四个工具：

| 工具 | 作用 |
|---|---|
| `swarm` | 派发 1～8 个后台 worker，可带一个 verifier；立刻返回，不阻塞 |
| `agent_status` | 谁在跑、跑到第几步、正在执行什么命令 |
| `agent_send` | 给某个子 Agent 追加指示，下一步生效（正在跑的那一步不打断） |
| `agent_kill` | 强制终止一个或全部 |

子 Agent 是普通 Agent：独立对话历史、独立 provider，看不到父会话，只能看到 brief；危险命令确认、输出截断、
上下文压缩照常生效；不能再开子 Agent。步数上限跟主 Agent 一致——交互模式不限（人就是监督者），无人值守 90 步。

子 Agent 完成时，汇报作为一条 user 消息插回主会话。主任务已经结束时，输入框会**自动续一轮**把汇报交给模型；
再晚到的汇报由常驻观察线程叫醒（对应 Antigravity `/swarm` 用 Stop Hook 解决的"丢失唤醒"问题）。

人在终端里：

- 输入框上方常驻面板显示运行中的子 Agent：名字、第几步、耗时、正在执行的命令
- `/agents` 列出全部；`/agent <名字>` 查看详情并**进入它的对话窗口**，之后输入的文字直接发给它；`/back` 返回
- `/kill <名字|all>` 强制终止。Ctrl+C 只中断主任务，后台子 Agent 继续跑完再汇报
- 无人值守（单任务 / 管道）自动用前台模式：阻塞等完，把汇报拼成看板返回

### 自举自救

改自己最容易出的事故是"改完起不来，下次启动直接崩"。三层防护：

1. **任务前快照**：每个任务开始前把 `devagent/` 包复制到 `~/.devagent/snapshots/<时间>-task`，最多留 20 份
2. **任务后自检**：在独立子进程里 import 一遍所有模块（测的是改完的文件，不是当前进程里的缓存）；失败且源码确实
   变过，自动回滚到任务开始前的状态，并把错误输出给用户
3. **启动自检**：`devagent` 的入口是 `boot.py` 而不是 `cli.py`，它在 import 之前先自检；起不来就用
   `~/.devagent/snapshots/last_good` 恢复再启动

因为 Python 的模块在启动时就加载完了，**改坏不会影响当前会话**，所以 `/rollback` 在会话里就能把文件救回来，
重启即可。快照只覆盖 devagent 包本身；git 仍然是最外层的兜底。

```bash
devagent --rollback          # 列出快照
devagent --rollback <id>     # 恢复指定快照
devagent --self-check        # 只自检
devagent --no-recover        # 自检失败时不要自动回滚（调试用）
```

### 流式输出与思考折叠

交互模式下主 Agent 的回答流式显示（Chat 协议）：正在生成的回答放在输入框上方的活动区域里，每次刷新都按 Markdown
重新渲染；这一次模型调用结束后，再整段打印到终端滚动区。不直接边收边写 stdout：输入框接管 stdout 后要攒到换行才写出，
没写出的半行会被重绘的输入框盖掉。回答第一行前面是 `●`，其余行缩进对齐。

模型的思考内容（DeepSeek 等网关的 `reasoning_content`）不逐字铺屏，只在回答前面显示一行灰色的
「∴ 思考了 Ns · N 字」，按 `Ctrl+O` 或输入 `/think` 查看上一次的完整思考。

思考内容会随回复原样存进对话历史，下一轮回传给同协议、同模型：DeepSeek 带 tools 的请求必须回传 `reasoning_content`，
否则 400；Anthropic 新模型默认就思考，thinking 块（带 signature）要按原顺序回传；Responses 在 `store=false` 下回传
带 `encrypted_content` 的 reasoning item。换协议或换模型时不回传（签名和加密内容只对产生它的模型有效）。原样回传不改变
请求前缀，不影响缓存。上下文压缩时，保留下来的消息会去掉 Anthropic 的 thinking 块（签名绑定了被摘要替换掉的前文）。
子 Agent 和无人值守模式不流式，避免多个线程抢同一个终端。

部分网关会把整段回答放在一个 chunk 里返回，这种网关下看不到逐字效果，但解析和拼接走的是同一套代码。

### 粘贴图片

输入框里按 **Alt+V** 把剪贴板里的图片粘进来：存成临时 PNG，插入 `[image: 路径]`，发送时读成图片块，三种协议
各自翻译。Windows 用 Pillow（`pip install pillow`），没装就用 PowerShell；Linux 用 `wl-paste` 或 `xclip`。

### 会话持久化

对话不再只存在内存里。每次启动开一个新会话，目录在 `~/.devagent/sessions/<id>/`：

```
<id>/meta.json      创建 / 更新时间、目录、协议、模型、标题、条数、用量
<id>/messages.json  内部消息格式的完整历史（换协议也能读）
```

- 每步（模型回复、工具结果）结束后整份覆盖，先写 `.tmp` 再 `os.replace`，进程被杀不会留下坏文件
- `/clear` **新开一个会话**，而不是清空内存继续写同一个文件——第二轮自举评测里会话功能被打回，
  就是因为旧对话被新对话覆盖了
- `/session` 看当前会话的 id、路径、条数；`/resume` 列出最近会话，`/resume <序号|id 前缀>` 恢复
  （前缀撞到多个会列出候选）
- 恢复会带回对话历史、用量、上下文大小，以及当时用的协议和模型；原会话在别的目录打开的会提示一句

会话只存对话，不存进程状态：恢复之后 bash 仍然在**当前**目录执行，这一点和 Claude Code 的 `--resume` 一致。

## License

Apache-2.0
