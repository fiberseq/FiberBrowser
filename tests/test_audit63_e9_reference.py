"""Audit 63 e9: the reference contract on a public server and with any FASTA path.

- The shared response cache never answers one reference claim with another's answer (H5): an hg19 claim after an
  hg38 one for the same coordinates is refused, not replayed.
- A public server shows the page its FASTA's file name only; the page's claim (that name with the server's sequence
  token) is the active reference (M2).
- The page percent-encodes its claim (a FASTA path outside Latin-1); the server reads it (M3).
"""
from __future__ import annotations

import json
from urllib.parse import quote

import pytest

from test_audit63_e8_reference import served  # noqa: F401
from test_public_protection import DEMO_BAM, limits, public_catalog, _visitor  # noqa: F401


def _raw(claim: dict) -> dict:
    """A claim as plain JSON (Python and headless clients; still read)."""
    return {"X-FiberBrowser-Reference": json.dumps(claim)}


def _encoded(claim: dict) -> dict:
    return {"X-FiberBrowser-Reference": quote(json.dumps(claim), safe="")}


def test_e9_a_percent_encoded_claim_with_a_non_latin_path_is_read(served):
    client, state, fa = served
    state.current_genome = None
    ok = client.get("/api/sequence?chrom=chr1&start=0&end=8",
                    headers=_encoded({"assembly": None, "fasta": fa, "sequence": None}))
    assert ok.status_code == 200 and ok.json()["sequence"] == "ACGTACGT"
    other = client.get("/api/sequence?chrom=chr1&start=0&end=8",
                       headers=_encoded({"assembly": None, "fasta": "/Users/李/参考/ref.fa", "sequence": None}))
    assert other.status_code == 409 and "参考" in other.json()["detail"]["message"]


def test_e9_a_redacted_fasta_name_with_the_server_token_is_the_active_reference(served, monkeypatch):
    from services import runtime
    client, state, fa = served
    state.current_genome = None
    token = client.get("/api/status").json()["reference"]["sequence"]
    name = fa.rsplit("/", 1)[-1]
    url = "/api/sequence?chrom=chr1&start=0&end=8"
    # the token decides: what a public page holds (the file name and the token) is the active reference
    assert client.get(url, headers=_raw({"assembly": None, "fasta": name, "sequence": token})).status_code == 200
    # a bare file name without a token: only a public server (which shows the page no more) takes it; elsewhere
    # another project's ref.fa is another reference
    bare = {"assembly": None, "fasta": name, "sequence": None}
    assert client.get(url, headers=_raw(bare)).status_code == 409
    monkeypatch.setattr(runtime, "_public_mode", True)
    assert client.get(url, headers=_raw(bare)).status_code == 200
    assert client.get("/api/sequence?chrom=chr1&start=0&end=8", headers=_raw(
        {"assembly": None, "fasta": "other.fa", "sequence": None})).status_code == 409


def test_e9_the_public_cache_never_replays_another_claims_answer(client, public_catalog, tmp_path):
    import pysam
    import server as srv
    fa = tmp_path / "hg38.fa"
    fa.write_text(">chr19\n" + "ACGT" * 500 + "\n")
    pysam.faidx(str(fa))
    saved = dict(srv.state.__dict__)      # the session-wide template: put back as it was
    try:
        assert srv.state._load_fasta(str(fa)) is None
        srv.state.current_genome = "hg38"
        _replay_check(client)
    finally:
        srv.state.__dict__.clear()
        srv.state.__dict__.update(saved)


def _replay_check(client):
    a, b = _visitor(client.app, "198.51.100.61"), _visitor(client.app, "198.51.100.62")
    url = "/api/sequence?chrom=chr19&start=0&end=8"
    first = a.get(url, headers=_raw({"assembly": "hg38", "fasta": None, "sequence": None}))
    assert first.status_code == 200 and first.headers["x-fiberbrowser-cache"] == "miss"
    same = b.get(url, headers=_raw({"assembly": "hg38", "fasta": None, "sequence": None}))
    assert same.status_code == 200 and same.headers["x-fiberbrowser-cache"] == "hit"
    stale = b.get(url, headers=_raw({"assembly": "hg19", "fasta": None, "sequence": None}))
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "reference_mismatch"
