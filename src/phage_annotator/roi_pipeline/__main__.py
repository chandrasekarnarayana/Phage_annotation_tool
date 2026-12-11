"""``python -m phage_annotator.roi_pipeline {measure|analyse|extras|run} ...``"""

from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__ + "\n\nrun SHEET --root RAW --work WORK --out OUT [--workers 1] [--boot 300] [--no-figures] [--skip-extras]")
        return 0
    stage, rest = argv[0], argv[1:]
    if stage == "measure":
        from .measure import main as m
        return m(rest) or 0
    if stage == "analyse":
        from .analyse import main as m
        return m(rest) or 0
    if stage == "extras":
        from .extras import main as m
        return m(rest) or 0
    if stage == "dynamics":
        from .dynamics import main as m
        return m(rest) or 0
    if stage == "crowding":
        from .crowding import main as m
        return m(rest) or 0
    if stage == "export":
        from .export import main as m
        return m(rest) or 0
    if stage == "run":
        ap = argparse.ArgumentParser(prog="roi_pipeline run")
        ap.add_argument("sheet")
        ap.add_argument("--root", required=True)
        ap.add_argument("--work", required=True)
        ap.add_argument("--out", required=True)
        ap.add_argument("--workers", type=int, default=1)
        ap.add_argument("--boot", type=int, default=300)
        ap.add_argument("--rows", default="")
        ap.add_argument("--no-figures", action="store_true")
        ap.add_argument("--skip-extras", action="store_true")
        a = ap.parse_args(rest)
        from .analyse import main as analyse
        from .extras import main as extras
        from .measure import main as measure

        print("=== stage 1/3: measure", flush=True)
        measure([a.sheet, "--root", a.root, "--work", a.work, "--workers", str(a.workers)] + (["--rows", a.rows] if a.rows else []))
        print("=== stage 2/3: analyse", flush=True)
        analyse([a.sheet, "--work", a.work, "--out", a.out, "--boot", str(a.boot)] + (["--no-figures"] if a.no_figures else []))
        if not a.skip_extras:
            print("=== stage 3/3: extras", flush=True)
            extras([a.sheet, "--root", a.root, "--work", a.work, "--out", a.out])
        print("=== finished", flush=True)
        return 0
    print(f"unknown stage {stage!r}; use measure, analyse, extras or run", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
