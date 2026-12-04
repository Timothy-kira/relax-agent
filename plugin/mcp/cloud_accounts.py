"""One account-management CLI over the existing provider-owned stores."""
from __future__ import annotations

import argparse
import sys

import credentials


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="relax-agent accounts", allow_abbrev=False)
    parser.add_argument("--provider", choices=("kaggle", "colab"), required=True)
    parser.add_argument("action", choices=("list", "add", "use", "rename", "remove", "auth", "verify", "whoami", "doctor", "network"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    if options.provider == "colab":
        from colab_cli import main as colab_main

        return colab_main(["accounts", options.action, *options.arguments])
    if options.action == "rename":
        if len(options.arguments) != 2:
            parser.error("Kaggle rename requires OLD_NAME NEW_NAME")
        try:
            credentials.rename_account(*options.arguments)
        except credentials.AccountError as error:
            print("error: " + str(error), file=sys.stderr)
            return 2
        print("Account alias renamed; provider credentials are unchanged.")
        return 0
    commands = {"list": "accounts", "add": "login", "use": "use", "remove": "remove", "whoami": "whoami"}
    if options.action not in commands:
        parser.error("This action is Colab-specific; use Kaggle login/status for credential management")
    if options.action in {"list", "whoami"} and options.arguments:
        parser.error("This action takes no account name")
    from kaggle_cli import main as kaggle_main

    return kaggle_main([commands[options.action], *options.arguments])


if __name__ == "__main__":
    raise SystemExit(main())
