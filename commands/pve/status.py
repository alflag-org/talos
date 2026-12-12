"""Atlas entry point for pve-status."""

from talos.cli import main

if __name__ == "__main__":
    raise SystemExit(main(command="status"))
