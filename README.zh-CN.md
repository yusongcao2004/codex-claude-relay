# Codex Claude Relay

[English](README.md) · 简体中文 · [Deutsch](README.de.md)

我用这个 macOS 插件把一个项目的快照和我的测试证据发给 Claude Code，做一次审查。脚本会在发起调用的 Codex 任务里以 JSON 打印结果，并保存一份 Markdown 报告。默认情况下，它还会请 Claude Desktop 打开这次审查的会话。

## 离线试用

我在一个新克隆的仓库根目录运行这些命令。测试使用 Python 标准库，并用本地替身代替审查方和 Desktop。不需要账号，也不需要网络连接。

```sh
python3 -B scripts/relay.py --help
python3 -B scripts/relay.py review --help
python3 -B -m unittest discover -s tests -v
```

我在 Apple silicon、macOS 26.2 和 Python 3.14.6 上测试过这个版本。进程监管需要一个提供 `os.waitid` 和 `os.WNOWAIT` 的 Python 构建。插件清单在 [.codex-plugin/plugin.json](.codex-plugin/plugin.json) 里，[skill 说明](skills/relay/SKILL.md) 讲了如何在 Codex 里使用它。脚本也可以直接从检出的目录运行。

要看返回的 JSON，我用自带的替身配合一个小项目。这个示例使用合成的任务 ID，把文件留在临时目录里，并打印保存的报告位置。

```sh
(
  set -eu
  demo=$(mktemp -d)
  mkdir "$demo/project"
  printf '%s\n' 'example' > "$demo/project/sample.txt"
  printf '%s\n' 'Check that sample.txt contains example.' > "$demo/handoff.md"
  cp tests/fixtures/fake_claude.py "$demo/reviewer"
  chmod 700 "$demo/reviewer"
  task=$(python3 -B -c 'from uuid import UUID; print(UUID(int=1))')
  relay_demo() {
    env -i PATH="$PATH" PYTHONDONTWRITEBYTECODE=1 CODEX_THREAD_ID="$task" FAKE_CLAUDE_CALLS="$demo/calls" \
      python3 -B scripts/relay.py "$@"
  }
  relay_demo review --project "$demo/project" --handoff "$demo/handoff.md" \
    --claude-bin "$demo/reviewer" --desktop off --run-dir "$demo/run" > "$demo/review.json"
  relay_demo result --run-dir "$demo/run" > "$demo/saved.json"
  cmp "$demo/review.json" "$demo/saved.json"
  cat "$demo/saved.json"
)
```

## 发起一次审查

我从应该接收报告的那个 Codex 任务里开始。真实审查需要官方的 Claude Code CLI、一个已登录的官方订阅账号，以及该服务的访问权限。如果可执行文件不在搜索路径里，我用 `--claude-bin` 指定它。relay 会检查 CLI 的登录状态、版本和它声明支持的审查选项。它会拒绝 [runner](relay/runner.py) 里列出的其他认证设置。真实调用会消耗该账号的额度。要转交到桌面端，我还需要 Claude Desktop。

1. 我把要审查的文件放进一个项目目录。我写一份非空的 UTF-8 交接说明，最多 128 KiB，里面写明验收标准、测试命令、退出码和相关输出。
2. 我调用脚本的 `review` 子命令，用 `--project` 传入目录，用 `--handoff` 传入交接文件。路径里有空格时我会加引号。我用 `--desktop off` 跳过转交，或者用 `--model` 选择模型。每次运行只有一轮审查。
3. 我使用发起调用的任务的 `CODEX_THREAD_ID`。如果它不可用或格式不对，我用 `--thread-id` 传入那个任务经过核实的 ID。两者都有效时必须一致。
4. 我保留 JSON 里打印的 `run_dir`。默认是项目 `.relay/runs/` 下一个唯一的目录。我可以用 `--run-dir` 选一个新目录。审查超时默认 600 秒，可接受不超过 3600 的正数。桌面超时默认 45 秒，可接受不超过 120 的正数。

开始前我会检查项目范围。快照可能包含未被跟踪的文件。它会跳过符号链接、Git 元数据、当前运行目录、常见的依赖目录和一些指定的凭据文件名。它不读取项目的 ignore 规则，也不扫描文件内容里的密钥。它最多接受 2,000 个文件，每个文件 2 MiB，总共 20 MiB。我把交接说明和生成的运行记录保持私有。

审查命令启用了 CLI 的 Read、Glob 和 Grep 工具。我为自己跑过的测试提供证据。审查方收到的请求是检查快照，它无法通过这些工具重新运行我的测试。

## 读取结果

即使脚本以错误退出，我也会读 stdout。`review` 和 `result` 的退出码我这样理解：

* `0` 表示结论是 `PASS`，并且桌面转交已被确认或已关闭。
* `2` 表示结论是 `NEEDS_CHANGES` 或 `INCOMPLETE`，并且转交已被确认或已关闭。命令行语法无效时也以 2 退出，并在 stderr 打印用法。
* `3` 表示输入、登录、执行、响应或存储出错。有些存储错误发生在一次有效的审查之后。如果文件无法写入，我会检查 `persistence_error` 并保留 stdout。
* `4` 表示已有有效的审查结果，但请求的桌面转交没有成功。
* `124` 表示审查超时。`130` 表示审查被取消。

我用 `status`、`result`、`cancel` 或 `desktop`，配合保存的 `--run-dir` 和原始任务 ID。取消请求会为当前阶段写入一个标记。之后我会检查状态。如果某个监管进程消失了，这次审查可能被标记为 `STALE`，或者转交可能需要处理。这时进程清理仍未得到确认。

JSON 给出结论、发现的问题、检查项，以及现有证据的路径。报告针对的是保存下来的快照。之后的修复需要单独审查。`desktop` 子命令会重试转交已记录的会话，而不会开始第二次审查。转交依赖 CLI 的英文终端消息。`REQUESTED` 表示 CLI 确认了转交并成功退出。我会自己查看 Code 标签页，确认会话确实可见。

我参考过的接口和既有实现记录在 [SOURCES.md](SOURCES.md) 里。
