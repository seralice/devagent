"""模型适配层：内部消息格式 ↔ 三种协议（OpenAI Chat Completions / OpenAI Responses / Anthropic Messages）。

主循环只认内部格式，换协议、换模型时历史不用改：
    {"role": "user", "content": "..."}
    {"role": "assistant", "text": "...", "tool_calls": [{"id": "...", "name": "bash", "args": {...}}], "usage": {...},
     "reasoning": {"api": "chat", "model": "...", ...}}   # 可选：思考内容，见下
    {"role": "tool", "tool_call_id": "...", "content": "..."}
工具定义也用内部格式：{"name": ..., "description": ..., "parameters": JSON Schema}。

每个 Provider 只有一个方法 complete(system, messages, tools, allow_tools=True)，返回一条内部格式的 assistant 消息。
allow_tools=False 时工具定义照常发送（请求前缀不变，缓存能命中），但用 tool_choice 禁止模型调用。
usage 统一成 4 个数：input（本次请求的全部输入，含缓存部分）、output、cache_read（命中缓存）、cache_write（写入缓存）。

思考内容（reasoning）三家都要求回传，但格式互不相通，所以各存各的原样数据，只回传给"同协议 + 同模型"：
    chat       DeepSeek 等的 reasoning_content 明文。带 tools 的请求必须完整回传，否则 400
    anthropic  回复的全部 content 块（含带 signature 的 thinking 块），按原顺序原样回传
    responses  回复的全部 output item（含带 encrypted_content 的 reasoning item），按原顺序原样回传
换了协议或模型就不传：signature / 加密内容只对产生它的模型有效，其余字段照常转换，历史仍然不用改。
原样回传时请求前缀不变，不影响缓存。

思考强度（effort）对用户统一成 EFFORTS 这几档，由各协议自己映射：chat 发 reasoning_effort，responses 发
reasoning.effort，anthropic 发 output_config.effort（没有 none 档：新模型关不掉思考，none 按最低的 low 发）。
None 表示不发，用模型自己的默认值。网关不认识这个参数（返回 400 / 422）时去掉它重发一次，
成功就提示一次并在这个 provider 上不再发；重发仍失败说明是别的问题，抛出重发的错误。
"""
import copy
import json


def parse_args(raw):
    # 模型偶尔会输出不合法的 JSON，交给工具去报"缺少参数"，不让整个循环崩掉
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}


def make_usage(input=0, output=0, cache_read=0, cache_write=0):
    # 各家网关经常把没有的字段返回成 None
    return {"input": input or 0, "output": output or 0, "cache_read": cache_read or 0, "cache_write": cache_write or 0}


EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")


EFFORT_KEYS = ("reasoning_effort", "reasoning", "output_config")


def create(provider, fn, **kw):
    """调用 SDK 的 create；带思考强度参数被拒时去掉它重发（兜底：部分网关 / 模型不支持）。"""
    key = next((k for k in EFFORT_KEYS if k in kw), None)
    try:
        return fn(**kw)
    except Exception as e:
        if key is None or getattr(e, "status_code", None) not in (400, 422):
            raise
        resp = fn(**{k: v for k, v in kw.items() if k != key})
        provider.effort = None
        from devagent import ui
        ui.info(f"接口不接受思考强度参数 {key}，已忽略，按模型默认值继续（换模型或 /effort 会重新尝试）")
        return resp


def assistant(text, calls, usage, reasoning=None):
    """组装内部格式的 assistant 消息；没有思考内容时不带 reasoning 键。"""
    msg = {"role": "assistant", "text": text, "tool_calls": calls, "usage": usage}
    if reasoning:
        msg["reasoning"] = reasoning
    return msg


def replayable(message, api, model):
    """取出能原样回传给当前协议和模型的思考内容，不能回传时返回 None。"""
    r = message.get("reasoning")
    if r and r.get("api") == api and r.get("model") == model:
        return r
    return None


# 用户消息的内容有两种：纯字符串，或者 block 列表。block 只有两种，三种协议各自翻译：
#   {"type": "text", "text": "..."}
#   {"type": "image", "media_type": "image/png", "data": "<base64，不含 data: 前缀>"}
# 统一在这里转，各 Provider 不再自己拼图片格式，换协议时才不会出现"某个协议 400"。

