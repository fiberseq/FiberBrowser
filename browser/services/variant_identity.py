"""Variant identity for the Variants panel (FiberBrowser 3.2.1): one ``variantKey`` per variant on the target genome,
and the rules that say two records of different sources are the same variant.

TS twin: ``browser/frontend/src/features/variants/variantIdentity.ts``. Both are held to one golden,
``tests/fixtures/variants/variant_identity_golden.json`` (tests/test_variant_identity.py and variantIdentity.test.ts).

**Records.** A record is one source's view of a variant on the target genome: ``{source, chrom, kind, start, end,
length, id}`` with zero-based, half-open coordinates. Sources: ``sv`` (an SV row cluster: ``t``/``ref``/``len``/``end``),
``diff`` (a live-lift difference: ``t_start``/``t_end``/``ref_bp``/``alt_bp``), ``graph`` (a graph insertion
``ins:<target>:<lo>-<hi>:<digest>``: the boundary is ``hi``, the target base after the slot) and ``snp`` (a SNP scan
row: ``pos``/``kind``/``length``). An insertion has an empty span (``start == end`` = its boundary).

**variantKey** = ``chrom|kind|boundary-or-span|length bucket``:

- ``chrom``: the canonical name (``3``/``chr3`` -> ``chr3``, ``MT``/``chrM`` -> ``chrM``; other contigs unchanged);
- ``kind``: ``snv``, ``mnv``, ``ins``, ``del``, ``rep`` (replacement), ``inv``, ``cpx`` (aligned bubble / complex) or
  ``unr`` (unresolved);
- ``boundary-or-span``: ``<start>`` for an insertion (its boundary), else ``<start>-<end>``. **One position convention
  for every source** (Codex audit 63 D-1): an insertion's boundary is the zero-based reference index of the first base
  *after* the inserted bases (a CIGAR ``I`` before reference base ``b`` is at ``b``). The SV row, lift differences and
  graph features give it as it is; a SNP id (a SNP scan's or a var layer's, VCF-like) names the *anchor* base before it,
  ``<anchor>:ins:...``, so ``from_snp`` puts the boundary at ``anchor + 1`` and keeps the id (and ``pos``) on its alias
  for allele lookups. Deletions are their deleted span ``[first deleted base, last + 1)`` in every source;
- ``length bucket``: the allele length (inserted bp for ``ins``, deleted bp for ``del``, the longer allele otherwise)
  exactly below 50 bp, else its bucket of ``2^(k/8)`` (about 9% wide), written ``<lo>-<hi>``;
- a SNV whose alleles are known (a SNP scan's call) adds them, unordered and upper-case: ``chr3|snv|7000-7001|1|A/G``
  (A/G and A/T at one base are two variants, so two keys);
- a small insertion (below 50 bp) whose inserted bases are known adds them: ``chr3|ins|7000|1|+T`` (``+T`` and ``+G``
  at one anchor are two variants). ``Y`` / ``R`` stand for C-or-T / A-or-G where DAF conversion leaves only the class
  (a SNP scan in DAF mode);
- a small insertion whose bases are unknown, under ``unknown_insertion="separate"`` (below: it is its own variant),
  adds its own scope, ``|@<dataset>`` (``|@<dataset>:<haplotype>`` for a lift difference of one haplotype; the source
  for a record of no dataset): ``chr3|ins|7000|1|@A``. The key is the record's own, whatever else is pooled (Codex r3:
  a key that gained ``|@A`` only when B joined the pool lost every saved focus);
- under ``unknown_insertion="match"`` a group joining an unknown-base insertion to a known one takes the known bases,
  whichever record represents it;
- two groups that would still share a key (a corner of ``match``) add ``|@<dataset>`` of their representative, and a
  number if that is not enough.

A key names a variant within one pool; a saved reference to a variant (the panel's focus, a tick) keeps its exact
aliases (source, dataset, id) and is resolved by them first, then by key (frontend inspectModel.ts resolveFindRow,
browser_client.py ``_resolve_find_row``).

The key names a variant; it is not how variants are matched (two observations of one insertion can sit a few bp
apart or straddle a bucket edge). Matching uses the rules below and a matched group takes one key, from its
representative record (``group_variants``).

**Matching** (``same_variant``), on one canonical chromosome and one kind:

- small variants (both records below ``sv_floor_bp``, default 50 bp = the SV row's default minimum length; Find passes
  its SV ``min_len``): exact identity, no tolerance. The same position (an insertion's boundary, else its span), the same
  allele length and, when both records know them, the same alleles. A deletion is its span (the deleted bases are the
  reference's); a SNV its two bases; an insertion its inserted bases (``inserted``: the SNP scan's consensus of the
  reads' inserted bases, a lift difference's ALT sequence, a var layer's VCF ALT). Where either insertion's bases are
  unknown (the reads disagree, the lift has no source FASTA) ``unknown_insertion`` decides: ``separate`` (default:
  identity is not claimed without the bases; each stays its own "not matched" row) or ``match`` (one anchor and length
  are one variant, the 3.2.1 V0 rule). A small record and an SV-scale one keep the geometric rules below (the SV's
  position is uncertain);
- SV-scale insertions (point anchors): boundaries at most ``d_match`` bp apart (``D_MATCH``, as the hub's Find matching,
  features/hub/matching.ts) and, with ``match_length`` (default on), the shorter allele at least ``min_allele_fraction``
  of the longer one (``allele_need``, rounded up, as services/graph_panel/carriers.py's native-read rule). This is the
  SV cluster <-> graph feature bridge on the target boundary plus allele length; the same rule joins SV <-> lift
  difference (``nativeDifference`` geometry) and graph <-> lift difference;
- every other SV-scale kind: reciprocal overlap of at least ``MIN_RECIPROCAL`` (50%) of each span (SNVs are their one base, so
  only the same base matches).

Records of one source in one dataset (and haplotype) are never merged with each other, and a group never holds two
different allele pairs or two different inserted sequences (not even through a record that knows none).

This sits beside the hub's identities (services/hub/variation_identity.py: exact allele and geometry ``var:`` ids,
which never claim equivalence and stay as they are); a variant key groups observations for the Variants panel only. A record that matches nothing stays its own
variant and is marked ``matched: False`` ("not matched").
"""
from __future__ import annotations

