"""Parity tests: every FiberBrowser 3.2.1 Variants analysis, scan, lens, difference workspace and
Python client call must follow the workspace read/quality filters (owner rule: every analysis,
scan, export and headless call uses exactly the displayed reads).

Covers:
- Real demo BAM regression (napa_ddda.bam, chr19:47515400-47515500, CT strand, */nq >= 200 and
  nuc/nq >= 200): display shows 0 reads; SNP scan, Alleles, Genotype (HP), SVs and Find all
  report 0 reads.
- Synthetic Fiber-seq BAM with insertion, deletion, heterozygous SNP, HP tags, ns/nl/nq footprints,
  and explicit MA/AQ tf (tq) calls:
  * wildcard `*` filters (*/nq >= 200, */tq >= 240)
  * per-layer filters (nuc/nq >= 200, tf/tq >= 240)
  * Hide read (hidden_read_ids / hidden_reads)
  * Keep only (read_ids)
  * legacy_layer_inference off vs on (legacy footprint-only BAM)
  * read_end_footprints off vs on
  across /api/variants/snps, /api/variants/alleles, /api/variants/svs, /api/sv/split,
  /api/variants/sv_linkage, /api/variants/carriers, /api/variants/find, /api/variants/genotype
  (selected, informative, hp, mixed _states_groups), /api/variants/quantify (Compare insertion +
  deletion), /api/insertions/clusters, /api/insertions/lens, /api/differences/inspect,
  /api/differences/lens, /api/differences/alternate-blocks.
- Synthetic live-lift dataset (bam_livelift): /api/lift/difference_reads, /api/variants/carriers
  (lifted), /api/variants/genotype (haplotype), /api/differences/inspect, /api/differences/lens,
  and /api/variants/quantify (lifted Compare) under */nq and */tq.
- Python BrowserClient parity against /api/reads/compact.
"""
from __future__ import annotations

from array import array
from pathlib import Path

import pysam
import pytest

from realpath_helpers import DEMO_BAM, state_client


# ---------------------------------------------------------------------------
# Synthetic BAM builders (deterministic, self-contained, zero external data)

CHROM = "chrV"
CLEN = 20_000
INS_POS = 10_000
INS_LEN = 400
DEL_POS = 14_000
DEL_LEN = 500
SNP_POS = 10_200


