"""Data builders for the Variants carrier-façade goldens (FiberBrowser 3.2.1, V0).

The same builders record the goldens on the unchanged 3.2.0 code (tests/fixtures/variants/carriers_golden.json) and
rebuild the data for tests/test_variants_carriers.py, so both read identical inputs:

- ``native_sv_state``: the synthetic SV BAM (tests/sv_fixtures.py) as a BAM dataset of a standalone state;
- ``lift_evidence``: the synthetic live-lift difference fixture (the ``evidence`` fixture of
  tests/test_live_lift_differences.py, unchanged), a lifted dataset with an insertion and a deletion;
- ``hg002_demo``: the HG002 demo slice (graph helper, HPRC package, lifted and native BAMs from the e2e environment),
  set up as tests/test_graph_carriers.py's ``demo`` fixture; None without the environment.

Only explicitly synthetic data or environment-supplied paths; no sample names, read names or host paths here.
"""
from __future__ import annotations

import array
import os
from pathlib import Path
from types import SimpleNamespace

import pysam

LIFT_INSERTION = dict(pos=6010, end=6010, lift_hap="MAT")
HG002_WINDOW = (128_630_000, 128_680_000)   # the demo slice's graph window (as tests/test_graph_carriers.py)
HG002_TARGET = "grch38_chr3"


def native_sv_state(directory):
    from state.browser_state import BrowserState
    from sv_fixtures import write_sv_bam
    bam = write_sv_bam(Path(directory) / "sv.bam")
    state = BrowserState(None, None, None, None)
    state.add_dataset("sv", str(bam), label="sv")
    return state


def _fasta(path, entries):
    with open(path, "w") as fh:
        for chrom, seq in entries:
            fh.write(f">{chrom}\n{seq}\n")
    pysam.faidx(str(path))
    return str(path)


def _u32(values):
    return array.array("I", values)


def lift_evidence(directory):
    """(state, dataset): test_live_lift_differences.py's ``evidence`` fixture, built the same way."""
    from live_lift_fixtures import MAT, PAT, SSIZE, TARGET, TSIZE, make_record, write_bam, write_difference_sidecar
    from services.lift import live_lift as ll
    from services.lift.dataset import LiveLiftConfig
    directory = Path(directory)
    ll.clear_selection_cache()
    ll.clear_primary_cache()
    manifest = write_difference_sidecar(directory / "map")
    src = list("A" * SSIZE)
    src[100] = "C"
    src[110:113] = "GGG"
    src[200:220] = "G" * 20
    src[7000:9000] = "T" * 2000
    src[8010] = "A"
    src = "".join(src)
    source = _fasta(directory / "source.fa", [(MAT, src), (PAT, "A" * SSIZE)])
    target = _fasta(directory / "target.fa", [(TARGET, "A" * TSIZE)])

    def records(h):
        tags = [("ns", _u32([90, 4900, 5010, 5060, 5200, 5800])), ("nl", _u32([100, 100, 30, 30, 100, 100])),
                ("st", "CT"), ("MM", "A+a,99;"), ("ML", array.array("B", [255]))]
        yield make_record(h, "hg", MAT, 0, "6000M", seq=src[:6000], tags=[*tags, ("MD", "6000")])
        seq = list(src[:6000])
        seq[100] = "A"
        yield make_record(h, "ref", MAT, 0, "6000M", seq="".join(seq), tags=[*tags, ("MD", "100C5899")])
        seq = list(src[:6000])
        seq[150] = "G"
        yield make_record(h, "private", MAT, 0, "6000M", seq="".join(seq), tags=[*tags, ("MD", "150A5849")])
        yield make_record(h, "partial", MAT, 4990, "60M", seq=src[4990:5050], tags=[("MD", "60")])
        yield make_record(h, "minus", MAT, 7700, "700M", seq=src[7700:8400], tags=[
            ("ns", _u32([310, 360])), ("nl", _u32([30, 30])), ("st", "GA"), ("MD", "700"),
            ("MM", "A+a,0;"), ("ML", array.array("B", [255]))])

    bam = write_bam(directory / "source.bam", lambda h: list(records(h)))
    config = LiveLiftConfig(manifest, [], source_fasta=source)
    ds = SimpleNamespace(id="lift", paths=[bam], live_lift=config, data_type="bam_livelift", label="lift")
    state = SimpleNamespace(fasta=pysam.FastaFile(target), datasets={ds.id: ds}, dataset_order=[ds.id])
    return state, ds