import math
import re
from typing import Iterable, Optional

D_MATCH = 20
MIN_RECIPROCAL = 0.5
MIN_ALLELE_FRACTION = 0.5     # services/graph_panel/carriers.py DEFAULTS["min_allele_fraction"]
EXACT_BELOW_BP = 50
BUCKETS_PER_DOUBLING = 8
SV_FLOOR_BP = 50              # services/sv_events.py SV_MIN_LEN_DEFAULT: below it a variant is matched exactly
SOURCE_RANK = {"sv": 0, "diff": 1, "graph": 2, "snp": 3}

UNKNOWN_INSERTION = ("separate", "match")

MATCH_DEFAULTS = {"d_match": D_MATCH, "min_allele_fraction": MIN_ALLELE_FRACTION, "min_reciprocal": MIN_RECIPROCAL,
                  "match_length": True, "sv_floor_bp": SV_FLOOR_BP, "unknown_insertion": "separate"}

KIND_ALIASES = {
    "snv": "snv", "snp": "snv", "mnv": "mnv",
    "i": "ins", "ins": "ins", "insertion": "ins",
    "d": "del", "del": "del", "deletion": "del",
    "rep": "rep", "replacement": "rep", "substitution": "rep",
    "inv": "inv", "inversion": "inv",
    "cpx": "cpx", "complex": "cpx", "aligned_bubble": "cpx",
    "unr": "unr", "unresolved": "unr", "no_correspondence": "unr",
}


def normalize_kind(kind) -> str:
    return KIND_ALIASES.get(str(kind or "").strip().lower(), "unr")


def canonical_chrom(name) -> str:
    s = str(name or "")
    core = s[3:] if s.lower().startswith("chr") else s
    if core.upper() in ("M", "MT"):
        return "chrM"
    if core.isdigit() or core.upper() in ("X", "Y"):
        return "chr" + core.upper()
    return s


