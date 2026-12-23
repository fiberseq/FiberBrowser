"""Codex audit 63 G3 #1 / #2: a selected live-lift difference is carried by the bases a read shows there, not by the
read's haplotype; the selected allele comes from its haplotype's assembly even when no read of that haplotype is here.

Producer level (services/lift/differences.difference_reads on the two-parent synthetic map: MAT's assembly has C at
target 1100, PAT's and the reference A), the length / k-mer fit rule (allele_fit), and the classifier
(variant_carriers.observed_allele_status) including another geometry (a larger deletion over the selected site).
"""
import pytest

from test_live_lift_differences import evidence, two_hap_evidence  # noqa: F401  (fixtures)
from live_lift_fixtures import MAT, PAT, TARGET, make_record, write_bam
from services.lift import differences as diff
from services import variant_carriers as vc

pytestmark = [pytest.mark.usefixtures("analyses_at_min_footprints_0"), pytest.mark.usefixtures("all_reads_including_uncalled")]

MAT_SNV = f"MAT:{MAT}:100-101:snv"


def _statuses(result):
    item = {"id": MAT_SNV, "hap": "MAT"}
    return {r["id"]: vc.selected_allele_status(r, item, {}, None)[0] for r in result["rows"]}


def test_g3_1_a_reads_bases_decide_whatever_its_haplotype(two_hap_evidence):
    state, ds, tmp = two_hap_evidence
    ds.paths = [write_bam(tmp / "observed.bam", lambda h: [
        make_record(h, "mat-alt", MAT, 0, "200M", seq="A" * 100 + "C" + "A" * 99, tags=[("MD", "200")]),
        make_record(h, "mat-ref", MAT, 0, "200M", seq="A" * 200, tags=[("MD", "100C99")]),
        make_record(h, "mat-other", MAT, 0, "200M", seq="A" * 100 + "G" + "A" * 99, tags=[("MD", "100C99")]),
        # a PAT read showing MAT's allele: a carrier (before: other_allele, missed)
        make_record(h, "pat-alt", PAT, 0, "200M", seq="A" * 100 + "C" + "A" * 99, tags=[("MD", "100A99")]),
        make_record(h, "pat-ref", PAT, 0, "200M", seq="A" * 200, tags=[("MD", "200")])])]
    result = diff.difference_reads(state, ds, TARGET, 1100, 1101, item_id=MAT_SNV)
    assert result["selected"]["length"] == 1 and result["selected"]["hap_label"] == "MAT"
    st = _statuses(result)
    assert st == {"mat-alt": "carrier", "mat-ref": "non_carrier", "mat-other": "other_allele",
                  "pat-alt": "carrier", "pat-ref": "non_carrier"}
    # the inspector's own fields are unchanged
    assert {r["id"]: r["allele"] for r in result["rows"]}["mat-alt"] == "hg002"


def test_g3_2_the_selected_allele_needs_no_read_of_its_haplotype(two_hap_evidence):
    state, ds, tmp = two_hap_evidence
    ds.paths = [write_bam(tmp / "pat-only.bam", lambda h: [
        make_record(h, "pat-alt", PAT, 0, "200M", seq="A" * 100 + "C" + "A" * 99, tags=[("MD", "100A99")]),
        *[make_record(h, f"pat-{i}", PAT, 0, "200M", seq="A" * 200, tags=[("MD", "200")]) for i in range(3)]])]
    result = diff.difference_reads(state, ds, TARGET, 1100, 1101, item_id=MAT_SNV)
    assert result["selected"]["sha1"] is not None          # from MAT's assembly, not from MAT reads
    st = _statuses(result)
    assert st["pat-alt"] == "carrier" and {st[f"pat-{i}"] for i in range(3)} == {"non_carrier"}


def test_g3_1_a_read_not_spanning_the_site_is_not_covering(two_hap_evidence):
    state, ds, tmp = two_hap_evidence
    ds.paths = [write_bam(tmp / "short.bam", lambda h: [
        make_record(h, "mat-short", MAT, 0, "90M", seq="A" * 90, tags=[("MD", "90")])])]
    result = diff.difference_reads(state, ds, TARGET, 1100, 1101, item_id=MAT_SNV)
    assert all(s == "not_covering" for s in _statuses(result).values())