def _ref_seq(length: int = CLEN) -> str:
    # Deterministic non-repetitive reference sequence
    bases = "ACGT"
    out = [bases[(i * 7 + (i // 13) * 3 + (i // 97)) % 4] for i in range(length)]
    out[SNP_POS] = "A"
    return "".join(out)


def _write_synthetic_variants_bam(path: Path) -> Path:
    """Create a Fiber-seq BAM with:
    - 400 bp insertion at 10,000 + 500 bp deletion at 14,000 (carriers)
    - Het SNP at 10,200 (G on carriers, A on non-carriers)
    - HP=1 on carriers, HP=2 on non-carriers
    - Three quality cohorts per allele:
        * hi_*:  high nq (240) + high tq (245) in flank [10,080, 10,120)
        * ltq_*: high nq (240) + low tq (150)  in flank [10,080, 10,120)
        * lnq_*: low nq (150) spanning [9,850, 10,300) continuously (so in narrow window
                 [9,900, 10,250) their only interval is a low-nq footprint -> dropped by
                 */nq >= 200 and nuc/nq >= 200!) + low tq (150)
    """
    ref = _ref_seq()
    ins_seq = "".join("CGTA"[(i * 5 + 1) % 4] for i in range(INS_LEN))
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": CHROM, "LN": CLEN}],
        "PG": [{"ID": "fiberhmm", "PN": "fiberhmm", "VN": "3.3.2", "CL": "fiberhmm-call --ma-coord=molecular"}],
    }
    records = []

    def add_read(name: str, *, carrier: bool, reverse: bool, low_nq: bool, low_tq: bool):
        r_start = 8_000
        # Build sequence and CIGAR covering [8000, 16000)
        if carrier:
            left = ref[r_start:INS_POS]
            mid = list(ref[INS_POS:DEL_POS])
            mid[SNP_POS - INS_POS] = "G"
            right = ref[DEL_POS + DEL_LEN:16_000]
            seq = left + ins_seq + "".join(mid) + right
            cigar = [
                (0, INS_POS - r_start),
                (1, INS_LEN),
                (0, DEL_POS - INS_POS),
                (2, DEL_LEN),
                (0, 16_000 - (DEL_POS + DEL_LEN)),
            ]
        else:
            seq = ref[r_start:16_000]
            cigar = [(0, 16_000 - r_start)]

        qlen = len(seq)
        ins_shift = INS_LEN if carrier else 0

        # Query coordinates for footprints (0-based, SEQ frame); first footprint at 20 bp
        # and last at qlen-170 bp so both terminal gaps are <= 20 bp (passes max_terminal_gap=500).
        if low_nq:
            # 6 footprints (passes min_footprints=5); one covers the ENTIRE narrow window
            # [9,850, 10,300) (plus inserted bases on carriers) with nq=150 so no gap
            # survives inside [9,900, 10,250) when */nq >= 200 or nuc/nq >= 200 is set.
            fp_spans = [
                (20, 150, 150),
                (400, 150, 150),
                (800, 150, 150),
                (1850, 450 + ins_shift, 150),  # ref [9,850, 10,300) (+ insert)
                (3000 + ins_shift, 150, 150),
                (qlen - 170, 150, 150),
            ]
        else:
            # 6 high-nq nucleosomes + gap inside [9,900, 10,250)
            fp_spans = [
                (20, 150, 240),
                (400, 150, 240),
                (1860, 150, 240),  # ref [9,860, 10,010)
                (2080 + ins_shift, 150, 240),  # ref [10,080, 10,230)
                (3000 + ins_shift, 150, 240),
                (qlen - 170, 150, 240),
            ]

        # Explicit MA/AQ tf call in right flank [10,080, 10,120) (40 bp), 1-based molecular frame
        tf_q0 = (10_080 - r_start) + ins_shift
        tf_len = 40
        tf_q = 150 if low_tq else 245
        if reverse:
            # molecular frame is flipped for reverse reads
            tf_mol_start = qlen - (tf_q0 + tf_len) + 1
            nuc_parts = [f"{qlen - (s + l) + 1}-{l}" for s, l, _ in reversed(fp_spans)]
            nuc_aqs = [v for _, _, q in reversed(fp_spans) for v in (q, q, q)]
        else:
            tf_mol_start = tf_q0 + 1
            nuc_parts = [f"{s + 1}-{l}" for s, l, _ in fp_spans]
            nuc_aqs = [v for _, _, q in fp_spans for v in (q, q, q)]

        ma_str = f"{qlen};nuc+QQQ:{','.join(nuc_parts)};tf+QQQ:{tf_mol_start}-{tf_len}"
        aq_vals = array("B", nuc_aqs + [tf_q, tf_q, tf_q])

        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = seq
        a.flag = 16 if reverse else 0
        a.reference_id = 0
        a.reference_start = r_start
        a.mapping_quality = 60
        a.cigartuples = cigar
        a.query_qualities = pysam.qualitystring_to_array("I" * qlen)
        a.set_tag("ns", array("i", [s for s, _, _ in fp_spans]))
        a.set_tag("nl", array("i", [l for _, l, _ in fp_spans]))
        a.set_tag("nq", array("B", [q for _, _, q in fp_spans]))
        a.set_tag("MA", ma_str, "Z")
        a.set_tag("AQ", aq_vals)
        a.set_tag("HP", 1 if carrier else 2)
        records.append(a)

    for i in range(6):
        add_read(f"car_hi_{i}", carrier=True, reverse=(i % 2 == 1), low_nq=False, low_tq=False)
        add_read(f"ref_hi_{i}", carrier=False, reverse=(i % 2 == 1), low_nq=False, low_tq=False)
    for i in range(4):
        add_read(f"car_ltq_{i}", carrier=True, reverse=(i % 2 == 1), low_nq=False, low_tq=True)
        add_read(f"ref_ltq_{i}", carrier=False, reverse=(i % 2 == 1), low_nq=False, low_tq=True)
        add_read(f"car_lnq_{i}", carrier=True, reverse=(i % 2 == 1), low_nq=True, low_tq=True)
        add_read(f"ref_lnq_{i}", carrier=False, reverse=(i % 2 == 1), low_nq=True, low_tq=True)

    records.sort(key=lambda r: (r.reference_start, r.query_name))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for r in records:
            out.write(r)
    pysam.index(str(path))
    return path


def _write_legacy_only_bam(path: Path) -> Path:
    """Legacy ns/nl/nq-only BAM (no MA tag) with a 400 bp insertion at 10,000,
    small 40 bp legacy footprints in the right flank (inferred as TF when
    infer_legacy_layers=True, absent when False), and a 40 bp read-end stub
    near the read start (dropped when drop_short_terminal_footprints=True,
    kept when False)."""
    ref = _ref_seq()
    ins_seq = "A" * INS_LEN
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": CHROM, "LN": CLEN}]}
    records = []

    def add_read(name: str, *, carrier: bool, stub_in_flank: bool = False):
        r_start = 9_650 if stub_in_flank else 8_000
        if carrier:
            seq = ref[r_start:INS_POS] + ins_seq + ref[INS_POS:14_000]
            cigar = [(0, INS_POS - r_start), (1, INS_LEN), (0, 14_000 - INS_POS)]
        else:
            seq = ref[r_start:14_000]
            cigar = [(0, 14_000 - r_start)]
        qlen = len(seq)
        ins_shift = INS_LEN if carrier else 0
        if stub_in_flank:
            # First footprint is 40 bp at query offset 10 (at the read end, within 30 bp -> read-end stub!),
            # located at ref [9,660, 9,700) inside the 500 bp left flank of INS_POS=10,000.
            fp_spans = [
                (10, 40, 240),  # read-end stub (< 90 bp, outer edge 10 bp from read start)
                (450 + ins_shift, 40, 240),  # interior 40 bp TF-sized call at ref [10,100, 10,140)
                (700 + ins_shift, 150, 240),
                (1100 + ins_shift, 150, 240),
                (1500 + ins_shift, 150, 240),
                (qlen - 170, 150, 240),
            ]
        else:
            fp_spans = [
                (20, 150, 240),
                (400, 150, 240),
                (1600, 150, 240),
                (2100 + ins_shift, 40, 240),  # 40 bp TF-sized legacy footprint at ref [10,100, 10,140)
                (2500 + ins_shift, 150, 240),
                (qlen - 170, 150, 240),
            ]
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = seq
        a.flag = 0
        a.reference_id = 0
        a.reference_start = r_start
        a.mapping_quality = 60
        a.cigartuples = cigar
        a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
        a.set_tag("ns", array("i", [s for s, _, _ in fp_spans]))
        a.set_tag("nl", array("i", [l for _, l, _ in fp_spans]))
        a.set_tag("nq", array("B", [q for _, _, q in fp_spans]))
        a.set_tag("HP", 1 if carrier else 2)
        records.append(a)

    for i in range(4):
        add_read(f"leg_car_{i}", carrier=True, stub_in_flank=(i < 2))
        add_read(f"leg_ref_{i}", carrier=False, stub_in_flank=(i < 2))

    records.sort(key=lambda r: (r.reference_start, r.query_name))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for r in records:
            out.write(r)
    pysam.index(str(path))
    return path


def _display_reads(client, dataset_id: str, chrom: str, start: int, end: int, extra: str = "") -> list[dict]:
    resp = client.get(
        f"/api/reads/compact?chrom={chrom}&start={start}&end={end}&dataset_id={dataset_id}"
        f"&include_layers=true&layer_names=nuc,tf,msp&min_footprints=5&max_reads=0{extra}"
    )
    assert resp.status_code == 200, resp.text
    return resp.json().get("reads") or []


def _tf_bp_by_read(reads: list[dict]) -> dict[str, int]:
    out = {}
    for r in reads:
        ivs = ((r.get("layers") or {}).get("tf") or {}).get("intervals") or []
        out[r["id"]] = sum(max(0, int(iv[1]) - int(iv[0])) for iv in ivs)
    return out


# ---------------------------------------------------------------------------
# 1. Real demo BAM regression (napa_ddda.bam, */nq >= 200 and nuc/nq >= 200)

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
@pytest.mark.parametrize("qfilter", [
    {"layer": "*", "quality_name": "nq", "min_value": 200},
    {"layer": "nuc", "quality_name": "nq", "min_value": 200},
])
def test_demo_bam_nq_filter_hides_reads_in_display_and_every_variants_path(standalone_app, qfilter):
    """Display on chr19:47515400-47515500 CT strand drops 2 low-nq reads under */nq>=200 or nuc/nq>=200
    (1605 -> 1603; scoped to those 2 reads: 2 -> 0); SNP scan, Alleles, Genotype (HP) and SVs must match."""
    chrom, start, end = "chr19", 47_515_400, 47_515_500
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, _state):
        base_ids = {r["id"] for r in _display_reads(client, "demo", chrom, start, end, "&strand=CT&max_terminal_gap=500")}
        assert len(base_ids) > 100

        assert client.post("/api/quality_filters", json={"filters": [qfilter]}).status_code == 200
        disp_ids = {r["id"] for r in _display_reads(client, "demo", chrom, start, end, "&strand=CT&max_terminal_gap=500")}
        dropped = sorted(base_ids - disp_ids)
        assert len(dropped) >= 2

        # Scoped to the dropped reads: display shows 0 reads
        disp_dropped = _display_reads(
            client, "demo", chrom, start, end,
            "&strand=CT&max_terminal_gap=500&filter_ids=" + ",".join(dropped),
        )
        assert len(disp_dropped) == 0

        qs = "?min_footprints=5&max_terminal_gap=500"
        snp = client.post(f"/api/variants/snps{qs}", json={
            "dataset_id": "demo", "chrom": chrom, "start": start, "end": end,
            "strand": "CT", "read_ids": dropped, "min_depth": 1, "min_maf": 0.0, "both_strands": False,
        }).json()
        assert snp["n_reads"] == 0

        alleles = client.post(f"/api/variants/alleles{qs}", json={
            "dataset_id": "demo", "chrom": chrom, "start": start, "end": end,
            "source": "hp", "strand": "CT", "read_ids": dropped,
        }).json()
        assert alleles["n_reads"] == 0
        assert sum(g["count"] for g in alleles["groups"]) == 0

        geno = client.post(f"/api/variants/genotype{qs}", json={
            "chrom": chrom, "start": start, "end": end,
            "datasets": ["demo"], "source": "hp", "strands": {"demo": "CT"},
            "read_ids": {"demo": dropped},
        }).json()
        assert geno["datasets"][0]["n_reads"] == 0
        assert all(row["counts"].get("demo", 0) == 0 for row in geno["table"])

        svs = client.post(f"/api/variants/svs{qs}", json={
            "dataset_id": "demo", "chrom": chrom, "start": start, "end": end,
            "strand": "CT", "read_ids": dropped,
        }).json()
        assert svs["n_reads"] == 0

        # Full CT cohort also matches disp_ids count (1603, not 1605)
        geno_all = client.post(f"/api/variants/genotype{qs}", json={
            "chrom": chrom, "start": start, "end": end,
            "datasets": ["demo"], "source": "hp", "strands": {"demo": "CT"},
        }).json()
        assert set(geno_all["datasets"][0]["assignments"]) == disp_ids


# ---------------------------------------------------------------------------
# 2. Synthetic BAM: every Variants path under */nq, nuc/nq, */tq, tf/tq, Hide read, Keep only

@pytest.fixture(scope="module")
def synth_bams(tmp_path_factory):
    d = tmp_path_factory.mktemp("varfilt_synth")
    return (
        _write_synthetic_variants_bam(d / "synth.bam"),
        _write_legacy_only_bam(d / "legacy.bam"),
    )


@pytest.mark.parametrize("qfilter", [
    {"layer": "*", "quality_name": "nq", "min_value": 200},
    {"layer": "nuc", "quality_name": "nq", "min_value": 200},
])
def test_every_variants_path_matches_displayed_reads_under_nq_filter(standalone_app, synth_bams, qfilter):
    bam_path, _ = synth_bams
    start, end = 9_900, 10_250
    with state_client(standalone_app, {"ds": str(bam_path)}) as (client, _state):
        base_ids = {r["id"] for r in _display_reads(client, "ds", CHROM, start, end)}
        assert len(base_ids) == 28  # 14 carriers + 14 non-carriers

        assert client.post("/api/quality_filters", json={"filters": [qfilter]}).status_code == 200
        disp_ids = {r["id"] for r in _display_reads(client, "ds", CHROM, start, end)}
        assert len(disp_ids) == 20  # 8 low-nq reads dropped
        assert all("_lnq_" not in rid for rid in disp_ids)

        # 1. SNP scan
        snps = client.post("/api/variants/snps", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "min_depth": 5, "min_maf": 0.1, "both_strands": True,
        }).json()
        assert snps["n_reads"] == len(disp_ids)
        snp_call = next(s for s in snps["snps"] if s["pos"] == SNP_POS)
        assert snp_call["depth"] == len(disp_ids)

        # 2. Alleles (selected SNP, informative, HP, SNP+SV)
        for body in (
            {"source": "snps", "snps": [snp_call["id"]]},
            {"source": "snps", "snps": "informative"},
            {"source": "hp"},
            {"source": "snps", "snps": [snp_call["id"]], "svs": [{"t": "I", "ref": INS_POS, "len": INS_LEN}]},
        ):
            al = client.post("/api/variants/alleles", json={
                "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
                "min_depth": 5, "min_maf": 0.1, **body,
            }).json()
            assert set(al["assignments"]) == disp_ids, body
            assert al["n_reads"] == len(disp_ids), body

        # 3. SV list (/api/variants/svs)
        svs = client.post("/api/variants/svs", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end, "min_len": 50,
        }).json()
        assert svs["n_reads"] == len(disp_ids)
        ins_cluster = next(c for c in svs["clusters"] if c["t"] == "I")
        assert ins_cluster["support"] == 10 and ins_cluster["informative"] == 20

        # 4. SV split (/api/sv/split)
        split = client.post("/api/sv/split", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "t": "I", "ref": INS_POS, "len": INS_LEN,
        }).json()
        assert set(split["assignments"]) == disp_ids
        assert split["counts"][:2] == [10, 10]

        # 5. SV-SNP linkage (/api/variants/sv_linkage)
        link = client.post("/api/variants/sv_linkage", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "t": "I", "ref": INS_POS, "len": INS_LEN,
            "min_depth": 5, "min_maf": 0.1, "both_strands": True,
        }).json()
        assert link["counts"]["carriers"] == 10 and link["counts"]["reference"] == 10

        # 6. Carrier facade (/api/variants/carriers)
        car = client.post("/api/variants/carriers", json={
            "source": "native", "dataset_id": "ds", "chrom": CHROM,
            "start": start, "end": end, "t": "I", "ref": INS_POS, "len": INS_LEN,
            "include_reads": True,
        }).json()
        assert {r["id"] for r in car["reads"]} == disp_ids
        assert car["counts"]["carrier"] == 10 and car["counts"]["non_carrier"] == 10

        # 7. Find (/api/variants/find)
        found = client.post("/api/variants/find", json={
            "chrom": CHROM, "start": start, "end": end, "datasets": ["ds"],
            "snp_params": {"min_depth": 5, "min_maf": 0.1, "both_strands": True},
        }).json()
        ins_row = next(r for r in found["rows"] if r["kind"] == "ins")
        assert ins_row["cells"]["ds"]["sv"]["carriers"] == 10
        assert ins_row["cells"]["ds"]["sv"]["n"] == 20
        snp_row = next(r for r in found["rows"] if r["kind"] == "snv")
        assert snp_row["cells"]["ds"]["snp"]["n"] == 20

        # 8. Genotype (/api/variants/genotype: selected, informative, hp, and _states_groups via Find hit)
        for gbody in (
            {"source": "selected", "refs": [{"kind": "snp", "id": snp_call["id"], "snp": snp_call}]},
            {"source": "selected", "refs": [{"kind": "sv", "id": f"I:{INS_POS}:{INS_LEN}", "dataset_id": "ds",
                                             "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}}]},
            {"source": "informative"},
            {"source": "hp"},
        ):
            geno = client.post("/api/variants/genotype", json={
                "chrom": CHROM, "start": start, "end": end, "datasets": ["ds"],
                "params": {"min_depth": 5, "min_maf": 0.1, "both_strands": True},
                **gbody,
            }).json()
            assert set(geno["datasets"][0]["assignments"]) == disp_ids, gbody

        # 9. Insertion clusters (/api/insertions/clusters)
        cl = client.get(
            f"/api/insertions/clusters?chrom={CHROM}&start={start}&end={end}&dataset_id=ds&min_len=50"
        ).json()
        assert cl["clusters"][0]["carriers"] == 10 and cl["clusters"][0]["informative"] == 20

        # 10. Insertion lens (/api/insertions/lens) with small flank inside narrow window
        lens = client.get(
            f"/api/insertions/lens?chrom={CHROM}&pos={INS_POS}&ref={INS_POS}&length={INS_LEN}"
            f"&dataset_id=ds&flank=100&consensus=false"
        ).json()
        lens_ids = {e["id"] for e in lens["carriers"]} | {e["id"] for e in lens["reference"]}
        assert lens_ids == disp_ids

        # 11. Compare (/api/variants/quantify) with view=[start, end]
        q = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "views": {"ds": [start, end]},
            "measures": ["layer:tf", "layer:nuc"],
            "options": {"part": "flanks", "flank": 100, "junction": 100, "margin": 0},
            "compute": True,
        }).json()
        assert set(q["read_names"]["ds"].values()) == disp_ids

        # 12. Differences inspect (/api/differences/inspect)
        target = {"target_id": "ins1", "revision": 1, "target_type": "geometry",
                  "chrom": CHROM, "ref_start": INS_POS, "ref_end": INS_POS, "alt_bp": INS_LEN}
        di = client.post("/api/differences/inspect", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "target": target, "analysis_scope": "native_only",
        }).json()
        assert di["targets"][0]["counts"][:2] == [10, 10]