def length_bucket(length) -> str:
    n = max(0, int(length or 0))
    if n < EXACT_BELOW_BP:
        return str(n)
    k = math.floor(math.log2(n) * BUCKETS_PER_DOUBLING)
    lo = math.ceil(2 ** (k / BUCKETS_PER_DOUBLING))
    hi = math.ceil(2 ** ((k + 1) / BUCKETS_PER_DOUBLING)) - 1
    return f"{max(lo, EXACT_BELOW_BP)}-{max(hi, lo)}"


def normalize_alleles(alleles) -> Optional[list]:
    """A SNV's two alleles as its identity: upper-case bases, sorted (major/minor order differs between datasets);
    None when they are not two plain bases (an indel's ``ref``/``+N`` labels say no more than its length)."""
    if not isinstance(alleles, (list, tuple)) or len(alleles) != 2:
        return None
    bases = [str(a or "").strip().upper() for a in alleles]
    if not all(b and set(b) <= set("ACGTN") for b in bases) or bases[0] == bases[1]:
        return None
    return sorted(bases)


_DAF_CLASS = str.maketrans({"C": "Y", "T": "Y", "A": "R", "G": "R"})


def normalize_inserted(seq, length=None) -> Optional[str]:
    """A small insertion's inserted bases as its identity: upper-case ``A C G T`` (``Y`` / ``R``: C-or-T / A-or-G, a
    DAF read's class), of the insertion's own length; None when unknown (N, another length, nothing)."""
    if not isinstance(seq, str):
        return None
    s = seq.strip().upper()
    if not s or not set(s) <= set("ACGTYR") or (length is not None and len(s) != int(length)):
        return None
    return s


def daf_class(seq: str) -> str:
    """Bases as DAF conversion leaves them comparable: C and T are Y, A and G are R."""
    return seq.translate(_DAF_CLASS)


def same_inserted(x: str, y: str) -> bool:
    """Two known inserted sequences are one allele: equal, or equal by DAF class when either is a class (Y / R)."""
    if "Y" in x or "R" in x or "Y" in y or "R" in y:
        return daf_class(x) == daf_class(y)
    return x == y


def variant_key(chrom, kind, start, end=None, length=None, alleles=None, inserted=None) -> str:
    kind = normalize_kind(kind)
    start = int(start)
    end = start if end is None else int(end)
    where = str(start) if kind == "ins" or end <= start else f"{start}-{end}"
    if length is None:
        length = 1 if kind == "snv" else max(0, end - start)
    pair = normalize_alleles(alleles) if kind in ("snv", "mnv") else None
    seq = normalize_inserted(inserted, length) if kind == "ins" and int(length) < EXACT_BELOW_BP else None
    return (f"{canonical_chrom(chrom)}|{kind}|{where}|{length_bucket(length)}" + (f"|{'/'.join(pair)}" if pair else "")
            + (f"|+{seq}" if seq else ""))


# ── SNP ids (one decoder: services, the Python client and frontend variantIdentity.ts parseSnpId) ─────────────────

SNP_ID_KINDS = ("snv", "ins", "del")
_SNV_LABEL = re.compile(r"^(?:[ACGTN]+|REF|ALT\d*)$")
_POS = re.compile(r"^[0-9]{1,12}$")
# The decoder's bounds (one in every decoder: TS variantIdentity.ts, browser_client.py): a position on any contig
# (under 2^32) and a small indel's length.
MAX_SNP_POS = 2 ** 32
MAX_SNP_INDEL = 100_000
_INDEL_LABEL = re.compile(r"^[+-][1-9]\d*$")


