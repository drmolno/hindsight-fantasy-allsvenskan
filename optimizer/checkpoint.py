"""Save the incumbent to disk while Gurobi runs, so a long solve survives a crash or reboot.

A checkpoint directory holds:
  values.parquet       every nonzero variable value of the incumbent (to resume via start_values)
  picks.parquet        the incumbent's picks, ready for validate_play / score_play
  chips.parquet        the incumbent's chips
  convergence.parquet  the incumbent/bound log so far
  meta.json            objective, solver time and wall-clock time of the checkpoint
"""
import json
import os
import time
from pathlib import Path

import pandas as pd
import pulp
from gurobipy import GRB


def _write_atomic(df_or_text, path: Path) -> None:
    # Write to a temp file and rename, so a crash mid-write never leaves a broken checkpoint
    tmp = path.with_name(path.name + ".tmp")
    if isinstance(df_or_text, pd.DataFrame):
        df_or_text.to_parquet(tmp)
    else:
        tmp.write_text(df_or_text, encoding="utf-8")
    os.replace(tmp, path)


class Checkpointer:
    """Called from the Gurobi callback. Writes at most once per min_interval seconds."""

    def __init__(self, directory, prob, extract, convergence_rows, min_interval: float = 60.0):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.prob = prob
        self.extract = extract                  # function value_of(var) -> (picks, chips)
        self.convergence_rows = convergence_rows
        self.min_interval = min_interval
        self.lp_vars = None
        self.pending = None                     # (runtime, obj, values) not yet written
        self.last_write = -float("inf")

    def on_solution(self, model) -> None:
        """Call at where == MIPSOL."""
        if self.lp_vars is None:
            self.lp_vars = self.prob.variables()
            self.grb_vars = [v.solverVar for v in self.lp_vars]
        values = model.cbGetSolution(self.grb_vars)
        self.pending = (model.cbGet(GRB.Callback.RUNTIME), model.cbGet(GRB.Callback.MIPSOL_OBJ), values)
        self.maybe_flush()

    def maybe_flush(self, force: bool = False) -> None:
        if self.pending is None:
            return
        if not force and time.monotonic() - self.last_write < self.min_interval:
            return
        runtime, obj, values = self.pending
        self.write(runtime, obj, values)
        self.pending = None
        self.last_write = time.monotonic()

    def write(self, runtime: float, obj: float, values: list[float]) -> None:
        by_name = {}
        rows = []
        for var, x in zip(self.lp_vars, values):
            if var.cat == pulp.LpInteger:   # PuLP stores binaries as integers in [0, 1]
                x = round(x)
            by_name[var.name] = x
            if x != 0:
                rows.append((var.name, float(x)))
        picks, chips = self.extract(lambda v: by_name.get(v.name, 0))

        d = self.directory
        _write_atomic(pd.DataFrame(rows, columns=["name", "value"]), d / "values.parquet")
        _write_atomic(picks, d / "picks.parquet")
        _write_atomic(chips, d / "chips.parquet")
        _write_atomic(pd.DataFrame(self.convergence_rows, columns=["time", "best_obj", "best_bound", "new_obj", "new_bound"]),
                      d / "convergence.parquet")
        meta = {"objective": obj, "solver_time_s": runtime, "written_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _write_atomic(json.dumps(meta, indent=2), d / "meta.json")
        print(f"[checkpoint] objective {obj:.0f} at {runtime:.0f}s -> {d}", flush=True)


def load_checkpoint(directory) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict]:
    """picks, chips, convergence and meta of a checkpoint."""
    d = Path(directory)
    return (pd.read_parquet(d / "picks.parquet"), pd.read_parquet(d / "chips.parquet"),
            pd.read_parquet(d / "convergence.parquet"), json.loads((d / "meta.json").read_text(encoding="utf-8")))


def load_start_values(directory) -> dict[str, float]:
    """Variable values of a checkpoint, to pass as start_values to solve_all_gameweeks.

    Works across runs on the same gameweeks with different pruning or chips, as long as the
    checkpointed solution is feasible for the new run (e.g. pruned run -> unpruned run).
    """
    df = pd.read_parquet(Path(directory) / "values.parquet")
    return dict(zip(df["name"], df["value"]))
