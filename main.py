"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json.

The live bot (bot.py) runs on the entrant's own infrastructure against
predicted.gg; the grading sandbox is offline and only needs the bind receipt.
Paths are overridable for local testing via MAKEFUN_BOT_DIR / MAKEFUN_OUTPUT_DIR.
"""
import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    if not (bot_dir / "PREDICTED.json").exists():
        bot_dir = Path(__file__).resolve().parent
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(bot_dir / "PREDICTED.json", output_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"could not copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
