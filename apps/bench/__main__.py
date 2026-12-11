"""`python -m apps.bench`: naive retries, check-then-retry and Oncer against the
demo CRM."""

import argparse
import asyncio
import shlex
import sys
import time
from pathlib import Path

from apps.bench.harness import BenchSettings, environment, run_bench
from apps.bench.plan import SCENARIO_NAMES
from apps.bench.report import results_json, results_markdown, summary, terminal_table


def parse_args(argv: list[str]) -> BenchSettings:
    """Settings from the command line; browser runs default to fewer, slower runs."""
    parser = argparse.ArgumentParser(
        prog="python -m apps.bench", description=__doc__.strip("`")
    )
    parser.add_argument(
        "--runs", type=int, help="runs per row (100; 20 with --browser)"
    )
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--fault-rate", type=float, default=0.2)
    parser.add_argument(
        "--browser", action="store_true", help="drive the UI with Playwright"
    )
    parser.add_argument(
        "--concurrency", type=int, help="runs at a time (25; 5 with --browser)"
    )
    parser.add_argument(
        "--scenario", action="append", choices=SCENARIO_NAMES, help="repeatable"
    )
    parser.add_argument("--out", type=Path, default=Path("bench-results"))
    args = parser.parse_args(argv)
    if not 0 <= args.fault_rate <= 1:
        parser.error("--fault-rate must be between 0 and 1")
    runs = args.runs if args.runs is not None else (20 if args.browser else 100)
    concurrency = args.concurrency
    if concurrency is None:
        concurrency = 5 if args.browser else 25
    if runs < 1 or concurrency < 1:
        parser.error("--runs and --concurrency must be at least 1")
    return BenchSettings(
        runs=runs,
        seed=args.seed,
        fault_rate=args.fault_rate,
        browser=args.browser,
        concurrency=concurrency,
        scenarios=tuple(args.scenario or SCENARIO_NAMES),
        out=args.out,
    )


def main(argv: list[str] | None = None) -> None:
    """Run the benchmark, print the table, and write results.md and results.json."""
    arguments = sys.argv[1:] if argv is None else argv
    settings = parse_args(arguments)
    started = time.monotonic()
    rows = asyncio.run(run_bench(settings))
    elapsed = time.monotonic() - started

    heading = (
        f"Naive retry vs check then retry vs Oncer: {settings.runs} runs per row, "
        f"{settings.fault_rate:.0%} of calls faulted, seed {settings.seed}, "
        f"{settings.driver_name} driver"
    )
    command = shlex.join(["uv", "run", "python", "-m", "apps.bench", *arguments])
    settings.out.mkdir(parents=True, exist_ok=True)
    summary_line = summary(rows, settings.runs, settings.fault_rate)
    (settings.out / "results.md").write_text(
        results_markdown(rows, heading, command, summary_line)
    )
    details = {**environment(), "elapsed_seconds": round(elapsed, 1)}
    (settings.out / "results.json").write_text(
        results_json(rows, settings.as_json(), details)
    )
    print(terminal_table(rows, f"{heading}\n\n{summary_line}"))
    print(f"\nTook {elapsed:.0f}s. Wrote {settings.out}/results.md and results.json.")


if __name__ == "__main__":  # pragma: no cover
    main()