@pytest.mark.parametrize("qfilter", [
    {"layer": "*", "quality_name": "tq", "min_value": 240},
    {"layer": "tf", "quality_name": "tq", "min_value": 240},
])
def test_compare_lens_and_differences_apply_tf_quality_filter_like_display(standalone_app, synth_bams, qfilter):
    """Codex #1 parity: */tq >= 240 and tf/tq >= 240 drop low-TQ TF calls (tq=150) identically in
    display, Insertion Lens, Compare (flanks & interior), and Differences workspace lens/blocks."""
    bam_path, _ = synth_bams
    start, end = 9_500, 10_600
    with state_client(standalone_app, {"ds": str(bam_path)}) as (client, _state):
        # Baseline unfiltered: every read has a 40 bp TF call in right flank [10,080, 10,120)
        unfiltered_tf = _tf_bp_by_read(_display_reads(client, "ds", CHROM, start, end))
        assert all(bp == 40 for bp in unfiltered_tf.values())

        q_unfilt = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 250, "junction": 150, "margin": 0},
            "compute": True,
        }).json()
        # Every read has 40 TF bp unfiltered
        for uid, pair in q_unfilt["data"]["layer:tf"]["units"].items():
            assert pair[0] == 40.0, uid

        # Apply */tq >= 240 or tf/tq >= 240
        assert client.post("/api/quality_filters", json={"filters": [qfilter]}).status_code == 200
        disp_tf = _tf_bp_by_read(_display_reads(client, "ds", CHROM, start, end))
        assert all(disp_tf[r] == 40 for r in disp_tf if "_hi_" in r)
        assert all(disp_tf[r] == 0 for r in disp_tf if "_ltq_" in r or "_lnq_" in r)

        # 1. Insertion Lens (/api/insertions/lens)
        lens = client.get(
            f"/api/insertions/lens?chrom={CHROM}&pos={INS_POS}&ref={INS_POS}&length={INS_LEN}"
            f"&dataset_id=ds&flank=250&consensus=false"
        ).json()
        for e in lens["carriers"] + lens["reference"]:
            tf_ivs = ((e["read"].get("layers") or {}).get("tf") or {}).get("intervals") or []
            got_bp = sum(iv[1] - iv[0] for iv in tf_ivs)
            assert got_bp == disp_tf[e["id"]], (e["id"], got_bp, disp_tf[e["id"]])

        # 2. Compare (/api/variants/quantify) — insertion flanks
        q_filt = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 250, "junction": 150, "margin": 0},
            "compute": True,
        }).json()
        names = q_filt["read_names"]["ds"]
        for uid, pair in q_filt["data"]["layer:tf"]["units"].items():
            aid = uid.split("\x01", 1)[1]
            rname = names[aid]
            assert pair[0] == float(disp_tf[rname]), (rname, pair, disp_tf[rname])

        # 3. Differences workspace lens (/api/differences/inspect + /api/differences/lens)
        target = {"target_id": "ins1", "revision": 1, "target_type": "geometry",
                  "chrom": CHROM, "ref_start": INS_POS, "ref_end": INS_POS, "alt_bp": INS_LEN}
        calls = client.post("/api/differences/inspect", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "target": target, "analysis_scope": "native_only",
        }).json()
        dlens = client.post("/api/differences/lens", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "target": target, "frozen_calls": calls, "flank": 250, "consensus": False,
        }).json()
        for e in dlens["carriers"] + dlens["reference"]:
            tf_ivs = ((e["read"].get("layers") or {}).get("tf") or {}).get("intervals") or []
            got_bp = sum(iv[1] - iv[0] for iv in tf_ivs)
            assert got_bp == disp_tf[e["id"]], (e["id"], got_bp, disp_tf[e["id"]])


def test_hide_read_and_keep_only_parity_across_variants_paths(standalone_app, synth_bams):
    bam_path, _ = synth_bams
    start, end = 9_500, 10_600
    keep_ids = ["car_hi_0", "car_hi_1", "car_hi_2", "ref_hi_0", "ref_hi_1", "ref_hi_2"]
    hide_ids = ["car_hi_0", "ref_hi_0"]
    expected = set(keep_ids) - set(hide_ids)
    with state_client(standalone_app, {"ds": str(bam_path)}) as (client, _state):
        disp = {r["id"] for r in _display_reads(
            client, "ds", CHROM, start, end,
            "&filter_ids=" + ",".join(sorted(expected)),
        )}
        assert disp == expected

        snps = client.post("/api/variants/snps", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "read_ids": keep_ids, "hidden_read_ids": hide_ids,
            "min_depth": 1, "min_maf": 0.1, "both_strands": False,
        }).json()
        assert snps["n_reads"] == len(expected)

        split = client.post("/api/sv/split", json={
            "dataset_id": "ds", "chrom": CHROM, "start": start, "end": end,
            "t": "I", "ref": INS_POS, "len": INS_LEN,
            "read_ids": keep_ids, "hidden_read_ids": hide_ids,
        }).json()
        assert set(split["assignments"]) == expected

        geno = client.post("/api/variants/genotype", json={
            "chrom": CHROM, "start": start, "end": end, "datasets": ["ds"],
            "source": "hp", "read_ids": {"ds": keep_ids}, "hidden_reads": {"ds": hide_ids},
        }).json()
        assert set(geno["datasets"][0]["assignments"]) == expected

        quant = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "read_ids": {"ds": keep_ids}, "hidden_reads": {"ds": hide_ids},
            "measures": ["layer:tf"], "compute": True,
        }).json()
        assert set(quant["read_names"]["ds"].values()) == expected


