"""Relax Agent's unified CLI; provider commands retain their existing syntax."""

import sys

from kaggle_cli import main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
