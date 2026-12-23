"""The shared evidence policy of the Variants panel (FiberBrowser 3.2.1; CONTRACT §1 ``EvidencePolicy``).

One object, read by Find, Inspect › Reads, Genotype and Compare. Its defaults are today's per-source defaults, so
a request without a policy gives exactly what each source gives now:

- ``includePutative`` true: ``/api/sv/split`` and ``/api/variants/sv_linkage`` default ``include_putative`` to true,
  as the SVs tab's "Include putative carriers" box (SvTab.tsx: checked unless saved off);
- ``includeConflicting``, ``includeAmbiguous`` false: the same requests' defaults and boxes;
- ``includeDuplicates``, ``includeQcFail`` false: the read track's Show duplicates / Show QC-fail toggles
  (services/signal_evidence.py ``request_include_duplicates`` / ``request_include_qcfail``, default hidden), which
  native SV splits take as ``include_duplicates`` / ``include_qcfail`` and the lifted and graph paths read from the
  request.

Tiers (putative / conflicting / ambiguous) are native SV evidence levels; live-lift difference reads and graph path
carriage have none, so those flags do not apply there (``applies``). The TS type is ``EvidencePolicy`` in
``frontend/src/features/variants/variantIdentity.ts``.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

FIELDS = ("includePutative", "includeConflicting", "includeAmbiguous", "includeDuplicates", "includeQcFail")
SNAKE = {"includePutative": "include_putative", "includeConflicting": "include_conflicting",
         "includeAmbiguous": "include_ambiguous", "includeDuplicates": "include_duplicates",
         "includeQcFail": "include_qcfail"}
TIER_FIELDS = ("includePutative", "includeConflicting", "includeAmbiguous")
READ_FIELDS = ("includeDuplicates", "includeQcFail")


@dataclass(frozen=True)
class EvidencePolicy:
    includePutative: bool = True
    includeConflicting: bool = False
    includeAmbiguous: bool = False
    includeDuplicates: bool = False
    includeQcFail: bool = False

    def as_dict(self) -> dict:
        return asdict(self)

    def key(self) -> tuple:
        return tuple(getattr(self, f) for f in FIELDS)

    def sv_kwargs(self) -> dict:
        """The native SV split's keyword arguments (services/sv_endpoint.sv_split_payload)."""
        return {SNAKE[f]: getattr(self, f) for f in FIELDS}


DEFAULT_POLICY = EvidencePolicy()

#: which policy fields each source honours (the rest are reported as not applicable)
APPLIES = {"native": FIELDS, "lifted": READ_FIELDS, "graph": READ_FIELDS}


def parse_policy(raw) -> EvidencePolicy:
    """A policy from a request: camelCase (the TS type) or snake_case (the existing endpoints' names). Missing fields
    take their defaults; a non-boolean value or an unknown field is refused, never silently replaced."""
    if raw is None:
        return DEFAULT_POLICY
    if not isinstance(raw, dict):
        raise ValueError("policy must be an object")
    camel = {v: k for k, v in SNAKE.items()}
    values = {}
    for k, v in raw.items():
        name = k if k in FIELDS else camel.get(k)
        if name is None:
            raise ValueError(f"unknown policy field {k!r} (fields: {', '.join(FIELDS)})")
        if not isinstance(v, bool):
            raise ValueError(f"policy.{name} must be true or false")
        values[name] = v
    return EvidencePolicy(**values)


def applies(source: str) -> dict:
    """``{field: True/False}``: whether ``source`` (native / lifted / graph) honours each field."""
    on = APPLIES.get(source, ())
    return {f: f in on for f in FIELDS}
