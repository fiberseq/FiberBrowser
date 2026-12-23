"""An SV read that stops part-way (a cancelled Difference inspector, a budget check) must give its BAM reader back.

A half-read ``fetch`` iterator kept alive by the exception's traceback was finalized later on another thread: its
reader lock (an RLock) could not be released there, so every later read of that BAM on another worker thread waited
for ever (Variants › Genotype stayed on "Grouping the reads…" until the server restarted).
"""
from concurrent.futures import ThreadPoolExecutor
import gc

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


@pytest.mark.parametrize("where", ["consumer", "checkpoint"])
def test_a_stopped_sv_read_releases_its_reader_for_other_threads(sv_state, where):
    from services.sv_endpoint import _bam_records
    state, bam = sv_state
    owner, other = ThreadPoolExecutor(1), ThreadPoolExecutor(1)   # long-lived workers, as the server's
    seen = []

    def check():
        seen.append(1)
        if where == "checkpoint" and len(seen) > 3:
            raise Stop()

    def stopped_read():
        try:
            for i, _ in enumerate(_bam_records(state, "sv", fx.CHROM, *fx.VIEW, checkpoint_fn=check)):
                if where == "consumer" and i == 2:
                    raise Stop()
        except Stop as e:
            return e   # the traceback (and the frames it holds) outlives the read, as a cancelled job's does
        return None

    error = owner.submit(stopped_read).result(timeout=30)
    assert error is not None
    del error
    gc.collect()   # finalized off the owner thread
    try:
        assert other.submit(_read_all, bam).result(timeout=20) > 0
    finally:
        owner.shutdown(wait=False, cancel_futures=True)
        other.shutdown(wait=False, cancel_futures=True)