def parse_snp_id(sid) -> dict:
    """A SNP id (``<pos>:<kind>:<a1>/<a2>[:<bases>]``: a SNP scan's call, services/snp_scan.py, or a FiberHMM var layer's
    site, services/fiberhmm_variant_layers.py) as one canonical decode, or ValueError when it is not one.

    ``pos`` is the zero-based reference position the id names: a SNV's base, a deletion's first deleted base, an
    insertion's *anchor* (the base before it; its boundary is ``pos + 1``, ``boundary``). ``a1``/``a2`` are the major and
    minor alleles (a SNV's bases, or ``REF``/``ALT`` for a layer site without bases; an indel's ``ref`` and ``+N`` / ``-N``
    in either order: the event can be the major allele). ``alt`` is the event allele of an indel (whichever side it is
    on, Codex audit 63 D-10), None for a SNV (the id does not say which base is the reference's). ``length`` is an
    indel's length (1 for a SNV), ``inserted`` an insertion's known bases (``:<bases>``, as many as its length)."""
    text = str(sid if sid is not None else "")
    parts = text.split(":")
    if len(parts) not in (3, 4) or not _POS.match(parts[0]):
        raise ValueError(f"not a SNP id: {text!r} (expected '<pos>:<kind>:<allele>/<allele>')")
    pos, kind = int(parts[0]), parts[1]
    if pos >= MAX_SNP_POS:
        raise ValueError(f"not a SNP id: {text!r} (position past {MAX_SNP_POS:,})")
    if kind not in SNP_ID_KINDS:
        raise ValueError(f"not a SNP id: {text!r} (kind must be one of {', '.join(SNP_ID_KINDS)})")
    pair = parts[2].split("/")
    if len(pair) != 2 or not all(pair):
        raise ValueError(f"not a SNP id: {text!r} (two alleles, '<a1>/<a2>')")
    a1, a2 = pair
    alt, length = None, 1
    if kind == "snv":
        if not (_SNV_LABEL.match(a1) and _SNV_LABEL.match(a2)) or a1 == a2:
            raise ValueError(f"not a SNP id: {text!r} (a SNV's alleles are two different bases)")
        bases = set(a1 + a2) <= set("ACGTN")
        if bases and len(a1) != len(a2):
            raise ValueError(f"not a SNP id: {text!r} (a substitution's alleles are as long as each other)")
        if bases:
            length = len(a1)    # (a layer's multi-base substitution: one length)
    else:
        labels = [a for a in (a1, a2) if a != "ref"]
        sign = "+" if kind == "ins" else "-"
        if len(labels) != 1 or not _INDEL_LABEL.match(labels[0]) or labels[0][0] != sign:
            raise ValueError(f"not a SNP id: {text!r} (an {'insertion' if kind == 'ins' else 'deletion'}'s alleles are "
                             f"'ref' and '{sign}<length>')")
        alt, length = labels[0], int(labels[0][1:])
        if length > MAX_SNP_INDEL:
            raise ValueError(f"not a SNP id: {text!r} (an indel of at most {MAX_SNP_INDEL:,} bp)")
    inserted = None
    if len(parts) == 4:
        inserted = parts[3].strip().upper()
        if kind != "ins" or not inserted or not set(inserted) <= set("ACGTYR") or len(inserted) != length:
            raise ValueError(f"not a SNP id: {text!r} (only an insertion carries bases, as many as its length)")
    return {"id": text, "pos": pos, "kind": kind, "alleles": [a1, a2], "alt": alt, "length": length,
            "inserted": inserted, "boundary": pos + 1 if kind == "ins" else pos}


def snp_ids_compatible(a: dict, b: dict) -> bool:
    """Whether a requested SNP id ``a`` can be answered by a call or site ``b`` (both decoded, ``parse_snp_id``): the
    same position, kind and length, and alleles that do not contradict (two SNVs' bases, when both name bases). An
    insertion request with known bases needs a call of the same bases: a site whose bases are unknown never stands for
    a known allele (audit 63 Codex m1 #8), while a 3.2.0 insertion id (no bases) is answered by one that knows them. A
    layer site's ``REF``/``ALT`` labels contradict no SNV pair (Codex audit 63 D-5: never another kind or length at the
    position)."""
    if (a["pos"], a["kind"], a["length"]) != (b["pos"], b["kind"], b["length"]):
        return False
    if a["kind"] == "snv":
        pa, pb = normalize_alleles(a["alleles"]), normalize_alleles(b["alleles"])
        return pa is None or pb is None or pa == pb
    if a["kind"] == "ins" and a["inserted"]:
        return bool(b["inserted"]) and same_inserted(a["inserted"], b["inserted"])
    return True


