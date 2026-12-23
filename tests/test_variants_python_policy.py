"""Codex r2 HIGH 7: every Python Variants entry point replays the browser's effective evidence policy and SV conflict
settings (variantsState.ts ``effectiveEvidencePolicy``: the panel's policy with the read track's Show duplicates /
QC-fail, here the client's read policy; ``svConflictOptions``, here ``get_variants_state()['conflict_options']``):
``find_variants``, ``inspect_variant``, ``carrier_status`` and ``quantify_variant`` (``quantify_window(bounds=
{'variant': ...})``). An explicit argument wins over both."""
from __future__ import annotations

from browser_client import BrowserClient
from test_variants_parity import Recorder2

D = BrowserClient.VARIANT_POLICY_DEFAULTS
CONFLICT = {"enabled": True, "min_clip": 9}
SV = {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"}
DIFF = {"dataset": "lift1", "id": "d7", "chrom": "chr3", "ref_start": 5000, "ref_end": 5000, "alt_bp": 310}


def _client(policy=None, conflict=CONFLICT, duplicates=None, qcfail=None):
    state = {"policy": dict(policy or {})}
    if conflict is not None:
        state["conflict_options"] = conflict
    c = Recorder2(snapshot={"variants_state": state, "spanning_only": False})
    if duplicates is not None or qcfail is not None:
        c.set_read_policy(include_duplicates=duplicates, include_qcfail=qcfail)
    return c


def _last(c, path):
    return c.sent("POST", path)[-1]


def test_duplicates_shown_reach_every_entry_points_policy():
    """Python 1 vs browser 4 (one ordinary carrier, three duplicates): the read toggle is in the policy of every
    request, as the browser's effectiveEvidencePolicy puts it."""
    want = {**D, "includeDuplicates": True, "includeQcFail": True}
    c = _client(duplicates=True, qcfail=True)
    c.find_variants(("chrT", 14000, 16000), kinds="svs")
    assert _last(c, "/api/variants/find")["policy"] == want
    c.inspect_variant(SV, graph=False)
    assert all(b["policy"] == want for b in c.sent("POST", "/api/variants/carriers"))
    assert _last(c, "/api/variants/find")["policy"] == want
    c.carrier_status(SV, region="chrT:1-20000")
    assert _last(c, "/api/variants/carriers")["policy"] == want
    c.carrier_status(DIFF)
    assert _last(c, "/api/variants/carriers")["policy"] == want
    c.quantify_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"})
    assert _last(c, "/api/variants/quantify")["policy"] == want


def test_the_panels_policy_is_compares_default_and_the_read_toggles_decide_duplicates():
    """Confirmed-only in Variants: Python Compare does not bring putative carriers back. A policy whose duplicates
    flag the read toggles do not show is the browser's: duplicates out (effectiveEvidencePolicy overrides it)."""
    c = _client(policy={"includePutative": False, "includeDuplicates": True})
    c.quantify_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"})
    assert _last(c, "/api/variants/quantify")["policy"] == {**D, "includePutative": False}
    c.quantify_window(bounds={"variant": {"ref": {"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"}}})
    assert _last(c, "/api/variants/quantify")["policy"] == {**D, "includePutative": False}
    c.find_variants(("chrT", 14000, 16000), kinds="svs")
    assert _last(c, "/api/variants/find")["policy"] == {**D, "includePutative": False}


def test_the_browsers_conflict_settings_reach_find_carriers_inspect_and_compare():
    c = _client()
    c.find_variants(("chrT", 14000, 16000), kinds="svs")
    assert _last(c, "/api/variants/find")["conflict_options"] == CONFLICT
    c.inspect_variant(SV, graph=False)
    assert _last(c, "/api/variants/find")["conflict_options"] == CONFLICT
    natives = [b for b in c.sent("POST", "/api/variants/carriers") if b["source"] == "native"]
    assert natives and all(b["conflict_options"] == CONFLICT for b in natives)
    c.carrier_status(SV, region="chrT:1-20000")
    assert _last(c, "/api/variants/carriers")["conflict_options"] == CONFLICT
    c.carrier_status(DIFF)
    assert "conflict_options" not in _last(c, "/api/variants/carriers")      # the lifted rule has none (as the card)
    c.quantify_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"})
    assert _last(c, "/api/variants/quantify")["conflict_options"] == CONFLICT
    # None set in the browser: none sent (the server's defaults).
    n = _client(conflict=None)
    n.find_variants(("chrT", 14000, 16000), kinds="svs")
    n.quantify_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"})
    assert "conflict_options" not in _last(n, "/api/variants/find")
    assert "conflict_options" not in _last(n, "/api/variants/quantify")


def test_explicit_arguments_win():
    c = _client(policy={"includePutative": False}, duplicates=True)
    c.find_variants(("chrT", 14000, 16000), kinds="svs", policy={"include_duplicates": False}, conflict_options={"mode": "strict"})
    body = _last(c, "/api/variants/find")
    assert body["policy"] == D and body["conflict_options"] == {"mode": "strict"}
    c.carrier_status(SV, region="chrT:1-20000", policy={"includeAmbiguous": True}, conflict_options={"mode": "strict"})
    body = _last(c, "/api/variants/carriers")
    assert body["policy"] == {**D, "includeAmbiguous": True, "includeDuplicates": True}
    assert body["conflict_options"] == {"mode": "strict"}
    c.quantify_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"},
                       policy={"includePutative": True, "includeDuplicates": False}, conflict_options={"mode": "strict"})
    body = _last(c, "/api/variants/quantify")
    assert body["policy"] == D and body["conflict_options"] == {"mode": "strict"}