def to_chat_content(content):
    if isinstance(content, str):
        return content
    out = []
    for b in content:
        if b["type"] == "text":
            out.append({"type": "text", "text": b["text"]})
        else:
            out.append({"type": "image_url", "image_url": {"url": f"data:{b['media_type']};base64,{b['data']}"}})
    return out


def to_responses_content(content):
    if isinstance(content, str):
        return content
    out = []
    for b in content:
        if b["type"] == "text":
            out.append({"type": "input_text", "text": b["text"]})
        else:
            out.append({"type": "input_image", "image_url": f"data:{b['media_type']};base64,{b['data']}"})
    return out


def to_anthropic_content(content):
    # Anthropic 的消息内容必须永远是 block 列表（cache_control 只能挂在 block 上），字符串也要包一层
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    out = []
    for b in content:
        if b["type"] == "text":
            out.append({"type": "text", "text": b["text"]})
        else:
            out.append({"type": "image", "source": {"type": "base64", "media_type": b["media_type"], "data": b["data"]}})
    return out


class ChatProvider:
    """OpenAI Chat Completions：system 是第一条消息，工具结果用 role=tool 回填。前缀缓存由服务端自动完成。"""

    def __init__(self, model, base_url, api_key, effort=None):
        from openai import OpenAI
        self.client, self.model, self.effort = OpenAI(base_url=base_url, api_key=api_key), model, effort

    def _request(self, system, messages, tools, allow_tools):
        """内部格式 → Chat Completions 请求参数。complete 和 stream 共用，两边的请求前缀完全一致，缓存能命中。"""
        wire = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "assistant":
                calls = [{"id": c["id"], "type": "function",
                          "function": {"name": c["name"], "arguments": json.dumps(c["args"], ensure_ascii=False)}}
                         for c in m["tool_calls"]]
                msg = {"role": "assistant", "content": m["text"] or None, **({"tool_calls": calls} if calls else {})}
                r = replayable(m, "chat", self.model)
                if r:
                    msg[r["field"]] = r["data"]  # 用网关返回时的字段名送回去
                wire.append(msg)
            elif m["role"] == "tool":
                wire.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            else:
                wire.append({"role": "user", "content": to_chat_content(m["content"])})
        specs = [{"type": "function", "function": t} for t in tools]
        return dict(model=self.model, messages=wire, tools=specs, tool_choice="auto" if allow_tools else "none",
                    **self._effort())

    def _effort(self):
        return {"reasoning_effort": self.effort} if self.effort else {}

    def complete(self, system, messages, tools, allow_tools=True):
        resp = create(self, self.client.chat.completions.create, **self._request(system, messages, tools, allow_tools))
        reply, u = resp.choices[0].message, resp.usage
        usage = make_usage(u.prompt_tokens, u.completion_tokens,
                           getattr(u.prompt_tokens_details, "cached_tokens", 0)) if u else make_usage()
        calls = [{"id": c.id, "name": c.function.name, "args": parse_args(c.function.arguments)}
                 for c in reply.tool_calls or []]
        field, thought = reasoning_field(reply)
        return assistant(reply.content or "", calls, usage, self._reasoning(field, thought))

    def _reasoning(self, field, thought):
        return {"api": "chat", "model": self.model, "field": field, "data": thought} if thought else None


    def stream(self, system, messages, tools, allow_tools, sink):
        """流式版本：边收边把文字交给 sink，返回和 complete 一样的内部格式消息。

        reasoning_content / reasoning 是 DeepSeek 等网关放的思考内容（不属于 OpenAI 官方字段，
        SDK 会收进 model_extra）：一边交给 sink 折叠显示，一边拼起来存进消息，下一轮原样回传。

        tool_calls 在流里是按 index 分片的：id / name 一般只在第一片出现，arguments 会分很多片，
        所以要按 index 拼起来，不能指望一次拿到完整 JSON。
        """
        req = self._request(system, messages, tools, allow_tools)
        try:
            resp = create(self, self.client.chat.completions.create, **req, stream=True,
                          stream_options={"include_usage": True})
        except Exception:
            # 部分网关不认 stream_options，退回不带 usage 的普通流（用量记 0，不影响对话）
            resp = create(self, self.client.chat.completions.create, **req, stream=True)

        text, thought, field, usage = [], [], "", make_usage()
        pending = {}  # index -> {"id", "name", "arguments"}
        for chunk in resp:
            if getattr(chunk, "usage", None):
                u = chunk.usage
                usage = make_usage(u.prompt_tokens, u.completion_tokens,
                                   getattr(u.prompt_tokens_details, "cached_tokens", 0))
            for choice in chunk.choices or []:
                delta = choice.delta
                name, reasoning = reasoning_field(delta)
                if reasoning:
                    field = field or name
                    thought.append(reasoning)
                    sink.reasoning(reasoning)
                if getattr(delta, "content", None):
                    text.append(delta.content)
                    sink.text(delta.content)
                for part in getattr(delta, "tool_calls", None) or []:
                    slot = pending.setdefault(part.index, {"id": "", "name": "", "arguments": []})
                    if part.id:
                        slot["id"] = part.id
                    if part.function:
                        slot["name"] = part.function.name or slot["name"]
                        if part.function.arguments:
                            slot["arguments"].append(part.function.arguments)
        calls = [{"id": v["id"], "name": v["name"], "args": parse_args("".join(v["arguments"]))}
                 for _, v in sorted(pending.items()) if v["name"]]
        return assistant("".join(text), calls, usage, self._reasoning(field, "".join(thought)))