def lift_deletion_item(state, ds):
    """The fixture's deletion (the first one in the toy map), as the Differences strip lists it."""
    from live_lift_fixtures import TARGET
    from services.lift import differences as diff
    items = diff.differences_for_region(state, ds, TARGET, 1000, 20000)["items"]
    return next(i for i in items if i["kind"] == "deletion")


def hg002_env():
    """The e2e environment's HG002 demo inputs, or None when any is missing."""
    helper = os.environ.get("FIBERBROWSER_TEST_GRAPH_HELPER", "").strip()
    hprc = os.environ.get("FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE", "").strip()
    bam = os.environ.get("FIBERBROWSER_TEST_LIFT_BAM", "")
    manifest = os.environ.get("FIBERBROWSER_TEST_LIFT_MAP", "")
    native = os.environ.get("FIBERBROWSER_TEST_LIFT_NATIVE", "")
    if not (helper and os.path.isfile(helper) and hprc and Path(hprc).is_dir() and bam and Path(bam).is_file()
            and manifest and Path(manifest).is_file() and native and Path(native).is_file()):
        return None
    return dict(helper=helper, hprc=hprc, bam=bam, manifest=manifest, native=native)


def hg002_state(env):
    """A state with the lifted ('lifted') and native ('native') HG002 datasets, as test_graph_carriers.py's demo
    fixture (the caller sets FIBERBROWSER_GRAPH_HELPER, FIBERBROWSER_GRAPH_REGISTRY and FIBERBROWSER_LIVE_LIFT=1 and
    resets the graph service)."""
    from plugins import init_context
    from services.lift.registration import add_live_lift_dataset
    from state.browser_state import BrowserState
    st = BrowserState(None, None, None, None)
    init_context(st)
    st.max_working_reads = 10000
    assert add_live_lift_dataset(st, paths=[env["bam"]], manifest=env["manifest"], dataset_id="lifted")["success"]
    st.add_dataset("native", env["native"], "native")
    st.chroms = [SimpleNamespace(name="chr1", size=248_956_422), SimpleNamespace(name="chr3", size=198_295_559)]
    return st


async def hg002_registration(hprc):
    from services.graph_panel import service
    await service.ensure_ready()
    reg = service.registry().list()
    if reg:
        return service.registry().get(reg[0]["id"])
    import asyncio
    return await asyncio.to_thread(service.registry().register, service.helper_status().path, hprc)


def pick_het_insertion(features):
    """The demo slice's heterozygous insertion of at least 300 bp, found by rule (as test_graph_carriers.py)."""
    het = [f for f in features if f["zygosity"] == "heterozygous" and f["bp"] >= 300]
    assert het, "the demo slice has a heterozygous insertion of at least 300 bp"
    return het[0]


# ── V5 (Genotype engine): a synthetic BAM with SNPs and SVs together ─────────────────────────────────────────────────

SNP_SV_POS = 12_500        # a SNP between the deletion's end (~11.5 kb) and the insertion (14 kb)
SNP_SV_POS2 = 15_000       # a second SNP after the insertion


def _query_offset(start: int, cigar, pos: int):
    """The query offset aligned to reference position ``pos``, or None (deleted, clipped or not covered)."""
    r, q = start, 0
    for op, n in cigar:
        if op in (0, 7, 8):
            if r <= pos < r + n:
                return q + pos - r
            r += n
            q += n
        elif op in (2, 3):
            if r <= pos < r + n:
                return None
            r += n
        elif op in (1, 4):
            q += n
    return None


def snp_sv_alleles():
    """(ref, alt) bases of the two SNPs (the alt a fixed transversion of the reference base)."""
    from sv_fixtures import reference_sequence
    ref = reference_sequence()
    other = {"A": "C", "C": "A", "G": "T", "T": "G"}
    return {p: (ref[p], other[ref[p]]) for p in (SNP_SV_POS, SNP_SV_POS2)}


def snp_sv_ids():
    """The SNP ids (``<pos0>:snv:<ref>/<alt>``) as the Variants panel names them."""
    return [f"{p}:snv:{a}/{b}" for p, (a, b) in sorted(snp_sv_alleles().items())]


