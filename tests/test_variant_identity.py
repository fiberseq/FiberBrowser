"""Variant identity (FiberBrowser 3.2.1 Variants, services/variant_identity.py) and the shared evidence policy
(services/variant_policy.py).

The golden tests/fixtures/variants/variant_identity_golden.json is shared with the TS twin
(frontend/src/features/variants/variantIdentity.test.ts): keys, length buckets, matching and grouping.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from services import variant_identity as vi
from services import variant_policy as vp

GOLDEN = json.loads((Path(__file__).resolve().parent / "fixtures" / "variants" / "variant_identity_golden.json").read_text())


def test_keys_buckets_and_defaults_match_the_shared_golden():
    assert vi.MATCH_DEFAULTS == GOLDEN["defaults"]
    for case in GOLDEN["keys"]:
        assert vi.variant_key(*case["args"]) == case["key"], case
    for n, bucket in GOLDEN["buckets"]:
        assert vi.length_bucket(n) == bucket, n


def test_matching_follows_the_shared_golden_either_way_round():
    for m in GOLDEN["matches"]:
        assert vi.same_variant(m["a"], m["b"], m.get("options")) is m["same"], m["label"]
        assert vi.same_variant(m["b"], m["a"], m.get("options")) is m["same"], m["label"]


def test_grouping_follows_the_shared_golden_whatever_the_order():
    def got(recs):
        return [{"variantKey": g["variantKey"], "matched": g["matched"], "ids": [r["id"] for r in g["records"]]}
                for g in vi.group_variants(recs)]
    assert got(GOLDEN["groups"]["records"]) == GOLDEN["groups"]["expect"]
    assert got(list(reversed(GOLDEN["groups"]["records"]))) == GOLDEN["groups"]["expect"]


def test_key_parts_by_hand():
    # chrom · kind · boundary-or-span · length bucket on the target genome
    assert vi.variant_key("3", "I", 1000, 1000, 310) == "chr3|ins|1000|305-331"
    assert vi.variant_key("chr1", "D", 100, 1600) == "chr1|del|100-1600|1449-1579"
    assert vi.variant_key("chrM", "snv", 5, 6) == "chrM|snv|5-6|1"
    assert vi.length_bucket(49) == "49" and vi.length_bucket(63) != vi.length_bucket(64)


def test_the_sv_graph_bridge_uses_the_boundary_and_the_allele_share_of_the_native_carrier_rule():
    from services.graph_panel.carriers import DEFAULTS, allele_need
    # the bridge's default is the graph carriers' native-read rule, rounded up the same way
    assert vi.MIN_ALLELE_FRACTION == DEFAULTS["min_allele_fraction"]
    assert all(vi.allele_need(n, f) == allele_need(n, f) for n in (1, 7, 155, 310, 311, 2400) for f in (0.5, 0.4, 0.9, 1.0))
    # the HG002 insertion: the SV row's cluster sits 3 bp left of the graph boundary (tests/fixtures/variants/carriers_golden.json)
    golden = json.loads((Path(__file__).resolve().parent / "fixtures" / "variants" / "carriers_golden.json").read_text())
    h = golden["hg002"]
    cluster = h["native"]["clusters"][0]
    sv = vi.from_sv_cluster({"t": "I", "ref": 10_000 + cluster["ref_offset"], "len": cluster["len"]}, "chr3", "native")
    graph = vi.from_graph_feature({"id": "ins:grch38_chr3:9999-10000:abc", "contig": "chr3", "lo": 9_999, "hi": 10_000,
                                   "bp": h["bp"]})
    lift = h["lift"][0]
    diff = vi.from_lift_difference({"id": "MAT:x", "kind": lift["kind"], "t_start": 10_000 + lift["t_offset"],
                                    "t_end": 10_000 + lift["t_offset"], "ref_bp": lift["ref_bp"], "alt_bp": lift["alt_bp"],
                                    "hap_label": lift["hap_label"]}, "chr3", "lifted")
    [group] = vi.group_variants([graph, diff, sv])
    assert group["matched"] and [r["source"] for r in group["records"]] == ["sv", "diff", "graph"]
    assert group["variantKey"] == vi.record_key(sv)
    # a tolerance is a parameter: too tight a boundary leaves three "not matched" variants
    assert [g["matched"] for g in vi.group_variants([graph, diff, sv], {"d_match": 2})].count(False) == 1


def test_match_options_are_validated():
    assert vi.normalize_match_options({"d_match": 50})["d_match"] == 50
    for bad in ({"d_match": -1}, {"min_allele_fraction": 0}, {"match_length": "yes"}, {"nope": 1}):
        with pytest.raises(ValueError):
            vi.normalize_match_options(bad)


def test_policy_defaults_are_todays_per_source_defaults():
    import inspect
    from services.sv_endpoint import sv_split_payload
    p = vp.DEFAULT_POLICY
    sig = inspect.signature(sv_split_payload).parameters
    for field, snake in vp.SNAKE.items():
        assert getattr(p, field) is sig[snake].default, field
    from services.signal_evidence import request_include_duplicates, request_include_qcfail
    assert request_include_duplicates() is p.includeDuplicates and request_include_qcfail() is p.includeQcFail


def test_policy_parses_camel_and_snake_case_and_refuses_bad_values():
    assert vp.parse_policy(None) == vp.DEFAULT_POLICY
    assert vp.parse_policy({"includePutative": False}).includePutative is False
    assert vp.parse_policy({"include_conflicting": True}).includeConflicting is True
    for bad in ({"includePutative": "no"}, {"unknown": True}, []):
        with pytest.raises(ValueError):
            vp.parse_policy(bad)
    assert vp.applies("graph") == {"includePutative": False, "includeConflicting": False, "includeAmbiguous": False,
                                   "includeDuplicates": True, "includeQcFail": True}
    assert all(vp.applies("native").values())


def test_small_variants_keep_their_allele_identity_and_sv_scale_ones_the_geometric_rule():
    # Codex r1 HIGH 1: SNP-scan indels took the SV insertion tolerance (+1 at 100 and +1 at 120 were one row).
    a = vi.from_snp({"id": "100:ins:ref/+1", "pos": 100, "kind": "ins", "length": 1, "alleles": ["ref", "+1"]}, "chr1", "A")
    b = vi.from_snp({"id": "120:ins:ref/+1", "pos": 120, "kind": "ins", "length": 1, "alleles": ["ref", "+1"]}, "chr1", "B")
    assert not vi.same_variant(a, b)
    assert [g["matched"] for g in vi.group_variants([a, b])] == [False, False]
    # SNVs carry their (unordered) alleles: A/G and A/T at one base are two variants with two keys
    g1 = vi.from_snp({"id": "300:snv:A/G", "pos": 300, "kind": "snv", "length": 1, "alleles": ["A", "G"]}, "chr1", "A")
    g2 = vi.from_snp({"id": "300:snv:T/A", "pos": 300, "kind": "snv", "length": 1, "alleles": ["T", "A"]}, "chr1", "B")
    g3 = vi.from_snp({"id": "300:snv:G/A", "pos": 300, "kind": "snv", "length": 1, "alleles": ["G", "A"]}, "chr1", "C")
    groups = vi.group_variants([g1, g2, g3])
    assert sorted(len(g["records"]) for g in groups) == [1, 2]
    assert len({g["variantKey"] for g in groups}) == 2
    # the floor is a parameter: SV-scale observations keep the tolerance
    s1 = vi.from_sv_cluster({"t": "I", "ref": 100, "len": 30}, "chr1", "A")
    s2 = vi.from_sv_cluster({"t": "I", "ref": 105, "len": 30}, "chr1", "B")
    assert not vi.same_variant(s1, s2) and vi.same_variant(s1, s2, {"sv_floor_bp": 20})
    with pytest.raises(ValueError):
        vi.normalize_match_options({"sv_floor_bp": -1})


# ── Codex r1 HIGH 1 (cx2a): small insertions carry their inserted bases ─────────────────────────────────────────────

def test_insertion_groups_follow_the_shared_golden_whatever_the_order():
    for case in GOLDEN["groups_insertions"]:
        def got(recs):
            return [{"variantKey": g["variantKey"], "matched": g["matched"], "ids": [r["id"] for r in g["records"]]}
                    for g in vi.group_variants(recs, case["options"])]
        assert got(case["records"]) == case["expect"], case["label"]
        assert got(list(reversed(case["records"]))) == case["expect"], case["label"]
        keys = [g["variantKey"] for g in vi.group_variants(case["records"], case["options"])]
        assert len(keys) == len(set(keys)), case["label"]


def test_unknown_insertion_is_a_validated_match_option():
    assert vi.MATCH_DEFAULTS["unknown_insertion"] == "separate"
    assert vi.normalize_match_options({"unknown_insertion": "match"})["unknown_insertion"] == "match"
    for bad in ("yes", True, 1, None):
        with pytest.raises(ValueError):
            vi.normalize_match_options({"unknown_insertion": bad})


def _insertion_bam(tmp_path, name, inserted, n_ref=12):
    """Reads with an insertion after base 9,000 (the bases of each read's insertion from ``inserted``), and reference
    reads, on the SNP fixture's chromosome."""
    import snp_fixtures as sf
    ref = sf.reference_sequence()
    anchor = 9_000
    specs = []
    for i, ins in enumerate(inserted):
        start = 6_000 + i * 3
        specs.append({"name": f"{name}i{i}", "start": start, "flag": 16 if i % 2 else 0,
                      "cigar": [(0, anchor + 1 - start), (1, len(ins)), (0, 2_000)],
                      "seq": ref[start:anchor + 1] + ins + ref[anchor + 1:anchor + 2_001]})
    for j in range(n_ref):
        start = 6_100 + j * 3
        specs.append({"name": f"{name}r{j}", "start": start, "flag": 16 if j % 2 else 0, "cigar": [(0, 5_000)],
                      "seq": ref[start:start + 5_000]})
    return sf.write_reads(tmp_path / f"{name}.bam", specs)


def _insertion_call(bam, mode="basecall"):
    import pysam
    import snp_fixtures as sf
    from services import snp_scan
    lo, hi = 8_000, 10_000
    with pysam.AlignmentFile(bam) as f:
        pile = snp_scan.pileup(f.fetch(sf.CHROM, lo, hi), sf.CHROM, lo, hi, ref=snp_scan.encode(sf.reference_sequence()[lo:hi]))
    [call] = [s for s in snp_scan.call_snps(pile, mode=mode)["snps"] if s["kind"] == "ins"]
    return call


def test_the_snp_scan_carries_an_insertions_bases_and_find_keeps_plus_t_and_plus_g_apart(tmp_path):
    """Codex r1 HIGH 1: two datasets' +T and +G at one anchor were one Find row (the scan knew only +1)."""
    t = _insertion_call(_insertion_bam(tmp_path, "t", ["T"] * 12))
    g = _insertion_call(_insertion_bam(tmp_path, "g", ["G"] * 12))
    t2 = _insertion_call(_insertion_bam(tmp_path, "t2", ["T"] * 11 + ["A"]))     # one read's base differs
    # The alleles' labels are 3.2.0's; the id carries the known bases since Codex r3 (an id of length only made +T and
    # +G one SNP in the selection and in Genotype's columns): tests/test_variants_cx3_identity.py.
    assert (t["id"], t["alleles"], t["length"]) == ("9000:ins:ref/+1:T", ["ref", "+1"], 1)
    assert (t["inserted"], g["inserted"], t2["inserted"]) == ("T", "G", "T")
    recs = [vi.from_snp(t, "chrSNP", "A"), vi.from_snp(g, "chrSNP", "B"), vi.from_snp(t2, "chrSNP", "C")]
    groups = vi.group_variants(recs)
    assert sorted(([r["dataset"] for r in x["records"]], x["variantKey"]) for x in groups) == [
        (["A", "C"], "chrSNP|ins|9001|1|+T"), (["B"], "chrSNP|ins|9001|1|+G")]   # (anchor 9000, boundary 9001: audit 63 D-1)


def test_reads_that_disagree_on_the_bases_leave_them_unknown_and_daf_reads_compare_by_conversion_class(tmp_path):
    mixed = _insertion_call(_insertion_bam(tmp_path, "m", ["T"] * 6 + ["G"] * 6))
    assert mixed["inserted"] is None
    # DAF: a C read as T on the deaminated strand: C and T are one class (Y), A and G another (R)
    daf = _insertion_call(_insertion_bam(tmp_path, "d", ["C", "T"] * 6), mode="daf")
    assert daf["inserted"] == "Y"
    plain = vi.from_snp(_insertion_call(_insertion_bam(tmp_path, "p", ["T"] * 12)), "chrSNP", "P")
    assert vi.same_variant(vi.from_snp(daf, "chrSNP", "D"), plain)


def test_lift_differences_and_var_layer_sites_carry_their_inserted_bases():
    d = vi.from_lift_difference({"id": "x", "kind": "insertion", "t_start": 100, "t_end": 100, "ref_bp": 0, "alt_bp": 2,
                                 "alt": "ac", "alt_sequence_status": "available"}, "chr3", "L")
    assert d["inserted"] == "AC" and vi.record_key(d) == "chr3|ins|100|2|+AC"
    unavailable = vi.from_lift_difference({"id": "y", "kind": "insertion", "t_start": 100, "t_end": 100, "ref_bp": 0,
                                           "alt_bp": 2, "alt": None, "alt_sequence_status": "unavailable"}, "chr3", "M")
    assert unavailable.get("inserted") is None
    from services import fiberhmm_variant_layers as fvl
    site = fvl._site_for(99, 1, ["A", "AGT"], 1)
    assert site.kind == "ins" and fvl.site_inserted(site) == "GT"
    # the var layer's call: its length is the inserted bases' (REF is the anchor base; it said 0), and it carries them
    from collections import Counter
    t = {"alleles": Counter({0: 5, 1: 5}), "fwd": Counter({0: 3, 1: 3}), "rev": Counter({0: 2, 1: 2}), "other": 0,
         "deleted": 0, "ambiguous": 0}
    entry = fvl._snp_entry(site, t, {}, 10)
    assert (entry["id"], entry["length"], entry["inserted"]) == ("99:ins:ref/+2:GT", 2, "GT")   # (its id with its bases, as a scan's)
    assert vi.record_key(vi.from_snp(entry, "chr3", "V")) == "chr3|ins|100|2|+GT"   # (anchor 99: boundary 100, audit 63 D-1)
