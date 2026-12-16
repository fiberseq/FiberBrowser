"""Audit 63 B-H10: a headless view restores its whole saved read policy; headless peaks key on identities."""
from types import SimpleNamespace


def _spec(fe):
    return SimpleNamespace(fe=fe)


def test_view_filters_restore_the_saved_read_policy():
    from services.figure.compose import view_filters
    from services.read_policy import ReadPolicy
    fe = {"minFootprints": 0, "showDuplicateReads": True, "showQcFailReads": True, "minFpQuality": 200, "spanningOnly": True}
    with view_filters(_spec(fe), SimpleNamespace(datasets={})):
        p = ReadPolicy.capture()
    assert (p.min_footprints, p.hide_uncalled, p.include_duplicates, p.include_qcfail, p.min_fp_quality, p.spanning) == \
        (0, True, True, True, 200, True)
    with view_filters(_spec({"minFootprints": -1}), SimpleNamespace(datasets={})):
        p = ReadPolicy.capture()
    assert p.hide_uncalled is False and p.min_footprints == 0


def test_view_filters_keep_the_request_values_the_view_did_not_save():
    from services.figure.compose import view_filters
    from services.read_policy import ReadPolicy
    outside = ReadPolicy.capture()
    with view_filters(_spec({}), SimpleNamespace(datasets={})):
        inside = ReadPolicy.capture()
    assert inside.key() == outside.key()


def test_headless_peaks_key_on_identities_not_counts():
    from services.figure.tracks.peaks import _ids_digest
    assert _ids_digest({"D": ["a", "b"]}) != _ids_digest({"D": ["a", "c"]})
    assert _ids_digest({"D": ["a", "b"]}) == _ids_digest({"D": ["b", "a"]})


def test_headless_peaks_scan_nothing_when_every_panel_shows_no_reads(monkeypatch):
    """Codex r3 H8: an empty displayed cohort is not "unspecified": no peak scan of the overlapping reads."""
    from types import SimpleNamespace
    from services.figure.tracks import peaks, reads
    from services import clustering_endpoint
    called = []
    monkeypatch.setattr(reads, "display_read_ids", lambda ctx: [])
    monkeypatch.setattr(clustering_endpoint, "run_scan_peaks_endpoint", lambda **kw: called.append(kw) or {"peaks": [{"start": 1, "end": 2}]})
    panel = SimpleNamespace(dataset_id="d", region=None, strand=None)
    spec = SimpleNamespace(chrom="chr1", start=0, end=1000, panels=[panel])
    from dataclasses import dataclass

    @dataclass
    class Ctx:
        fe: dict
        spec: object
        state: object
        data: object
        panel: object = None

    ctx = Ctx(fe={}, spec=spec, state=None, data=SimpleNamespace(get=lambda key, load: load()))
    assert peaks._scan_rule(ctx, {"source": "accessibility"}) == []
    assert called == []

    # Codex r4 M1: a membership lookup that fails leaves its dataset out (not a scan of every overlapping read).
    def broken(ctx):
        raise ValueError("no reads")
    monkeypatch.setattr(reads, "display_read_ids", broken)
    assert peaks._scan_rule(ctx, {"source": "accessibility"}) == []
    assert called == []