def test_legacy_inference_and_read_end_footprints_parity(standalone_app, synth_bams):
    """Turning legacy_layer_inference OFF drops inferred TF calls in display, Insertion Lens,
    Compare and Differences lens to 0; toggling read_end_footprints changes stub footprints identically."""
    _, legacy_bam = synth_bams
    start, end = 9_500, 10_600
    with state_client(standalone_app, {"leg": str(legacy_bam)}) as (client, _state):
        # Legacy inference ON (default): 40 bp legacy footprint in right flank -> inferred as TF
        disp_on = _tf_bp_by_read(_display_reads(client, "leg", CHROM, start, end))
        assert all(bp > 0 for bp in disp_on.values())

        q_on = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "leg",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "leg"}],
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 400, "junction": 150, "margin": 0},
            "compute": True,
        }).json()
        assert any(pair[0] > 0 for pair in q_on["data"]["layer:tf"]["units"].values())

        # Turn legacy inference OFF -> display TF drops to 0; Lens, Compare and Differences lens must too!
        assert client.post("/api/legacy_layer_inference", json={"enabled": False, "nuc_min_size": 90}).status_code == 200
        disp_off = _tf_bp_by_read(_display_reads(client, "leg", CHROM, start, end))
        assert all(bp == 0 for bp in disp_off.values())

        lens_off = client.get(
            f"/api/insertions/lens?chrom={CHROM}&pos={INS_POS}&ref={INS_POS}&length={INS_LEN}"
            f"&dataset_id=leg&flank=400&consensus=false"
        ).json()
        for e in lens_off["carriers"] + lens_off["reference"]:
            tf_ivs = ((e["read"].get("layers") or {}).get("tf") or {}).get("intervals") or []
            assert tf_ivs == [], e["id"]

        q_off = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "leg",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "leg"}],
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 400, "junction": 150, "margin": 0},
            "compute": True,
        }).json()
        for uid, pair in q_off["data"]["layer:tf"]["units"].items():
            assert pair[0] == 0.0, (uid, pair)

        # Turn legacy inference back ON and compare read_end_footprints hide_short=True vs False on stub reads
        assert client.post("/api/legacy_layer_inference", json={"enabled": True, "nuc_min_size": 90}).status_code == 200
        assert client.post("/api/read_end_footprints", json={"hide_short": True}).status_code == 200
        disp_hide = _tf_bp_by_read(_display_reads(client, "leg", CHROM, start, end))
        q_hide = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "leg",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "leg"}],
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 400, "junction": 150, "margin": 0},
            "compute": True,
        }).json()

        assert client.post("/api/read_end_footprints", json={"hide_short": False}).status_code == 200
        disp_keep = _tf_bp_by_read(_display_reads(client, "leg", CHROM, start, end))
        q_keep = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "leg",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "leg"}],
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 400, "junction": 150, "margin": 0},
            "compute": True,
        }).json()
        # On stub reads (leg_car_0, leg_ref_0), keeping short read-end footprints adds the 40 bp stub in left flank!
        assert disp_keep["leg_car_0"] > disp_hide["leg_car_0"]
        for tag, q_res, disp_map in (("hide", q_hide, disp_hide), ("keep", q_keep, disp_keep)):
            names = q_res["read_names"]["leg"]
            for uid, pair in q_res["data"]["layer:tf"]["units"].items():
                rname = names[uid.split("\x01", 1)[1]]
                assert pair[0] == float(disp_map[rname]), (tag, rname, pair, disp_map[rname])


# ---------------------------------------------------------------------------
# 3. Synthetic Live-Lift dataset parity

def test_lifted_variants_paths_apply_workspace_quality_filters(standalone_app, tmp_path, monkeypatch):
    """Lifted difference_reads, lifted carriers, lifted Differences lens and lifted Compare follow
    */nq >= 200 and */tq >= 240 identically to /api/reads/compact."""
    from live_lift_fixtures import MAT, TARGET, make_record, write_bam, write_toy_sidecar
    from services.lift.registration import add_live_lift_dataset

    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    sidecar = write_toy_sidecar(tmp_path / "map")
    # Chain 0 maps MAT [3000, 5000) -> TARGET [4010, 6010), 100 bp source_insertion at MAT [5000, 5100)
    # -> TARGET 6010, MAT [5100, 6990) -> TARGET [6010, 7900).
    # Build two MAT reads spanning MAT [4600, 5500) (length 900):
    # - lift_hi: high nq (240) + high tq (245) at MAT [5150, 5190) (TARGET [6060, 6100))
    # - lift_lo: continuous low nq (150) over MAT [4900, 5250) + low tq (150) at MAT [5150, 5190)
    def build_records(h):
        out = []
        for name, nq_val, tq_val, span_all in (
            ("lift_hi", 240, 245, False),
            ("lift_lo", 150, 150, True),
        ):
            r_start, qlen = 4600, 900
            if span_all:
                fp_spans = [(20, 100, nq_val), (140, 100, nq_val), (300, 350, nq_val), (680, 100, nq_val), (790, 90, nq_val)]
            else:
                fp_spans = [(20, 100, nq_val), (160, 100, nq_val), (320, 120, nq_val), (540, 120, nq_val), (760, 100, nq_val)]
            nuc_parts = [f"{s + 1}-{l}" for s, l, _ in fp_spans]
            nuc_aqs = [v for _, _, q in fp_spans for v in (q, q, q)]
            ma = f"{qlen};nuc+QQQ:{','.join(nuc_parts)};tf+QQQ:551-40"
            aq = array("B", nuc_aqs + [tq_val, tq_val, tq_val])
            rec = make_record(
                h, name, MAT, r_start, f"{qlen}M", seq="A" * qlen,
                tags=[
                    ("MD", str(qlen)),
                    ("ns", array("i", [s for s, _, _ in fp_spans])),
                    ("nl", array("i", [l for _, l, _ in fp_spans])),
                    ("nq", array("B", [q for _, _, q in fp_spans])),
                    ("MA", ma, "Z"),
                    ("AQ", aq),
                ],
            )
            out.append(rec)
        return out

    bam_path = write_bam(tmp_path / "lift.bam", build_records)
    with state_client(standalone_app, {}) as (client, state):
        add_live_lift_dataset(state, paths=[bam_path], manifest=str(sidecar), haplotypes=["H#1"], label="Lifted", dataset_id="lift_ds")

        # Find the 100 bp insertion at TARGET 6010
        diffs = client.get(f"/api/lift/differences?dataset_id=lift_ds&chrom={TARGET}&start=5900&end=6200").json()
        ins_item = next(d for d in diffs["items"] if d["kind"] == "insertion" and d["t_start"] == 6010)

        # 1. */tq >= 240: lifted Compare & Differences lens must drop low-TQ TF calls to match display
        assert client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "tq", "min_value": 240}]}).status_code == 200
        disp_tf = _tf_bp_by_read(_display_reads(client, "lift_ds", TARGET, 5800, 6300))
        assert disp_tf["lift_hi"] == 40 and disp_tf["lift_lo"] == 0

        target = {
            "target_id": ins_item["id"], "revision": 1, "target_type": "geometry",
            "chrom": TARGET, "ref_start": 6010, "ref_end": 6010, "alt_bp": 100,
        }
        q_lift = client.post("/api/variants/quantify", json={
            "ref": {"kind": "difference", "chrom": TARGET, "dataset_id": "lift_ds", "target": target},
            "datasets": [{"dataset_id": "lift_ds", "target": target}],
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 200, "junction": 100, "margin": 0},
            "compute": True,
        }).json()
        names = q_lift["read_names"]["lift_ds"]
        for uid, pair in q_lift["data"]["layer:tf"]["units"].items():
            rname = names[uid.split("\x01", 1)[1]]
            assert pair[0] == float(disp_tf[rname]), (rname, pair, disp_tf[rname])

        # 2. */nq >= 200 on narrow window [5960, 6060): display drops lift_lo;
        # difference_reads, lifted carriers and genotype (haplotype) must drop lift_lo too!
        assert client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}]}).status_code == 200
        disp_nq = {r["id"] for r in _display_reads(client, "lift_ds", TARGET, 5960, 6060)}
        assert disp_nq == {"lift_hi"}

        dr = client.get(
            f"/api/lift/difference_reads?dataset_id=lift_ds&chrom={TARGET}&pos=6010&end=6010&item_id={ins_item['id']}"
        ).json()
        assert {r["id"] for r in dr["rows"]} == {"lift_hi"}

        car = client.post("/api/variants/carriers", json={
            "source": "lifted", "dataset_id": "lift_ds", "chrom": TARGET,
            "pos": 6010, "end": 6010, "item_id": ins_item["id"], "include_reads": True,
        }).json()
        from services.window_quant_selection import _qname_of
        assert {_qname_of(r["id"]) for r in car["reads"]} == {"lift_hi"}

        geno_hap = client.post("/api/variants/genotype", json={
            "chrom": TARGET, "start": 5960, "end": 6060,
            "datasets": ["lift_ds"], "source": "haplotype",
        }).json()
        assert geno_hap["datasets"][0]["n_reads"] == 1


# ---------------------------------------------------------------------------
# 4. Python BrowserClient parity (real HTTP client routed to in-process TestClient)

