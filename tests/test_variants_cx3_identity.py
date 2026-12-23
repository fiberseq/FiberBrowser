"""Codex round 3 (3.2.1 Variants): variant identity that does not depend on the pool, and insertion alleles kept apart
by their bases through selection and Genotype.

1. A small insertion whose bases are unknown is its own variant under ``unknown_insertion="separate"``, so its key is
   scoped to its own dataset (and haplotype) whatever else is pooled; a saved focus resolves alias first (its exact
   source, dataset and id), then by key, then through a legacy key only when exactly one row fits.
2. A SNP scan's insertion call with known bases carries them in its id (``<pos>:ins:ref/+1:T``), so +T and +G at one
   anchor are two SNPs everywhere ids are used (the SNP selection, the matrix columns, Genotype's columns), and each
   read's insertion is classified by its bases, not only its length. Older ids without bases still parse and read by
   length (3.2.0).

The golden pool cases live in tests/fixtures/variants/variant_identity_golden.json (``pool_changes``), shared with the
TS twin (variantIdentity.test.ts).
"""
from __future__ import annotations

import json
from pathlib import Path

import pysam
import pytest

import snp_fixtures as sf
from services import snp_scan
from services import variant_identity as vi
from services import variants_endpoint as ve
from services.variant_genotype import _states_groups, genotype_sync
from services.variant_policy import parse_policy
from test_variant_identity import _insertion_bam, _insertion_call

# Synthetic records without footprint calls (they test variant rules, not Min footprints): analyses read every record,
# as at "All reads, including uncalled" (3.1.3; tests/test_min_footprints_analyses.py tests the default itself).
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")

GOLDEN = json.loads((Path(__file__).resolve().parent / "fixtures" / "variants" / "variant_identity_golden.json").read_text())


@pytest.fixture(autouse=True)
def _fresh():
    ve.clear_cache()
    yield
    ve.clear_cache()


# ── 1. keys and focus resolution independent of the pool ────────────────────────────────────────────────────────────

def _grouped(records, options):
    return [{"variantKey": g["variantKey"], "ids": [r["id"] for r in g["records"]]} for g in vi.group_variants(records, options)]


def test_pool_changes_leave_every_key_alone_shared_golden():
    """Codex r3 HIGH 1: A's unknown-base insertion was chr1|ins|100|1 alone, ...|@A once B joined the pool."""
    for case in GOLDEN["pool_changes"]:
        for pool in case["pools"]:
            recs = [r for r in case["records"] if r.get("dataset") in pool["datasets"]]
            assert _grouped(recs, case["options"]) == pool["expect"], (case["label"], pool["datasets"])
            assert _grouped(list(reversed(recs)), case["options"]) == pool["expect"], (case["label"], pool["datasets"])


def _diff(ds, i, inserted=None, pos=100, hap=None):
    d = {"id": i, "kind": "insertion", "t_start": pos, "t_end": pos, "ref_bp": 0, "alt_bp": 1, "hap_label": hap,
         "alt": inserted, "alt_sequence_status": "available" if inserted else "unavailable"}
    return vi.from_lift_difference(d, "chr1", ds, f"lift-{ds}")


def _find_rows(records, options=None):
    """Rows as /api/variants/find lists them (services/variant_find.py): key, geometry and aliases."""
    rows = []
    for g in vi.group_variants(records, options):
        row = {k: g[k] for k in ("variantKey", "kind", "chrom", "start", "end", "length", "matched")}
        row["seen_as"] = sorted({r["source"] for r in g["records"]})
        row["aliases"] = [dict({"source": r["source"], "id": r.get("id"), "dataset": r.get("dataset")}, **(r.get("alias") or {}))
                          for r in g["records"]]
        rows.append(row)
    return rows


@pytest.fixture()
def bc():
    from browser_client import BrowserClient
    return BrowserClient.__new__(BrowserClient)


def _resolve(bc, rows, ref):
    v = bc._variant_ref(ref)
    row, ambiguous = bc._resolve_find_row(rows, v, bc._focus_info(v))
    return row, ambiguous