def record_key(rec: dict) -> str:
    return variant_key(rec["chrom"], rec["kind"], rec["start"], rec["end"], rec.get("length"), rec.get("alleles"),
                       rec.get("inserted"))


def key_scope(rec: dict) -> str:
    """A record's own scope in a key: its dataset (and haplotype), else its source."""
    scope = str(rec.get("dataset") or rec.get("source") or "")
    return f"{scope}:{rec['hap']}" if rec.get("hap") else scope


def group_key(rep: dict, members: list, options: Optional[dict] = None) -> str:
    """A group's key from its representative ``rep``: ``record_key``, with the group's known inserted bases (a group of
    ``unknown_insertion="match"`` joining unknown and known ones) and, for a small insertion of unknown bases kept
    apart (``separate``), its own scope ``|@<dataset>``. Never depends on records outside the group."""
    o = normalize_match_options(options) if options is not None else MATCH_DEFAULTS
    kind = normalize_kind(rep["kind"])
    seq = _inserted_of(rep)
    if kind == "ins" and seq is None:
        known = {s for s in (_inserted_of(m) for m in members) if s}
        seq = next(iter(known)) if len(known) == 1 else None
    pair = normalize_alleles(rep.get("alleles")) if kind in ("snv", "mnv") else None
    alt = None
    if kind in ("snv", "mnv") and pair is None:
        # (Codex audit 63 D-3: a representative of unknown alleles, e.g. a lift SNV without its bases, takes the group's
        # one known pair: group_variants never joins two.)
        known = {tuple(p) for p in (normalize_alleles(m.get("alleles")) for m in members) if p}
        pair = list(next(iter(known))) if len(known) == 1 else None
        if pair is None:
            # ... else the group's one known ALT (m1 #12): MAT >C and PAT >G at one base are two keys
            alts = {a for a in (_alt_of(m) for m in members) if a}
            alt = next(iter(alts)) if len(alts) == 1 else None
    key = variant_key(rep["chrom"], kind, rep["start"], rep["end"], rep.get("length"), pair, seq)
    if alt:
        key += f"|>{alt}"
    if kind == "ins" and seq is None and o["unknown_insertion"] == "separate" and _small(rep, kind, o):
        key += f"|@{key_scope(rep)}"
    return key


def _inserted_of(rec: dict) -> Optional[str]:
    if normalize_kind(rec.get("kind")) != "ins":
        return None
    return normalize_inserted(rec.get("inserted"), _allele_len(rec, "ins"))


# ── Records from each source ────────────────────────────────────────────────

def from_sv_cluster(c: dict, chrom: str, dataset_id: Optional[str] = None) -> dict:
    """An SV row cluster (``/api/variants/svs``: ``t``, ``ref``, ``len``, ``end``)."""
    t = str(c.get("t") or "")
    ref = int(c["ref"])
    if t == "I":
        start, end, length = ref, ref, int(c.get("alt_len") or c["len"])
    else:
        end = int(c.get("end") if c.get("end") is not None else ref + int(c["len"]))
        start, length = ref, max(0, end - ref)
    return {"source": "sv", "dataset": dataset_id, "chrom": chrom, "kind": "ins" if t == "I" else "del",
            "start": start, "end": end, "length": length, "id": c.get("id") or f"{t}:{ref}:{c['len']}",
            "alias": {"datasetId": dataset_id, "t": t, "ref": ref, "len": int(c["len"])}}