class _TestClientBrowserClient:
    """Thin adapter connecting BrowserClient's HTTP methods to FastAPI TestClient."""

    @staticmethod
    def make(test_client):
        from browser_client import BrowserClient

        bc = BrowserClient.__new__(BrowserClient)
        bc.url = "http://testserver"
        bc.base_url = "http://testserver"
        bc._session = None
        bc._timeout = 30.0
        bc._read_policy = {}

        class _Resp:
            def __init__(self, r):
                self._r = r
                self.status_code = r.status_code
                self.ok = 200 <= r.status_code < 300
                self.text = r.text
                self.headers = r.headers

            def json(self):
                return self._r.json()

            def raise_for_status(self):
                if not self.ok:
                    raise RuntimeError(f"HTTP {self.status_code}: {self.text}")

        def _req(method, path, *, params=None, json=None, **_kw):
            r = test_client.request(method, path, params=params, json=json)
            return _Resp(r)

        bc._get = lambda path, params=None, **kw: _req("GET", path, params=params).json()
        bc._post = lambda path, data=None, params=None, **kw: _req("POST", path, params=params, json=data).json()
        bc._post_json_or_raise = lambda path, data=None, **kw: _req("POST", path, json=data).json()
        bc._variants_get = lambda path, params=None: _req("GET", path, params=params).json()
        bc._browser_variants_state = lambda: {}
        bc.get_browser_settings = lambda: {}
        bc.get_datasets = lambda: _req("GET", "/api/datasets").json().get("datasets", [])
        return bc


def test_python_client_variants_parity_with_display(standalone_app, synth_bams):
    bam_path, legacy_bam = synth_bams
    start, end = 9_900, 10_250
    with state_client(standalone_app, {"ds": str(bam_path), "leg": str(legacy_bam)}) as (client, _state):
        bc = _TestClientBrowserClient.make(client)

        # 1. Wildcard */nq >= 200 via BrowserClient.set_quality_filters
        bc.set_quality_filters([{"layer": "*", "quality_name": "nq", "min_value": 200}])
        disp_ids = {r["id"] for r in _display_reads(client, "ds", CHROM, start, end)}
        assert len(disp_ids) == 20

        snps_df = bc.scan_snps("ds", (CHROM, start, end), min_depth=5, min_maf=0.1, both_strands=True)
        assert snps_df.attrs["scan"]["n_reads"] == len(disp_ids)

        found_df = bc.find_variants((CHROM, start, end), datasets=["ds"],
                                    filters={"min_depth": 5, "min_maf": 0.1, "both_strands": True})
        ins_rows = found_df[found_df["kind"] == "ins"]
        assert len(ins_rows) == 1
        assert int(ins_rows.iloc[0]["ds.n"]) == len(disp_ids)

        car = bc.carrier_status(
            {"kind": "sv", "chrom": CHROM, "dataset_id": "ds", "id": f"I:{INS_POS}:{INS_LEN}"},
            region=(CHROM, start, end),
        )
        assert {r["id"] for r in car["reads"]} == disp_ids

        geno = bc.genotype_groups(source="hp", datasets=["ds"], region=(CHROM, start, end), as_dataframe=False)
        assert set(geno["datasets"][0]["assignments"]) == disp_ids

        # 2. Wildcard */tq >= 240: Compare & insertion_lens via BrowserClient
        bc.set_quality_filters([{"layer": "*", "quality_name": "tq", "min_value": 240}])
        disp_tf = _tf_bp_by_read(_display_reads(client, "ds", CHROM, 9_500, 10_600))
        q = bc.quantify_window(
            bounds={"variant": {
                "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                        "id": f"I:{INS_POS}:{INS_LEN}"},
                "datasets": ["ds"],
                "part": "flanks", "flank": 250, "junction": 150, "margin": 0,
            }},
            measures=["layer:tf"],
        )
        # In the filtered set, 6 of 14 carriers have 40 TF bp and 8 have 0 TF bp -> mean TF fraction
        # over 500 bp flanks = (6 * 40 / 500) / 14 = 240 / 7000; compare directly with display mean!
        expected_car_frac = sum(disp_tf[r] / 500.0 for r in disp_tf if r.startswith("car_")) / 14.0
        car_cell = next(c for c in q["result"]["cells"] if c["measure"] == "layer:tf" and "carrier" in c["group"] and "non" not in c["group"])
        assert abs(car_cell["value"] - expected_car_frac) < 1e-6

        lens = bc.insertion_lens(
            {"chrom": CHROM, "pos": INS_POS, "len": INS_LEN, "t": "I", "dataset": "ds"},
            flank=250, consensus=False,
        )
        for e in lens["carriers"] + lens["reference"]:
            tf_ivs = ((e["read"].get("layers") or {}).get("tf") or {}).get("intervals") or []
            assert sum(iv[1] - iv[0] for iv in tf_ivs) == disp_tf[e["id"]]

        # 3. Legacy layer inference OFF via BrowserClient.set_legacy_layer_inference
        bc.clear_quality_filters()
        bc.set_legacy_layer_inference(False, 90)
        q_leg = bc.quantify_window(
            bounds={"variant": {
                "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "leg",
                        "id": f"I:{INS_POS}:{INS_LEN}"},
                "datasets": ["leg"],
                "part": "flanks", "flank": 400, "junction": 150, "margin": 0,
            }},
            measures=["layer:tf"],
        )
        for cell in q_leg["result"]["cells"]:
            if cell["measure"] == "layer:tf":
                assert cell["value"] == 0.0

        # 4. Python client viewport propagation under */nq >= 200 (Spanning OFF) for Lens & Compare (Codex r1 #1, #17)
        bc.set_legacy_layer_inference(True, 90)
        bc.set_quality_filters([{"layer": "*", "quality_name": "nq", "min_value": 200}])
        bc._browser_variants_state = lambda: {
            "dataset_views": {"ds": {"chrom": CHROM, "start": start, "end": end}},
        }
        lens_nq = bc.insertion_lens(
            {"chrom": CHROM, "pos": INS_POS, "len": INS_LEN, "t": "I", "dataset": "ds"},
            flank=500, consensus=False,
        )
        lens_nq_ids = {e["id"] for e in lens_nq["carriers"]} | {e["id"] for e in lens_nq["reference"]}
        assert lens_nq_ids == disp_ids

        q_nq = bc.quantify_window(
            bounds={"variant": {
                "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                        "id": f"I:{INS_POS}:{INS_LEN}"},
                "datasets": ["ds"],
                "part": "flanks", "flank": 250, "junction": 150, "margin": 0,
            }},
            measures=["layer:tf"],
        )
        assert set(q_nq["read_names"]["ds"].values()) == disp_ids


# ---------------------------------------------------------------------------
# 5. Codex r1 regressions (#1-#17)