def _focus_from(row, dataset):
    """The focus the browser saves for a Find difference row (findModel.ts rowRef): the alias's own id and dataset,
    its exact aliases and the row's key."""
    a = next(x for x in row["aliases"] if x["dataset"] == dataset)
    return {"kind": "var-diff", "source": "browser:variants-find", "id": a["id"], "datasetId": dataset, "chrom": row["chrom"],
            "start": row["start"], "end": row["end"], "variantKey": row["variantKey"],
            "aliases": [{"source": "diff", "dataset": dataset, "id": a["id"]}],
            "ref_start": row["start"], "ref_end": row["end"], "alt_bp": row["length"]}


def test_a_saved_focus_follows_its_own_dataset_when_the_pool_changes(bc):
    """Codex r3 HIGH 1 (Python twin): focus A's unknown-base insertion alone; add B; then leave only B."""
    a, b = _diff("A", "A-d1"), _diff("B", "B-d1")
    [row_a] = _find_rows([a])
    focus = _focus_from(row_a, "A")
    both = _find_rows([a, b])
    row, _ = _resolve(bc, both, focus)
    assert row is not None and [x["dataset"] for x in row["aliases"]] == ["A"]
    only_b = _find_rows([b])
    row, ambiguous = _resolve(bc, only_b, focus)
    assert row is None and ambiguous == []           # never B's variant


def test_a_legacy_unsuffixed_focus_migrates_only_when_one_row_fits(bc):
    """A focus saved with an older key (no bases, no dataset): the one row of that anchor and length is it; with +T and
    +G both listed, neither is taken."""
    legacy = {"kind": "var-diff", "source": "browser:variants-find", "id": "chr1|ins|100|1", "chrom": "chr1", "start": 100,
              "end": 100, "variantKey": "chr1|ins|100|1", "ref_start": 100, "ref_end": 100, "alt_bp": 1}
    t_rows = _find_rows([_diff("A", "A-d1", "T")])
    assert t_rows[0]["variantKey"] == "chr1|ins|100|1|+T"
    row, _ = _resolve(bc, t_rows, legacy)
    assert row is t_rows[0]
    tg_rows = _find_rows([_diff("A", "A-d1", "T"), _diff("B", "B-d1", "G")])
    row, _ = _resolve(bc, tg_rows, legacy)
    assert row is None


def test_a_row_that_split_resolves_to_the_part_holding_the_named_record(bc):
    """The ref names B's record and keeps the merged row's other records too; the row splits: B's part, in either
    order (the named record before the saved ones)."""
    [merged] = _find_rows([_diff("A", "A-d1", "T"), _diff("B", "B-d1", "T")])
    focus = dict(_focus_from(merged, "B"), aliases=[{"source": "diff", "dataset": d, "id": i} for d, i in (("A", "A-d1"), ("B", "B-d1"))])
    split = _find_rows([_diff("A", "A-d1", "T"), _diff("B", "B-d1", "G")])
    for rows in (split, list(reversed(split))):
        row, _ = _resolve(bc, rows, focus)
        assert [a["dataset"] for a in row["aliases"]] == ["B"]


def test_a_haplotype_focus_saved_apart_resolves_to_the_row_its_bases_joined(bc):
    """Final fix (HG002 +3 bp): MAT's difference was its own row (|@L:MAT, no bases); once the graph gives MAT, PAT and
    the bubble their bases they are one row, and the saved MAT focus is that row (by its own record)."""
    mat, pat = _diff("L", "L-mat", hap="MAT"), _diff("L", "L-pat", hap="PAT")
    apart = _find_rows([mat, pat])
    assert sorted(r["variantKey"] for r in apart) == ["chr1|ins|100|1|@L:MAT", "chr1|ins|100|1|@L:PAT"]
    focus = _focus_from(next(r for r in apart if r["variantKey"].endswith(":MAT")), "L")
    graph = {"source": "graph", "dataset": None, "chrom": "chr1", "kind": "ins", "start": 100, "end": 100, "length": 1,
             "id": "ins:t:99-100:x", "inserted": "T", "alias": {"id": "ins:t:99-100:x"}}
    joined = _find_rows([dict(mat, inserted="T"), dict(pat, inserted="T"), graph])
    assert [r["variantKey"] for r in joined] == ["chr1|ins|100|1|+T"]
    row, _ = _resolve(bc, joined, focus)
    assert row is joined[0]


