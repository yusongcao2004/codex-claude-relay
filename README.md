# Codex Claude Relay

English · [简体中文](README.zh-CN.md) · [Deutsch](README.de.md)

I use this macOS plugin to send a snapshot of a project and my test evidence to Claude Code for one review. The script prints the result as JSON in the calling Codex task and saves a Markdown report. By default it also asks Claude Desktop to open the review session.

## Try it offline

I run these commands from the root of a fresh clone. The tests use the Python standard library and local stand-ins for the reviewer and Desktop. They need no account or network connection.

```sh
python3 -B scripts/relay.py --help
python3 -B scripts/relay.py review --help
python3 -B -m unittest discover -s tests -v
```

I tested this release on Apple silicon with macOS 26.2 and Python 3.14.6. The process supervisor needs a Python build that exposes `os.waitid` and `os.WNOWAIT`. The plugin manifest is in [.codex-plugin/plugin.json](.codex-plugin/plugin.json), and the [skill instructions](skills/relay/SKILL.md) describe how to use it from Codex. The script can also run directly from a checkout.

To see the returned JSON, I use the bundled stand-in with a small project. This example uses a synthetic task ID, leaves its files in a temporary directory and prints the saved report location.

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

## Run a review

I start in the Codex task that should receive the report. For a live review I need the official Claude Code CLI, a signed-in first-party subscription account and access to the service. I supply the executable with `--claude-bin` if it is outside my search path. The relay checks the CLI's login status, version and advertised review options. It rejects the alternative authentication settings listed in the [runner](relay/runner.py). A live call uses the account's quota. For a desktop transfer I also need Claude Desktop.

1. I put the files I want reviewed in a project directory. I write a nonempty UTF-8 handoff of at most 128 KiB with my acceptance criteria, test commands, exit codes and relevant output.
2. I invoke the script's `review` subcommand with the directory as `--project` and the handoff file as `--handoff`. I quote paths containing spaces. I use `--desktop off` to skip the transfer or `--model` to select a model. Each run has one review round.
3. I use the calling task's `CODEX_THREAD_ID`. If it is unavailable or malformed, I pass the verified ID of that task with `--thread-id`. When both are valid they must match.
4. I keep the `run_dir` printed in the JSON. The default is a unique directory under the project's `.relay/runs/`. I can choose a new directory with `--run-dir`. The review timeout defaults to 600 seconds and accepts positive values up to 3600. The desktop timeout defaults to 45 seconds and accepts positive values up to 120.

I check the project scope before starting. The snapshot can include untracked files. It skips symlinks, Git metadata, the current run directory, common dependency directories and selected credential filenames. It does not read the project's ignore rules or scan file contents for secrets. It accepts up to 2,000 files, 2 MiB per file and 20 MiB in total. I keep the handoff and generated run records private.

The review command enables the CLI's Read, Glob and Grep tools. I supply evidence for tests I ran. The reviewer receives a request to inspect the snapshot and cannot rerun my tests through those tools.

## Read the result

I read stdout even when the script exits with an error. I interpret the exit codes for `review` and `result` as follows.

* `0` means the verdict is `PASS` and desktop transfer was acknowledged or disabled.
* `2` means the verdict is `NEEDS_CHANGES` or `INCOMPLETE` and transfer was acknowledged or disabled. Invalid command-line syntax also exits with 2 and prints usage on stderr.
* `3` means an input, login, execution, response or storage error. Some storage errors occur after a valid review. I check `persistence_error` and keep stdout if the files could not be written.
* `4` means a valid review is available and the requested desktop transfer did not succeed.
* `124` means the review timed out. `130` means it was cancelled.

I use `status`, `result`, `cancel` or `desktop` with the saved `--run-dir` and the original task ID. A cancellation request writes a marker for the active stage. I check status afterwards. If a supervisor disappears, the review may be marked `STALE`, or the transfer may need attention. Process cleanup then remains unconfirmed.

The JSON gives me the verdict, findings, checks and paths to the available evidence. The report covers the saved snapshot. A later fix needs its own review. The `desktop` subcommand retries delivery of the recorded session without starting a second review. Delivery depends on the CLI's English terminal messages. `REQUESTED` means the CLI acknowledged the transfer and exited successfully. I check the Code tab myself to confirm the visible session.

I recorded the interfaces and prior implementations I consulted in [SOURCES.md](SOURCES.md).
