"""CLI entry point for paseo-flow."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys

from . import ops, router

CACHE_DIR = None


def cache_dir():
    return CACHE_DIR if CACHE_DIR is not None else Path.home() / ".cache" / "paseo-flow"


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parser():
    cli = Parser(prog="paseo-flow", allow_abbrev=False)
    commands = cli.add_subparsers(dest="command", required=True)
    ops.add_commands(commands)
    router.add_commands(commands)
    return cli


def private_directory(path, create=False):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"expected a private directory: {path}")


def main(argv=None):
    os.umask(0o077)
    try:
        args = parser().parse_args(argv)
        cache = cache_dir()
        private_directory(cache, create=True)
        summary, code = router.entry(args, cache, private_directory)
    except KeyboardInterrupt:
        summary, code = {"ok": False, "reason": "interrupted"}, 130
    except (OSError, ValueError) as error:
        summary, code = {"ok": False, "reason": str(error) or "invalid input"}, 1
    print(json.dumps(summary, separators=(",", ":")))
    return code
