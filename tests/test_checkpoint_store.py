"""Unit tests for durable content-addressed checkpoint storage (services/checkpoint_store.py)."""
from __future__ import annotations

import gzip
import json
import os

import pytest

from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    compute_payload_content_digest,
)
from services.checkpoint_store import CheckpointStore


def _make_payload(tag: str, *, shared_clusters: dict | None = None) -> dict:
    clustering = shared_clusters if shared_clusters is not None else {
        "ds1": {"assignments": {f"read_{i}": i % 3 for i in range(400)}},
    }
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": {
            "version": "2.0",
            "viewport": {"chrom": "chr1", "start": 0, "end": 1000},
            "datasets": [{"id": "ds1", "label": tag, "paths": ["/tmp/a.bam"]}],
            "clustering": clustering,
            "frontend": {"sessionName": tag, "clusterAssignments": {"ds1": clustering["ds1"]["assignments"]}},
        },
        "read_settings": {"revision": 1},
        "panel_read_scopes": {"ds1": {"panel_id": "ds1", "dataset_id": "ds1", "displayed_ids": ["read_0", "read_1"]}},
        "strong_fingerprints": {},
        "capture_mode": "headless",
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


def test_deduplication_and_reference_safe_deletion(tmp_path):
    store = CheckpointStore("proj-dedup0001", root_dir=str(tmp_path))
    shared = {"ds1": {"assignments": {f"read_{i}": i % 4 for i in range(1500)}}}

    rec_a = store.save_checkpoint(
        name="Checkpoint A",
        payload=_make_payload("A", shared_clusters=shared),
        summary={"dataset_count": 1},
        created_at="2026-06-01T10:00:00+00:00",
    )
    bytes_after_a = store.physical_bytes()

    rec_b = store.save_checkpoint(
        name="Checkpoint B",
        payload=_make_payload("B", shared_clusters=shared),
        summary={"dataset_count": 1},
        created_at="2026-06-01T10:05:00+00:00",
    )
    bytes_after_b = store.physical_bytes()

    # Large shared cluster assignments object must be deduplicated across A and B.
    shared_refs = set(rec_a["object_refs"]) & set(rec_b["object_refs"])
    assert len(shared_refs) >= 2
    assert bytes_after_b < bytes_after_a * 1.4

    # Deleting A must keep shared objects alive so B still loads cleanly.
    del_a = store.delete_checkpoint(rec_a["id"])
    assert del_a["deleted"] is True
    loaded_b_rec, loaded_b_payload = store.load_payload(rec_b["id"])
    assert loaded_b_rec["name"] == "Checkpoint B"
    assert len(loaded_b_payload["session"]["clustering"]["ds1"]["assignments"]) == 1500

    # Deleting B reclaims all remaining objects (only empty manifest.json remains in physical_bytes).
    del_b = store.delete_checkpoint(rec_b["id"])
    assert del_b["reclaimed_objects"] > 0
    remaining_objects = [p for p in (tmp_path / "proj-dedup0001" / "objects").rglob("*") if p.is_file()]
    assert remaining_objects == []
    assert store.physical_bytes() == (tmp_path / "proj-dedup0001" / "manifest.json").stat().st_size
    assert store.list_records() == []


def test_corrupt_object_digest_refused(tmp_path):
    store = CheckpointStore("proj-corrupt01", root_dir=str(tmp_path))
    rec = store.save_checkpoint(
        name="Good",
        payload=_make_payload("good"),
        summary={"dataset_count": 1},
        created_at="2026-06-01T10:00:00+00:00",
    )
    # Tamper with one deduplicated object on disk (valid gzip JSON, wrong content).
    target_digest = next(d for d in rec["object_refs"] if d != rec["state_ref"])
    obj_path = store._object_path(target_digest)
    with open(obj_path, "wb") as fh:
        fh.write(gzip.compress(b'{"tampered":true}'))

    with pytest.raises(CheckpointRefusalError) as exc_info:
        store.load_payload(rec["id"])
    assert exc_info.value.code == "corrupt_checkpoint"

    # Missing object file also fails with corrupt_checkpoint.
    os.unlink(obj_path)
    with pytest.raises(CheckpointRefusalError) as exc_info2:
        store.load_payload(rec["id"])
    assert exc_info2.value.code == "corrupt_checkpoint"


def test_crash_during_write_preserves_previous_manifest(tmp_path, monkeypatch):
    store = CheckpointStore("proj-atomic01", root_dir=str(tmp_path))
    rec_1 = store.save_checkpoint(
        name="Committed first",
        payload=_make_payload("first"),
        summary={"dataset_count": 1},
        created_at="2026-06-01T10:00:00+00:00",
    )

    real_replace = os.replace

    def fail_on_manifest(src, dst):
        if str(dst).endswith("manifest.json"):
            raise OSError("simulated power loss during manifest publish")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_on_manifest)
    with pytest.raises(OSError, match="simulated power loss"):
        store.save_checkpoint(
            name="Interrupted second",
            payload=_make_payload("second"),
            summary={"dataset_count": 1},
            created_at="2026-06-01T10:05:00+00:00",
        )
    monkeypatch.setattr(os, "replace", real_replace)

    # Previous manifest and checkpoint 1 remain intact and readable.
    records = store.list_records()
    assert [r["id"] for r in records] == [rec_1["id"]]
    _, loaded = store.load_payload(rec_1["id"])
    assert loaded["session"]["datasets"][0]["label"] == "first"