def test_codex_r1_viewport_both_directions_double_filter_and_states_engine(standalone_app, synth_bams):
    """Covers Codex r1 #1, #2, #3, #9, #10, #17:
    - Narrow view [9900,10250) + */nq>=200 (Spanning OFF): Lens (wide flank=500), Clusters (wide query),
      Compare (wide flank=250), Genotype HP (wide query + views) and genuine _states_groups (Find hit)
      all match the 20 displayed reads.
    - Permissive */nq>=1 must not corrupt Compare measurements (double-filter / split_at_breakpoints bug #2).
    - Wide view [9500,10600) + */nq>=200 (28 displayed reads) + narrow measurement slice (flank=100):
      zero displayed reads become not_covering and independent TF calls survive (#3).
    - Padded SV search (view=None) with Spanning ON + */nq>=1 must keep all 28 reads (#9).
    """
    bam_path, _ = synth_bams
    narrow = (9_900, 10_250)
    wide = (9_500, 10_600)
    with state_client(standalone_app, {"ds": str(bam_path)}) as (client, _state):
        # (#2) Double-filter / split_at_breakpoints regression on car_hi_0 under */nq >= 1
        q_opts = {"part": "flanks", "flank": 100, "junction": 100, "margin": 0}
        q_base = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "measures": ["layer:tf"], "options": q_opts, "compute": True,
        }).json()
        assert client.post("/api/quality_filters", json={
            "filters": [{"layer": "*", "quality_name": "nq", "min_value": 1}],
        }).status_code == 200
        q_nq1 = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "measures": ["layer:tf"], "options": q_opts, "compute": True,
        }).json()
        base_units = {q_base["read_names"]["ds"][k.split("\x01", 1)[1]]: v
                      for k, v in q_base["data"]["layer:tf"]["units"].items()}
        nq1_units = {q_nq1["read_names"]["ds"][k.split("\x01", 1)[1]]: v
                     for k, v in q_nq1["data"]["layer:tf"]["units"].items()}
        assert nq1_units["car_hi_0"][:2] == base_units["car_hi_0"][:2]
        assert nq1_units["car_hi_0"][0] == 20.0 and nq1_units["car_hi_0"][1] == 200.0

        # (#9) Padded SV search (view: null) with Spanning ON + */nq>=1 must NOT apply Spanning to padding
        sv_padded = client.post("/api/variants/svs?spanning=true", json={
            "dataset_id": "ds", "chrom": CHROM, "start": 7_500, "end": 13_000, "view": None, "min_len": 50,
        }).json()
        assert sv_padded["n_reads"] == 28

        # (#1, #10, #17) Narrow view [9900, 10250) + */nq >= 200 (Spanning OFF)
        assert client.post("/api/quality_filters", json={
            "filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}],
        }).status_code == 200
        disp_narrow = {r["id"] for r in _display_reads(client, "ds", CHROM, *narrow)}
        assert len(disp_narrow) == 20

        # Wide flank=500 Lens with displayed view_start/view_end -> 20 reads (not 28)
        lens_wide_flank = client.get(
            f"/api/insertions/lens?chrom={CHROM}&pos={INS_POS}&ref={INS_POS}&length={INS_LEN}"
            f"&dataset_id=ds&flank=500&consensus=false&view_start={narrow[0]}&view_end={narrow[1]}"
        ).json()
        assert ({e["id"] for e in lens_wide_flank["carriers"]}
                | {e["id"] for e in lens_wide_flank["reference"]}) == disp_narrow

        # Clusters on wider [9500, 10600) with displayed view_start/view_end -> 10 carriers / 20 informative
        cl = client.get(
            f"/api/insertions/clusters?chrom={CHROM}&start={wide[0]}&end={wide[1]}&dataset_id=ds"
            f"&min_len=50&view_start={narrow[0]}&view_end={narrow[1]}"
        ).json()
        assert cl["clusters"][0]["carriers"] == 10 and cl["clusters"][0]["informative"] == 20

        # Compare with wide flank=250 + views={"ds": [9900, 10250]} -> 20 reads
        q_narrow = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "views": {"ds": list(narrow)},
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 250, "junction": 150, "margin": 0},
            "compute": True,
        }).json()
        assert set(q_narrow["read_names"]["ds"].values()) == disp_narrow

        # (#10) Genotype HP on wider [9000, 11000) with views={"ds": [9900, 10250]} and Spanning OFF -> 20 reads
        geno_hp = client.post("/api/variants/genotype", json={
            "chrom": CHROM, "start": 9_000, "end": 11_000, "datasets": ["ds"],
            "views": {"ds": list(narrow)}, "source": "hp",
        }).json()
        assert set(geno_hp["datasets"][0]["assignments"]) == disp_narrow

        # (#17) Genuine _states_groups via Find hit (routes through genotype_sync -> _states_groups -> browser_feature_states)
        snp_scan = client.post("/api/variants/snps", json={
            "dataset_id": "ds", "chrom": CHROM, "start": narrow[0], "end": narrow[1],
            "min_depth": 5, "min_maf": 0.1, "both_strands": True,
        }).json()
        snp_call = next(s for s in snp_scan["snps"] if s["pos"] == SNP_POS)
        sv_hit = {
            "setId": "browser:variants-find", "hitId": f"{CHROM}|ins|{INS_POS}|{INS_LEN}",
            "typeId": "var.sv", "chrom": CHROM, "start": INS_POS, "end": INS_POS, "datasets": ["ds"],
            "stateSpec": {"kind": "sv", "t": "I", "length": INS_LEN},
        }
        snp_hit = {
            "setId": "browser:variants-find", "hitId": f"{CHROM}|snv|{SNP_POS}|{snp_call['id']}",
            "typeId": "var.snp", "chrom": CHROM, "start": SNP_POS, "end": SNP_POS + 1, "datasets": ["ds"],
            "stateSpec": {"kind": "snp", "snpId": snp_call["id"], "pos": SNP_POS,
                          "variantKind": "snv", "alleles": snp_call["alleles"], "alt": snp_call["alt"], "length": 1},
        }
        geno_states = client.post("/api/variants/genotype", json={
            "chrom": CHROM, "start": narrow[0], "end": narrow[1], "datasets": ["ds"],
            "source": "selected",
            "params": {"min_depth": 5, "min_maf": 0.1, "both_strands": True},
            "refs": [
                {"kind": "difference", "id": f"I:{INS_POS}:{INS_LEN}", "chrom": CHROM, "hit": sv_hit},
                {"kind": "difference", "id": snp_call["id"], "chrom": CHROM, "hit": snp_hit},
            ],
        }).json()
        assert geno_states["datasets"][0]["engine"] == "states"
        assert set(geno_states["datasets"][0]["assignments"]) == disp_narrow

        # (#3) Wide view [9500, 10600) + */nq >= 200 -> 28 surviving reads; narrow flank=100 Compare
        # must keep all 28 reads covering (0 not covering) and Lens must preserve car_lnq_0's TF call!
        disp_wide = {r["id"] for r in _display_reads(client, "ds", CHROM, *wide)}
        assert len(disp_wide) == 28
        q_wide_narrow_slice = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "I", "ref": INS_POS, "len": INS_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "views": {"ds": list(wide)},
            "measures": ["layer:tf"],
            "options": {"part": "flanks", "flank": 100, "junction": 100, "margin": 0},
            "compute": True,
        }).json()
        assert q_wide_narrow_slice["counts"]["not covering"] == 0
        assert set(q_wide_narrow_slice["read_names"]["ds"].values()) == disp_wide

        lens_wide_view = client.get(
            f"/api/insertions/lens?chrom={CHROM}&pos={INS_POS}&ref={INS_POS}&length={INS_LEN}"
            f"&dataset_id=ds&flank=100&consensus=false&view_start={wide[0]}&view_end={wide[1]}"
        ).json()
        car_lnq_0 = next(e for e in lens_wide_view["carriers"] if e["id"] == "car_lnq_0")
        assert not car_lnq_0["read"].get("no_calls")
        tf_ivs = ((car_lnq_0["read"].get("layers") or {}).get("tf") or {}).get("intervals") or []
        assert sum(iv[1] - iv[0] for iv in tf_ivs) > 0


def test_codex_r1_deletion_narrow_slice_preserves_displayed_reads(standalone_app, tmp_path):
    """Codex r1 #3 (deletion): a reference read with a low-nq footprint spanning [13700, 14800)
    survives the displayed [13000, 15500) and must NOT disappear when Compare _deletion_rows
    decodes the narrow measurement window [13800, 14700)."""
    ref = _ref_seq()
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": CHROM, "LN": CLEN}],
        "PG": [{"ID": "fiberhmm", "PN": "fiberhmm", "VN": "3.3.2", "CL": "fiberhmm-call --ma-coord=molecular"}],
    }
    bam_path = tmp_path / "del_slice.bam"
    records = []
    for name, carrier, low_mid in (
        ("del_car_0", True, False),
        ("del_car_1", True, False),
        ("del_ref_hi", False, False),
        ("del_ref_lnq", False, True),
    ):
        r_start = 12_500
        if carrier:
            seq = ref[r_start:DEL_POS] + ref[DEL_POS + DEL_LEN:16_000]
            cigar = [(0, DEL_POS - r_start), (2, DEL_LEN), (0, 16_000 - (DEL_POS + DEL_LEN))]
        else:
            seq = ref[r_start:16_000]
            cigar = [(0, 16_000 - r_start)]
        qlen = len(seq)
        if low_mid:
            # High-nq flanks at 13100..13250 & 15100..15250, continuous low-nq across 13700..14800
            fps = [(100, 150, 240), (600, 150, 240), (1200, 1100, 120), (2600, 150, 240), (qlen - 250, 150, 240)]
        else:
            fps = [(100, 150, 240), (600, 150, 240), (1200, 150, 240), (2200, 150, 240), (qlen - 250, 150, 240)]
        nuc_parts = [f"{s + 1}-{l}" for s, l, _ in fps]
        nuc_aqs = [v for _, _, q in fps for v in (q, q, q)]
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = seq
        a.flag = 0
        a.reference_id = 0
        a.reference_start = r_start
        a.mapping_quality = 60
        a.cigartuples = cigar
        a.query_qualities = pysam.qualitystring_to_array("I" * qlen)
        a.set_tag("ns", array("i", [s for s, _, _ in fps]))
        a.set_tag("nl", array("i", [l for _, l, _ in fps]))
        a.set_tag("nq", array("B", [q for _, _, q in fps]))
        a.set_tag("MA", f"{qlen};nuc+QQQ:{','.join(nuc_parts)};tf+QQQ:1351-40", "Z")
        a.set_tag("AQ", array("B", nuc_aqs + [245, 245, 245]))
        records.append(a)
    records.sort(key=lambda r: (r.reference_start, r.query_name))
    with pysam.AlignmentFile(bam_path, "wb", header=header) as dst:
        for r in records:
            dst.write(r)
    pysam.index(str(bam_path))

    with state_client(standalone_app, {"ds": str(bam_path)}) as (client, _state):
        assert client.post("/api/quality_filters", json={
            "filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}],
        }).status_code == 200
        disp_ids = {r["id"] for r in _display_reads(client, "ds", CHROM, 13_000, 15_500)}
        assert disp_ids == {"del_car_0", "del_car_1", "del_ref_hi", "del_ref_lnq"}

        q = client.post("/api/variants/quantify", json={
            "ref": {"kind": "sv", "chrom": CHROM, "dataset_id": "ds",
                    "sv": {"t": "D", "ref": DEL_POS, "len": DEL_LEN}},
            "datasets": [{"dataset_id": "ds"}],
            "views": {"ds": [13_000, 15_500]},
            "measures": ["layer:tf"],
            "options": {"part": "junction", "flank": 100, "junction": 100, "margin": 0},
            "compute": True,
        }).json()
        assert set(q["read_names"]["ds"].values()) == disp_ids
        assert q["counts"]["not covering"] == 0


