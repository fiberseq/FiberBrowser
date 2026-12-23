"""Codex audit 63, track D, identity (Variants 3.2.1): one canonical variant identity across the SNP scan, FiberHMM var
layers, lift differences and graph insertions.

- D-1: an insertion's boundary is the reference base after it in every source (a SNP id names its anchor: boundary =
  anchor + 1), so the same insertion pools and a neighbour does not;
- D-3: lift substitutions keep their alleles (A>C and A>G at one base are two variants), and a group's key takes its
  known pair whichever record represents it;
- D-5: a layer site request never falls back to another kind or length at the position;
- D-10 / D-27: one SNP id decoder (an insertion-major id's event allele; a malformed id is a 422);
- D-2: a lift difference takes graph bases only through the verified graph-to-lift binding, and only when every
  fitting graph insertion agrees.

The cross-source case is the shared golden's ``cross_source`` section (tests/fixtures/variants/variant_identity_golden.json):
raw source rows, the records the adapters make of them and the groups they make; the TS twin groups the same records
(variantIdentity.test.ts). ``FIBERBROWSER_REGEN_GOLDEN=1`` rewrites that section from the adapters.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pysam
import pytest

from services import fiberhmm_variant_layers as fvl
from services import variant_find as vf
from services import variant_identity as vi

GOLDEN_PATH = Path(__file__).resolve().parent / "fixtures" / "variants" / "variant_identity_golden.json"

RAW = {
    "snp": [
        {"dataset": "A", "row": {"id": "99:ins:ref/+1:T", "pos": 99, "kind": "ins", "length": 1, "inserted": "T", "alleles": ["ref", "+1"]}},
        {"dataset": "C", "row": {"id": "100:ins:ref/+1:T", "pos": 100, "kind": "ins", "length": 1, "inserted": "T", "alleles": ["ref", "+1"]}},
        {"dataset": "A", "row": {"id": "21000:snv:A/G", "pos": 21000, "kind": "snv", "length": 1, "alleles": ["A", "G"]}},
        # m1 #13: a SNP scan's deletion names its first deleted base
        {"dataset": "A", "row": {"id": "30000:del:ref/-2", "pos": 30000, "kind": "del", "length": 2, "alleles": ["ref", "-2"]}},
    ],
    "layer": [{"dataset": "B", "site": {"pos": 99, "ref_len": 1, "bases": ["A", "AT"], "alt_index": 1}},
              # ... and a var layer's VCF ACG>A at POS 29,999 (0-based) is the same deletion
              {"dataset": "B", "site": {"pos": 29999, "ref_len": 3, "bases": ["ACG", "A"], "alt_index": 1}}],
    "diff": [
        {"dataset": "L", "item": {"id": "MAT:ins", "hap": "S#2", "hap_label": "MAT", "kind": "insertion", "t_start": 100, "t_end": 100,
                                  "ref_bp": 0, "alt_bp": 1, "alt": "T", "alt_sequence_status": "available"}},
        {"dataset": "L", "item": {"id": "MAT:snv", "hap": "S#2", "hap_label": "MAT", "kind": "snv", "t_start": 21000, "t_end": 21001,
                                  "ref_bp": 1, "alt_bp": 1, "grch38": "A", "alt": "C", "alt_sequence_status": "available",
                                  "ref_sequence_status": "available"}},
        {"dataset": "L", "item": {"id": "PAT:snv", "hap": "S#1", "hap_label": "PAT", "kind": "snv", "t_start": 21000, "t_end": 21001,
                                  "ref_bp": 1, "alt_bp": 1, "grch38": "A", "alt": "G", "alt_sequence_status": "available",
                                  "ref_sequence_status": "available"}},
        # m1 #12: only the ALT known (no target FASTA): >C and >G at one base are still two variants
        {"dataset": "M", "item": {"id": "MAT:snv2", "hap": "S#2", "hap_label": "MAT", "kind": "snv", "t_start": 22000, "t_end": 22001,
                                  "ref_bp": 1, "alt_bp": 1, "alt": "C", "alt_sequence_status": "available",
                                  "ref_sequence_status": "unavailable"}},
        {"dataset": "M", "item": {"id": "PAT:snv2", "hap": "S#1", "hap_label": "PAT", "kind": "snv", "t_start": 22000, "t_end": 22001,
                                  "ref_bp": 1, "alt_bp": 1, "alt": "G", "alt_sequence_status": "available",
                                  "ref_sequence_status": "unavailable"}},
    ],
    "graph": [{"feature": {"id": "ins:t:99-100:abc", "contig": "chr3", "lo": 99, "hi": 100, "bp": 1}, "inserted": "T"}],
}


def _layer_row(site: dict) -> dict:
    s = fvl._site_for(site["pos"], site["ref_len"], site["bases"], site["alt_index"])
    seq = fvl.site_inserted(s)
    return {"id": s.sid, "pos": s.at, "kind": s.kind, "length": fvl._sid_length(s), "alleles": list(fvl._sid_alleles(s.sid)),
            **({"inserted": seq} if seq else {})}


def build_records() -> list:
    out = []
    for x in RAW["snp"]:
        out.append(vi.from_snp(x["row"], "chr3", x["dataset"], "scan"))
    for x in RAW["layer"]:
        out.append(vi.from_snp(_layer_row(x["site"]), "chr3", x["dataset"], "layer"))
    for x in RAW["diff"]:
        out.append(vi.from_lift_difference(x["item"], "chr3", x["dataset"], "lk"))
    for x in RAW["graph"]:
        out.append(dict(vi.from_graph_feature(x["feature"], "chr3"), inserted=x["inserted"]))
    return out


def _groups(records) -> list:
    return [{"variantKey": g["variantKey"], "matched": g["matched"], "ids": sorted(str(r["id"]) for r in g["records"])}
            for g in vi.group_variants(records)]


def test_cross_source_golden_is_the_adapters_output():
    golden = json.loads(GOLDEN_PATH.read_text())
    records = build_records()
    section = {"_comment": "Codex audit 63 D-1 / D-3: the same +T insertion from a SNP scan (anchor 99), a FiberHMM var "
                           "layer (anchor 99), a lift difference and a graph feature (boundary 100) is one variant; a SNP "
                           "anchored at 100 (boundary 101) is its neighbour; lift A>C and A>G at one base are two variants "
                           "(A>G pools with a SNP scan's A/G). records: what services/variant_identity.py's adapters make "
                           "of RAW in tests/test_variants_audit63_identity.py; expect: group_variants (both twins).",
               "records": records, "expect": _groups(records)}
    if os.environ.get("FIBERBROWSER_REGEN_GOLDEN") == "1":
        golden["cross_source"] = section
        GOLDEN_PATH.write_text(json.dumps(golden, indent=1, ensure_ascii=False) + "\n")
    assert golden.get("cross_source", {}).get("records") == json.loads(json.dumps(records))
    assert golden["cross_source"]["expect"] == section["expect"]


def test_the_same_insertion_from_every_source_pools_and_substitutions_keep_their_alleles():
    groups = {g["variantKey"]: g for g in _groups(build_records())}
    assert groups == {
        "chr3|ins|100|1|+T": {"variantKey": "chr3|ins|100|1|+T", "matched": True,
                              "ids": sorted(["99:ins:ref/+1:T", "99:ins:ref/+1:T", "MAT:ins", "ins:t:99-100:abc"])},
        "chr3|ins|101|1|+T": {"variantKey": "chr3|ins|101|1|+T", "matched": False, "ids": ["100:ins:ref/+1:T"]},
        "chr3|snv|21000-21001|1|A/C": {"variantKey": "chr3|snv|21000-21001|1|A/C", "matched": False, "ids": ["MAT:snv"]},
        "chr3|snv|21000-21001|1|A/G": {"variantKey": "chr3|snv|21000-21001|1|A/G", "matched": True, "ids": ["21000:snv:A/G", "PAT:snv"]},
        # m1 #13: a SNP scan's deletion and a var layer's VCF ACG>A name the same first deleted base
        "chr3|del|30000-30002|2": {"variantKey": "chr3|del|30000-30002|2", "matched": True, "ids": ["30000:del:ref/-2", "30000:del:ref/-2"]},
        # m1 #12: a lift SNV whose target bases are unknown still keeps its ALT
        "chr3|snv|22000-22001|1|>C": {"variantKey": "chr3|snv|22000-22001|1|>C", "matched": False, "ids": ["MAT:snv2"]},
        "chr3|snv|22000-22001|1|>G": {"variantKey": "chr3|snv|22000-22001|1|>G", "matched": False, "ids": ["PAT:snv2"]},
    }
    # The SNP record keeps its id's own position (allele lookups, hub states) on its alias.
    snp = next(r for r in build_records() if r["id"] == "99:ins:ref/+1:T" and r["dataset"] == "A")
    assert (snp["start"], snp["end"], snp["alias"]["pos"]) == (100, 100, 99)


def test_a_lift_snv_without_bases_takes_the_groups_known_pair_in_its_key():
    lift = vi.from_lift_difference({"id": "MAT:snv", "hap": "S#2", "kind": "snv", "t_start": 5, "t_end": 6, "ref_bp": 1, "alt_bp": 1,
                                    "alt": None, "alt_sequence_status": "unavailable"}, "chr1", "L")
    snp = vi.from_snp({"id": "5:snv:A/G", "pos": 5, "kind": "snv", "alleles": ["A", "G"]}, "chr1", "A")
    [g] = vi.group_variants([lift, snp])
    assert g["records"][0]["source"] == "diff" and g["variantKey"] == "chr1|snv|5-6|1|A/G"


def _bam(path, reads, ref_len=400):
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chr3", "LN": ref_len}]}
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for name, start, cigar, seq in reads:
            a = pysam.AlignedSegment()
            a.query_name, a.reference_id, a.reference_start, a.mapping_quality = name, 0, start, 60
            a.cigarstring, a.query_sequence = cigar, seq
            a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
            out.write(a)
    pysam.index(str(path))


def test_a_scanned_bam_insertion_lands_on_the_graph_boundary(tmp_path):
    """The audit's reproduction (D-1): a read starting at 90 with 10M1I10M inserts before reference base 100; the scan
    calls it at anchor 99, and its record pools with a graph insertion at boundary 100, not one at 99."""
    from services import snp_scan
    ref = "ACGT" * 100
    reads = [(f"i{k}", 90, "10M1I10M", ref[90:100] + "T" + ref[100:110]) for k in range(10)]
    reads += [(f"r{k}", 90, "20M", ref[90:110]) for k in range(14)]
    _bam(tmp_path / "x.bam", sorted(reads, key=lambda r: r[1]))
    with pysam.AlignmentFile(str(tmp_path / "x.bam")) as bam:
        pile = snp_scan.pileup(bam.fetch("chr3", 80, 120), "chr3", 80, 120, ref=snp_scan.encode(ref[80:120]))
    call = next(s for s in snp_scan.call_snps(pile, min_depth=5)["snps"] if s["kind"] == "ins")
    assert call["id"] == "99:ins:ref/+1:T" and call["pos"] == 99
    snp = vi.from_snp(call, "chr3", "A")
    at100 = dict(vi.from_graph_feature({"id": "g100", "hi": 100, "bp": 1}, "chr3"), inserted="T")
    at99 = dict(vi.from_graph_feature({"id": "g99", "hi": 99, "bp": 1}, "chr3"), inserted="T")
    groups = vi.group_variants([snp, at100, at99])
    pooled = next(g for g in groups if g["matched"])
    assert sorted(r["id"] for r in pooled["records"]) == ["99:ins:ref/+1:T", "g100"]
    assert pooled["variantKey"] == "chr3|ins|100|1|+T"


# ── D-10 / D-27: one SNP id decoder ─────────────────────────────────────────

SNP_ID_CASES = ["99:ins:ref/+1:T", "99:ins:+1/ref:T", "99:ins:ref/+3:TTC", "99:ins:ref/+1", "99:del:-2/ref", "99:del:ref/-12",
                "99:snv:A/G", "99:snv:REF/ALT", "99:snv:REF/ALT2", "99:snv:AC/GT", "bad:snv:A/G", "99:ins:ref/-1",
                "99:ins:ref/+3:T", "99:snv:A/A", "99:del:ref/-1:T", "99:x:A/G", "99:snv:A", "", "99:ins:ref/+1:TN",
                # m1 #17: bounds and grammar every decoder enforces alike
                "9999999999999999999999:snv:A/G", "4294967296:snv:A/G", "4294967295:snv:A/G", "99:snv:A/AC",
                "99:ins:ref/+100001", "99:del:ref/-100000", "\u0669\u0669:snv:A/G"]


def _decode(sid):
    try:
        return vi.parse_snp_id(sid)
    except ValueError:
        return None


def test_snp_id_golden_is_the_decoders_output():
    """The shared golden's ``snp_ids`` (variantIdentity.test.ts decodes the same ids with parseSnpId)."""
    golden = json.loads(GOLDEN_PATH.read_text())
    want = [{"id": sid, "parsed": _decode(sid)} for sid in SNP_ID_CASES]
    if os.environ.get("FIBERBROWSER_REGEN_GOLDEN") == "1":
        golden["snp_ids"] = want
        GOLDEN_PATH.write_text(json.dumps(golden, indent=1, ensure_ascii=False) + "\n")
    assert golden.get("snp_ids") == want


