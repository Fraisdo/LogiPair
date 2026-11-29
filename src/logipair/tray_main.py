import sys

from logipair.cli import main

raise SystemExit(main(["--background", *sys.argv[1:]]))