def test_an_older_snp_id_names_the_call_that_now_carries_its_bases(bc):
    rows = _find_rows([vi.from_snp({"id": "9000:ins:ref/+1:T", "pos": 9_000, "kind": "ins", "length": 1, "inserted": "T",
                                    "alleles": ["ref", "+1"]}, "chr1", "A"),
                       vi.from_snp({"id": "9000:ins:ref/+1:G", "pos": 9_000, "kind": "ins", "length": 1, "inserted": "G",
                                    "alleles": ["ref", "+1"]}, "chr1", "B")])
    old = {"kind": "var-snp", "source": "browser:snp:B:k", "id": "snp:B:chr1:9000:ins:ref/+1", "chrom": "chr1", "start": 9_000,
           "end": 9_000, "pos": 9_000, "datasetId": "B"}
    row, _ = _resolve(bc, rows, old)
    assert row is not None and row["variantKey"] == "chr1|ins|9001|1|+G"   # (anchor 9000: boundary 9001, audit 63 D-1)


# ── 2. insertion alleles by their bases ─────────────────────────────────────────────────────────────────────────────

def test_an_insertion_calls_id_carries_its_known_bases_and_older_ids_still_parse(tmp_path):
    t = _insertion_call(_insertion_bam(tmp_path, "t", ["T"] * 12))
    g = _insertion_call(_insertion_bam(tmp_path, "g", ["G"] * 12))
    mixed = _insertion_call(_insertion_bam(tmp_path, "m", ["T"] * 6 + ["G"] * 6))
    assert (t["id"], g["id"], mixed["id"]) == ("9000:ins:ref/+1:T", "9000:ins:ref/+1:G", "9000:ins:ref/+1")
    assert t["alleles"] == ["ref", "+1"] and t["length"] == 1          # the alleles' labels stay 3.2.0's
    assert ve._parse_snp_id("9000:ins:ref/+1:T", 8_000, 10_000)["inserted"] == "T"
    legacy = ve._parse_snp_id("9000:ins:ref/+1", 8_000, 10_000)
    assert legacy["length"] == 1 and legacy.get("inserted") is None
    with pytest.raises(ve.VariantsRequestError):
        ve._parse_snp_id("9000:ins:ref/+1:TT", 8_000, 10_000)              # bases of another length


def _two_dataset_state(tmp_path, with_fasta: bool):
    from state.browser_state import BrowserState
    a = _insertion_bam(tmp_path, "a", ["T"] * 12)
    b = _insertion_bam(tmp_path, "b", ["G"] * 12)
    state = BrowserState(None, None, None, None)
    state.add_dataset("A", str(a), label="A")
    state.add_dataset("B", str(b), label="B")
    if with_fasta:
        state.fasta = pysam.FastaFile(sf.write_snp_fasta(tmp_path / "ref.fa"))
    return state


REGION = dict(chrom=sf.CHROM, start=8_000, end=10_000)
PLAIN = dict(hide_uncalled=False)         # plain reads (no FiberHMM calls): the scan and the engine keep them


def _ins_call(state, ds):
    [call] = [s for s in ve.snps_payload(state, dict(REGION, dataset_id=ds, **PLAIN))["snps"] if s["kind"] == "ins"]
    return call


def _snp_ref(call, ds):
    """A SNP ref as Genotype sends it (genotypeModel.ts engineRef)."""
    return dict(kind="snp", id=call["id"], dataset_id=ds,
                snp=dict(id=call["id"], pos=call["pos"], kind=call["kind"], alleles=call["alleles"], alt=call["alt"],
                         length=call["length"], inserted=call.get("inserted")))


def _table(res):
    """The pooled table's rows holding reads: {join key's alleles: {dataset: reads}}."""
    return {r["key"].split("=", 1)[-1]: r["counts"] for r in res["table"] if sum(r["counts"].values())}