@pytest.mark.parametrize("sid,alt,length,inserted", [
    ("99:ins:ref/+1:T", "+1", 1, "T"), ("99:ins:+1/ref:T", "+1", 1, "T"), ("99:ins:ref/+3:TTC", "+3", 3, "TTC"),
    ("99:del:-2/ref", "-2", 2, None), ("99:snv:A/G", None, 1, None), ("99:snv:REF/ALT", None, 1, None),
])
def test_snp_ids_decode_the_event_allele_whichever_side(sid, alt, length, inserted):
    p = vi.parse_snp_id(sid)
    assert (p["alt"], p["length"], p["inserted"]) == (alt, length, inserted)


@pytest.mark.parametrize("sid", ["bad:snv:A/G", "99:ins:ref/-1", "99:ins:ref/+3:T", "99:snv:A/A", "99:del:ref/-1:T", "99:x:A/G", ""])
def test_malformed_snp_ids_are_refused(sid):
    with pytest.raises(ValueError):
        vi.parse_snp_id(sid)


def test_an_insertion_major_id_keeps_insertion_reads_as_the_insertion(monkeypatch):
    """D-10: with the call object unavailable a client sent alt = the id's second allele ('ref'); the engine now takes
    the event allele from the id, so reads carrying the insertion are its '+1' group."""
    from services import variant_genotype as vg
    snp = vg.canonical_snp({"kind": "snp", "snp": {"id": "99:ins:+1/ref:T", "pos": 99, "kind": "ins", "alleles": ["+1", "ref"], "alt": "ref"}})
    assert (snp["alt"], snp["length"], snp["inserted"]) == ("+1", 1, "T")
    states = {("A", f"i{k}"): "1" for k in range(16)} | {("A", f"r{k}"): "0" for k in range(8)}
    import services.hub.provider_states as ps
    monkeypatch.setattr(ps, "browser_feature_states", lambda *a, **k: (states, ["A"], "x", (0, 1)))
    res = vg._states_groups(None, {"chrom": "c", "start": 0, "end": 200}, "A", [{"kind": "snp", "id": "x", "label": "", "snp": snp}],
                            vg._policy(None))
    by = {tuple(g["alleles"]): g["count"] for g in res["groups"] if g["kind"] == "combo"}
    assert by == {("+1",): 16, ("ref",): 8}