class ResponsesProvider:
    """OpenAI Responses：输入是一串 item，工具调用和结果各是独立的 item，用 call_id 对应。"""

    def __init__(self, model, base_url, api_key, effort=None):
        from openai import OpenAI
        self.client, self.model, self.effort = OpenAI(base_url=base_url, api_key=api_key), model, effort

    def complete(self, system, messages, tools, allow_tools=True):
        items = []
        for m in messages:
            if m["role"] == "assistant":
                r = replayable(m, "responses", self.model)
                if r:
                    items += copy.deepcopy(r["data"])
                    continue
                if m["text"]:
                    items.append({"role": "assistant", "content": m["text"]})
                items += [{"type": "function_call", "call_id": c["id"], "name": c["name"],
                           "arguments": json.dumps(c["args"], ensure_ascii=False)} for c in m["tool_calls"]]
            elif m["role"] == "tool":
                items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]})
            else:
                items.append({"role": "user", "content": to_responses_content(m["content"])})
        # Responses 的工具定义是扁平的，没有 Chat 那层 "function"
        specs = [{"type": "function", **t} for t in tools]

        # store=False：不依赖服务端保存的会话，每轮都带完整历史，和另外两种协议保持一致
        resp = create(self, self.client.responses.create, model=self.model, instructions=system, input=items, tools=specs,
                      store=False, tool_choice="auto" if allow_tools else "none",
                      **({"reasoning": {"effort": self.effort}} if self.effort else {}))
        u = resp.usage
        usage = make_usage(u.input_tokens, u.output_tokens,
                           getattr(u.input_tokens_details, "cached_tokens", 0)) if u else make_usage()
        calls = [{"id": o.call_id, "name": o.name, "args": parse_args(o.arguments)}
                 for o in resp.output if o.type == "function_call"]
        return assistant(resp.output_text or "", calls, usage, self._reasoning(resp.output))

    def _reasoning(self, output):
        """有 reasoning item 时把全部 output 原样存下（reasoning 必须和它后面的 item 一起按原顺序回传）。
        store=False 时服务端不保存，reasoning item 缺 encrypted_content 就无法回传（会报找不到 id），这时整个不存，
        退回按 text / tool_calls 重建（不带 id），和不支持推理的模型一样能用。"""
        items = [o.model_dump(exclude_unset=True) for o in output]
        thoughts = [o for o in items if o.get("type") == "reasoning"]
        if not thoughts or not all(o.get("encrypted_content") for o in thoughts):
            return None
        return {"api": "responses", "model": self.model, "data": items}


