"""Entry point of the Windows build (vbdec.exe): the graphical interface."""
import sys

from vbdec.gui.app import run

if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else None))
