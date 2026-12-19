"""Entry point of the Windows build (vbdec-cli.exe): the command line."""
import sys

from vbdec.cli import main

if __name__ == "__main__":
    sys.exit(main())
