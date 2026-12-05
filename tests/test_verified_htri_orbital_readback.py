"""Regression coverage for restored strict publication consumers."""
import hashlib
import json

import pytest

from ciel_geometry.orbital_state_contract import (
    RECEIPT_SCHEMA,
    STATE_SCHEMA,
    summarize_verified_orbital_state,
)
from ciel_sot_agent import htri_scheduler


def test_strict_htri_does_not_promote_legacy_state(monkeypatch, tmp_path):
    monkeypatch.setattr(htri_scheduler, "_VERIFIED_STATE_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(htri_scheduler, "_COMPUTATION_PATH", tmp_path / "missing-computation.json")
    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"n_threads_optimal": 12}')
    monkeypatch.setattr(htri_scheduler, "_STATE_PATH", legacy)
    monkeypatch.setattr(htri_scheduler, "run", lambda: pytest.fail("readback must not recompute"))
    result = htri_scheduler.get_state_status()
    assert result["status"] == "unavailable"
    assert result["metrics"]["optimal_thread_count"]["value"] is None
    assert result["fallback_used"] is False


def test_orbital_reader_verifies_receipt_and_rejects_modified_source(tmp_path):
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    source, producer, output = (tmp_path / name for name in ("source", "producer", "state.json"))
    source.write_text("synthetic source")
    producer.write_text("synthetic producer")
    output.write_text(json.dumps({
        "schema": STATE_SCHEMA,
        "source": {"path": str(source), "sha256": digest(source)},
        "producer": {"path": str(producer), "sha256": digest(producer)},
        "output": {"path": str(output)},
        "inference_used": False,
        "fallback_used": False,
    }))
    receipt = tmp_path / "receipts" / output.stem / f"{digest(output)}.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({
        "schema": RECEIPT_SCHEMA,
        "source_path": str(source),
        "source_sha256": digest(source),
        "producer_path": str(producer),
        "producer_sha256": digest(producer),
        "output_path": str(output),
        "output_sha256": digest(output),
        "read_back_verified": True,
        "inference_used": False,
        "fallback_used": False,
    }))
    assert summarize_verified_orbital_state(output)["publication"]["status"] == "verified"
    source.write_text("changed since publication")
    with pytest.raises(ValueError, match="source hash"):
        summarize_verified_orbital_state(output)
