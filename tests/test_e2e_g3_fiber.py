from __future__ import annotations

import pytest

from lilies.cas import BlobStore
from lilies.manifest import load_package
from test_e2e_t_smoke import EXAMPLES, load_oracle, recorded_artifact, run_package


PACKAGE = EXAMPLES / "g3-fiber.lilies"
ORACLE = load_oracle(PACKAGE)


@pytest.fixture(scope="module")
def expected_batch():
    return ORACLE.expected_batch()


@pytest.mark.parametrize("entry_point", ["cli", "asgi"])
def test_g3_fiber_real_model_pipeline(entry_point, tmp_path, capsys, expected_batch):
    data_dir = tmp_path / "data"
    store = BlobStore(data_dir)
    slot, = load_package(PACKAGE).manifest.model_slots
    assert (slot.slot, slot.sha256, slot.filename) == ORACLE.MODEL_SLOT
    blob = store.ingest_file(ORACLE.MODEL, expected_sha256=slot.sha256)
    assert not blob.existed and blob.sha256 == slot.sha256
    assert blob.size_bytes == ORACLE.MODEL.stat().st_size
    assert store.resolve(slot.sha256) == blob.path == data_dir / "blobs" / "sha256" / slot.sha256
    assert blob.path.stat().st_mode & 0o222 == 0

    result, db = run_package(entry_point, PACKAGE, data_dir, ORACLE.REQUEST, capsys)
    assert blob.path.stat().st_mode & 0o222 == 0 and store.resolve(slot.sha256) == blob.path
    path = recorded_artifact(db, result, *ORACLE.REPORT)
    ORACLE.check_result(expected_batch, result, db.get_quarantine_rows(result["run_id"]), path)