def from_lift_difference(d: dict, chrom: str, dataset_id: Optional[str] = None, lift_key: Optional[str] = None) -> dict:
    """A live-lift difference (``/api/lift/differences`` item: ``kind``, ``t_start``, ``t_end``, ``ref_bp``, ``alt_bp``)."""
    kind = normalize_kind(d.get("kind"))
    start, end = int(d["t_start"]), int(d["t_end"])
    ref_bp, alt_bp = int(d.get("ref_bp") or 0), int(d.get("alt_bp") or 0)
    length = alt_bp if kind == "ins" else ref_bp if kind == "del" else max(ref_bp, alt_bp, 1)
    rec = {"source": "diff", "dataset": dataset_id, "chrom": chrom, "kind": kind, "start": start, "end": end,
           "length": length, "id": d.get("id"), "hap": d.get("hap_label") or d.get("hap"),
           "alias": {"datasetId": dataset_id, "hap": d.get("hap_label") or d.get("hap"), "id": d.get("id"),
                     "lift_key": lift_key}}
    # A small insertion's bases: the difference's ALT sequence when the lift has it whole (its source FASTA).
    seq = (normalize_inserted(d.get("alt"), length)
           if kind == "ins" and length < EXACT_BELOW_BP and d.get("alt_sequence_status", "available") == "available" else None)
    if seq:
        rec["inserted"] = seq
    # A substitution's alleles (Codex audit 63 D-3): the target's bases (``grch38``) and the ALT, when the lift has both
    # whole and each spans the substitution: A>C and A>G at one base are two variants.
    if kind in ("snv", "mnv") and d.get("alt_sequence_status", "available") == "available" \
            and d.get("ref_sequence_status", "available") == "available":
        ref_seq, alt_seq = d.get("grch38"), d.get("alt")
        span = end - start
        if isinstance(ref_seq, str) and isinstance(alt_seq, str) and len(ref_seq) == len(alt_seq) == span:
            pair = normalize_alleles([ref_seq, alt_seq])
            if pair:
                rec["alleles"] = pair
                rec["alias"] = dict(rec["alias"], ref=ref_seq.upper(), alt=alt_seq.upper())
    # Only the ALT known (no target FASTA): it still tells C from G at one base (audit 63 Codex m1 #12).
    if kind in ("snv", "mnv") and "alleles" not in rec and d.get("alt_sequence_status", "available") == "available":
        alt_seq = d.get("alt")
        if isinstance(alt_seq, str) and len(alt_seq) == end - start and set(alt_seq.upper()) <= set("ACGT"):
            rec["alt_bases"] = alt_seq.upper()
            rec["alias"] = dict(rec["alias"], alt=alt_seq.upper())
    return rec


def _alt_of(rec: dict) -> Optional[str]:
    """A substitution's ALT bases when they are all that is known of its alleles (a lift SNV without its target bases)."""
    if normalize_kind(rec.get("kind")) not in ("snv", "mnv") or normalize_alleles(rec.get("alleles")):
        return None
    x = rec.get("alt_bases")
    return str(x).upper() if x else None


def _alt_fits(alts: set, pairs: set) -> bool:
    """Known ALTs and known pairs that can be one substitution: one ALT at most, inside every pair."""
    return len(alts) <= 1 and all(a in pair for a in alts for pair in pairs)


def from_graph_feature(f: dict, chrom: Optional[str] = None) -> dict:
    """A graph insertion (``/api/graph/features``: ``id``, ``contig``, ``lo``, ``hi``, ``bp``); the boundary is ``hi``."""
    hi = int(f["hi"])
    return {"source": "graph", "dataset": None, "chrom": chrom or f.get("contig") or f.get("target"), "kind": "ins",
            "start": hi, "end": hi, "length": int(f.get("bp") or 0), "id": f.get("id"),
            "alias": {"id": f.get("id"), "target": f.get("target"), "revisions": f.get("revisions")}}


def from_snp(s: dict, chrom: str, dataset_id: Optional[str] = None, scan_key: Optional[str] = None) -> dict:
    """A SNP scan row (``/api/variants/snps``: ``id``, ``pos``, ``kind`` snv/ins/del, ``length``)."""
    kind = normalize_kind(s.get("kind") or "snv")
    pos = int(s["pos"])
    length = int(s.get("length") or 1)
    # An insertion's boundary is the base after its anchor (the id's ``pos``; one convention with SV, lift and graph
    # records, Codex audit 63 D-1); the alias keeps the id's own position for allele lookups and hub states.
    start, end = (pos + 1, pos + 1) if kind == "ins" else (pos, pos + (length if kind == "del" else 1))
    rec = {"source": "snp", "dataset": dataset_id, "chrom": chrom, "kind": kind, "start": start, "end": end,
           "length": length, "id": s.get("id"),
           "alias": {"datasetId": dataset_id, "scan_key": scan_key, "id": s.get("id"), "pos": pos}}
    pair = normalize_alleles(s.get("alleles")) if kind in ("snv", "mnv") else None
    if pair:
        rec["alleles"] = pair
    seq = normalize_inserted(s.get("inserted"), length) if kind == "ins" else None
    if seq:
        rec["inserted"] = seq
    return rec


