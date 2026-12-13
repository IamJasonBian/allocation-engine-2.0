"""Run the signals/risk eval suite and print a scorecard.

    python3 -m evals.run_evals [--section intake|chain|risk-producers|...]
                                [--tag dedupe] [--json PATH] [--no-fail]

Exit code is 1 when any check fails (unless --no-fail), so this can gate CI.
Latency is in-process chain cost with captured notifications — a relative
measure of backend chain work, not network throughput.
"""

import argparse
import json
import sys

from evals.cases import CASES
from evals.harness import render, run_all


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--section", action="append",
                        help="only this section (repeatable)")
    parser.add_argument("--tag", action="append", help="only cases with this tag (repeatable)")
    parser.add_argument("--json", type=str, help="write the full report JSON to this path")
    parser.add_argument("--no-fail", action="store_true", help="exit 0 even when checks fail")
    args = parser.parse_args(argv)

    report = run_all(CASES, sections=args.section, tags=args.tag)
    print(render(report))
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(report, fh, indent=2)
    return 0 if args.no_fail or report["totals"]["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
