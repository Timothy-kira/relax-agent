"""Entry point for the Kaggle Agent CLI and its Colab subcommands.

The plugin's ``bin/kaggle-cli.cmd`` (Windows) and ``python3 bin/kaggle-cli.sh`` (macOS/Linux)
forward every invocation here. Doing the work in Python avoids the fragile part of batch
scripting and keeps one implementation shared with the MCP server.

Usage::

    kaggle-cli accounts                       list accounts, mark the active one
    kaggle-cli login [--as NAME] [TOKEN]      add or replace an account (prompts if no token)
    kaggle-cli use NAME                       switch the active account (permanent)
    kaggle-cli remove NAME                    forget an account
    kaggle-cli whoami                         active account, token source, Kaggle's view
    kaggle-cli colab --help                   manage Colab profiles and experiments
    kaggle-cli runs --help                    inspect or explicitly resume persisted cloud runs
    kaggle-cli archive --help                 manage explicit private GitHub archives and bounded cache
    kaggle-cli topics --help                  search or audit cross-task topic experience
    kaggle-cli team --help                    manage shared task roles, approvals and synchronization
    kaggle-cli <kaggle args...>               run the Kaggle CLI, authenticated
    kaggle-cli --as NAME <kaggle args...>     run ONE command as NAME; the active account is
                                              unchanged, so the next command still runs as before

The token is resolved from the environment, then the active saved account, then
KAGGLE_KEY — or, when ``--as NAME`` is given, from that one account for that one command. It is
placed in this process's environment for the child CLI and is never printed by any command.
"""

from __future__ import annotations

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import credentials  # noqa: E402
from background_process import cli_interpreter, forwarded_stdio  # noqa: E402
import model_cli_compat  # noqa: E402
import push_diagnostics  # noqa: E402

TIMEOUT = 900  # a kernels push uploads a notebook; give the CLI room


def _kaggle(args: list[str], account: str = "") -> int:
    """Run the Kaggle CLI.

    ``account`` names a saved account for THIS invocation only. The CLI has no way to pass a
    credential per call, so the alternative is 'kaggle-cli use NAME', which rewrites the stored
    active account and silently changes the identity of every later command — including the
    competition reads that the newly active account may not be entitled to. A one-shot --as is
    how a single command runs as somebody else without that.
    """
    if account:
        try:
            token, _source = credentials.token_for(account)
        except credentials.AccountError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    else:
        token, _source = credentials.resolve_token()
    if not token:
        print(
            "Kaggle is not signed in.\n"
            "Add an account:  kaggle-cli login --as <name> <ACCESS_TOKEN>\n"
            "Create a token at https://www.kaggle.com/settings/account",
            file=sys.stderr,
        )
        return 2
    env = {**os.environ, "KAGGLE_API_TOKEN": token}
    python = cli_interpreter()
    command = [python, "-m", "kaggle", *args]
    if push_diagnostics.handles(args):
        command = [python, "-B", push_diagnostics.__file__, *args]
    elif model_cli_compat.handles(args):
        command = [python, "-B", model_cli_compat.__file__, *args]
    # An explicitly interactive invocation keeps the user's existing console.
    interactive = (sys.stdin is not None and sys.stdout is not None
                   and sys.stdin.isatty() and sys.stdout.isatty())
    try:
        return subprocess.run(
            command, env=env, timeout=TIMEOUT, **({} if interactive else forwarded_stdio())
        ).returncode
    except subprocess.TimeoutExpired:
        print(f"kaggle {' '.join(args)} timed out after {TIMEOUT}s", file=sys.stderr)
        return 124


def _print_status() -> None:
    st = credentials.status()
    print(f"configured: {st['configured']}")
    print(f"source: {st['source']}")
    print(f"active: {st['active'] or '(none)'}")
    for a in st["accounts"]:
        mark = "*" if a["active"] else " "
        label = a["username"] or "(unknown user)"
        print(f"  {mark} {a['name']:<20} {label}")
    if not st["accounts"]:
        print("  (no saved accounts)")
    print(f"store: {st['store_path']}")


def _prompt_token() -> str:
    try:
        import getpass

        print("Paste your Kaggle access token (input hidden).")
        print("Create one at https://www.kaggle.com/settings/account")
        return getpass.getpass("Access token: ")
    except (ImportError, EOFError, KeyboardInterrupt):
        return ""