# ── Matching ────────────────────────────────────────────────────────────────

def allele_need(allele_bp: int, fraction: float) -> int:
    """The bp an allele must reach to be ``fraction`` of ``allele_bp``, rounded up (carriers.py's rule)."""
    return max(1, math.ceil(fraction * allele_bp - 1e-9))


def lengths_agree(a: int, b: int, fraction: float = MIN_ALLELE_FRACTION) -> bool:
    lo, hi = sorted((max(0, int(a or 0)), max(0, int(b or 0))))
    if hi == 0:
        return True
    return lo >= allele_need(hi, fraction)


def _reciprocal(a0, a1, b0, b1, frac) -> bool:
    ov = min(a1, b1) - max(a0, b0)
    return ov > 0 and ov >= frac * (a1 - a0) and ov >= frac * (b1 - b0)


def normalize_match_options(raw=None) -> dict:
    o = dict(MATCH_DEFAULTS)
    for k, v in (raw or {}).items():
        if k not in MATCH_DEFAULTS:
            raise ValueError(f"unknown match option {k!r} (options: {', '.join(sorted(MATCH_DEFAULTS))})")
        if k == "match_length":
            if not isinstance(v, bool):
                raise ValueError("match_length must be true or false")
        elif k == "d_match":
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 5000:
                raise ValueError("d_match must be an integer in 0-5000")
        elif k == "sv_floor_bp":
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 1_000_000:
                raise ValueError("sv_floor_bp must be an integer in 0-1000000")
        elif k == "unknown_insertion":
            if v not in UNKNOWN_INSERTION:
                raise ValueError(f"unknown_insertion must be one of {', '.join(UNKNOWN_INSERTION)}")
        elif not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 < v <= 1:
            raise ValueError(f"{k} must be in (0, 1]")
        o[k] = v
    return o


def same_variant(a: dict, b: dict, options: Optional[dict] = None) -> bool:
    o = normalize_match_options(options) if options is not None else MATCH_DEFAULTS
    if canonical_chrom(a["chrom"]) != canonical_chrom(b["chrom"]):
        return False
    ka, kb = normalize_kind(a["kind"]), normalize_kind(b["kind"])
    if ka != kb:
        return False
    if a.get("source") == b.get("source") and a.get("dataset") == b.get("dataset") and a.get("hap") == b.get("hap"):
        return False   # one source reports each variant once per dataset (and haplotype)
    a0, a1, b0, b1 = int(a["start"]), int(a["end"]), int(b["start"]), int(b["end"])
    if _small(a, ka, o) and _small(b, kb, o):
        # below the SV floor: the variant is its position, allele length and (when both know them) alleles
        if (a0, a1) != (b0, b1) or _allele_len(a, ka) != _allele_len(b, kb):
            return False
        if ka == "ins":
            x, y = _inserted_of(a), _inserted_of(b)
            if x is None or y is None:
                return o["unknown_insertion"] == "match"
            return same_inserted(x, y)
        if not _alleles_agree(a.get("alleles"), b.get("alleles")):
            return False
        alts = {x for x in (_alt_of(a), _alt_of(b)) if x}
        pairs = {tuple(p) for p in (normalize_alleles(a.get("alleles")), normalize_alleles(b.get("alleles"))) if p}
        return _alt_fits(alts, pairs)
    if ka == "ins" or (a1 <= a0 and b1 <= b0):
        if abs(a0 - b0) > o["d_match"]:
            return False
        return not o["match_length"] or lengths_agree(a.get("length"), b.get("length"), o["min_allele_fraction"])
    if a1 <= a0 or b1 <= b0:
        return False
    return _reciprocal(a0, a1, b0, b1, o["min_reciprocal"])


def _allele_len(rec: dict, kind: str) -> int:
    if rec.get("length") is not None:
        return max(0, int(rec["length"]))
    return 1 if kind == "snv" else max(0, int(rec["end"]) - int(rec["start"]))