def test_codex_r1_no_qname_suffix_aliasing_multi_bam_identity_and_insert_seq(standalone_app, tmp_path):
    """Codex r1 #4 and #16:
    - Passing read `molecule_17` must NOT re-admit quality-rejected `molecule` in SNPs/SVs/Lens.
    - Two BAMs in one dataset sharing QNAME `shared` at the same insertion (bam1 rejected/QC-fail
      with insert 'A'*100, bam2 passing with insert 'C'*100): SNP scan, SV split and /api/sv/insert_seq
      all use ONLY bam2's surviving record.
    """
    ref = _ref_seq()
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": CHROM, "LN": CLEN}],
        "PG": [{"ID": "fiberhmm", "PN": "fiberhmm", "VN": "3.3.2", "CL": "fiberhmm-call --ma-coord=molecular"}],
    }

    def mk_rec(name: str, ins_base: str, nq: int, snp_base: str, *, qcfail: bool = False):
        r_start = 9_000
        ins_seq = ins_base * 100
        mid = list(ref[INS_POS:11_500])
        mid[SNP_POS - INS_POS] = snp_base
        seq = ref[r_start:INS_POS] + ins_seq + "".join(mid)
        qlen = len(seq)
        fps = [(10, 100, nq), (300, 100, nq), (600, 100, nq), (950, 500, nq), (qlen - 200, 150, nq)]
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = seq
        a.flag = 0x200 if qcfail else 0
        a.reference_id = 0
        a.reference_start = r_start
        a.mapping_quality = 60
        a.cigartuples = [(0, INS_POS - r_start), (1, 100), (0, 11_500 - INS_POS)]
        a.query_qualities = pysam.qualitystring_to_array("I" * qlen)
        a.set_tag("ns", array("i", [s for s, _, _ in fps]))
        a.set_tag("nl", array("i", [l for _, l, _ in fps]))
        a.set_tag("nq", array("B", [q for _, _, q in fps]))
        return a

    bam1 = tmp_path / "b1.bam"
    bam2 = tmp_path / "b2.bam"
    with pysam.AlignmentFile(bam1, "wb", header=header) as dst:
        dst.write(mk_rec("molecule", "T", 100, "T"))        # rejected by nq>=200
        dst.write(mk_rec("molecule_17", "G", 240, "G"))     # passes nq>=200
        dst.write(mk_rec("shared", "A", 100, "A"))          # rejected by nq>=200
        dst.write(mk_rec("shared_qc", "A", 240, "A", qcfail=True))
    pysam.index(str(bam1))
    with pysam.AlignmentFile(bam2, "wb", header=header) as dst:
        dst.write(mk_rec("shared", "C", 240, "C"))          # passes nq>=200!
        dst.write(mk_rec("shared_qc", "C", 240, "C"))       # passes (not qcfail)!
    pysam.index(str(bam2))

    with state_client(standalone_app, {}) as (client, state):
        state.add_dataset("multi", [str(bam1), str(bam2)], "Multi")
        assert client.post("/api/quality_filters", json={
            "filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}],
        }).status_code == 200
        # Narrow view [9980, 10300) sits inside the low-nq footprint (9950..10450)
        disp = _display_reads(client, "multi", CHROM, 9_980, 10_300)
        assert {r["id"] for r in disp} == {"molecule_17", "shared", "shared_qc"}

        # SNP scan: must NOT alias `molecule` from `molecule_17`, and must count ONLY bam2's `shared` (3 reads total, not 5)
        snps = client.post("/api/variants/snps", json={
            "dataset_id": "multi", "chrom": CHROM, "start": 9_980, "end": 10_300,
            "min_depth": 1, "min_maf": 0.0, "both_strands": False,
        }).json()
        assert snps["n_reads"] == 3

        # SV split: must NOT admit `molecule`
        split = client.post("/api/sv/split", json={
            "dataset_id": "multi", "chrom": CHROM, "start": 9_980, "end": 10_300,
            "t": "I", "ref": INS_POS, "len": 100,
        }).json()
        assert set(split["assignments"]) == {"molecule_17", "shared", "shared_qc"}

        # (#16) /api/sv/insert_seq returns surviving bam2's 'C'*100 for both `shared` (nq-filtered) and `shared_qc` (qcfail-filtered)
        for rname in ("shared", "shared_qc"):
            r = client.get("/api/sv/insert_seq", params={
                "dataset_id": "multi", "chrom": CHROM, "ref": INS_POS, "read_id": rname,
                "q": INS_POS - 9_000, "len": 100, "view_start": 9_980, "view_end": 10_300,
            })
            assert r.status_code == 200, r.text
            assert r.json()["seq"] == "C" * 100


def test_codex_r1_differences_cohort_min_fp_spanning_qcfail_and_lifted_view_cache(standalone_app, synth_bams, tmp_path, monkeypatch):
    """Codex r1 #5, #8, #12:
    - Differences inspect, observations and sequence obey view (under */nq>=200), read_ids,
      hidden_reads, Spanning (even with quality filters off), and Min footprints (raising to 7
      removes 6-footprint reads from both observations and /api/differences/sequence).
    - QC-fail read admitted with include_qcfail=True keeps its TF annotations in observations (#12).
    - Lifted carriers do not discard or cache-collide views across [5900,6200) vs [5960,6060) (#5).
    """
    bam_path, _ = synth_bams
    target = {"target_id": "ins1", "revision": 1, "target_type": "geometry",
              "chrom": CHROM, "ref_start": INS_POS, "ref_end": INS_POS, "alt_bp": INS_LEN}
    with state_client(standalone_app, {"ds": str(bam_path)}) as (client, _state):
        # (#8) Narrow view=[9900,10250] on wider search [9000,11000) under */nq>=200 -> 10+10, not 14+14
        assert client.post("/api/quality_filters", json={
            "filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}],
        }).status_code == 200
        di = client.post("/api/differences/inspect", json={
            "dataset_id": "ds", "chrom": CHROM, "start": 9_000, "end": 11_000,
            "target": target, "analysis_scope": "native_only", "view": [9_900, 10_250],
        }).json()
        assert di["targets"][0]["counts"][:2] == [10, 10]

        obs = client.post("/api/differences/observations", json={
            "dataset_id": "ds", "chrom": CHROM, "start": 9_000, "end": 11_000,
            "target": target, "view": [9_900, 10_250],
            "hidden_reads": ["car_hi_0"],
        }).json()
        obs_ids = {b["row_id"] for b in obs["blocks"]}
        assert len(obs_ids) == 19 and "car_hi_0" not in obs_ids and "car_lnq_0" not in obs_ids

        # Pick one surviving carrier block for /sequence test
        sample_blk = next(b for b in obs["blocks"] if b["row_id"] == "car_hi_1")
        # Under default min_footprints=5, /sequence succeeds
        seq_ok = client.post("/api/differences/sequence", json={
            "dataset_id": "ds", "chrom": CHROM, "start": 9_000, "end": 11_000,
            "target": target, "row_ids": [sample_blk["row_id"]], "record_id": sample_blk["record_id"],
            "view": [9_900, 10_250],
        }).json()
        assert seq_ok.get("complete") is True

        # Raising min_footprints=7 removes 6-footprint reads from observations AND rejects /sequence!
        obs_mf7 = client.post("/api/differences/observations?min_footprints=7", json={
            "dataset_id": "ds", "chrom": CHROM, "start": 9_000, "end": 11_000,
            "target": target, "view": [9_900, 10_250],
        }).json()
        assert obs_mf7["blocks"] == []
        seq_mf7 = client.post("/api/differences/sequence?min_footprints=7", json={
            "dataset_id": "ds", "chrom": CHROM, "start": 9_000, "end": 11_000,
            "target": target, "row_ids": [sample_blk["row_id"]], "record_id": sample_blk["record_id"],
            "view": [9_900, 10_250],
        }).json()
        assert seq_mf7.get("status") == "unavailable" and seq_mf7.get("reason") == "record_not_in_scope"

        # With quality filters OFF + Spanning ON on view [7500, 17000) (reads span [8000, 16000)): 0 observations!
        assert client.post("/api/quality_filters", json={"filters": []}).status_code == 200
        obs_span = client.post("/api/differences/observations?spanning=true", json={
            "dataset_id": "ds", "chrom": CHROM, "start": 9_000, "end": 11_000,
            "target": target, "view": [7_500, 17_000],
        }).json()
        assert obs_span["blocks"] == []

    # (#12) QC-fail read admitted with include_qcfail=True keeps TF annotations in Differences observations
    ref = _ref_seq()
    qcfail_bam = tmp_path / "qcfail_diff.bam"
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": CHROM, "LN": CLEN}],
        "PG": [{"ID": "fiberhmm", "PN": "fiberhmm", "VN": "3.3.2", "CL": "fiberhmm-call --ma-coord=molecular"}],
    }
    ins_seq = "ACGT" * 100
    seq = ref[9_000:INS_POS] + ins_seq + ref[INS_POS:11_500]
    qlen = len(seq)
    a = pysam.AlignedSegment()
    a.query_name = "qc_car"
    a.query_sequence = seq
    a.flag = 0x200
    a.reference_id = 0
    a.reference_start = 9_000
    a.mapping_quality = 60
    a.cigartuples = [(0, INS_POS - 9_000), (1, INS_LEN), (0, 11_500 - INS_POS)]
    a.query_qualities = pysam.qualitystring_to_array("I" * qlen)
    # Put a 40 bp TF call inside the inserted sequence [1000, 1400) and keep terminal gaps < 500 bp
    a.set_tag("MA", f"{qlen};nuc+QQQ:101-150,301-150,601-150,1501-150,{qlen - 200}-150;tf+QQQ:1101-40", "Z")
    a.set_tag("AQ", array("B", [240] * 15 + [245, 245, 245]))
    with pysam.AlignmentFile(qcfail_bam, "wb", header=header) as dst:
        dst.write(a)
    pysam.index(str(qcfail_bam))
    with state_client(standalone_app, {"qc": str(qcfail_bam)}) as (client, _state):
        obs_qc = client.post("/api/differences/observations", json={
            "dataset_id": "qc", "chrom": CHROM, "start": 9_000, "end": 11_000,
            "target": target, "include_qcfail": True, "layers": ["nuc", "tf"],
        }).json()
        assert len(obs_qc["blocks"]) == 1
        tf_ivs = ((obs_qc["blocks"][0].get("layers") or {}).get("tf") or {}).get("intervals") or []
        assert sum(iv[1] - iv[0] for iv in tf_ivs) == 40

    # (#5) Lifted carriers honor view independently of Spanning and never reuse cached counts across views
    from live_lift_fixtures import MAT, TARGET, make_record, write_bam, write_toy_sidecar
    from services.lift.registration import add_live_lift_dataset
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    sidecar = write_toy_sidecar(tmp_path / "map_view")

    def build_records(h):
        out = []
        for name, nq_mid in (("l_hi", 240), ("l_lo", 150)):
            r_start, qlen = 4600, 900
            # l_lo has high-nq footprints outside [4900, 5250) (survives wide [5800, 6300))
            # and a continuous low-nq footprint across [4900, 5250) (dropped on narrow [5960, 6060))
            fps = [(20, 100, 240), (140, 100, 240), (300, 350, nq_mid), (680, 100, 240), (790, 90, 240)]
            nuc_parts = [f"{s + 1}-{l}" for s, l, _ in fps]
            nuc_aqs = [v for _, _, q in fps for v in (q, q, q)]
            rec = make_record(
                h, name, MAT, r_start, f"{qlen}M", seq="A" * qlen,
                tags=[
                    ("MD", str(qlen)),
                    ("ns", array("i", [s for s, _, _ in fps])),
                    ("nl", array("i", [l for _, l, _ in fps])),
                    ("nq", array("B", [q for _, _, q in fps])),
                    ("MA", f"{qlen};nuc+QQQ:{','.join(nuc_parts)}", "Z"),
                    ("AQ", array("B", nuc_aqs)),
                ],
            )
            out.append(rec)
        return out

    lbam = write_bam(tmp_path / "lift_view.bam", build_records)
    with state_client(standalone_app, {}) as (client, state):
        add_live_lift_dataset(state, paths=[lbam], manifest=str(sidecar), haplotypes=["H#1"], label="L", dataset_id="lv")
        diffs = client.get(f"/api/lift/differences?dataset_id=lv&chrom={TARGET}&start=5900&end=6200").json()
        ins_item = next(d for d in diffs["items"] if d["kind"] == "insertion" and d["t_start"] == 6010)
        assert client.post("/api/quality_filters", json={
            "filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}],
        }).status_code == 200
        # Narrow view [5960, 6060) -> 1 read; wide view [5800, 6300) -> 2 reads (Spanning OFF!)
        c_narrow = client.post("/api/variants/carriers", json={
            "source": "lifted", "dataset_id": "lv", "chrom": TARGET, "pos": 6010, "end": 6010,
            "item_id": ins_item["id"], "view": [5960, 6060], "include_reads": True,
        }).json()
        c_wide = client.post("/api/variants/carriers", json={
            "source": "lifted", "dataset_id": "lv", "chrom": TARGET, "pos": 6010, "end": 6010,
            "item_id": ins_item["id"], "view": [5800, 6300], "include_reads": True,
        }).json()
        from services.window_quant_selection import _qname_of
        assert {_qname_of(r["id"]) for r in c_narrow["reads"]} == {"l_hi"}
        assert {_qname_of(r["id"]) for r in c_wide["reads"]} == {"l_hi", "l_lo"}