@pytest.mark.parametrize("with_fasta", [True, False], ids=["pileup-matrix", "bam-matrix"])
def test_plus_t_in_a_and_plus_g_in_b_are_two_columns_and_no_group_mixes_them(tmp_path, with_fasta):
    """Codex r3 HIGH 2: A with 12 +T carriers and B with 12 +G: one duplicate column and a +1/+1 group of 12 reads
    from each dataset, although no read carries both. Now: two columns, named apart; a read carrying one insertion is
    neither allele at the other's column ('x', as another base at a SNV: 3.2.0's rule), so with every column required
    it is not informative (a note says why), and with Require all off each dataset's carriers are a group of their own."""
    state = _two_dataset_state(tmp_path, with_fasta)
    ta, gb = _ins_call(state, "A"), _ins_call(state, "B")
    assert (ta["id"], gb["id"]) == ("9000:ins:ref/+1:T", "9000:ins:ref/+1:G")
    refs = [_snp_ref(ta, "A"), _snp_ref(gb, "B")]
    strict = genotype_sync(state, dict(REGION, params=PLAIN, datasets=["A", "B"], refs=refs))
    assert [(c["id"], c["name"]) for c in strict["columns"]] == [(ta["id"], "9,001^9,002 +T"), (gb["id"], "9,001^9,002 +G")]
    assert _table(strict) == {"ref|ref": {"A": 12, "B": 12}, "not-informative": {"A": 12, "B": 12}}
    assert any("Insertions of different bases at 9,001" in n for n in strict["notes"])
    partial = genotype_sync(state, dict(REGION, params=PLAIN, partial=True, datasets=["A", "B"], refs=refs))
    assert _table(partial) == {"ref|ref": {"A": 12, "B": 12}, "+1|?": {"A": 12}, "?|+1": {"B": 12}}
    assert not any("Insertions of different bases" in n for n in partial["notes"])


@pytest.mark.parametrize("with_fasta", [True, False], ids=["pileup-matrix", "bam-matrix"])
def test_one_insertion_asked_of_the_other_dataset_reads_its_bases(tmp_path, with_fasta):
    """A's +T asked of B (whose reads carry +G): B's insertion reads are another allele, never +T's carriers."""
    state = _two_dataset_state(tmp_path, with_fasta)
    ta = _ins_call(state, "A")
    res = genotype_sync(state, dict(REGION, params=PLAIN, datasets=["A", "B"], refs=[_snp_ref(ta, "A")]))
    by = {d["dataset_id"]: {g["key"]: g["count"] for g in d["groups"]} for d in res["datasets"]}
    assert by["A"]["+1"] == 12 and by["B"].get("+1", 0) == 0
    assert by["B"]["other"] == 12


@pytest.mark.parametrize("partial", [False, True])
def test_the_states_engine_reads_the_bases_too(tmp_path, partial):
    """The per-read states path (variant_states.native_snp_states through the hub resolver) gives the alleles
    engine's groups: B's +G reads at A's +T column are neither allele (not A's reference reads)."""
    state = _two_dataset_state(tmp_path, True)
    ta, gb = _ins_call(state, "A"), _ins_call(state, "B")
    from services.variant_genotype import parse_refs
    parsed = parse_refs([_snp_ref(ta, "A"), _snp_ref(gb, "B")])
    want = {False: {"A": {("ref", "ref"): 12}, "B": {("ref", "ref"): 12}},
            True: {"A": {("ref", "ref"): 12, ("+1", None): 12}, "B": {("ref", "ref"): 12, (None, "+1"): 12}}}[partial]
    for ds in ("A", "B"):
        res = _states_groups(state, dict(REGION, params=PLAIN, partial=partial), ds, parsed, parse_policy(None))
        combos = {tuple(g["alleles"]): g["count"] for g in res["groups"] if g["kind"] == "combo" and g["count"]}
        assert combos == want[ds], (ds, combos)
        ni = sum(g["count"] for g in res["groups"] if g["kind"] == "not-informative")
        assert ni == (0 if partial else 12), (ds, ni)


def test_hub_snp_states_without_a_policy_read_the_bases(tmp_path):
    """The hub's own SNP states (provider_states, no policy: 3.2.0's request): B's +G reads are not A's +T carriers."""
    from services.feature_states import feature_states
    import variant_golden_builders as vb
    state = _two_dataset_state(tmp_path, False)
    ta = _ins_call(state, "A")
    hit = vb.snp_hit("A", sf.CHROM, ta)
    hit["stateSpec"]["inserted"] = ta["inserted"]
    hit["datasets"] = ["A", "B"]
    res = feature_states(state, [dict(kind="hub-hit", source=hit["setId"], id=hit["hitId"], hub_hit=hit)], None)
    per = {ds: vb.pattern_counts(res["by_dataset"], ds) for ds in ("A", "B")}
    assert per["A"].get("1") == 12
    assert per["B"].get("1", 0) == 0


