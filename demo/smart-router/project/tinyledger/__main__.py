"""Enable python -m tinyledger without import-time command execution."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
