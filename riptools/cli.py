"""riptools - command-line tools for archiving disc rips.

Each subcommand owns its own options: `riptools <command> --help`.
"""

import importlib
import sys

COMMANDS = {
    "identify": ("riptools.identify", "name the episodes in a folder of disc rips and rename them"),
    "fixsubs": ("riptools.fixsubs", "fix OCR errors in .srt subtitles"),
}


def usage():
    lines = ["usage: riptools <command> [options]", "", "commands:"]
    lines += [f"  {name:<10} {desc}" for name, (_mod, desc) in COMMANDS.items()]
    lines += ["", "Run 'riptools <command> --help' for a command's options."]
    return "\n".join(lines)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage())
        return
    cmd, rest = argv[0], argv[1:]
    if cmd not in COMMANDS:
        sys.exit(f"riptools: unknown command '{cmd}'\n\n{usage()}")
    importlib.import_module(COMMANDS[cmd][0]).main(rest, prog=f"riptools {cmd}")