def test_checkpoint_names_never_become_filesystem_paths(tmp_path):
    store = CheckpointStore("proj-safepath", root_dir=str(tmp_path))
    tricky = "../../../etc/passwd\x00weird/name"
    rec = store.save_checkpoint(
        name=tricky,
        payload=_make_payload("safe"),
        summary={"dataset_count": 1},
        created_at="2026-06-01T10:00:00+00:00",
    )
    assert rec["name"] == tricky
    assert rec["id"].startswith("cp-")
    assert os.path.dirname(store._checkpoint_path(rec["id"])) == store.checkpoints_dir


def test_manual_checkpoint_quota_and_expanded_size_limit(tmp_path):
    store = CheckpointStore(
        "proj-quota001",
        root_dir=str(tmp_path),
        max_manual_checkpoints=2,
        max_expanded_bytes=500_000,
    )
    store.save_checkpoint(name="One", payload=_make_payload("1"), summary={}, created_at="2026-06-01T10:00:00+00:00")
    store.save_checkpoint(name="Two", payload=_make_payload("2"), summary={}, created_at="2026-06-01T10:01:00+00:00")
    with pytest.raises(CheckpointRefusalError) as exc_info:
        store.save_checkpoint(name="Three", payload=_make_payload("3"), summary={}, created_at="2026-06-01T10:02:00+00:00")
    assert exc_info.value.code == "checkpoint_quota_exceeded"

    tiny_store = CheckpointStore("proj-tiny0001", root_dir=str(tmp_path), max_expanded_bytes=128)
    with pytest.raises(CheckpointRefusalError) as exc_size:
        tiny_store.save_checkpoint(name="Big", payload=_make_payload("big"), summary={}, created_at="2026-06-01T10:00:00+00:00")
    assert exc_size.value.code == "checkpoint_too_large"


def test_storage_safety_invariants(tmp_path, monkeypatch):
    """Verify multi-digit integer key canonical digests, bounded gzip decompression,
    orphan-free quota refusals, lab-member override partitioning, and strict ID matching."""
    import gzip
    from types import SimpleNamespace
    from services.checkpoint_store import checkpoint_store_root, valid_checkpoint_id, valid_project_id

    # LOW-2: strict full-string ID validation rejects trailing newlines
    assert not valid_checkpoint_id("cp-abcdef123456\n")
    assert not valid_project_id("proj-abcdef123456\n")

    # #12: multi-digit integer dict keys (2 vs 10) produce identical content_digest before and after JSON round-trip
    store = CheckpointStore("proj-multidig", root_dir=str(tmp_path))
    payload = _make_payload("multi")
    payload["session"]["clustering"] = {
        "ds1": {
            "assignments": {"r1": 2, "r2": 10},
            "element_info": {
                "n_elements": 11,
                "cluster_patterns": {2: [1, 0], 10: [0, 1]},
                "element_read_ids": {2: ["r1"], 10: ["r2"]},
            },
        }
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    rec = store.save_checkpoint(name="Multi-digit", payload=payload, summary={}, created_at="2026-06-01T10:00:00+00:00")
    _, loaded = store.load_payload(rec["id"])
    assert compute_payload_content_digest(loaded) == loaded["content_digest"] == rec["content_digest"]

    # #29: rejected project storage quota leaves ZERO newly written orphan objects behind
    quota_store = CheckpointStore("proj-qorphan1", root_dir=str(tmp_path), max_project_bytes=32)
    assert quota_store.physical_bytes() == 0
    with pytest.raises(CheckpointRefusalError) as exc_q:
        quota_store.save_checkpoint(name="Too big for quota", payload=_make_payload("q"), summary={}, created_at="2026-06-01T10:00:00+00:00")
    assert exc_q.value.code == "project_storage_quota_exceeded"
    assert quota_store.physical_bytes() == 0

    # #22: decompression bomb on load is refused with corrupt_checkpoint before unbounded expansion
    bomb_store = CheckpointStore("proj-bomb0001", root_dir=str(tmp_path), max_expanded_bytes=16384)
    small_rec = bomb_store.save_checkpoint(name="Small", payload=_make_payload("s"), summary={}, created_at="2026-06-01T10:00:00+00:00")
    obj_path = bomb_store._object_path(small_rec["state_ref"])
    with open(obj_path, "wb") as fh:
        fh.write(gzip.compress(b"A" * 50_000, compresslevel=9))
    with pytest.raises(CheckpointRefusalError) as exc_bomb:
        bomb_store.load_payload(small_rec["id"])
    assert exc_bomb.value.code == "corrupt_checkpoint"

    # #30: FIBERBROWSER_CHECKPOINT_DIR override still enforces lab-member partitioning in lab mode
    override_dir = str(tmp_path / "custom_lab_root")
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", override_dir)
    monkeypatch.setattr("services.runtime.get_lab_mode", lambda: True)
    monkeypatch.setattr("services.lab.get_config", lambda: SimpleNamespace(state_dir=str(tmp_path / "unused")))
    monkeypatch.setattr("services.runtime.current_lab_user", lambda: SimpleNamespace(name="lab_user_1"))
    r1 = checkpoint_store_root()
    monkeypatch.setattr("services.runtime.current_lab_user", lambda: SimpleNamespace(name="lab_user_2"))
    r2 = checkpoint_store_root()
    assert r1 != r2
    assert r1.startswith(override_dir) and r2.startswith(override_dir)
