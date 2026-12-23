"""One reference contract between the page and the server (audit 63 e8).

The server's active reference is its assembly (``current_genome``) and its sequence identity (the FASTA's path and a
token of its size and modification time). A request that reads reference bases for the page's coordinates (a capture
FASTA, the sequence track) or writes the page's session names the reference the page shows in the
``X-FiberBrowser-Reference`` header; the server refuses it (409 ``reference_mismatch``, naming its own reference) when
that is not the active one. The page then takes the server's reference (utils/referenceContract.ts). Nothing is
checked without the header (Python, headless and notebook clients always read the server's own reference).
"""
from __future__ import annotations

import hashlib
import json
from typing import Optional

from fastapi import HTTPException

HEADER = "x-fiberbrowser-reference"


def snapshot_reference_fields_locked(state) -> tuple[Optional[str], Optional[str], object]:
    """Pure O(1) in-memory snapshot of active reference fields (zero os.stat / disk I/O) (R8-M01)."""
    fasta_obj = getattr(state, "fasta", None)
    fasta_path = getattr(state, "fasta_path", None) if fasta_obj is not None else None
    assembly = getattr(state, "current_genome", None) or None
    return (assembly, fasta_path or None, fasta_obj)


def active_reference_from_snapshot(assembly: Optional[str], fasta_path: Optional[str], fasta_obj: object) -> dict:
    """Compute ``{assembly, fasta, sequence}`` strictly outside ``state_lock`` from an in-memory snapshot (R8-M01)."""
    from services.sv_alleles import reference_key
    token = None
    if fasta_path:
        ident = reference_key(fasta_obj or fasta_path)
        ident = (_same_path(ident[0]) if isinstance(ident[0], str) else ident[0], *ident[1:])
        token = hashlib.sha1(repr(ident).encode("utf-8")).hexdigest()[:16]
    return {"assembly": assembly or None, "fasta": fasta_path or None, "sequence": token}


def active_reference(state) -> dict:
    """``{assembly, fasta, sequence}``: the assembly id (None for a FASTA without one), the FASTA path (None without
    one) and the sequence identity token (None without a FASTA)."""
    assembly, fasta_path, fasta_obj = snapshot_reference_fields_locked(state)
    return active_reference_from_snapshot(assembly, fasta_path, fasta_obj)


def mismatch(claimed: dict, active: dict) -> Optional[str]:
    """Why the page's reference is not the active one, or None. The page's assembly must be the active one (both
    None: a FASTA without an assembly); a FASTA path or a sequence token it names must be the active one too."""
    if (claimed.get("assembly") or None) != active["assembly"]:
        return (f"the request names {claimed.get('assembly') or 'a custom FASTA'}, the server has "
                f"{active['assembly'] or 'a custom FASTA'} loaded")
    if claimed.get("sequence"):
        # The sequence token names the FASTA's content: it decides (a public server shows the page its FASTA's file
        # name only, so the path the page holds is not the server's).
        if claimed["sequence"] != active["sequence"]:
            return "the server's reference sequence changed since the page read it"
        return None
    if claimed.get("fasta") and not _same_fasta(str(claimed["fasta"]), active["fasta"]):
        return f"the request names {claimed['fasta']}, the server has {active['fasta'] or 'no FASTA'} loaded"
    return None


def _same_fasta(claimed: str, active) -> bool:
    """The page's FASTA is the active one: the same file, or on a public server (its redacted path) its file name."""
    import os
    if not active:
        return False
    if _same_path(claimed) == _same_path(active):
        return True
    # Only where the server shows the page that name and no more (a public server's redaction): elsewhere two
    # projects' ref.fa are different references (audit 63 e9).
    from services.runtime import get_public_mode
    return (get_public_mode() and os.sep not in claimed and "/" not in claimed
            and claimed == os.path.basename(str(active)))


def _same_path(path) -> Optional[str]:
    import os
    if not path:
        return None
    try:
        return os.path.realpath(os.path.expanduser(str(path)))
    except (OSError, ValueError):
        return str(path)


def require_active_reference_from_snapshot(
    request,
    assembly: Optional[str],
    fasta_path: Optional[str],
    fasta_obj: object,
) -> None:
    """Refuse (409) a request whose ``X-FiberBrowser-Reference`` mismatches a pre-captured snapshot (zero lock I/O)."""
    if request is None:
        return
    raw = request.headers.get(HEADER)
    if not raw:
        return
    try:
        # The page percent-encodes the JSON (a header carries Latin-1 only; a FASTA path may not be).
        from urllib.parse import unquote
        claimed = json.loads(unquote(raw) if raw.lstrip().startswith("%7B") else raw)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{HEADER} is not JSON")
    if not isinstance(claimed, dict):
        raise HTTPException(status_code=400, detail=f"{HEADER} is not an object")
    active = active_reference_from_snapshot(assembly, fasta_path, fasta_obj)
    why = mismatch(claimed, active)
    if why:
        raise HTTPException(status_code=409, detail={
            "code": "reference_mismatch", "message": f"Refused: {why}. The page now takes the server's reference.",
            "reference": active})


def require_active_reference(request, state) -> None:
    """Refuse (409) a request whose ``X-FiberBrowser-Reference`` names another reference than the active one."""
    assembly, fasta_path, fasta_obj = snapshot_reference_fields_locked(state)
    require_active_reference_from_snapshot(request, assembly, fasta_path, fasta_obj)
