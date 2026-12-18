#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys

from snasp import __version__
from snasp.pipeline import run


def main() -> int:
    parser = argparse.ArgumentParser(description="SNR-based adaptive stacking photometry for ground-based FITS images")
    parser.add_argument("-c", "--config", default="snasp.config", help="SNASP configuration file")
    parser.add_argument("--no-stacks", action="store_true", help="Skip stacked FITS products for a faster photometry run")
    parser.add_argument("--version", action="version", version=f"SNASP {__version__}")
    args = parser.parse_args()
    if args.no_stacks:
        from snasp.config import Config
        config = Config.read(args.config)
        config.values["SAVE_STACKS"] = "N"
        temporary = config.path.with_name(config.path.stem + ".no_stacks.config")
        temporary.write_text("\n".join(f"{key} {value}" for key, value in config.values.items()), encoding="utf-8")
        try:
            run(temporary)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        run(args.config)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"SNASP error: {exc}", file=sys.stderr)
        sys.exit(1)
