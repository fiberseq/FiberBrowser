"""The Variants readers that can stop part-way give their BAM reader back on the thread that read (as ``_bam_records``,
tests/test_bam_records_reader_lock.py).

A consumer that stops while it holds a reader generator as an argument (a cancelled job, a budget check, an error in
a classifier) keeps that generator alive in the exception's traceback. Finalized later on another thread, the fetch
iterator inside it cannot release its reader lock there, and every later read of that BAM on another worker waits
for ever. Covered here: the SNP scan's and allele reader's records (Find, Genotype, the hub's SNP states) and the
insertion lens's site records (the lens, Quantify).
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

import sv_fixtures as fx


class Stop(Exception):
    pass


@pytest.fixture
def sv_state(tmp_path):
    from state.browser_state import BrowserState
    bam = tmp_path / "sv.bam"
    fx.write_sv_bam(bam)
    state = BrowserState(None, None, None, None)
    state.add_dataset("sv", str(bam), "SV")
    return state, str(bam)


def _read_all(bam_path):
    from services.bam_handles import get_bam_handle
    return sum(1 for _ in get_bam_handle(bam_path).fetch(fx.CHROM, *fx.VIEW))


def _stopping_consumer(records, *args, **kwargs):
    """Reads a few records, then stops (as a cancelled or failing consumer does), holding ``records`` in its frame."""
    for i, _ in enumerate(records):
        if i == 2:
            raise Stop()
    raise AssertionError("the view has more than three records")


def _snp_scan(state, monkeypatch):
    from services import snp_scan, variants_endpoint
    monkeypatch.setattr(snp_scan, "pileup", _stopping_consumer)
    params = variants_endpoint.scan_params({})
    variants_endpoint._entry(state, "sv", fx.CHROM, *fx.VIEW, params, None)


def _snp_alleles(state, monkeypatch):
    from services import snp_scan
    from services.variant_policy import parse_policy
    from services.variant_states import native_snp_states
    monkeypatch.setattr(snp_scan, "read_alleles", _stopping_consumer)
    native_snp_states(state, state.datasets["sv"], fx.CHROM, snp_id="s1", pos=fx.INS_POS - 500, variant_kind="snv",
                      alleles=["A", "G"], alt="G", length=1, policy=parse_policy({}))


def _stop_in_molecule_bundles(monkeypatch):
    """A cancel noticed while the lens's records are collected into molecules (sv_molecules' checkpoint)."""
    import sys
    from services import background_work
    real = background_work.checkpoint

    def checkpoint(*args, **kwargs):
        if sys._getframe(1).f_code.co_name == "molecule_bundles":
            raise Stop()
        return real(*args, **kwargs)
    monkeypatch.setattr(background_work, "checkpoint", checkpoint)


def _lens_classify(state, monkeypatch):
    from services.insertion_lens import classify_site
    _stop_in_molecule_bundles(monkeypatch)
    classify_site(state.datasets["sv"].paths, fx.CHROM, pos=fx.INS_POS, ref=fx.INS_POS, length=fx.INS_LEN)


def _lens_resolve(state, monkeypatch):
    from services.insertion_lens import classify_site
    _stop_in_molecule_bundles(monkeypatch)
    classify_site(state.datasets["sv"].paths, fx.CHROM, pos=fx.INS_POS)


def _lens_consumer(state, monkeypatch):
    from services import sv_endpoint
    from services.insertion_lens import classify_site
    monkeypatch.setattr(sv_endpoint, "classify_records", _stopping_consumer)
    classify_site(state.datasets["sv"].paths, fx.CHROM, pos=fx.INS_POS, ref=fx.INS_POS, length=fx.INS_LEN)


@pytest.mark.parametrize("reader", [_snp_scan, _snp_alleles, _lens_classify, _lens_resolve, _lens_consumer],
                         ids=["snp-scan", "snp-alleles", "lens-classify", "lens-resolve", "lens-consumer"])
def test_a_stopped_variants_read_releases_its_reader_for_other_threads(sv_state, monkeypatch, reader):
    state, bam = sv_state
    owner, other = ThreadPoolExecutor(1), ThreadPoolExecutor(1)   # long-lived workers, as the server's

    def stopped_read():
        try:
            reader(state, monkeypatch)
        except Stop as e:
            return e   # the traceback (and the frames it holds) outlives the read, as a cancelled job's does
        return None

    error = owner.submit(stopped_read).result(timeout=30)
    assert error is not None
    del error   # finalized here, off the owner thread
    try:
        assert other.submit(_read_all, bam).result(timeout=20) > 0
    finally:
        owner.shutdown(wait=False, cancel_futures=True)
        other.shutdown(wait=False, cancel_futures=True)