def test_low_quality_bases_and_unknown_columns_count_by_length_as_3_2_0(tmp_path):
    """Defaults kept from 3.2.0: a read whose inserted base is under the base-quality floor counts by its length
    (``snp_scan.UNKNOWN_READ_BASES = 'length'``; 'other' makes it another allele), and an insertion whose bases are not
    known (an older id, reads that disagree) reads every insertion of its length."""
    assert snp_scan.UNKNOWN_READ_BASES == "length"
    events = snp_scan._read_events([(100, 1, None), (200, 1, "G")], [])
    assert snp_scan._indel_code(events, "ins", 100, 1, "T") == snp_scan.HAS_EVENT
    assert snp_scan._indel_code(events, "ins", 100, 1, "T", unknown_read_bases="other") == snp_scan.N
    assert snp_scan._indel_code(events, "ins", 200, 1, "T") == snp_scan.N
    assert snp_scan._indel_code(events, "ins", 200, 1, "G") == snp_scan.HAS_EVENT
    assert snp_scan._indel_code(events, "ins", 200, 1, None) == snp_scan.HAS_EVENT
    assert snp_scan._indel_code(events, "ins", 200, 1, "R") == snp_scan.HAS_EVENT        # DAF class: A or G
    assert snp_scan._indel_code(events, "ins", 200, 1, "Y") == snp_scan.N
    assert snp_scan._indel_code(events, "ins", 300, 1, "G") == snp_scan.NO_EVENT


def test_an_older_id_without_bases_groups_by_length_as_3_2_0(tmp_path):
    """A session's 3.2.0 SNP id (no bases) on B: every +1 read is its carrier (the old rule)."""
    state = _two_dataset_state(tmp_path, True)
    old = dict(kind="snp", id="9000:ins:ref/+1", dataset_id="B",
               snp=dict(id="9000:ins:ref/+1", pos=9_000, kind="ins", alleles=["ref", "+1"], alt="+1", length=1))
    res = genotype_sync(state, dict(REGION, params=PLAIN, datasets=["B"], refs=[old]))
    [d] = res["datasets"]
    assert {g["key"]: g["count"] for g in d["groups"]}["+1"] == 12


@pytest.mark.parametrize("mode, carriers", [("daf", 12), ("basecall", 6)])
def test_daf_reads_compare_an_insertions_bases_by_conversion_class(tmp_path, mode, carriers):
    """A DAF dataset's +Y (reads C or T) is Find's one variant with a plain +T: asked of its reads, a +T column counts
    every C and T read in DAF mode (a deaminated C reads as T), only the T reads as basecalls; a +G column none."""
    from state.browser_state import BrowserState
    state = BrowserState(None, None, None, None)
    state.add_dataset("D", str(_insertion_bam(tmp_path, "daf", ["C", "T"] * 6)), label="D")
    state.fasta = pysam.FastaFile(sf.write_snp_fasta(tmp_path / "ref.fa"))
    params = dict(PLAIN, mode=mode)

    def plus(sid):
        ref = dict(kind="snp", id=sid, dataset_id="D", snp=dict(id=sid, pos=9_000, kind="ins", alleles=["ref", "+1"], alt="+1", length=1))
        [d] = genotype_sync(state, dict(REGION, params=params, datasets=["D"], refs=[ref]))["datasets"]
        return {g["key"]: g["count"] for g in d["groups"]}
    assert plus("9000:ins:ref/+1:T")["+1"] == carriers
    got = plus("9000:ins:ref/+1:G")
    assert got["+1"] == 0 and got["other"] == 12


def _daf_state(tmp_path, chemistry=None):
    from state.browser_state import BrowserState
    tmp_path.mkdir(parents=True, exist_ok=True)
    state = BrowserState(None, None, None, None)
    state.add_dataset("D", str(_insertion_bam(tmp_path, "dafc", ["C", "T"] * 6)), label="D")
    state.fasta = pysam.FastaFile(sf.write_snp_fasta(tmp_path / "ref.fa"))
    if chemistry:
        state.datasets["D"].consensus_chemistry = chemistry      # the dataset's declared footprint chemistry
    return state