class AnthropicProvider:
    """Anthropic Messages：system 单独传，工具调用是 assistant 的 tool_use 块，结果放进 user 消息的 tool_result 块。
    缓存不是自动的，要自己打 cache_control 断点。"""

    def __init__(self, model, base_url, api_key, input_includes_cache=False, effort=None):
        from anthropic import Anthropic
        # SDK 会自己拼 /v1/messages，三种协议共用一个 base_url 时要去掉结尾的 /v1
        base_url = base_url.rstrip("/").removesuffix("/v1") if base_url else None
        self.client, self.model, self.effort = Anthropic(base_url=base_url, api_key=api_key), model, effort
        # 官方 API 的 input_tokens 不含缓存部分；部分网关按 OpenAI 口径返回，已经含了。
        # 自动判断会在"新增内容比缓存还多"的那一步误判，所以由配置指定
        self.input_includes_cache = input_includes_cache

    def complete(self, system, messages, tools, allow_tools=True):
        wire = []
        for m in messages:
            if m["role"] == "assistant":
                r = replayable(m, "anthropic", self.model)
                if r:
                    # 深拷贝：后面会往最后一个块上挂 cache_control，不能改到历史里
                    blocks = copy.deepcopy(r["data"])
                else:
                    blocks = [{"type": "text", "text": m["text"]}] if m["text"] else []
                    blocks += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]}
                               for c in m["tool_calls"]]
                wire.append({"role": "assistant", "content": blocks})
            elif m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                # 一轮里的多个工具结果合并进同一条 user 消息。现在的官方 API 会自动合并连续的同角色消息，
                # 但旧版 API 和部分网关要求 user / assistant 严格交替，自己合并在哪都能用
                if wire and wire[-1]["role"] == "user":
                    wire[-1]["content"].append(block)
                else:
                    wire.append({"role": "user", "content": [block]})
            elif wire and wire[-1]["role"] == "user":
                # 紧跟在工具结果后面的用户消息（比如步数用完时的总结指令）也合并进去，保持严格交替
                wire[-1]["content"] += to_anthropic_content(m["content"])
            else:
                wire.append({"role": "user", "content": to_anthropic_content(m["content"])})
        specs = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools]

        # 两个断点：system（连同前面的 tools）基本不变；最后一条消息之前的历史下一轮会原样再发，打上断点下一轮就能命中
        system_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if wire:
            wire[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}

        resp = create(self, self.client.messages.create, model=self.model, system=system_blocks, messages=wire, tools=specs,
                      max_tokens=8192, tool_choice={"type": "auto" if allow_tools else "none"},
                      **({"output_config": {"effort": "low" if self.effort == "none" else self.effort}} if self.effort else {}))
        u = resp.usage
        read, write = u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0
        # 统一成 OpenAI 口径（input 含缓存部分），命中率才能都用 cache_read / input 算
        total = (u.input_tokens or 0) if self.input_includes_cache else (u.input_tokens or 0) + read + write
        usage = make_usage(total, u.output_tokens, read, write)
        return assistant("".join(b.text for b in resp.content if b.type == "text"),
                         [{"id": b.id, "name": b.name, "args": b.input} for b in resp.content if b.type == "tool_use"],
                         usage, self._reasoning(resp.content))

    def _reasoning(self, content):
        """新模型（Opus 5.5 等）不传 thinking 参数也会思考。有 thinking 块时把全部块按原顺序存下：
        thinking 块可能夹在多个 tool_use 之间，只存 thinking 再拼回去会打乱顺序、签名校验失败。"""
        if not any(b.type in ("thinking", "redacted_thinking") for b in content):
            return None
        return {"api": "anthropic", "model": self.model, "data": [b.model_dump(exclude_none=True) for b in content]}


def reasoning_field(obj):
    """取思考内容（流式时是增量），返回 (字段名, 内容)。不同网关字段名不一样：DeepSeek 用 reasoning_content，
    部分用 reasoning；回传时要用同一个字段名。openai SDK 把未声明的字段放进 model_extra，所以两处都要找。"""
    extra = getattr(obj, "model_extra", None) or {}
    for name in ("reasoning_content", "reasoning"):
        value = getattr(obj, name, None) or extra.get(name)
        if isinstance(value, str) and value:
            return name, value
    return "", ""


PROVIDERS = {"chat": ChatProvider, "responses": ResponsesProvider, "anthropic": AnthropicProvider}


def make_provider(config):
    api = config["api"]
    if api not in PROVIDERS:
        raise ValueError(f"不支持的协议 {api!r}，可选：{', '.join(PROVIDERS)}")
    args = [config["model"], config["base_url"], config["api_key"]]
    if api == "anthropic":
        args.append(config.get("anthropic_input_includes_cache", False))
    return PROVIDERS[api](*args, effort=config.get("effort"))
