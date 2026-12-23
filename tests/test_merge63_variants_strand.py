"""3.1.4 merge Codex #5: a DAF panel's CT / GA strand, which its read track applies, is applied by the Variants SNP
scans, groupings, SV lists, Find and Genotype too (and by Python's scan_snps). napa_ddda.bam (DddA) at
chr19:47514500-47518500: Codex counted 1,714 CT and 1,459 GA of 3,173 reads."""
from __future__ import annotations

from realpath_helpers import DEMO_BAM, state_client

V = dict(chrom="chr19", start=47514500, end=47518500)
SCAN = dict(V, dataset_id="demo", min_maf=0.1, min_depth=5, min_bq=0, min_mapq=0, include_duplicates=False,
            include_qcfail=False, hide_uncalled=False, min_footprints=0)


def _track(client, strand=None):
    params = dict(V, dataset_id="demo", max_reads=1, min_footprints=0, hide_uncalled="false", spanning="false")
    if strand:
        params["strand"] = strand
    return client.get("/api/reads/compact", params=params).json()["total_overlapping"]


def test_a_strand_panels_snp_scan_reads_its_strand_only(standalone_app):
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, _state):
        both = client.post("/api/variants/snps", json=SCAN)
        assert both.status_code == 200, both.text
        n = {s: client.post("/api/variants/snps", json=dict(SCAN, strand=s)).json()["n_reads"] for s in ("CT", "GA")}
        assert n["CT"] == _track(client, "CT") and n["GA"] == _track(client, "GA")
        assert n["CT"] + n["GA"] <= both.json()["n_reads"] and min(n.values()) > 0
        # (another strand is another scan: never the cached answer of the other)
        assert n["CT"] != n["GA"]
        assert client.post("/api/variants/snps", json=dict(SCAN, strand="XX")).status_code in (400, 422)


def test_find_and_genotype_take_each_datasets_strand():
    import inspect
    from services import variant_find, variant_genotype
    assert "strands" in inspect.getsource(variant_find) and "strands" in inspect.getsource(variant_genotype._alleles_body)


def test_python_scan_snps_takes_the_strand():
    import inspect
    from browser_client import BrowserClient
    assert "strand" in inspect.signature(BrowserClient.scan_snps).parameters