def _small(rec: dict, kind: str, o: dict) -> bool:
    return _allele_len(rec, kind) < o["sv_floor_bp"]


def _alleles_agree(x, y) -> bool:
    px, py = normalize_alleles(x), normalize_alleles(y)
    return px is None or py is None or px == py


def _rep_order(rec: dict) -> tuple:
    return (SOURCE_RANK.get(rec.get("source"), 9), int(rec["start"]), int(rec["end"]), int(rec.get("length") or 0),
            str(rec.get("dataset") or ""), str(rec.get("id") or ""))


def _signature(rec: dict) -> tuple:
    return (rec.get("source"), rec.get("dataset"), rec.get("hap"))


def group_variants(records: Iterable[dict], options: Optional[dict] = None) -> list[dict]:
    """Records joined into variants: ``[{variantKey, kind, chrom, start, end, length, matched, records}]``.

    Single linkage over ``same_variant`` (records sorted first, so the result does not depend on input order), never
    joining two records of one source in one dataset and haplotype into one variant (not even through a third); each
    group's key is its representative's (the first by source rank sv < diff < graph < snp, then position, length,
    dataset and id). A group of one record is ``matched: False`` (not matched)."""
    o = normalize_match_options(options)
    recs = sorted(records, key=_rep_order)
    parent = list(range(len(recs)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    sigs = [{_signature(r)} for r in recs]
    pairs = [{tuple(p)} if (p := normalize_alleles(r.get("alleles"))) else set() for r in recs]
    seqs = [{s} if (s := _inserted_of(r)) else set() for r in recs]
    alts = [{x} if (x := _alt_of(r)) else set() for r in recs]
    for i in range(len(recs)):
        for j in range(i + 1, len(recs)):
            if same_variant(recs[i], recs[j], o):
                ri, rj = find(i), find(j)
                # never two records of one source in one dataset (and haplotype) in one variant, even through a third,
                # nor two different allele pairs (A/G and A/T joined through a record that knows none), nor two
                # different inserted sequences (+T and +G joined through an insertion of unknown bases)
                if (ri != rj and not (sigs[ri] & sigs[rj]) and not (pairs[ri] and pairs[rj] and pairs[ri] != pairs[rj])
                        and all(same_inserted(x, y) for x in seqs[ri] for y in seqs[rj])
                        and _alt_fits(alts[ri] | alts[rj], pairs[ri] | pairs[rj])):
                    lo, hi = min(ri, rj), max(ri, rj)
                    parent[hi] = lo
                    sigs[lo] |= sigs[hi]
                    pairs[lo] |= pairs[hi]
                    seqs[lo] |= seqs[hi]
                    alts[lo] |= alts[hi]
    groups: dict = {}
    for i in range(len(recs)):
        groups.setdefault(find(i), []).append(recs[i])
    out = []
    for members in groups.values():
        rep = members[0]
        out.append({"variantKey": group_key(rep, members, o), "kind": normalize_kind(rep["kind"]), "chrom": canonical_chrom(rep["chrom"]),
                    "start": int(rep["start"]), "end": int(rep["end"]), "length": int(rep.get("length") or 0),
                    "matched": len(members) > 1,
                    "records": members})
    # Two variants never share a key (a corner of unknown_insertion="match"): each adds its representative's dataset
    # (or source), and a number if that is not enough.
    seen: dict = {}
    for g in out:
        seen[g["variantKey"]] = seen.get(g["variantKey"], 0) + 1
    taken = {k for k, n in seen.items() if n == 1}
    for g in sorted((g for g in out if seen[g["variantKey"]] > 1), key=lambda g: _rep_order(g["records"][0])):
        base = f"{g['variantKey']}|@{g['records'][0].get('dataset') or g['records'][0].get('source')}"
        key, n = base, 2
        while key in taken:
            key, n = f"{base}#{n}", n + 1
        taken.add(key)
        g["variantKey"] = key
    out.sort(key=lambda g: (g["chrom"], g["start"], g["end"], g["kind"], g["variantKey"]))
    return out
