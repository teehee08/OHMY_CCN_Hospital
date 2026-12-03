"""Run and verify the Brooklyn experiments from the packaged public-data inputs."""

import argparse
from pathlib import Path

from brooklyn_replay_io import write_json
from run_brooklyn_2024_turnover import SOURCES, run_suite
from run_brooklyn_near_snf_choice import run as run_choice
from run_brooklyn_rolling_arrivals import run as run_rolling_arrivals
from run_brooklyn_rolling_near import run as run_rolling
from verify_brooklyn_2024 import verify


DEFAULT_OUTPUT = Path(__file__).resolve().parent / "outputs" / "brooklyn-suite"


def run(output, workers):
    output.mkdir(parents=True, exist_ok=False)
    turnover = output / "turnover"
    choice = output / "snf_choice"
    rolling = output / "rolling"

    run_suite(SOURCES, turnover)
    run_choice(choice, turnover=turnover)
    run_rolling(rolling, turnover=turnover, choice=choice)
    run_rolling_arrivals(output / "rolling_arrivals", workers, turnover=turnover, rolling=rolling)

    verification = verify(output)
    write_json(output / "verification.json", verification)
    return verification


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT, help="New directory for all replay stages")
    parser.add_argument("--workers", type=int, default=4, help="Parallel workers for the arrival-pattern replay")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    output = args.output_dir.resolve()
    if output.exists():
        parser.error("--output-dir must be a new directory")
    result = run(output, args.workers)
    print(f"Verification {result['status']}: {output / 'verification.json'}")