def write_snp_sv_bam(path) -> str:
    """tests/sv_fixtures.py's SV reads (the 1.5 kb deletion and the 400 bp insertion) with two SNPs added: SNP 1
    (``SNP_SV_POS``) alt on reads whose number is even, SNP 2 (``SNP_SV_POS2``) alt on reads numbered 0-3 (records of
    one read get the same bases). Only explicitly synthetic reads."""
    import re
    from sv_fixtures import CHROM, CHROM_LEN, CHEMISTRY_CO, PG_MOLECULAR, sv_read_specs
    alleles = snp_sv_alleles()
    path = Path(path)
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": CHROM, "LN": CHROM_LEN}],
              "PG": [PG_MOLECULAR], "CO": [CHEMISTRY_CO]}
    unsorted = str(path) + ".unsorted.bam"
    with pysam.AlignmentFile(unsorted, "wb", header=header) as out:
        for spec in sv_read_specs():
            number = int(re.search(r"(\d+)/ccs$", spec["name"]).group(1))
            seq = list(spec["seq"])
            for pos, carried in ((SNP_SV_POS, number % 2 == 0), (SNP_SV_POS2, number < 4)):
                q = _query_offset(spec["start"], spec["cigar"], pos)
                if q is not None and carried:
                    seq[q] = alleles[pos][1]
            a = pysam.AlignedSegment(out.header)
            a.query_name = spec["name"]
            a.query_sequence = "".join(seq)
            a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
            a.flag = spec["flag"]
            a.reference_id = 0
            a.reference_start = spec["start"]
            a.mapping_quality = 60
            a.cigartuples = spec["cigar"]
            for tag, value in spec["tags"]:
                if isinstance(value, list):
                    value = array.array("B" if tag in ("AQ", "ML") else "I", value)
                a.set_tag(tag, value)
            out.write(a)
    pysam.sort("-o", str(path), unsorted)
    Path(unsorted).unlink()
    pysam.index(str(path))
    return str(path)


def snp_sv_state(directory):
    """A standalone state with the SNP + SV BAM as dataset ``snpsv``."""
    from state.browser_state import BrowserState
    bam = write_snp_sv_bam(Path(directory) / "snpsv.bam")
    state = BrowserState(None, None, None, None)
    state.add_dataset("snpsv", str(bam), label="snpsv")
    return state


def snp_state(directory):
    """A standalone state with tests/snp_fixtures.py's SNP BAM (and its FASTA) as dataset ``snp``."""
    import snp_fixtures as sf
    from state.browser_state import BrowserState
    bam = sf.write_snp_bam(Path(directory) / "snp.bam")
    fasta = sf.write_snp_fasta(Path(directory) / "snp.fa")
    state = BrowserState(None, None, None, None)
    state.add_dataset("snp", str(bam), label="snp")
    return state, fasta


def sv_hit(dataset: str, chrom: str, t: str, ref: int, length: int, end=None) -> dict:
    """The browser hub hit of an SV row cluster, as the 3.2.0 front end builds it (features/variants/hubProvider.ts:
    an insertion's boundary is zero width at ref, a deletion its span)."""
    stop = ref if t == "I" else (end if end is not None else ref + length)
    return dict(setId="browser:sv", hitId=f"sv:{chrom}:{t}:{ref}:{length}", typeId="var.sv", chrom=chrom, start=ref,
                end=stop, anchor=ref, stateSpec=dict(kind="sv", t=t, length=length), datasets=[dataset])


def snp_hit(dataset: str, chrom: str, snp: dict, scan_key: str = "golden") -> dict:
    """The browser hub hit of a scanned SNP (features/variants/snpHubProvider.ts)."""
    return dict(setId=f"browser:snp:{dataset}:{scan_key}", hitId=f"snp:{dataset}:{chrom}:{snp['id']}", typeId="var.snp",
                chrom=chrom, start=snp["pos"], end=snp["pos"] + max(1, int(snp.get("length") or 1)), anchor=snp["pos"],
                stateSpec=dict(kind="snp", alleles=snp["alleles"], alt=snp.get("alt"), variantKind=snp.get("kind", "snv"),
                               length=snp.get("length") or 1),
                datasets=[dataset])


def pattern_counts(by_dataset: dict, dataset: str) -> dict:
    """{pattern: reads} of one dataset's /api/features/states rows (the hub's Combinations groups before naming)."""
    out = {}
    for chars in (by_dataset.get(dataset) or {}).values():
        out[chars] = out.get(chars, 0) + 1
    return dict(sorted(out.items()))