def test_codex_r1_fiberhmm_layers_msp_aq_and_keep_only_overlay(standalone_app, tmp_path):
    """Codex r1 #15:
    - Single-site genotype accessibility (_msp_fraction) drops MSP blocks failing msp/aq>=200.
    - /api/fiberhmm_layers/reads obeys Keep-only read_ids in both reads and sv_summary.
    """
    import fiberhmm_variant_fixtures as fvx
    from fire_fixtures import bed_to_bigbed_tool
    if bed_to_bigbed_tool() is None:
        pytest.skip("bedToBigBed is not installed")
    sample = fvx.write_sample(tmp_path / "fvl_aq")
    with state_client(standalone_app, {}) as (client, state):
        resp = client.post("/api/datasets/add", json={"path": str(sample["footprint"]), "label": "fvl"})
        assert resp.status_code == 200, resp.text
        ds_id = resp.json()["dataset"]["id"]

        # Keep-only read_ids on /api/fiberhmm_layers/reads
        all_ov = client.get("/api/fiberhmm_layers/reads", params={
            "dataset_id": ds_id, "chrom": "chr1", "start": 0, "end": 10_000, "layers": "sv,var",
        }).json()
        assert len(all_ov["reads"]) > 4
        subset = sorted(list(all_ov["reads"].keys()))[:3]
        sub_ov = client.get("/api/fiberhmm_layers/reads", params={
            "dataset_id": ds_id, "chrom": "chr1", "start": 0, "end": 10_000, "layers": "sv,var",
            "read_ids": __import__("json").dumps(subset),
        }).json()
        assert set(sub_ov["reads"]).issubset(set(subset))
        for cl in (sub_ov.get("sv_summary") or {}).get("clusters") or []:
            assert cl["informative"] <= len(subset)

        # Single-site genotype accessibility with msp/aq>=200 (fixture MSP scores are synthetic/below or filtered)
        # Verify _msp_fraction routes through AnalysisReadQuery when msp/aq filter is active
        from services import fiberhmm_variant_layers as fvl
        ds_obj = state.datasets[ds_id]
        raw_frac = fvl._msp_fraction(ds_obj, "chr1", 4_500, 5_501, state=state)
        assert raw_frac  # baseline has MSP fractions on REF reads
        # Set an impossible msp/aq>=255 filter and attach a scored aq=50 read via monkeypatched build_working_set
        assert client.post("/api/quality_filters", json={
            "filters": [{"layer": "msp", "quality_name": "aq", "min_value": 200}],
        }).status_code == 200
        # Calling _msp_fraction with state uses AnalysisReadQuery; mock a scored aq=50 MSP block to prove filtering!
        orig_bws = state.build_working_set
        from types import SimpleNamespace
        from services.read_quality_filters import active_quality_filters, apply_quality_filters

        def scored_ws(*_a, **_k):
            low = {
                "id": "r08", "intervals": [[0, 1000, 1000]],
                "layers": {"msp": {"intervals": [[100, 600, 500]], "quality_names": ["aq"],
                                   "qualities": [[50]], "quality_source": "fire"}},
            }
            high = {
                "id": "r09", "intervals": [[0, 1000, 1000]],
                "layers": {"msp": {"intervals": [[100, 600, 500]], "quality_names": ["aq"],
                                   "qualities": [[240]], "quality_source": "fire"}},
            }
            qfs = active_quality_filters(state)
            return SimpleNamespace(reads=[apply_quality_filters(r, qfs) for r in (low, high)])

        state.build_working_set = scored_ws
        try:
            filt_frac = fvl._msp_fraction(ds_obj, "chr1", 4_500, 5_501, state=state)
            assert "r08" not in filt_frac
            assert abs(filt_frac["r09"] - 0.5) < 1e-6
        finally:
            state.build_working_set = orig_bws


def test_codex_r1_alt_allele_cohort_and_strand(standalone_app, synth_bams, tmp_path):
    """Codex r1 #6: alt_allele reconstruction obeys hidden_reads, read_ids, view, and separates disk cache keys."""
    bam_path, _ = synth_bams
    fasta_path = tmp_path / "ref.fa"
    fasta_path.write_text(f">{CHROM}\n{_ref_seq()}\n")
    pysam.faidx(str(fasta_path))
    with state_client(standalone_app, {"ds": str(bam_path)}) as (client, state):
        state.fasta = pysam.FastaFile(str(fasta_path))
        state.fasta_path = str(fasta_path)
        try:
            r_all = client.post("/api/alt_allele/open", json={
                "dataset_id": "ds", "chrom": CHROM, "ref": INS_POS, "length": INS_LEN, "pos": INS_POS,
                "view": [9_900, 10_250],
            }).json()
            assert r_all["success"] is True, r_all
            all_total = r_all["alt_allele"]["meta"]["carriers"]["total"]
            assert all_total == 14

            # Hide 2 carriers -> written/total drops to 12 and uses a distinct alt-allele dataset!
            r_hid = client.post("/api/alt_allele/open", json={
                "dataset_id": "ds", "chrom": CHROM, "ref": INS_POS, "length": INS_LEN, "pos": INS_POS,
                "view": [9_900, 10_250], "hidden_reads": ["car_hi_0", "car_hi_1"],
            }).json()
            assert r_hid["success"] is True, r_hid
            assert r_hid["alt_allele"]["meta"]["carriers"]["total"] == 12
            assert r_hid["dataset"]["path"] != r_all["dataset"]["path"]

            # Keep only 3 carriers -> total == 3
            r_keep = client.post("/api/alt_allele/open", json={
                "dataset_id": "ds", "chrom": CHROM, "ref": INS_POS, "length": INS_LEN, "pos": INS_POS,
                "view": [9_900, 10_250], "read_ids": ["car_hi_0", "car_hi_1", "car_hi_2", "ref_hi_0"],
            }).json()
            assert r_keep["success"] is True, r_keep
            assert r_keep["alt_allele"]["meta"]["carriers"]["total"] == 3
        finally:
            state.fasta.close()