def test_an_id_only_insertion_ref_keeps_its_length_and_bases():
    from services import variant_genotype as vg
    snp = vg.canonical_snp({"kind": "snp", "snp_id": "99:ins:ref/+3:TTC"})
    assert (snp["kind"], snp["length"], snp["inserted"], snp["alt"]) == ("ins", 3, "TTC", "+3")


def test_a_malformed_or_contradicted_snp_ref_is_a_422():
    from services import variant_genotype as vg
    for ref in ({"kind": "snp", "snp": {"id": "bad:snv:A/G"}}, {"kind": "snp", "snp": {"id": "99:ins:ref/+1:T", "kind": "snv"}},
                {"kind": "snp", "snp": {"id": "99:ins:ref/+1:T", "pos": 100}}, {"kind": "snp", "snp": {"id": "99:ins:ref/+1:T", "inserted": "G"}}):
        with pytest.raises(vg.GenotypeError) as e:
            vg.parse_refs([ref])
        assert e.value.status == 422
    # The audit's mixed SNP / graph request (D-27) answers 422, not a plain ValueError.
    from types import SimpleNamespace as N
    refs = [dict(kind="snp", snp_id="bad:snv:A/G"), dict(kind="graph", hit=dict(stateSpec={}))]
    with pytest.raises(vg.GenotypeError):
        vg.genotype_sync(N(datasets={"A": N(data_type="bam")}), dict(chrom="c", start=0, end=1, refs=refs, datasets=["A"]))


def test_genotype_route_answers_422_for_a_malformed_snp_id(client):
    r = client.post("/api/variants/genotype", json={"chrom": "c", "start": 0, "end": 1, "datasets": [],
                                                    "refs": [{"kind": "snp", "snp_id": "bad:snv:A/G"}]})
    assert r.status_code == 422, r.text


# ── D-5: a layer site never stands for another kind ────────────────────────

def test_layer_site_fallback_needs_the_same_kind_length_and_alleles():
    snv = fvl._site_for(99, 1, ["A", "G"], 1)
    dele = fvl._site_for(99, 3, ["ACG", "A"], 1)
    assert (dele.sid, dele.at, dele.key) == ("100:del:ref/-2", 100, (99, 3))      # VCF padding trimmed
    by_id = {s.sid: (s, {}) for s in (snv, dele)}
    by_pos = {99: [(snv, {}), (dele, {})]}
    assert fvl.site_of_id(by_id, by_pos, "99:ins:ref/+1:T") is None         # no insertion there: not the SNV, not the deletion
    assert fvl.site_of_id(by_id, {99: (snv, {})}, "99:ins:ref/+1:T") is None
    assert fvl.site_of_id(by_id, by_pos, "99:snv:G/A")[0] is snv             # another dataset's call of the same pair
    assert fvl.site_of_id(by_id, by_pos, "99:snv:A/T") is None               # another pair
    assert fvl.site_of_id(by_id, {**by_pos, 100: [(dele, {})]}, "100:del:ref/-2")[0] is dele
    assert fvl.site_of_id(by_id, {100: [(dele, {})]}, "100:del:ref/-5") is None          # another length
    assert fvl.site_of_id(by_id, by_pos, "not-an-id") is None


# ── D-2: graph bases only through the verified binding ─────────────────────

def _lift_rec(dataset="lifted", contig="c_MAT", start=100, strand="+"):
    item = {"id": "MAT:ins", "hap": "S#2", "hap_label": "MAT", "kind": "insertion", "t_start": 7_000, "t_end": 7_000, "ref_bp": 0,
            "alt_bp": 3, "src": {"contig": contig, "start": start, "end": start + 3}, "alt": None, "alt_sequence_status": "unavailable",
            "strand": strand}
    return dict(vi.from_lift_difference(item, "chrT", dataset, "lk"), item=item)


def _graph_rec(bases, contig="c_MAT", reg="g1", fid="ins:t:6999-7000:abc", reverse=False):
    g = vi.from_graph_feature({"id": fid, "hi": 7_000, "bp": 3}, "chrT")
    g["alias"] = dict(g["alias"], registration_id=reg)
    return dict(g, inserted=bases, carriage=[{"binding": "mat_c", "hap": "S#2", "contig": contig, "interior": [100, 103],
                                              "reverse": reverse}])


def test_graph_bases_need_the_verified_binding_of_the_source_contig():
    bound = {("lifted", "g1"): {"mat_c": "c_MAT"}}
    rec = _lift_rec()
    vf.bases_from_graph([rec, _graph_rec("TTT")], bound)
    assert rec.get("inserted") == "TTT"
    # Another source contig at the same numeric interval (the audit's contig Y): not this path.
    rec = _lift_rec(contig="c_OTHER")
    vf.bases_from_graph([rec, _graph_rec("TTT")], bound)
    assert "inserted" not in rec
    # No verified binding for this dataset: nothing is claimed.
    rec = _lift_rec()
    vf.bases_from_graph([rec, _graph_rec("TTT")], {})
    assert "inserted" not in rec
    # Two fitting graph insertions that disagree: unknown, whatever their order.
    for order in ((0, 1), (1, 0)):
        rec = _lift_rec()
        gs = [_graph_rec("TTT", fid="a"), _graph_rec("GGG", fid="b")]
        vf.bases_from_graph([rec] + [gs[i] for i in order], bound)
        assert "inserted" not in rec


def test_graph_bases_need_the_lifts_own_orientation():
    """Codex m1 #15: a graph path read forward (ACG in target orientation) is not the bases of a lift that reads its
    source contig on '-' (its own rule gives the reverse complement): unresolved. Agreeing orientations still recover."""
    bound = {("lifted", "g1"): {"mat_c": "c_MAT"}}
    rec = _lift_rec(strand="-")
    vf.bases_from_graph([rec, _graph_rec("ACG")], bound)
    assert "inserted" not in rec
    rec = _lift_rec(strand="-")
    vf.bases_from_graph([rec, _graph_rec("CGT", reverse=True)], bound)
    assert rec.get("inserted") == "CGT"
    rec = _lift_rec(strand="+")
    vf.bases_from_graph([rec, _graph_rec("ACG", reverse=True)], bound)
    assert "inserted" not in rec
    # A lift without a strand, or a carriage without its orientation (an older cache entry): nothing is claimed.
    rec = _lift_rec(strand=None)
    vf.bases_from_graph([rec, _graph_rec("ACG")], bound)
    assert "inserted" not in rec
    rec = _lift_rec()
    g = _graph_rec("ACG")
    g["carriage"][0].pop("reverse")
    vf.bases_from_graph([rec, g], bound)
    assert "inserted" not in rec


def test_graph_carriage_names_its_source_contig():
    class Reg:
        id, revisions = "g1", {"package": "p"}

        def binding(self, key):
            return {"key": key, "path": {"sample": "S", "haplotype": "2", "contig": "c_MAT"}}

    async def fetch(reg, binding, a, b):
        return "TTT"

    vf.clear_graph_bases_cache()
    f = {"id": "f", "bp": 3, "carrier_paths": ["mat_c"], "paths": {"mat_c": {"status": "carrier", "interior": [100, 103]}}}
    asyncio.run(vf.with_graph_bases(Reg(), [f], fetch))
    assert f["carriage"] == [{"binding": "mat_c", "hap": "S#2", "contig": "c_MAT", "interior": [100, 103], "reverse": False}]


# ── the Python client's twins ──────────────────────────────────────────────

def test_the_client_decodes_snp_ids_as_the_server():
    from browser_client import BrowserClient
    for sid in SNP_ID_CASES:
        assert BrowserClient._parse_snp_id(sid) == _decode(sid), sid


