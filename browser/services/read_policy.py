"""One snapshot of the read track's read policy: every filter that decides which reads (and footprints) an
analysis sees.

The browser sends its read filters with every request (``signal_evidence.SignalFilterMiddleware``); code inside a
request reads them through ``signal_evidence``'s ``request_*`` helpers and the server's layer-quality filters
through ``read_quality_filters.active_quality_filters``. A job that runs later on a worker thread, a cache key or a
job key must see the same values the request saw, all of them at once: :class:`ReadPolicy` captures them
(``capture``), names them for keys (``key``), and re-enters them for code run elsewhere (``applied``).

The fields:

- ``hide_uncalled`` / ``min_footprints``: Min footprints (``-1`` in the browser is threshold 0 with uncalled reads
  shown);
- ``min_fp_quality``: Min footprint quality (BAM footprints below it are dropped);
- ``include_duplicates`` / ``include_qcfail``: the toolbar's Show duplicates / Show QC-fail reads;
- ``spanning``: Spanning reads only (a read must cover the whole analysed window);
- ``signal``: the signal filters (``signal_evidence.FILTER_KEYS``), in that order;
- ``quality``: the layer-quality filters (layer, quality name, minimum), sorted.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Optional


def fiberhmm_effective_quality_filters(filters) -> list:
    """The layer-quality rules for FiberHMM's gate: every enabled rule, in the read track's order, thresholds in
    FiberHMM's canonical form (an integral value as an int) and exact repeats dropped, as FiberHMM normalises them.

    FiberHMM 3.3.1 keeps the order (it sorts each rule's own keys only while de-duplicating), decides the nucleosome
    calls with the first nq rule matching nuc and applies every matching rule to the other layers, as the read track
    does (Codex r5 M1: dropping or refusing a later '*' rule was wrong)."""
    out, seen = [], set()
    for f in filters or []:
        if not isinstance(f, dict) or not f.get('quality_name'):
            continue
        try:
            value = float(f.get('min_value') or 0)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        rule = {'layer': str(f.get('layer') or '*'), 'quality_name': str(f['quality_name']),
                'min_value': int(value) if value.is_integer() else value}
        key = tuple(sorted(rule.items()))
        if key in seen:
            continue
        seen.add(key)
        out.append(rule)
    return out


def _quality_tuple(filters) -> tuple:
    # Every rule, in order (Codex r3 H2): the display applies all matching rules to named layers, so a later rule is
    # part of the policy's identity; FiberHMM gets the effective list (ReadPolicy.fiberhmm_quality_filters).
    out = []
    for f in filters or []:
        if not isinstance(f, dict):
            continue
        try:
            value = float(f.get('min_value', 0) or 0)
        except (TypeError, ValueError):
            continue
        if value > 0 and f.get('quality_name'):
            rule = (str(f.get('layer') or '*'), str(f['quality_name']), value)
            if rule not in out:
                out.append(rule)
    # In the display's order, not sorted: the first rule matching a call decides it (read_quality_filters, FiberHMM's
    # gate), so [200, 50] and [50, 200] on one quality are different policies (Codex r1 M2).
    return tuple(out)


@dataclass(frozen=True)
class ReadPolicy:
    hide_uncalled: bool = True
    min_footprints: int = 5
    min_fp_quality: int = 0
    include_duplicates: bool = False
    include_qcfail: bool = False
    spanning: bool = False
    signal: tuple = (False, False, False, False)
    quality: tuple = field(default=())
    # "Hide terminal gaps" + "Max gap" (bp; 0: off): a read whose first or last call lies further than this from
    # its alignment end is hidden (signal_evidence.request_max_terminal_gap; the browser's default 500).
    max_terminal_gap: int = 500

    @classmethod
    def capture(cls, state=None) -> 'ReadPolicy':
        """The policy of the current request (the browser's values; defaults where the request gave none)."""
        from services.signal_evidence import (request_hide_uncalled, request_include_duplicates,
                                              request_include_qcfail, request_min_footprints,
                                              request_min_fp_quality, request_spanning, signal_filter_key,
                                              request_max_terminal_gap)
        from services.read_quality_filters import active_quality_filters
        hide = request_hide_uncalled()
        return cls(hide_uncalled=hide, min_footprints=request_min_footprints(),
                   min_fp_quality=request_min_fp_quality(), include_duplicates=request_include_duplicates(),
                   include_qcfail=request_include_qcfail(), spanning=request_spanning(),
                   signal=tuple(bool(v) for v in signal_filter_key(state)),
                   quality=_quality_tuple(active_quality_filters(state)),
                   max_terminal_gap=request_max_terminal_gap())

    # ---- names
    @property
    def signal_filters(self) -> dict:
        from services.signal_evidence import FILTER_KEYS
        return {k: bool(v) for k, v in zip(FILTER_KEYS, self.signal)}

    @property
    def quality_filters(self) -> list:
        return [dict(layer=layer, quality_name=name, min_value=value) for layer, name, value in self.quality]

    @property
    def fiberhmm_quality_filters(self) -> list:
        """The rules handed to FiberHMM's gate: every ordered rule in FiberHMM's canonical form (Codex r5 M1)."""
        return fiberhmm_effective_quality_filters(self.quality_filters)

    @property
    def footprint_floor(self) -> int:
        """The quality a footprint call needs to count on the read track: the larger of Min footprint quality and the
        first nucleosome-layer ``nq`` rule (the two gates the read loader applies to the footprints; FiberHMM's
        record gate applies the same floor, ``read_filters`` ``floor = max(nq_floor, min_fp_quality)``). Min
        footprints counts calls at or above it (Codex r2 H7)."""
        floor = int(self.min_fp_quality or 0)
        for layer, name, value in self.quality:
            if name == 'nq':
                from services.read_quality_filters import _layer_matches
                if _layer_matches(layer, 'nuc'):
                    floor = max(floor, int(value))
                    break
        return floor

    @property
    def browser_min_footprints(self) -> int:
        """Min footprints as the browser writes it: -1 for "All reads, including uncalled"."""
        return -1 if not self.hide_uncalled and self.min_footprints <= 0 else int(self.min_footprints)

    def key(self) -> tuple:
        """Every filter, for cache and job keys (a change of any one gives another key)."""
        return ('read-policy:v1', bool(self.hide_uncalled), int(self.min_footprints), int(self.min_fp_quality),
                bool(self.include_duplicates), bool(self.include_qcfail), bool(self.spanning), tuple(self.signal),
                tuple(self.quality)) + ((('max_terminal_gap', int(self.max_terminal_gap)),)
                                        if int(self.max_terminal_gap) != 500 else ())

    def key_without_spanning(self) -> tuple:
        """``key`` for results that do not depend on a window (a read's own decode, a dataset-wide calibration)."""
        return self.key()[:6] + self.key()[7:]

    def as_dict(self) -> dict:
        """The policy as provenance (JSON)."""
        return dict(min_footprints=self.browser_min_footprints, hide_uncalled=self.hide_uncalled,
                    min_fp_quality=self.min_fp_quality, include_duplicates=self.include_duplicates,
                    include_qcfail=self.include_qcfail, spanning=self.spanning,
                    signal_filters={k: v for k, v in self.signal_filters.items() if v},
                    quality_filters=self.quality_filters, max_terminal_gap=int(self.max_terminal_gap))

    def as_query(self) -> dict:
        """The policy as the browser's request query parameters (``SignalFilterMiddleware`` reads them back)."""
        import json
        q = dict(min_footprints=str(self.browser_min_footprints),
                 hide_uncalled='true' if self.hide_uncalled else 'false',
                 include_duplicates='true' if self.include_duplicates else 'false',
                 include_qcfail='true' if self.include_qcfail else 'false',
                 spanning='true' if self.spanning else 'false')
        if self.min_fp_quality:
            q['min_fp_quality'] = str(int(self.min_fp_quality))
        if int(self.max_terminal_gap) != 500:
            q['max_terminal_gap'] = str(int(self.max_terminal_gap))
        if any(self.signal):
            q['signal_filters'] = json.dumps({k: True for k, v in self.signal_filters.items() if v}, sort_keys=True)
        return q

    @property
    def active(self) -> bool:
        """Whether any filter differs from FiberHMM's defaults (every record of the file)."""
        return bool(self.hide_uncalled or self.min_footprints > 0 or self.min_fp_quality > 0
                    or not self.include_duplicates or not self.include_qcfail or self.spanning
                    or any(self.signal) or self.quality or self.max_terminal_gap > 0)

    @contextmanager
    def applied(self, state=None):
        """Re-enter this policy for code run inside (a worker thread, a later step of a job)."""
        from services.read_quality_filters import quality_filters_for_request
        from services.signal_evidence import (hide_uncalled_for_request, min_footprints_for_request,
                                              read_filters_for_request, read_policy_for_request,
                                              signal_filters_for_request, max_terminal_gap_for_request)
        with ExitStack() as stack:
            stack.enter_context(max_terminal_gap_for_request(self.max_terminal_gap))
            stack.enter_context(signal_filters_for_request(self.signal_filters))
            stack.enter_context(hide_uncalled_for_request(self.hide_uncalled))
            stack.enter_context(min_footprints_for_request(self.browser_min_footprints))
            stack.enter_context(read_filters_for_request(self.min_fp_quality, self.spanning))
            stack.enter_context(read_policy_for_request(self.include_duplicates, self.include_qcfail))
            stack.enter_context(quality_filters_for_request(self.quality_filters))
            yield self


def current_read_policy(state=None) -> ReadPolicy:
    return ReadPolicy.capture(state)


def analysis_policy_key(state=None) -> tuple:
    """Every read filter of the current request, for cache and job keys (``ReadPolicy.key``)."""
    return ReadPolicy.capture(state).key()


def workspace_read_settings_key(state) -> tuple:
    """Canonical workspace read-construction settings for cache, revision and scan keys:
    active quality filters (in display order), legacy-layer inference (enabled, nuc_min_size),
    and the read-end footprint cutoff."""
    from services.compact_read_loader import SHORT_TERMINAL_FOOTPRINT_BP, short_terminal_footprint_bp_for
    from services.read_quality_filters import active_quality_filters
    if state is None:
        return ((), True, 90, SHORT_TERMINAL_FOOTPRINT_BP)
    return (
        _quality_tuple(active_quality_filters(state)),
        bool(getattr(state, "infer_legacy_layers", True)),
        int(getattr(state, "legacy_nuc_min_size", 90)),
        short_terminal_footprint_bp_for(state),
    )


def workspace_read_settings_digest(state) -> Optional[str]:
    """Short stable hex digest of non-default workspace read settings, or None at defaults."""
    import hashlib
    from services.compact_read_loader import SHORT_TERMINAL_FOOTPRINT_BP
    key = workspace_read_settings_key(state)
    if key == ((), True, 90, SHORT_TERMINAL_FOOTPRINT_BP):
        return None
    return hashlib.sha1(repr(key).encode("utf-8")).hexdigest()[:12]


def policy_from_dict(value: Optional[dict]) -> Optional[ReadPolicy]:
    """A policy from its ``as_dict`` form (None when not given)."""
    if not isinstance(value, dict):
        return None
    from services.signal_evidence import FILTER_KEYS
    mf = int(value.get('min_footprints', 5))
    hide = bool(value.get('hide_uncalled', mf >= 0))
    sig = value.get('signal_filters') or {}
    return ReadPolicy(hide_uncalled=hide, min_footprints=max(0, mf), min_fp_quality=int(value.get('min_fp_quality') or 0),
                      include_duplicates=bool(value.get('include_duplicates')),
                      include_qcfail=bool(value.get('include_qcfail')), spanning=bool(value.get('spanning')),
                      signal=tuple(bool(sig.get(k)) for k in FILTER_KEYS),
                      quality=_quality_tuple(value.get('quality_filters')),
                      max_terminal_gap=max(0, int(value.get('max_terminal_gap', 500) if value.get('max_terminal_gap') is not None else 500)))
