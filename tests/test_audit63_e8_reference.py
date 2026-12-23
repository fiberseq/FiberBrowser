"""Audit 63 e8: one reference contract. A page request that reads reference bases (a capture FASTA, the sequence
track) or saves its session names the reference the page shows (X-FiberBrowser-Reference); the server refuses
another one than its active reference (409 reference_mismatch, naming its own). The hg19 capture on an hg38 server
is refused, never answered with hg38 bases."""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def served(tmp_path):
    import pysam
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import genome, sessions
    from state.browser_state import BrowserState
    from state.dependencies import get_state
    fa = tmp_path / "hg38.fa"
    fa.write_text(">chr1\n" + "ACGT" * 500 + "\n")
    pysam.faidx(str(fa))
    state = BrowserState(None, None, None, None)
    assert state._load_fasta(str(fa)) is None
    state.current_genome = "hg38"
    app = FastAPI()
    app.include_router(genome.router)
    app.include_router(sessions.router)
    app.dependency_overrides[get_state] = lambda: state
    return TestClient(app), state, str(fa)


def _named(assembly, fasta=None, sequence=None):
    return {"X-FiberBrowser-Reference": json.dumps({"assembly": assembly, "fasta": fasta, "sequence": sequence})}


def test_e8_an_hg19_capture_on_an_hg38_server_is_refused_with_the_server_reference(served):
    client, state, fa = served
    r = client.get("/api/sequence?chrom=chr1&start=0&end=40", headers=_named("hg19"))
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "reference_mismatch" and "hg19" in detail["message"] and "hg38" in detail["message"]
    assert detail["reference"]["assembly"] == "hg38" and detail["reference"]["fasta"] == fa


def test_e8_the_active_reference_is_answered(served):
    client, state, fa = served
    ref = client.get("/api/status").json()["reference"]
    assert ref["assembly"] == "hg38" and ref["fasta"] == fa and ref["sequence"]
    r = client.get("/api/sequence?chrom=chr1&start=0&end=8", headers=_named("hg38", None, ref["sequence"]))
    assert r.status_code == 200 and r.json()["sequence"] == "ACGTACGT"


def test_e8_a_changed_sequence_under_the_same_assembly_is_refused(served):
    client, state, fa = served
    r = client.get("/api/sequence?chrom=chr1&start=0&end=8", headers=_named("hg38", None, "0000000000000000"))
    assert r.status_code == 409 and "changed" in r.json()["detail"]["message"]


def test_e8_a_custom_fasta_is_named_by_its_path(served, tmp_path):
    client, state, fa = served
    state.current_genome = None
    assert client.get("/api/sequence?chrom=chr1&start=0&end=8", headers=_named(None, fa)).status_code == 200
    other = str(tmp_path / "elsewhere" / "hg38.fa")
    r = client.get("/api/sequence?chrom=chr1&start=0&end=8", headers=_named(None, other))
    assert r.status_code == 409 and r.json()["detail"]["reference"]["assembly"] is None


def test_e8_without_the_header_nothing_is_checked(served):
    client, *_ = served       # Python, headless and notebook clients read the server's own reference
    assert client.get("/api/sequence?chrom=chr1&start=0&end=8").status_code == 200


def test_e8_a_malformed_header_is_a_bad_request(served):
    client, *_ = served
    r = client.get("/api/sequence?chrom=chr1&start=0&end=8", headers={"X-FiberBrowser-Reference": "hg19"})
    assert r.status_code == 400


def test_e8_a_session_saved_for_another_reference_is_refused(served):
    client, *_ = served
    r = client.post("/api/session/export", json={"chrom": "chr1", "start": 0, "end": 100, "frontend_state": {}},
                    headers=_named("hg19"))
    assert r.status_code == 409 and r.json()["detail"]["reference"]["assembly"] == "hg38"