def test_the_client_genotype_ref_takes_an_insertion_major_ids_event_allele():
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    ref = c._genotype_ref({"kind": "var-snp", "id": "snp:A:chr1:99:ins:+3/ref:TTC", "dataset": "A", "chrom": "chr1"})
    assert ref["snp"] == {"id": "99:ins:+3/ref:TTC", "pos": 99, "kind": "ins", "alleles": ["+3", "ref"], "alt": "+3", "length": 3,
                          "inserted": "TTC"}


def test_the_client_resolves_a_saved_ref_on_its_own_chromosome_only():
    """D-6 (browser_client.py _resolve_find_row, the twin of variantRefIdentity.ts): an SV id I:1000:100 of dataset A
    on chr1 is not the chr2 row of the same local id."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    row2 = {"chrom": "chr2", "variantKey": "chr2|ins|1000|100", "kind": "ins", "start": 1000, "length": 100,
            "aliases": [{"source": "sv", "dataset": "A", "id": "I:1000:100", "t": "I", "ref": 1000, "len": 100}]}
    ref = {"chrom": "chr1", "id": "I:1000:100", "aliases": [{"source": "sv", "dataset": "A", "id": "I:1000:100"}]}
    v = {"row": ref, "dataset": "A", "kind": "sv", "t": "I", "ref": 1000, "len": 100}
    info = {"kind": "ins", "start": 1000, "length": 100, "chrom": "chr1"}
    assert c._resolve_find_row([row2], v, info)[0] is None
    row1 = dict(row2, chrom="chr1", variantKey="chr1|ins|1000|100")
    assert c._resolve_find_row([row2, row1], v, info)[0] is row1


# ── Codex audit 63 m1 follow-ups (#3, #8, #9) ────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def snp_state(tmp_path_factory):
    import variant_golden_builders as vb
    state, _fasta = vb.snp_state(tmp_path_factory.mktemp("a63snp"))
    return state


def _native(state, sid, alleles, alt):
    from services import variant_states as vs
    from services.variant_policy import parse_policy
    import snp_fixtures as sf
    return vs.native_snp_states(state, state.datasets["snp"], sf.CHROM, snp_id=sid, pos=sf.SNP1, variant_kind="snv",
                                alleles=alleles, alt=alt, length=1, policy=parse_policy({}))


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_m1_9_a_third_base_is_not_informative_at_a_snv(snp_state):
    """A read of base C at an A/G site is neither allele: '.', as the alleles engine reads it (not '0', A's)."""
    import snp_fixtures as sf
    ref, alt = sf.alleles()[sf.SNP1]
    third = next(b for b in "ACGT" if b not in (ref, alt))
    own = _native(snp_state, f"{sf.SNP1}:snv:{ref}/{alt}", [ref, alt], alt)
    other = _native(snp_state, f"{sf.SNP1}:snv:{ref}/{third}", [ref, third], third)
    assert set(own.values()) == {"0", "1"}
    # The reads carrying `alt` are neither `ref` nor `third` at the second site; the reference reads stay '0'.
    for read, v in own.items():
        assert other[read] == ("." if v == "1" else "0"), read


@pytest.mark.usefixtures("analyses_with_all_reads")
@pytest.mark.parametrize("alleles", [["AC", "GT"], ["REF", "ALT"]])
def test_m1_9_multi_base_and_symbolic_snvs_are_refused_not_guessed(snp_state, alleles):
    import snp_fixtures as sf
    with pytest.raises(ValueError, match="not read from aligned reads"):
        _native(snp_state, f"{sf.SNP1}:snv:{'/'.join(alleles)}", alleles, alleles[1])


def test_m1_8_a_legacy_insertion_id_sent_with_its_bases_names_them():
    from services.variant_genotype import GenotypeError, canonical_snp
    out = canonical_snp({"snp": {"id": "99:ins:ref/+2", "inserted": "tc"}})
    assert out["id"] == "99:ins:ref/+2:TC" and out["legacy_id"] == "99:ins:ref/+2" and out["inserted"] == "TC"
    with pytest.raises(GenotypeError, match="not 2 base"):
        canonical_snp({"snp": {"id": "99:ins:ref/+2", "inserted": "TCA"}})
    with pytest.raises(GenotypeError, match="length must be an integer"):
        canonical_snp({"snp": {"id": "99:ins:ref/+2", "length": "two"}})
    with pytest.raises(GenotypeError, match="not its id's"):
        canonical_snp({"snp": {"id": "99:ins:ref/+2:TC", "inserted": "GG"}})


def test_m1_3_the_client_never_resolves_a_saved_snp_to_a_neighbour_by_its_old_key():
    """99:ins:ref/+1:T is the insertion after base 99 (boundary 100); its 3.2.0 key named the anchor, 99, now the key
    of the insertion anchored at 98 (variantRefIdentity.ts snpRowFits, the twin)."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    neighbour = {"chrom": "chr3", "variantKey": "chr3|ins|99|1|+T", "kind": "ins", "start": 99, "end": 99, "length": 1,
                 "aliases": [{"source": "snp", "dataset": "B", "id": "98:ins:ref/+1:T"}]}
    ref = {"kind": "var-snp", "id": "snp:A:chr3:99:ins:ref/+1:T", "datasetId": "A", "chrom": "chr3", "start": 99, "end": 100,
           "variantKey": "chr3|ins|99|1|+T"}
    v = c._variant_ref(ref)
    assert c._resolve_find_row([neighbour], v, c._focus_info(v))[0] is None
    own = dict(neighbour, variantKey="chr3|ins|100|1|+T", start=100, end=100, aliases=[])
    ref2 = dict(ref, variantKey="chr3|ins|100|1|+T")
    v2 = c._variant_ref(ref2)
    assert c._resolve_find_row([neighbour, own], v2, c._focus_info(v2))[0] is own


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_m1_9_the_states_engine_notes_a_refused_snv_and_keeps_the_other_column(snp_state):
    """Through Genotype's per-read states path (a mixed selection): a symbolic SNV's column is empty with the reason in
    the notes; the single-base SNV beside it is still read."""
    import snp_fixtures as sf
    from services import variant_genotype as vg
    from services.variant_policy import parse_policy
    ref, alt = sf.alleles()[sf.SNP1]
    good = {"kind": "snp", "id": f"{sf.SNP1}:snv:{ref}/{alt}", "dataset_id": "snp",
            "snp": {"id": f"{sf.SNP1}:snv:{ref}/{alt}", "pos": sf.SNP1, "kind": "snv", "alleles": [ref, alt], "alt": alt, "length": 1}}
    bad = {"kind": "snp", "id": f"{sf.SNP1}:snv:REF/ALT", "dataset_id": "snp",
           "snp": {"id": f"{sf.SNP1}:snv:REF/ALT", "pos": sf.SNP1, "kind": "snv", "alleles": ["REF", "ALT"], "alt": "ALT", "length": 1}}
    body = {"chrom": sf.CHROM, "start": sf.VIEW[0], "end": sf.VIEW[1], "min_fraction": 0, "min_reads": 1, "partial": True}
    res = vg._states_groups(snp_state, body, "snp", [good, bad], parse_policy({}))
    assert any("symbolic SNV is not read from aligned reads" in n for n in res["notes"])
    assigned = [g for g in res["groups"] if g.get("kind") == "combo"]
    assert assigned and all(g["alleles"][1] in (None, "?") for g in assigned)
    assert {g["alleles"][0] for g in assigned} == {ref, alt}


def test_m1_12_an_alt_only_key_never_takes_another_alt_or_a_pair_without_it():
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    row = lambda key: {"variantKey": key, "aliases": [{"source": "diff", "dataset": "M"}]}  # noqa: E731
    base = "chr3|snv|22000-22001|1"
    rows = [row(f"{base}|>G"), row(f"{base}|A/T"), row(f"{base}|>C"), row(f"{base}|A/C")]
    assert [r["variantKey"] for r in c._legacy_key_rows(rows, f"{base}|>C", None, "var-diff")] == [f"{base}|>C", f"{base}|A/C"]
    assert [r["variantKey"] for r in c._legacy_key_rows(rows, f"{base}|A/C", None, "var-diff")] == [f"{base}|>C", f"{base}|A/C"]


# ── D-11: the states engine and haplotype groups read the request's cohort ────────────────────────────────────────


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_d11_mixed_genotype_snp_states_keep_spanning_reads_only(snp_state):
    """With Spanning reads only for the view, a read covering just the SNP (the fixture's part* reads) is not in the
    states engine's column (it read records over the SNP's few bases)."""
    import snp_fixtures as sf
    from services import variant_genotype as vg
    from services.signal_evidence import read_filters_for_request
    from services.variant_policy import parse_policy
    ref, alt = sf.alleles()[sf.SNP1]
    good = {"kind": "snp", "id": f"{sf.SNP1}:snv:{ref}/{alt}", "dataset_id": "snp",
            "snp": {"id": f"{sf.SNP1}:snv:{ref}/{alt}", "pos": sf.SNP1, "kind": "snv", "alleles": [ref, alt], "alt": alt, "length": 1}}
    body = {"chrom": sf.CHROM, "start": sf.VIEW[0], "end": sf.VIEW[1], "min_fraction": 0, "min_reads": 1, "partial": True}
    every = vg._states_groups(snp_state, body, "snp", [good], parse_policy({}))
    with read_filters_for_request(spanning="true"):
        spanning = vg._states_groups(snp_state, body, "snp", [good], parse_policy({}))
    part = {k for k in every["assignments"] if "part" in k}
    assert part and not (part & set(spanning["assignments"]))
    assert set(spanning["assignments"]) == set(every["assignments"]) - part


def test_d11_haplotype_groups_read_the_requests_read_scope():
    from services import variant_genotype as vg

    class WS:
        reads = [{"id": "r1", "live_lift": {"hap_label": "MAT"}}, {"id": "r2", "live_lift": {"hap_label": "PAT"}}]

    class State:
        def build_working_set(self, *a, **k):
            return WS()
    body = {"chrom": "chr1", "start": 0, "end": 100}
    assert vg._haplotype_groups(State(), body, "L")["n_reads"] == 2
    assert vg._haplotype_groups(State(), dict(body, read_ids={"L": []}), "L")["n_reads"] == 0
    assert set(vg._haplotype_groups(State(), dict(body, read_ids={"L": ["r2"]}), "L")["assignments"]) == {"r2"}


# ── D-7 / m1 #1: a pooled Find hit reads each dataset by its own source ───────────────────────────────────────────


def _ins_state(tmp_path):
    """Dataset A: 12 reads with +T after reference base 199 (200M1I200M) and 8 reference reads (401M)."""
    from state.browser_state import BrowserState
    ref = "ACGT" * 150
    reads = [(f"i{k}", 0, "200M1I200M", ref[0:200] + "T" + ref[200:400]) for k in range(12)]
    reads += [(f"r{k}", 0, "401M", ref[0:401]) for k in range(8)]
    _bam(tmp_path / "a.bam", reads, ref_len=600)
    state = BrowserState(None, None, None, None)
    state.add_dataset("A", str(tmp_path / "a.bam"), label="A")
    return state


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_d7_m1_1_a_pooled_small_insertion_is_read_by_its_snp_call_not_the_sv_engine(tmp_path):
    """m1 #1: a SNP-only 1 bp insertion pooled with a graph or lift record became an sv {t: I, length: 1} spec: the SV
    engine's 10 bp floor read every +T read as reference. Each dataset now reads the source of its displayed count."""
    from services.hub.provider_states import browser_feature_states
    from services.variant_policy import parse_policy
    state = _ins_state(tmp_path)
    policy = parse_policy({})
    top = {"kind": "sv", "t": "I", "length": 1, "policy": policy.as_dict()}
    hit = {"setId": "browser:variants-find", "hitId": "chr3|ins|200|1|+T", "typeId": "var.snp", "chrom": "chr3",
           "start": 200, "end": 200, "anchor": 200, "datasets": ["A"], "stateSpec": top}
    # a saved single-SV-spec hit of a small insertion is refused with the way back (G3 #7), not read by the SV floor
    with pytest.raises(ValueError, match="tick it again"):
        browser_feature_states(state, hit["setId"], {"hub_hit": hit, "id": hit["hitId"]})
    snp = {"kind": "snp", "alleles": ["ref", "+1"], "alt": "+1", "variantKind": "ins", "length": 1, "inserted": "T",
           "snpId": "199:ins:ref/+1:T", "start": 199, "end": 200}
    pooled = dict(hit, stateSpec=dict(top, byDataset={"A": snp}))
    new, ds, _l, _s = browser_feature_states(state, hit["setId"], {"hub_hit": pooled, "id": hit["hitId"]})
    carriers = {k[1] for k, v in new.items() if v == "1"}
    assert carriers == {f"i{k}" for k in range(12)}
    assert {k[1] for k, v in new.items() if v == "0"} == {f"r{k}" for k in range(8)}
    # a hit none of whose datasets can be read says why (G3 #18; one that can keeps the rest: test_g3_18_...)
    bad = dict(hit, stateSpec=dict(top, byDataset={"A": {"kind": "snp", "alleles": ["AC", "GT"], "variantKind": "snv",
                                                            "snpId": "199:snv:AC/GT", "start": 199, "end": 200}}))
    with pytest.raises(ValueError, match="multi-base SNV"):
        browser_feature_states(state, hit["setId"], {"hub_hit": bad, "id": hit["hitId"]})


def test_d7_graph_specs_inside_a_pooled_hit_are_prefetched():
    from services import variant_states as vs
    carriers = {"registration_id": "reg", "revisions": {"g": 1}, "feature": "b1"}
    hit = {"datasets": ["A", "B"], "stateSpec": {"kind": "sv", "t": "I", "length": 100,
                                                  "byDataset": {"A": {"kind": "graph", "carriers": carriers},
                                                                "B": {"kind": "sv", "t": "I", "length": 100}}}}
    specs = vs.graph_specs(hit)
    assert [(s["carriers"]["feature"], d) for s, d in specs] == [("b1", ["A"])]


# ── D-4 / m1 #2: a lifted row's carriers are those of its own allele ──────────────────────────────────────────────


def _lift_rows():
    """One MAT read carrying C and one PAT read carrying G at an A site, each matching its own haplotype (hg002)."""
    return [{"id": "m1", "hap_label": "MAT", "allele": "hg002", "hg002": "C", "read_bases": "C"},
            {"id": "p1", "hap_label": "PAT", "allele": "hg002", "hg002": "G", "read_bases": "G"},
            {"id": "r1", "hap_label": "PAT", "allele": "grch38", "hg002": "G", "read_bases": "A"}]


@pytest.mark.parametrize("mat,pat", [("C", "G"), ("T", "G")])
def test_d4_m1_2_two_haplotypes_alleles_have_disjoint_carriers(mat, pat):
    """The golden MAT A>C / PAT A>G rows (and a +T / +G pair): each read was hg002 against its own haplotype, so both
    rows counted both reads. With the selected item each row's carriers are its own allele's."""
    from services import variant_carriers as vc
    labels = {"h1": "MAT", "h2": "PAT"}
    rows = [dict(r, hg002=mat if r["hap_label"] == "MAT" else pat) for r in _lift_rows()]
    carriers = {}
    for name, item in (("MAT", {"id": "MAT:1", "hap": "h1", "alt": mat}), ("PAT", {"id": "PAT:1", "hap": "h2", "alt": pat})):
        seq = vc.selected_sequence(item, rows, labels)
        st = {r["id"]: vc.selected_allele_status(r, item, labels, seq)[0] for r in rows}
        carriers[name] = {k for k, v in st.items() if v == "carrier"}
        assert st["r1"] == "non_carrier"
    assert carriers == {"MAT": {"m1"}, "PAT": {"p1"}}
    # the same allele on the other haplotype is a carrier (proven equal); unknown bases are not informative, not carriers
    same = [dict(r, hg002=mat) for r in rows]
    assert vc.selected_allele_status(same[1], {"id": "MAT:1", "hap": "h1", "alt": mat}, labels, mat)[0] == "carrier"
    unknown = {"id": "MAT:1", "hap": "h1", "alt": None, "alt_sequence_status": "unavailable"}
    assert vc.selected_allele_status(dict(rows[1], hg002=None), unknown, labels, None)[0] == "ambiguous"
    # no selected item: 3.2.1's reading
    assert vc.selected_allele_status(rows[1], None, labels, None)[0] == "carrier"


def test_d4_lifted_states_and_the_hub_pass_the_selected_item(monkeypatch):
    from services import variant_carriers as vc
    from services import variant_states as vs
    from services.variant_policy import parse_policy
    sent = {}
    monkeypatch.setattr(vc, "carriers_sync", lambda state, body: sent.update(body) or {"reads": []})
    vs.lifted_states(None, "L", "chr1", 5, 6, parse_policy({}), item_id="MAT:1")
    assert sent["item_id"] == "MAT:1"


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_d22_another_insertion_length_stays_another_allele_through_the_facade(tmp_path):
    """Codex audit 63 D-22: a fully spanning read with a different insertion length was classified allele 2 with
    evidence kind 'other'; the split payload dropped the kind, and the façade called it not_covering."""
    from state.browser_state import BrowserState
    from services import variant_carriers as vc
    ref = "ACGT" * 300
    reads = [(f"c{k}", 0, "500M100I500M", ref[0:500] + "T" * 100 + ref[500:1000]) for k in range(6)]
    reads += [(f"o{k}", 0, "500M150I500M", ref[0:500] + "G" * 150 + ref[500:1000]) for k in range(4)]
    reads += [(f"r{k}", 0, "1000M", ref[0:1000]) for k in range(5)]
    _bam(tmp_path / "sv.bam", reads, ref_len=1200)
    state = BrowserState(None, None, None, None)
    state.add_dataset("S", str(tmp_path / "sv.bam"), label="S")
    vc.clear_cache() if hasattr(vc, "clear_cache") else None
    res = vc.carriers_sync(state, {"source": "native", "dataset_id": "S", "chrom": "chr3", "start": 0, "end": 1000,
                                   "t": "I", "ref": 500, "len": 100, "include_reads": True, "hide_uncalled": False})
    status = {r["id"]: r["status"] for r in res["reads"]}
    assert {status[f"c{k}"] for k in range(6)} == {"carrier"}
    assert {status[f"o{k}"] for k in range(4)} == {"other_allele"}
    assert {status[f"r{k}"] for k in range(5)} == {"non_carrier"}


def test_g3_18_a_pooled_hit_none_of_whose_datasets_can_be_read_says_why():
    from services import variant_states as vs

    class S:
        datasets = {"A": 1, "B": 1}
    hit = {"datasets": ["A", "B"], "start": 10, "end": 11, "label": "x",
           "stateSpec": {"kind": "snp", "byDataset": {"A": {"kind": "snp", "start": 10, "end": 11}, "B": {"kind": "snp"}}}}

    def bad(*_a):
        raise ValueError("this allele cannot be read here")
    with pytest.raises(ValueError, match="cannot be read"):
        vs.per_dataset_states(S(), None, {"hub_hit": hit, "id": "x"}, bad)
    calls = []

    def one(_s, _src, f):
        calls.append(f["hub_hit"]["datasets"][0])
        if f["hub_hit"]["datasets"] == ["B"]:
            raise ValueError("no")
        return {("A", "r1"): "1"}, None, None, None
    out, *_ = vs.per_dataset_states(S(), None, {"hub_hit": hit, "id": "x"}, one)
    assert out == {("A", "r1"): "1"}


def test_g3_18_a_carrier_refusal_inside_genotype_keeps_its_status():
    import asyncio
    from routers import variants as rv
    from services.variant_carriers import CarrierFacadeError
    from services.variant_genotype import GenotypeError

    async def fn(_s, _b):
        raise CarrierFacadeError("stale graph feature", status=409, code="stale_feature")
    res = asyncio.run(rv._facade(None, fn, None, {}, GenotypeError))
    assert res.status_code == 409 and b"stale_feature" in res.body


POOLED_HIT = {"setId": "browser:variants-find", "hitId": "chr3|ins|200|1|+T", "typeId": "var.snp", "chrom": "chr3",
              "start": 199, "end": 200, "datasets": ["A", "L", "B"],
              "stateSpec": {"kind": "snp", "alleles": ["ref", "+1"], "alt": "+1", "variantKind": "ins", "length": 1,
                            "byDataset": {
                                "A": {"kind": "snp", "snpId": "199:ins:ref/+1:T", "alleles": ["ref", "+1"],
                                      "variantKind": "ins", "length": 1, "inserted": "T", "start": 199, "end": 200},
                                "B": {"kind": "sv", "t": "I", "length": 12, "start": 205, "end": 206},
                                "L": {"kind": "difference", "item_id": "MAT:7", "target": {"target_id": "MAT:7"},
                                      "start": 200, "end": 201}}}}


def test_g3_3_a_pooled_find_row_is_read_by_each_datasets_own_rule():
    """Codex audit 63 G3 #3: a tick on a merged Find row sent one SNP call (or one cluster's geometry) to every pooled
    dataset; the lift item and graph rule were lost."""
    from services import variant_genotype as vg
    ref = vg.parse_refs([{"kind": "snp", "id": "199:ins:ref/+1:T", "label": "+T", "chrom": "chr3",
                          "snp": {"id": "199:ins:ref/+1:T"}, "hit": POOLED_HIT}])[0]
    a, b, lifted, other = (vg.ref_for_dataset(ref, d) for d in ("A", "B", "L", "Z"))
    assert a["kind"] == "snp" and a["snp"]["inserted"] == "T" and "hit" not in a and a["id"] == ref["id"]
    assert b["kind"] == "sv" and b["sv"] == {"t": "I", "ref": 205, "len": 12, "end": None} and b["label"] == "+T"
    assert lifted is ref and lifted["hit"] is POOLED_HIT
    assert other["kind"] == "snp" and "hit" not in other


def test_g3_3_genotype_dispatches_each_dataset_by_its_rule(monkeypatch):
    from services import variant_genotype as vg
    from services import variants_endpoint as ve
    seen = {}
    monkeypatch.setattr(vg, "_dataset_kind", lambda _s, ds: "lifted" if ds == "L" else "native")

    def alleles(_state, body):
        seen[body["dataset_id"]] = ("alleles", [r["kind"] for r in body.get("_refs_probe", [])])
        raise vg.GenotypeError("probe")
    monkeypatch.setattr(ve, "alleles_payload", lambda s, b: alleles(s, b))
    monkeypatch.setattr(vg, "_alleles_body", lambda body, ds, refs, policy, source: {"dataset_id": ds, "_refs_probe": refs})

    def states(_state, _body, ds, refs, _policy):
        seen[ds] = ("states", [r["kind"] for r in refs])
        raise vg.GenotypeError("probe")
    monkeypatch.setattr(vg, "_states_groups", states)
    monkeypatch.setattr(vg, "host_only_refusal", lambda *_a: None, raising=False)
    import services.variant_carriers as vc
    monkeypatch.setattr(vc, "host_only_refusal", lambda *_a: None)

    class S:
        datasets = {"A": 1, "B": 1, "L": 1}
    try:
        vg.genotype_sync(S(), {"chrom": "chr3", "start": 0, "end": 1000, "datasets": ["A", "B", "L"],
                               "refs": [{"kind": "snp", "id": "199:ins:ref/+1:T", "label": "+T", "chrom": "chr3",
                                         "snp": {"id": "199:ins:ref/+1:T"}, "hit": POOLED_HIT}]})
    except vg.GenotypeError:
        pass
    assert seen["A"] == ("alleles", ["snp"]) and seen["B"] == ("alleles", ["sv"]) and seen["L"] == ("states", ["snp"])


def test_g3_7_a_find_difference_ref_replays_through_the_states_provider():
    """Codex audit 63 G3 #7: a Find difference ref (source browser:diff:L) with Find's pooled hit inside was refused
    by the resolver ('Restore this browser hit')."""
    from services.hub import provider_states as ps
    hit = {"setId": "browser:variants-find", "hitId": "k", "chrom": "chr1", "start": 1, "end": 2, "datasets": ["X"],
           "stateSpec": {"kind": "difference", "byDataset": {}}}

    class S:
        datasets = {}
    with pytest.raises(ValueError, match="No loaded dataset"):        # past the set check: resolved as Find's hit
        ps.browser_feature_states(S(), "browser:diff:L", {"hub_hit": hit, "id": "k"})
    with pytest.raises(ValueError, match="Restore this browser hit"):
        ps.browser_feature_states(S(), "browser:other", {"hub_hit": hit, "id": "k"})


def test_g3_9_haplotype_groups_take_back_their_own_assignment_keys_and_follow_spanning():
    """Codex audit 63 G3 #9: assignments are keyed by the record key; passing one back as read_ids matched nothing,
    and the working set ignored Spanning."""
    from services import variant_genotype as vg
    from services.signal_evidence import read_filters_for_request
    asked = {}

    class WS:
        reads = [{"id": "q1", "analysis_id": "lift-row:v1:mol1:q1:0", "live_lift": {"hap_label": "MAT", "qname": "q1"}},
                 {"id": "q2", "analysis_id": "lift-row:v1:mol2:q2:0", "live_lift": {"hap_label": "PAT", "qname": "q2"}}]

    class State:
        def build_working_set(self, *a, **k):
            asked.update(k)
            return WS()
    body = {"chrom": "chr1", "start": 0, "end": 100}
    key = next(iter(vg._haplotype_groups(State(), dict(body, read_ids={"L": ["q1"]}), "L")["assignments"]))
    again = vg._haplotype_groups(State(), dict(body, read_ids={"L": [key]}), "L")["assignments"]
    assert list(again) == [key]
    with read_filters_for_request(spanning=True):
        vg._haplotype_groups(State(), body, "L")
    assert asked["spanning"] is True


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_g3_10_the_sv_part_of_a_genotype_follows_spanning(tmp_path):
    """Codex audit 63 G3 #10: with Spanning reads only, a read covering only the SV still entered the genotype through
    the SV reader (the SNP reader checked the view, the SV reader did not)."""
    from state.browser_state import BrowserState
    from services.sv_endpoint import sv_split_payload
    from services.signal_evidence import read_filters_for_request
    ref = "ACGT" * 300
    reads = [("span", 0, "500M100I500M", ref[0:500] + "T" * 100 + ref[500:1000]),
             ("short", 300, "200M100I200M", ref[300:500] + "T" * 100 + ref[500:700])]
    _bam(tmp_path / "s.bam", reads, ref_len=1200)
    state = BrowserState(None, None, None, None)
    state.add_dataset("S", str(tmp_path / "s.bam"), label="S")
    kw = dict(dataset_id="S", chrom="chr3", start=100, end=900, t="I", ref=500, length=100, hide_uncalled=False)
    assert set(sv_split_payload(state, **kw)["assignments"]) == {"span", "short"}
    # judged on the view it is given, never on a caller's padded window (the façade's, off by default)
    assert set(sv_split_payload(state, spanning=(100, 900), **kw)["assignments"]) == {"span"}
    with read_filters_for_request(spanning=True):
        assert set(sv_split_payload(state, **kw)["assignments"]) == {"span", "short"}
    # the genotype engine (SVs only) passes its view when Spanning is on
    from services.variants_endpoint import alleles_payload
    body = {"dataset_id": "S", "chrom": "chr3", "start": 100, "end": 900, "svs": [{"t": "I", "ref": 500, "len": 100}],
            "hide_uncalled": False, "min_reads": 1}
    names = lambda out: set(out.get("assignments") or {})
    assert names(alleles_payload(state, dict(body))) == {"span", "short"}
    with read_filters_for_request(spanning=True):
        assert names(alleles_payload(state, dict(body))) == {"span"}


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_m2_7_spanning_reads_only_in_the_sv_list_and_the_lens_and_the_lens_key_holds_its_scope(tmp_path):
    """Audit 63 M2 #7: with Spanning reads only, the SV list and the insertion lens kept a carrier that ends inside the
    view (the SNP matrix had dropped it). G3 #13 follow-up: the lens's cache key now holds a Compare read scope."""
    from state.browser_state import BrowserState
    from services.signal_evidence import read_filters_for_request
    from services.variants_endpoint import svs_payload
    from services.insertion_lens import insertion_lens_payload, lens_read_scope
    ref = "ACGT" * 300
    reads = [("span", 0, "500M100I500M", ref[0:500] + "T" * 100 + ref[500:1000]),
             ("short", 300, "200M100I200M", ref[300:500] + "T" * 100 + ref[500:700])]
    _bam(tmp_path / "s.bam", reads, ref_len=1200)
    state = BrowserState(None, None, None, None)
    state.add_dataset("S", str(tmp_path / "s.bam"), label="S")
    body = {"dataset_id": "S", "chrom": "chr3", "start": 100, "end": 900, "min_len": 50, "hide_uncalled": False}
    assert svs_payload(state, dict(body))["n_reads"] == 2
    with read_filters_for_request(spanning=True):
        assert svs_payload(state, dict(body))["n_reads"] == 1
    kw = dict(chrom="chr3", pos=500, dataset_id="S", ref=500, length=100, consensus=False)

    def carriers(p):
        return {r["id"] for r in (p.get("carriers") or [])} if p.get("success") else set()
    both = carriers(insertion_lens_payload(state, **kw))
    assert both == {"span", "short"}, both
    with read_filters_for_request(spanning=True):
        assert carriers(insertion_lens_payload(state, view=(100, 900), **kw)) == {"span"}
        assert carriers(insertion_lens_payload(state, **kw)) == both     # no view: nothing to judge on
    with lens_read_scope(["short"]):
        assert carriers(insertion_lens_payload(state, **kw)) == {"short"}
    assert carriers(insertion_lens_payload(state, **kw)) == both          # never the scoped answer from the cache


def test_g4_8_a_merged_rows_datasets_join_in_one_genotype_column(monkeypatch):
    """Codex audit 63 G4 #8: a merged insertion read as I:100:300 in A and I:103:298 in B came back as two columns
    (each dataset's local geometry), so one pooled carrier group split into two rows."""
    from services import variant_genotype as vg
    from services import variants_endpoint as ve
    monkeypatch.setattr(vg, "_dataset_kind", lambda _s, ds: "native")
    import services.variant_carriers as vc
    monkeypatch.setattr(vc, "host_only_refusal", lambda *_a: None)

    def alleles(_state, body):
        sv = body["_refs"][0]["sv"]
        cid = f"I:{sv['ref']}:{sv['len']}"
        return {"groups": [{"kind": "combo", "alleles": ["+"], "key": "+", "label": "INS +", "count": 3}],
                "columns": [{"id": cid, "name": "INS", "kind": "sv"}], "svs": [cid], "n_reads": 3}
    monkeypatch.setattr(ve, "alleles_payload", alleles)
    monkeypatch.setattr(vg, "_alleles_body", lambda body, ds, refs, policy, source: {"dataset_id": ds, "_refs": refs})
    hit = {"setId": "browser:variants-find", "hitId": "chr3|ins|100|300", "typeId": "var.sv", "chrom": "chr3", "start": 100,
           "end": 100, "datasets": ["A", "B"],
           "stateSpec": {"kind": "sv", "t": "I", "length": 300, "byDataset": {
               "A": {"kind": "sv", "t": "I", "length": 300, "start": 100, "end": 101},
               "B": {"kind": "sv", "t": "I", "length": 298, "start": 103, "end": 104}}}}

    class S:
        datasets = {"A": 1, "B": 1}
    out = vg.genotype_sync(S(), {"chrom": "chr3", "start": 0, "end": 1000, "datasets": ["A", "B"],
                                 "refs": [{"kind": "sv", "id": "I:100:300", "label": "INS", "chrom": "chr3",
                                           "sv": {"t": "I", "ref": 100, "len": 300}, "hit": hit}]})
    rows = [r for r in out["table"] if "+" in str(r.get("key"))]
    assert len(rows) == 1, out["table"]
    assert {k: v for k, v in rows[0]["counts"].items() if v} == {"A": 3, "B": 3}


def test_g4_8_a_snp_call_and_an_sv_cluster_of_one_row_join_on_one_allele(monkeypatch):
    """G4 #8 (advisor check): A reads the row by its SNP call (alleles ref / +1), B by an SV cluster (+ / -): one
    carrier group, one row."""
    from services import variant_genotype as vg
    from services import variants_endpoint as ve
    monkeypatch.setattr(vg, "_dataset_kind", lambda _s, ds: "native")
    import services.variant_carriers as vc
    monkeypatch.setattr(vc, "host_only_refusal", lambda *_a: None)

    def alleles(_state, body):
        r = body["_refs"][0]
        if r["kind"] == "snp":
            cid, carrier = r["snp"]["id"], r["snp"]["alt"]
        else:
            cid, carrier = f"I:{r['sv']['ref']}:{r['sv']['len']}", "+"
        return {"groups": [{"kind": "combo", "alleles": [carrier], "key": carrier, "label": "c", "count": 2}],
                "columns": [{"id": cid, "name": "c", "kind": "sv" if r["kind"] == "sv" else "snv"}], "n_reads": 2}
    monkeypatch.setattr(ve, "alleles_payload", alleles)
    monkeypatch.setattr(vg, "_alleles_body", lambda body, ds, refs, policy, source: {"dataset_id": ds, "_refs": refs})
    hit = dict(POOLED_HIT, datasets=["A", "B"],
               stateSpec={k: v for k, v in POOLED_HIT["stateSpec"].items() if k != "byDataset"}
               | {"byDataset": {k: v for k, v in POOLED_HIT["stateSpec"]["byDataset"].items() if k in ("A", "B")}})

    class S:
        datasets = {"A": 1, "B": 1}
    out = vg.genotype_sync(S(), {"chrom": "chr3", "start": 0, "end": 1000, "datasets": ["A", "B"],
                                 "refs": [{"kind": "snp", "id": "199:ins:ref/+1:T", "label": "+T", "chrom": "chr3",
                                           "snp": {"id": "199:ins:ref/+1:T"}, "hit": hit}]})
    rows = [r for r in out["table"] if r.get("kind") == "combo"]
    assert len(rows) == 1, out["table"]
    assert {k: v for k, v in rows[0]["counts"].items() if v} == {"A": 2, "B": 2}


def test_g5_9_an_snv_called_a_g_and_g_a_joins_by_base(monkeypatch):
    """Codex audit 63 G5 #9: ALT-role translation mapped B's ALT (A) to the row's ALT (G): B's 'A' group took the
    'G' join key. Bases are bases: A joins A, G joins G."""
    from services import variant_genotype as vg
    from services import variants_endpoint as ve
    monkeypatch.setattr(vg, "_dataset_kind", lambda _s, ds: "native")
    import services.variant_carriers as vc
    monkeypatch.setattr(vc, "host_only_refusal", lambda *_a: None)
    counts = {"A": {"A": 7, "G": 3}, "B": {"A": 3, "G": 7}}

    def alleles(_state, body):
        ds, r = body["dataset_id"], body["_refs"][0]
        return {"groups": [{"kind": "combo", "alleles": [b], "key": b, "label": f"x {b}", "count": n} for b, n in counts[ds].items()],
                "columns": [{"id": r["snp"]["id"], "name": "x", "kind": "snv"}], "n_reads": 10}
    monkeypatch.setattr(ve, "alleles_payload", alleles)
    monkeypatch.setattr(vg, "_alleles_body", lambda body, ds, refs, policy, source: {"dataset_id": ds, "_refs": refs})
    hit = {"setId": "browser:variants-find", "hitId": "chr1|snv|10|1|A/G", "typeId": "var.snp", "chrom": "chr1", "start": 10,
           "end": 11, "datasets": ["A", "B"], "stateSpec": {"kind": "snp", "byDataset": {
               "A": {"kind": "snp", "snpId": "10:snv:A/G", "alleles": ["A", "G"], "variantKind": "snv", "alt": "G"},
               "B": {"kind": "snp", "snpId": "10:snv:G/A", "alleles": ["G", "A"], "variantKind": "snv", "alt": "A"}}}}

    class S:
        datasets = {"A": 1, "B": 1}
    out = vg.genotype_sync(S(), {"chrom": "chr1", "start": 0, "end": 100, "datasets": ["A", "B"],
                                 "refs": [{"kind": "snp", "id": "10:snv:A/G", "label": "A/G", "chrom": "chr1",
                                           "snp": {"id": "10:snv:A/G", "alt": "G"}, "hit": hit}]})
    by = {tuple(r["alleles"]): {k: v for k, v in r["counts"].items() if v} for r in out["table"] if r.get("kind") == "combo"}
    assert by == {("A",): {"A": 7, "B": 3}, ("G",): {"A": 3, "B": 7}}, out["table"]


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_g5_21_the_states_engine_reads_unknown_inserted_bases_as_the_scan(snp_state, monkeypatch):
    """Codex audit 63 G5 #21: the per-read states engine never passed unknown_read_bases to the allele reader."""
    from services import snp_scan, variant_states as vs
    from services.variant_policy import parse_policy
    from services.variants_endpoint import scan_params
    import snp_fixtures as sf
    seen = {}
    real = snp_scan.read_alleles

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)
    monkeypatch.setattr(snp_scan, "read_alleles", spy)
    ref, alt = sf.alleles()[sf.SNP1]
    vs.native_snp_states(snp_state, snp_state.datasets["snp"], sf.CHROM, snp_id=f"{sf.SNP1}:snv:{ref}/{alt}", pos=sf.SNP1,
                         variant_kind="snv", alleles=[ref, alt], alt=alt, length=1, policy=parse_policy({}),
                         params=scan_params({"unknown_read_bases": "other"}))
    assert seen.get("unknown_read_bases") == "other"


def test_g5_23_a_genotype_column_names_an_insertion_between_two_bases():
    from services.variant_genotype import _column
    ins = _column({"kind": "snp", "snp": {"id": "99:ins:ref/+1:T", "pos": 99, "kind": "ins", "inserted": "T"}, "label": None})
    snv = _column({"kind": "snp", "snp": {"id": "99:snv:A/G", "pos": 99, "kind": "snv"}, "label": None})
    assert (ins["name"], snv["name"]) == ("100^101 +T", "100")
