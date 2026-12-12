"""Train solely on the earlier SECOM dates and materialize the tutorial data."""
from argparse import ArgumentParser
from collections import Counter
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
import json
import os
import re
import tempfile

for variable in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS'):
    os.environ[variable] = '1'

import numpy as np
import scipy
import sklearn
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

PACKAGE = Path(__file__).resolve().parents[1]
ARCHIVE_SHA256 = "eea568baf3c2229096d7d294cf0b096b5502bd96d92c0b80a65b84714059be8e"
ATTRIBUTION = {
    "title": "SECOM",
    "authors": ["Michael McCann", "Adrian Johnston"],
    "year": 2008,
    "publisher": "UCI Machine Learning Repository",
    "doi": "10.24432/C54305",
    "url": "https://archive.ics.uci.edu/dataset/179/secom",
    "license": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/",
    "changes": "Chronological subsets, selected sensor columns, NaN encoded as null, source-row IDs and ISO timestamps",
}


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def read_archive(path):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("SECOM archive SHA-256 mismatch")
    with ZipFile(BytesIO(raw)) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    x = np.loadtxt(BytesIO(members["secom.data"]))
    metadata = [
        (int(label), datetime.strptime(stamp, "%d/%m/%Y %H:%M:%S"), index)
        for index, (label, stamp) in enumerate(
            re.fullmatch(r'(-1|1)\s+"([^"]+)"', line).groups()
            for line in members["secom_labels.data"].decode("ascii").splitlines()
        )
    ]
    # The archive has 590 numeric columns; UCI lists 591 attributes with timestamps described separately.
    if x.shape != (1567, 590) or len(metadata) != len(x) or np.isinf(x).any():
        raise ValueError("Unexpected SECOM matrix or label shape")
    return x, sorted(metadata, key=lambda row: (row[1], row[2])), members


def fit(x, y):
    # Rank absolute Pearson association after train-median imputation.
    missing = np.isnan(x).mean(axis=0)
    candidates = np.flatnonzero(missing <= 0.20)
    c = x[:, candidates]
    medians = np.nanmedian(c, axis=0)
    filled = np.where(np.isnan(c), medians, c)
    scaler = StandardScaler().fit(filled)
    standardized = scaler.transform(filled)
    target = (y - y.mean()) / y.std()
    strength = np.abs(standardized.T @ target) / len(y)
    ranked = sorted(np.flatnonzero(scaler.var_ > 0), key=lambda i: (-strength[i], candidates[i]))
    selected = ranked[:14]
    critical = next(i for i in selected if 0 < missing[candidates[i]] <= 0.08)
    estimator = LogisticRegression(C=0.25, solver="lbfgs", class_weight="balanced", max_iter=1000)
    estimator.fit(standardized[:, selected], y)
    features = [
        dict(name=f"sensor_{candidates[i]:03}", index=int(candidates[i]), critical=bool(i == critical),
             median=float(medians[i]), mean=float(scaler.mean_[i]), scale=float(scaler.scale_[i]))
        for i in selected
    ]
    return dict(format="lilies-logreg-v1", source_doi=ATTRIBUTION["doi"],
                decision_threshold=0.5, features=features, intercept=float(estimator.intercept_[0]),
                coefficients=estimator.coef_[0].tolist())


def class_counts(rows):
    counts = Counter(label for label, _, _ in rows)
    return {"pass": counts[-1], "fail": counts[1]}


def train_export(archive, output):
    x, rows, members = read_archive(archive)
    cutoff = rows[4 * len(rows) // 5][1].date()
    train = [row for row in rows if row[1].date() < cutoff]
    held_out = rows[len(train):]
    day_counts = Counter(stamp.date() for _, stamp, _ in held_out)
    dates = [date for date, count in sorted(day_counts.items()) if count >= 15][:3]
    # Blind sensors and labels do not participate in fitting, ranking or date selection.
    model = fit(x[[i for _, _, i in train]], np.array([label == 1 for label, _, _ in train], dtype=int))
    batches = {day.isoformat(): [] for day in dates}
    truth = {}
    for label, stamp, index in held_out:
        day = stamp.date().isoformat()
        if day not in batches or len(batches[day]) == 25:
            continue
        form_id = f"secom-{index + 1:04}"
        form = dict(form_id=form_id, inspected_at=stamp.isoformat(), batch_date=day)
        for feature in model["features"]:
            value = x[index, feature["index"]]
            form[feature["name"]] = None if np.isnan(value) else float(value)
        batches[day].append(form)
        truth[form_id] = dict(failed=label == 1, source_row_1_based=index + 1, inspected_at=stamp.isoformat())
    assert len(dates) == 3 and len(truth) == sum(len(forms) for forms in batches.values())
    data = {
        "dev/wafer_logreg_v1.model.json": model,
        "mocks/seed_batches.json": {"attribution": ATTRIBUTION, "batches": batches},
        "tests/ground_truth_blind.json": {"attribution": ATTRIBUTION, "labels": truth},
    }
    content = {name: json_bytes(doc) for name, doc in data.items()}
    lock = dict(
        dataset=ATTRIBUTION, archive_sha256=ARCHIVE_SHA256,
        member_sha256={name: sha256(raw).hexdigest() for name, raw in members.items()},
        artifact_sha256={name: sha256(raw).hexdigest() for name, raw in content.items()},
        rows=len(rows), sensor_columns=x.shape[1], classes=class_counts(rows),
        split=dict(rule="Stable sort by timestamp then original row; hold out entire dates at or after the date of zero-based row floor(0.8*N). Export up to the first 25 chronological rows of each of the earliest three held-out days having at least 15 rows, using timestamps and counts only.",
                   train_before=cutoff.isoformat(), train_rows=len(train), train_classes=class_counts(train),
                   held_out_rows=len(held_out), held_out_classes=class_counts(held_out),
                   demo_batches={date: len(forms) for date, forms in batches.items()},
                   unused_held_out_rows=len(held_out) - len(truth)),
        training=dict(feature_selection="Drop >20% train missingness and constants; top 14 absolute Pearson scores after train-median imputation and scaling. First ranked sensor with 0–8% (exclusive of zero) train missingness is critical.",
                      model="LogisticRegression(C=0.25, solver=lbfgs, class_weight=balanced, max_iter=1000)",
                      numpy=np.__version__, scipy=scipy.__version__, scikit_learn=sklearn.__version__),
    )
    content["dev/dataset.lock.json"] = json_bytes(lock)
    for name, raw in content.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    print(json.dumps(lock["artifact_sha256"], indent=2))


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path(tempfile.gettempdir()) / "secom.zip")
    parser.add_argument("--output-root", type=Path, default=PACKAGE)
    args = parser.parse_args()
    train_export(args.archive, args.output_root)
