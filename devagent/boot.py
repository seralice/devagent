"""启动器：import 之前先自检；起不来就用上一份"已验证"的快照恢复，再启动。

入口指向这里而不是 cli：如果 agent.py 之类被改坏了，`from devagent.cli import main`
会在入口 import 阶段就抛异常，那时连"回滚"的代码都还没机会跑。boot 只依赖标准库
（snapshot 是延迟导入的），所以只要 boot.py 自己没坏，就总有一次自救的机会。

    devagent                 正常启动（启动前自检，失败自动回滚）
    devagent --self-check    只自检，打印结果后退出
    devagent --rollback      列出快照
    devagent --rollback <id> 恢复指定快照，然后退出
    devagent --no-recover    自检失败时不要自动回滚（调试用）
"""
import sys

FLAGS = ("--self-check", "--rollback", "--no-recover")


def _log(message):
    print(message, file=sys.stderr)


def _check():
    from devagent import snapshot
    return snapshot.self_check()


def main():
    args = sys.argv[1:]
    from devagent import snapshot

    if "--self-check" in args:
        ok, detail = _check()
        print(detail.splitlines()[-1] if detail else "")
        raise SystemExit(0 if ok else 1)

    if "--rollback" in args:
        index = args.index("--rollback")
        target = args[index + 1] if len(args) > index + 1 else None
        if not target:
            for meta in snapshot.list_all():
                _log(f"{meta['id']}  {meta['created']}  {meta['files']} 个文件  [{meta['tag']}]")
            last = snapshot.last_good()
            _log(f"上一份已验证快照：{last or '（还没有）'}")
            return
        snapshot.restore(target)
        _log(f"已恢复快照 {target}，重新启动即可")
        return

    ok, detail = _check()
    if not ok:
        _log("[启动自检失败] 源码 import 不起来，可能刚被改坏：")
        for line in detail.splitlines()[-12:]:
            _log("  " + line)
        last = snapshot.last_good()
        if last and "--no-recover" not in args:
            try:
                snapshot.restore(last)
                _log(f"已自动恢复到上一份已验证快照 {last}，重新自检：")
                ok, detail = _check()
            except Exception as e:
                _log(f"自动恢复失败：{e!r}")
        if not ok:
            _log("仍然无法启动。手动恢复：devagent --rollback <id>，或 git checkout -- devagent/")
            raise SystemExit(1)
        _log("恢复成功。")

    # 任务参数里的 --no-recover 不要传给 cli（它不是任务的一部分）
    sys.argv = [sys.argv[0], *[a for a in args if a not in ("--no-recover",)]]

    try:
        snapshot.mark_good()  # 记下"这份源码能启动"，下次崩了回滚到这里
    except Exception as e:
        _log(f"[快照记录失败，不影响启动] {e!r}")

    from devagent.cli import main as cli_main
    cli_main()
