"""Analyse an experiment in Python (U.6): its runs as a DataFrame, and the report's paired effect recomputed.

pandas is optional (the `analysis` extra) and imported inside the functions that need it. `paired_effect` needs
nothing but the standard library once you have the table (any object with `.to_dict("records")` works).

    from maef_api.analysis import load_experiment, paired_effect
    df = load_experiment("exp-id")                      # from the API (MAEF_API_URL, MAEF_API_TOKEN)
    df = load_experiment("exp-id.tar.gz")               # or from `maef experiment export` (folder or tarball)
    paired_effect(df, "success", "plain", "careful")    # the number the report prints as the difference

The columns are those of `maef experiment results` (see `experiments/results.py` and docs/ANALYSIS.md).
"""

import io
import math
import tarfile
from pathlib import Path
from typing import Any

INSTALL_HINT = "install with: uv pip install 'maef-control-plane[analysis]' (or uv sync --extra analysis in a checkout)"
RESULTS_FILE = "results.csv"
_NO_TABLE = "{path} has no results.csv: it is not a `maef experiment export` bundle (or an old one)"


class AnalysisError(Exception):
    """Something the caller can act on: the message says what."""


def _pandas():
    try:
        import pandas as pd
    except ImportError as exc:
        raise AnalysisError(f"this needs pandas, which is the optional `analysis` extra; {INSTALL_HINT}") from exc
    return pd


def _read_csv(data: bytes):
    pd = _pandas()
    df = pd.read_csv(io.BytesIO(data), dtype={"variant": "string", "ending": "string"})
    for col in ("counted",):
        if col in df and df[col].dtype == object:
            df[col] = df[col].astype(str).str.lower().eq("true")
    return df


def _from_bundle(path: Path):
    if path.is_dir():
        file = path / RESULTS_FILE
        if not file.is_file():
            raise AnalysisError(
                f"{path} has no {RESULTS_FILE}: it is not a `maef experiment export` bundle (or an old one)"
            )
        return _read_csv(file.read_bytes())
    try:
        with tarfile.open(path, mode="r:*") as tar:
            for member in tar.getmembers():
                if member.isfile() and member.name.partition("/")[2] == RESULTS_FILE:
                    handle = tar.extractfile(member)
                    if handle is not None:
                        return _read_csv(handle.read())
    except tarfile.TarError as exc:
        raise AnalysisError(f"{path} is not a folder or a .tar.gz bundle: {exc}") from exc
    raise AnalysisError(_NO_TABLE.format(path=path))


def _from_project(path: Path, experiment: str | None):
    """Read straight from a project's own store (what `maef demo --keep DIR` leaves): no server needed."""
    from .artifacts import LocalArtifactStore
    from .experiments import results
    from .ledger import Ledger

    ledger = Ledger.open(path / "runs" / "maef.db")
    ids = [r.id for r in ledger.list_experiments()]
    if experiment is None:
        if len(ids) != 1:
            raise AnalysisError(f"{path} holds {len(ids)} experiments; pass experiment=<id> ({', '.join(ids[:5])})")
        experiment = ids[0]
    elif experiment not in ids:
        raise AnalysisError(f"no experiment {experiment!r} in {path}")
    table = results.build_table(ledger, LocalArtifactStore(path / "artifacts"), experiment)
    return _pandas().DataFrame(table["rows"], columns=table["columns"])


def load_experiment(
    id_or_path: str | Path, *, api_url: str | None = None, token: str | None = None, experiment: str | None = None
):
    """The runs of an experiment as a DataFrame, one row per run (every attempt).

    `id_or_path` is, if it exists on disk, an export bundle (a folder, or the `.tar.gz` `maef experiment export`
    writes) or a project folder with `runs/maef.db` (read directly; `experiment` picks one when it holds several);
    else an experiment id read from the API at `api_url` (default `MAEF_API_URL`) with `token` (default
    `MAEF_API_TOKEN`). Raises `AnalysisError` when pandas is missing, the bundle has no table, or the API says no."""
    pd = _pandas()
    path = Path(str(id_or_path)).expanduser()
    if path.exists():
        if (path / "runs" / "maef.db").is_file():
            return _from_project(path, experiment)
        return _from_bundle(path)
    from .client import HttpTransport, MaefClient, MaefClientError

    try:
        client = MaefClient(HttpTransport(api_url, token=token))
        table = client.experiment_results(str(id_or_path))
    except MaefClientError as exc:
        raise AnalysisError(f"could not read experiment {id_or_path!r} from the API: {exc}") from exc
    df = pd.DataFrame(table["rows"], columns=table["columns"])
    if "variant" in df:
        df["variant"] = df["variant"].astype("string")
    return df


def _records(df) -> list[dict[str, Any]]:
    return df.to_dict("records") if hasattr(df, "to_dict") else list(df)


def _isnull(x: Any) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x)) or str(x) in ("<NA>", "nan", "NaT")


def paired_effect(df, metric: str, arm_a: str, arm_b: str, *, split: str | None = None) -> dict[str, Any]:
    """The report's paired difference of `arm_b` against the baseline `arm_a` on `metric`, from the table.

    Exactly the report's pairing: only `counted` rows (latest attempt, not abandoned, the agent's own ending) with
    a value; the unit is the instance (task family, seed, noise level); repeats of one arm on one instance are
    averaged first; only instances both arms have are paired; the difference is `b - a` per instance and the effect
    is its mean. `split` keeps one split's rows (the report's headline uses the held-out splits when the spec has
    any, else all of them; the per-split tables are one split each).

    Returns {metric, baseline, other, n_pairs, mean_diff, mean_baseline, mean_other, dropped_baseline_only,
    dropped_other_only, instances: [{family, seed, noise, baseline, other, diff}]};
    `mean_diff` is None when no instance is shared. The interval and the verdict stay the report's job
    (bootstrap and permutation tests)."""
    rows = _records(df)
    if rows and metric not in rows[0]:
        raise AnalysisError(f"no column {metric!r} in the table; metrics: see the experiment spec or `df.columns`")
    groups: dict[str, dict[tuple, list[float]]] = {arm_a: {}, arm_b: {}}
    for r in rows:
        if r["arm"] not in groups or not _truthy(r["counted"]) or _isnull(r[metric]):
            continue
        if split is not None and r["split"] != split:
            continue
        key = (r["task_family"], int(r["seed"]), int(r["noise"]))
        groups[r["arm"]].setdefault(key, []).append(float(r[metric]))
    base, other = groups[arm_a], groups[arm_b]
    keys = sorted(set(base) & set(other))
    inst = [
        {
            "family": k[0],
            "seed": k[1],
            "noise": k[2],
            "baseline": (b := math.fsum(base[k]) / len(base[k])),
            "other": (o := math.fsum(other[k]) / len(other[k])),
            "diff": o - b,
        }
        for k in keys
    ]
    n = len(inst)

    def mean(name: str) -> float | None:
        return math.fsum(i[name] for i in inst) / n if n else None

    return {
        "metric": metric,
        "baseline": arm_a,
        "other": arm_b,
        "n_pairs": n,
        "mean_diff": mean("diff"),
        "mean_baseline": mean("baseline"),
        "mean_other": mean("other"),
        "dropped_baseline_only": len(set(base) - set(other)),
        "dropped_other_only": len(set(other) - set(base)),
        "instances": inst,
    }


def _truthy(x: Any) -> bool:
    return x is True or str(x).lower() == "true"