def test_allele_fit_compares_full_alleles_by_length_then_kmers():
    import random
    rng = random.Random(7)
    shared = "".join(rng.choice("ACGT") for _ in range(1500))
    mat = shared + "T" * 40
    pat = shared + "G" * 40
    # equal past 1,000 bases (the display truncation): still two alleles
    assert mat[:1000] == pat[:1000]
    assert diff.allele_fit(mat, mat, [pat, ""]) == "exact"
    assert diff.allele_fit(pat, mat, [pat, ""]) == "other"
    # a noisy read of the long allele: nearest by length when the other is far, by k-mers when as long
    noisy = mat[:700] + mat[701:]
    assert diff.allele_fit(noisy, mat, [""]) == "nearest"
    other = "".join(rng.choice("ACGT") for _ in range(len(mat)))
    assert diff.allele_fit(noisy, mat, [other, ""]) == "nearest"
    # a short allele is read exactly: bases that are none of the alleles are another allele
    assert diff.allele_fit("A", "T", ["G", ""]) == "other"
    # a long allele as near another by length and k-mers: not decidable
    assert diff.allele_fit(noisy, mat, [mat[:700] + "C" + mat[701:], ""]) == "tie"
    assert diff.allele_fit("A" * 400, "T" * 40, [""]) == "far"
    # the tolerance is a parameter (today's default 10 % / 50 bp)
    assert diff.allele_fit("A" * 180, "T" * 60, [], tolerance_bp=150) == "nearest"
    assert diff.allele_fit("A" * 180, "T" * 60, []) == "far"


@pytest.mark.parametrize("row,expected", [
    ({"observed_complete": False, "selected_geometry": True}, "not_covering"),
    # a larger deletion over the selected substitution: another allele (before: carrier via carries_deletion)
    ({"observed_complete": True, "selected_geometry": False, "observed_length": 0, "carries_deletion": True}, "other_allele"),
    ({"observed_complete": True, "selected_geometry": False, "observed_length": 3}, "ambiguous"),
    ({"observed_complete": True, "selected_geometry": True, "selected_known": False}, "ambiguous"),
    ({"observed_complete": True, "selected_geometry": True, "selected_known": True, "selected_match": True}, "carrier"),
    ({"observed_complete": True, "selected_geometry": True, "selected_known": True, "selected_match": False,
      "ref_match": True}, "non_carrier"),
    ({"observed_complete": True, "selected_geometry": True, "selected_known": True, "selected_match": False,
      "ref_match": False, "selected_fit": "tie"}, "ambiguous"),
    ({"observed_complete": True, "selected_geometry": True, "selected_known": True, "selected_match": False,
      "ref_match": False, "selected_fit": "other"}, "other_allele"),
])
def test_observed_allele_status(row, expected):
    assert vc.selected_allele_status(dict(row, allele="hg002"), {"id": "x", "hap": "MAT"}, {}, None)[0] == expected


def test_g5_4_a_short_mismatching_insertion_beside_the_reference_alone_is_another_allele():
    """Codex audit 63 G5 #4: allele_fit("G", "T", [""]) was "nearest" (no rival as near by length) before the short-
    allele exact rule: a +G read was a confirmed carrier of +T."""
    from services.lift.differences import allele_fit
    assert allele_fit("G", "T", [""]) == "other"
    assert allele_fit("T", "T", [""]) == "exact"
    long_sel = "ACGT" * 30
    assert allele_fit(long_sel[:-2], long_sel, [""]) == "nearest"      # a long allele keeps the length rule


def test_g5_5_a_named_difference_absent_from_the_lift_is_refused_not_called_generically(two_hap_evidence):
    """Codex audit 63 G5 #5: a saved difference id absent from the current lift fell through to the generic rule
    (a hg002 read was its confirmed carrier)."""
    from services.lift.live_lift import LiftRefused
    state, ds, tmp = two_hap_evidence
    ds.paths = [write_bam(tmp / "stale.bam", lambda h: [
        make_record(h, "mat-alt", MAT, 0, "200M", seq="A" * 100 + "C" + "A" * 99, tags=[("MD", "200")])])]
    with pytest.raises(LiftRefused, match="not in this dataset's current lift") as e:
        diff.difference_reads(state, ds, TARGET, 1100, 1101, item_id=f"MAT:{MAT}:900-901:snv")
    assert e.value.status == 409
    # through the carrier façade: a refusal, never carriers
    with pytest.raises(vc.CarrierFacadeError):
        vc._lifted(state, {"source": "lifted", "dataset_id": ds.id, "chrom": TARGET, "pos": 1100, "end": 1101,
                           "item_id": f"MAT:{MAT}:900-901:snv"}, vc.parse_policy(None), True)
