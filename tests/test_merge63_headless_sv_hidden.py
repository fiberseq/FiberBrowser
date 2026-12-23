"""Merge audit 63 Codex 32 r3 #15: a headless read panel's SV summary leaves out the reads the panel hides with Hide
read (as the browser panel asks with sv_hidden_reads), and the request key names them."""
from test_figure_sv import DEL_READ, REF_READ, SUMMARY, _render


def test_headless_sv_summary_request_names_the_panels_hidden_reads():
    _img, _h, data = _render([DEL_READ, REF_READ], SUMMARY, fe={'excludedReadIds': {'ds': ['d']}})
    assert data.requests[0]['sv_hidden'] == ('d',)
    _img, _h, data = _render([DEL_READ, REF_READ], SUMMARY)
    assert data.requests[0]['sv_hidden'] == ()


def test_the_summary_is_counted_without_them(monkeypatch):
    from services import read_endpoint
    from services.figure.tracks import reads as rt
    seen = {}

    def fake(state, **params):
        seen['hidden'] = read_endpoint._SV_SUMMARY_HIDDEN.get()
        return {'reads': [], 'count': 0, 'working_count': 0}
    monkeypatch.setattr(read_endpoint, 'compact_reads_payload_for_request', fake)

    import test_figure_sv as tfs

    class Data(tfs._Data):
        def get(self, key, load):
            return load() if key[0] == 'reads-compact' else super().get(key, load)
    monkeypatch.setattr(tfs, '_Data', Data)
    _render([DEL_READ], SUMMARY, fe={'excludedReadIds': {'ds': ['d']}})
    assert seen['hidden'] == frozenset({'d'})