def _plus_t(state, mode, engine="alleles"):
    sid = "9000:ins:ref/+1:T"
    ref = dict(kind="snp", id=sid, dataset_id="D", snp=dict(id=sid, pos=9_000, kind="ins", alleles=["ref", "+1"], alt="+1", length=1))
    params = dict(PLAIN, mode=mode)
    if engine == "alleles":
        [d] = genotype_sync(state, dict(REGION, params=params, datasets=["D"], refs=[ref]))["datasets"]
        return {g["key"]: g["count"] for g in d["groups"]}.get("+1", 0)
    from services.variant_genotype import parse_refs
    res = _states_groups(state, dict(REGION, params=params), "D", parse_refs([ref]), parse_policy(None))
    return sum(g["count"] for g in res["groups"] if g["kind"] == "combo" and g["alleles"] == ["+1"])


@pytest.mark.parametrize("order", [("basecall", "daf"), ("daf", "basecall")])
def test_the_allele_matrix_is_reused_for_one_mode_only(tmp_path, order):
    """The pileup's cache key does not hold the mode; a basecall and a DAF request on one view never share a matrix."""
    state = _daf_state(tmp_path)
    want = {"basecall": 6, "daf": 12}
    assert [_plus_t(state, m) for m in order] == [want[m] for m in order]      # (no cache clearing between)
    assert [_plus_t(state, m) for m in order] == [want[m] for m in order]


def test_auto_mode_decides_daf_the_same_way_in_both_engines(tmp_path):
    """Declared DddA chemistry: 'auto' is DAF for the alleles engine (its pileup) and for the states engine (no
    pileup of its own: the declared chemistry, else a cached scan's pileup); plain reads stay basecalls."""
    daf = _daf_state(tmp_path / "d", "ddda")
    assert _plus_t(daf, "auto", "alleles") == _plus_t(daf, "auto", "states") == 12
    plain = _daf_state(tmp_path / "p")
    assert _plus_t(plain, "auto", "alleles") == _plus_t(plain, "auto", "states") == 6


def test_var_layer_sites_by_id_with_bases_an_older_id_by_position_never_other_bases():
    from services import fiberhmm_variant_layers as fvl
    site = fvl._site_for(99, 1, ["A", "AT"], 1)
    assert site.sid == "99:ins:ref/+1:T" and fvl._sid_alleles(site.sid) == ("ref", "+1")
    by_id, by_pos = {site.sid: (site, {})}, {99: (site, {})}
    assert fvl.site_of_id(by_id, by_pos, "99:ins:ref/+1:T")[0] is site
    assert fvl.site_of_id(by_id, by_pos, "99:ins:ref/+1")[0] is site            # a 3.2.0 id: the site at its position
    assert fvl.site_of_id(by_id, by_pos, "99:ins:ref/+1:G") is None             # another dataset's +G: not this site
    snv = fvl._site_for(50, 1, ["C", "T"], 1)
    assert snv.sid == "50:snv:C/T"


def test_python_genotype_groups_send_an_insertions_bases_from_its_id():
    """browser_client.genotype_groups (genotypeModel.ts engineRef's twin): an id with bases sends them, a 3.2.0 id
    sends none (length only), and an id of another shape is refused."""
    from test_variants_parity import Recorder2
    c = Recorder2()

    def sent(sid):
        ref = {"kind": "var-snp", "source": "browser:snp:ins:k1", "id": f"snp:ins:chrT:{sid}", "chrom": "chrT", "start": 9_000,
               "end": 9_000, "dataset_id": "ins"}
        c.genotype_groups([ref], region="chrT:8000-10000", datasets=["ins"])
        return c.sent("POST", "/api/variants/genotype")[-1]["refs"][0]["snp"]
    assert sent("9000:ins:ref/+1:T") == {"id": "9000:ins:ref/+1:T", "pos": 9_000, "kind": "ins", "alleles": ["ref", "+1"],
                                         "alt": "+1", "length": 1, "inserted": "T"}
    old = sent("9000:ins:ref/+1")
    assert "inserted" not in old and old["length"] == 1
    with pytest.raises(ValueError, match="pos>:<kind>"):
        sent("9000:ins:ref/+1:T:X")
