"""Run the season optimizer from the command line, with checkpoints, for long time-limited runs.

    python run_season.py --hours 72                 # GW1-30, stop after 72 hours
    python run_season.py --hours 72 --resume        # warm start from the last checkpoint after a crash
    python run_season.py --hours 72 --warmup-hours 2 --warmup-threshold 1.2
                                                    # first a pruned solve, then warm start the full one

The incumbent is saved to solutions/checkpoints/through_XX/ during the run (at most once a minute).
At the end the solution is validated, scored and saved with save_solution as usual.
Ctrl+C stops the solver early and still saves the best solution found.
"""
import argparse
import ctypes
import shutil
import sys
import time
from pathlib import Path

from core.io import load_parquet, save_solution, SOLUTIONS_DIR
from core.scoring import score_play
from core.validation import validate_play
from optimizer.checkpoint import load_start_values
from optimizer.pruning import prune_by_three_score_per_price
from optimizer.solve import solve_all_gameweeks


def keep_awake() -> None:
    """Stop Windows from going to sleep while this process runs (has no effect on forced update restarts)."""
    if sys.platform == "win32":
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


def back_up(directory: Path) -> None:
    """Keep an earlier checkpoint instead of overwriting it."""
    if (directory / "values.parquet").exists():
        backup = directory.with_name(f"{directory.name}_until_{time.strftime('%Y%m%d_%H%M%S')}")
        shutil.copytree(directory, backup)
        print(f"Backed up the previous checkpoint to {backup}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--through-gw", type=int, default=30)
    parser.add_argument("--hours", type=float, required=True, help="time limit of the main solve")
    parser.add_argument("--gap", type=float, default=1e-4)
    parser.add_argument("--resume", action="store_true", help="warm start from the checkpoint of an earlier run")
    parser.add_argument("--warmup-hours", type=float, default=0, help="time limit of a pruned solve run first (0 = none)")
    parser.add_argument("--nodefile-start", type=float, default=8,
                        help="GB of search tree kept in memory before Gurobi writes nodes to disk (0 = never)")
    parser.add_argument("--warmup-threshold", type=float, default=1.2, help="threshold for prune_by_three_score_per_price")
    args = parser.parse_args()

    keep_awake()
    stats = load_parquet("player_data.parquet")
    stats = stats[stats["gw"] <= args.through_gw]
    run_dir = SOLUTIONS_DIR / "checkpoints" / f"through_{args.through_gw:02d}"
    warmup_dir = run_dir.with_name(run_dir.name + "_warmup")

    solver_params = {}
    if args.nodefile_start > 0:
        # Node files go next to the checkpoints (gitignored); there is plenty of disk, not of RAM
        nodefile_dir = run_dir.with_name(run_dir.name + "_nodefiles")
        nodefile_dir.mkdir(parents=True, exist_ok=True)
        solver_params = {"NodefileStart": args.nodefile_start, "NodefileDir": str(nodefile_dir)}

    start_values = None
    if args.resume:
        candidates = [d for d in (run_dir, warmup_dir) if (d / "values.parquet").exists()]
        if not candidates:
            sys.exit(f"--resume: no checkpoint found in {run_dir} or {warmup_dir}. Run without --resume first.")
        source = candidates[0]
        start_values = load_start_values(source)
        print(f"Warm start from {source}")
    elif args.warmup_hours > 0:
        back_up(warmup_dir)
        print(f"Warm-up: pruned solve for {args.warmup_hours} h")
        solve_all_gameweeks(stats, pruned_keys=prune_by_three_score_per_price(stats, args.warmup_threshold),
                            time_limit=args.warmup_hours * 3600, checkpoint_dir=warmup_dir, solver_params=solver_params,
                            log_path=str(warmup_dir / "gurobi.log"))
        start_values = load_start_values(warmup_dir)

    back_up(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    picks, chips, convergence = solve_all_gameweeks(stats, gap=args.gap, time_limit=args.hours * 3600,
                                                    checkpoint_dir=run_dir, start_values=start_values, solver_params=solver_params,
                                                    log_path=str(run_dir / "gurobi.log"))

    errors = validate_play(picks, chips, stats)
    print("Validation:", "OK" if not errors else errors)
    print("Score:", score_play(picks, chips, stats)["total"])
    if len(convergence):
        last = convergence.iloc[-1]
        print(f"Best objective {last.best_obj:.0f}, bound {last.best_bound:.0f}")
    save_solution(picks, chips, through_gw=args.through_gw, convergence=convergence)


if __name__ == "__main__":
    main()