def main(argv: list[str]) -> int:
    if not argv:
        _print_status()
        return 0

    # A one-shot account selector: `kaggle-cli --as B kernels list --mine`. It applies to this
    # invocation only, and it is stripped before the subcommand is read so it works in front of
    # any command. Read only in leading position, so `login --as NAME` below keeps its own meaning.
    # This exists because the alternative - 'kaggle-cli use B' - rewrites the stored active
    # account, and the account worth running one command as is often NOT the one you want every
    # later command to run as.
    as_account = ""
    argv = list(argv)
    while len(argv) >= 2 and argv[0] == "--as":
        as_account, argv = argv[1], argv[2:]

    if not argv:
        print("error: --as requires a Kaggle command", file=sys.stderr)
        return 2
    cmd, rest = argv[0].lower(), argv[1:]

    if cmd == "accounts" and rest:
        if as_account:
            print("error: select --provider inside accounts; --as does not change provider defaults", file=sys.stderr)
            return 2
        from cloud_accounts import main as accounts_main

        return accounts_main(rest)

    if cmd in ("runs", "team"):
        if as_account:
            print("error: select the saved account or GitHub identity inside the subcommand", file=sys.stderr)
            return 2
        if cmd == "runs":
            from run_resume import main as resume_main

            return resume_main(rest)
        from team_cli import main as team_main

        return team_main(rest)

    if cmd == "parallel-batch":
        if as_account:
            print("error: parallel-batch is local and does not take --as", file=sys.stderr)
            return 2
        from parallel_batches import main as batch_main

        return batch_main(rest)

    if cmd == "archive":
        if as_account:
            print("error: archive uses its own verified GitHub identity", file=sys.stderr)
            return 2
        from github_artifact_store import main as archive_main

        return archive_main(rest)

    if cmd == "topics":
        if as_account:
            print("error: topics is local and does not take --as", file=sys.stderr)
            return 2
        from topic_skills import main as topic_main

        return topic_main(rest)

    if cmd == "task-checklist":
        if as_account:
            print("error: task-checklist is local and does not take --as", file=sys.stderr)
            return 2
        from task_checklist import main as checklist_main

        return checklist_main(rest)

    if cmd == "colab":
        if as_account:
            print("error: use colab --help for Colab profile selection", file=sys.stderr)
            return 2
        from colab_cli import main as colab_main

        return colab_main(rest)

    if cmd == "login":
        # login [--as NAME] [TOKEN] [USERNAME]
        name, positional = credentials.DEFAULT_ACCOUNT, []
        i = 0
        while i < len(rest):
            if rest[i] == "--as" and i + 1 < len(rest):
                name, i = rest[i + 1], i + 2
            else:
                positional.append(rest[i])
                i += 1
        token = positional[0] if positional else _prompt_token()
        if not token or not token.strip():
            print("no token entered; nothing was saved", file=sys.stderr)
            return 2
        username = positional[1] if len(positional) > 1 else ""
        try:
            saved = credentials.add_account(name, token, username)
        except credentials.AccountError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"saved account '{saved}'")
        credentials.use_account(saved)
        print(f"active: {saved}")
        return _kaggle(["config", "view"])

    if cmd == "use":
        if not rest:
            print("usage: kaggle-cli use <account>", file=sys.stderr)
            return 2
        try:
            name = credentials.use_account(rest[0])
        except credentials.AccountError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"active: {name}")
        return _kaggle(["config", "view"])

    if cmd in ("remove", "rm"):
        if not rest:
            print("usage: kaggle-cli remove <account>", file=sys.stderr)
            return 2
        try:
            existed = credentials.remove_account(rest[0])
        except credentials.AccountError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"removed {rest[0]}" if existed else f"no such account: {rest[0]}")
        return 0 if existed else 1

    if cmd in ("accounts", "ls", "list"):
        _print_status()
        return 0

    if cmd == "whoami":
        _print_status()
        print()
        return _kaggle(["config", "view"])

    if cmd == "status":
        _print_status()
        return 0 if credentials.status()["configured"] else 1

    return _kaggle(argv, account=as_account)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
