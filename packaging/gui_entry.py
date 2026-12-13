import sys

from gugaview.app.cli import main

if __name__ == "__main__":
    # GugaView.exe [file] -> open the window (any other arguments go to the CLI)
    args = sys.argv[1:]
    if not args or not args[0] in ("render", "check", "inspect", "watch", "gui", "mcp"):
        args = ["gui"] + args
    sys.exit(main(args))
