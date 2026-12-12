"""Independent vectorized SECOM oracle. No import of the runtime step."""
from pathlib import Path
import json

import numpy as np
from scipy.special import expit

ROOT = Path(__file__).resolve().parents[1]


def load(relative_path):
    return json.loads((ROOT / relative_path).read_bytes())


def evaluate(rows, version):
    if not rows:
        return {}
    model = load("dev/wafer_logreg_v1.model.json")
    features = model["features"]
    # Seed and oracle inputs use numbers/null, not browser editor strings.
    raw = np.array([[row[f["name"]] for f in features] for row in rows], dtype=np.float64)
    missing = np.isnan(raw)
    medians = np.array([f["median"] for f in features])
    means = np.array([f["mean"] for f in features])
    scales = np.array([f["scale"] for f in features])
    with np.errstate(over="ignore"):
        normalized = (np.where(missing, medians, raw) - means) / scales
    extreme = ~np.isfinite(normalized) | (np.abs(normalized) > 1e6)
    normalized = np.where(extreme, (medians - means) / scales, normalized)
    probabilities = expit(normalized @ np.asarray(model["coefficients"]) + model["intercept"])
    threshold = model["decision_threshold"]
    margin = {"1.0.0": 0.08, "1.1.0": 0.05}[version]
    review = (extreme.any(axis=1) | missing[:, [f["critical"] for f in features]].any(axis=1)
              | (np.abs(probabilities - threshold) <= margin))
    badges = np.select(
        [review, (probabilities >= threshold) & (probabilities < 0.75) & (version == "1.1.0"),
         probabilities >= threshold],
        ["🟡 待人工复核", "🟠 重点巡检", "🔴 高危预警"], default="🟢 正常放行",
    )
    return {
        row["form_id"]: {"probability": float(p), "quarantine": bool(q), "badge": str(b)}
        for row, p, q, b in zip(rows, probabilities, review, badges)
    }


def blind_metrics(expected):
    """Evaluate the unrounded score at 0.5 against real test labels, before routing."""
    labels = load("tests/ground_truth_blind.json")["labels"]
    p = np.array([value["probability"] >= 0.5 for value in expected.values()], dtype=bool)
    y = np.array([labels[form_id]["failed"] for form_id in expected], dtype=bool)
    return dict(tp=int(np.sum(p & y)), tn=int(np.sum(~p & ~y)),
                fp=int(np.sum(p & ~y)), fn=int(np.sum(~p & y)))


if __name__ == "__main__":
    all_rows = [r for batch in load("mocks/seed_batches.json")["batches"].values() for r in batch]
    print(json.dumps(blind_metrics(evaluate(all_rows, "1.0.0"))))
