"""Portable browser scans (D10): at most 25 MiB total uncompressed per session."""
from __future__ import annotations
import base64
import copy
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import tempfile
import unicodedata
import zipfile

EMBED_LIMIT = 25 * 1024 * 1024
MAX_FILES = 10000


def snapshot_opened_scans(state) -> dict[str, dict]:
    """Capture an in-memory snapshot of currently opened Hub scans without touching the filesystem."""
    from .registry import list_scans
    out: dict[str, dict] = {}
    for s in list_scans(state):
        out[str(s.path)] = {
            'path': s.path,
            'scan_id': s.scan_id,
            'source': s.source,
            'manifest': copy.deepcopy(s.manifest),
            'manifest_digest': s.manifest_digest,
        }
    return out


def export_scans_from_snapshot(opened: dict[str, dict], frontend):
    """Export cache-backed Hub scans from a previously captured scan snapshot (safe to call off-lock)."""
    saved = copy.deepcopy(frontend) if isinstance(frontend, dict) else {}
    hub = saved.get('featureHub')
    raw_refs = hub.get('scans') if isinstance(hub, dict) else None
    refs = raw_refs if isinstance(raw_refs, list) else []
    bundles, used = [], 0
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        raw_path = ref.get('path')
        if not isinstance(raw_path, str) or not raw_path:
            continue
        scan = opened.get(raw_path)
        if scan is None or scan.get('source') != 'cache':
            continue
        scan_path = Path(scan['path'])
        files, size, unsafe = [], 0, False
        for p in scan_path.rglob('*'):
            if p.is_symlink():
                unsafe = True
                break
            if p.is_file():
                size += p.stat().st_size
                files.append(p)
                if size + used > EMBED_LIMIT or len(files) > MAX_FILES:
                    break
        ref['embedding'] = 'reference'
        if unsafe or size + used > EMBED_LIMIT or len(files) > MAX_FILES:
            ref['rescanPrompt'] = 'Browser scan saved by reference; locate its directory or re-scan if unavailable.'
            continue
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            for p in sorted(files):
                rel = p.relative_to(scan_path).as_posix()
                if rel == 'manifest.json':
                    manifest = dict(scan['manifest'], browser_set_identity=scan['manifest'].get('browser_set_identity') or f'cache:{scan_path}')
                    archive.writestr(rel, json.dumps(manifest))
                    from .registry import _digest
                    ref['manifestDigest'] = _digest(manifest, 32)
                else:
                    archive.write(p, rel)
        raw = data.getvalue()
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            size = sum(entry.file_size for entry in archive.infolist())
        if used + size > EMBED_LIMIT:
            ref['manifestDigest'] = scan.get('manifest_digest')
            ref['rescanPrompt'] = 'Browser scan saved by reference; locate its directory or re-scan if unavailable.'
            continue
        bundles.append(dict(scanId=scan['scan_id'], path=str(scan_path), size=size,
                            sha256=hashlib.sha256(raw).hexdigest(), archive=base64.b64encode(raw).decode('ascii')))
        ref['embedding'] = 'embedded'
        ref.pop('rescanPrompt', None)
        used += size
    return saved, bundles


def export_scans(state, frontend):
    return export_scans_from_snapshot(snapshot_opened_scans(state), frontend)


def _canonical_zip_member_path(filename: str) -> str:
    """Return a canonical collision-free relative POSIX path for a ZIP entry, or raise ValueError."""
    if not isinstance(filename, str) or not filename or '\\' in filename or ':' in filename or '\x00' in filename:
        raise ValueError('Unsafe scan archive member')
    if filename.startswith('/'):
        raise ValueError('Unsafe scan archive member')
    raw_parts = filename.rstrip('/').split('/')
    parts: list[str] = []
    for seg in raw_parts:
        if seg in ('', '.'):
            continue
        if seg == '..':
            raise ValueError('Unsafe scan archive member')
        parts.append(seg)
    if not parts:
        raise ValueError('Unsafe scan archive member')
    return '/'.join(parts)


def _fs_equiv_key(cpath: str) -> str:
    """Normalization- and case-folded path key catching NFC/NFD and case collisions (R8-H10, R9-M03)."""
    return unicodedata.normalize('NFC', cpath).casefold()


def validate_scan_archive_bundle(bundle, *, used_bytes: int = 0) -> tuple[bytes, int, dict]:
    """Validate an embedded Hub scan archive and its ``manifest.json`` without touching disk.

    Enforces canonical collision-free extraction names, full-member stream decompression &
    CRC-32 verification under size/entry/path/symlink limits, SHA-256 integrity,
    ``fiberhmm.scan.v1`` manifest schema, and presence of every declared output table/annotated
    BAM and companion index.
    """
    from .registry import SCHEMA

    if not isinstance(bundle, dict):
        raise ValueError('Scan archive bundle is not an object')
    text = bundle.get('archive', '')
    if not isinstance(text, str) or not text or len(text) > (EMBED_LIMIT * 2):
        raise ValueError('Scan archive exceeds the session limit or is empty')
    expected_sha = bundle.get('sha256')
    if not isinstance(expected_sha, str) or not expected_sha:
        raise ValueError('Scan archive is missing sha256 checksum')
    raw = base64.b64decode(text, validate=True)
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError('Scan archive checksum mismatch')

    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_FILES:
            raise ValueError('Scan archive exceeds the session file count limit')
        declared_size = sum(e.file_size for e in entries)
        if used_bytes + declared_size > EMBED_LIMIT:
            raise ValueError('Scan archive exceeds the session size limit')

        canonical_files: dict[str, zipfile.ZipInfo] = {}
        canonical_files_folded: dict[str, str] = {}
        canonical_dirs: set[str] = set()
        canonical_dirs_folded: dict[str, str] = {}
        actual_total_bytes = 0
        manifest_bytes: bytes | None = None

        for e in entries:
            if (e.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError('Unsafe scan archive symlink member')
            if e.is_dir():
                # Reject directory members carrying non-empty payloads or corrupt/non-zero CRCs (R8-H10).
                if e.file_size != 0 or e.compress_size != 0 or e.CRC != 0:
                    raise ValueError(f'Scan archive directory entry {e.filename!r} has non-empty payload or invalid CRC')
                with archive.open(e, 'r') as dir_fh:
                    if dir_fh.read(1):
                        raise ValueError(f'Scan archive directory entry {e.filename!r} has non-empty stream payload')
                raw_no_slash = e.filename.rstrip('/')
                if raw_no_slash and raw_no_slash != '.':
                    cdir = _canonical_zip_member_path(e.filename)
                    cdir_fold = _fs_equiv_key(cdir)
                    if cdir in canonical_files or cdir_fold in canonical_files_folded:
                        raise ValueError('Scan archive directory collides with file entry')
                    canonical_dirs.add(cdir)
                    canonical_dirs_folded.setdefault(cdir_fold, cdir)
                continue
            cname = _canonical_zip_member_path(e.filename)
            cname_fold = _fs_equiv_key(cname)
            if (
                cname in canonical_files
                or cname_fold in canonical_files_folded
                or cname in canonical_dirs
                or cname_fold in canonical_dirs_folded
            ):
                raise ValueError(f'Scan archive repeats canonical, Unicode-equivalent, or case-equivalent entry {cname!r}')
            # Reject file/directory prefix collisions (normalization- & case-insensitively) (R8-H10, R9-M03).
            parent_parts = cname_fold.split('/')[:-1]
            for i in range(1, len(parent_parts) + 1):
                if '/'.join(parent_parts[:i]) in canonical_files_folded:
                    raise ValueError('Scan archive member path collides with a file prefix')
            canonical_files[cname] = e
            canonical_files_folded[cname_fold] = cname
            # Stream-read EVERY member to verify actual expanded bytes AND ZIP CRC-32 (H07, R8-H10).
            chunks = [] if cname == 'manifest.json' else None
            with archive.open(e, 'r') as member_fh:
                while True:
                    chunk = member_fh.read(65536)
                    if not chunk:
                        break
                    actual_total_bytes += len(chunk)
                    if used_bytes + actual_total_bytes > EMBED_LIMIT:
                        raise ValueError('Scan archive expanded size exceeds the session limit')
                    if chunks is not None:
                        chunks.append(chunk)
            if chunks is not None:
                manifest_bytes = b''.join(chunks)

        # Also check no directory entry collides (case-insensitively) with a file added earlier or later.
        for cdir_fold in canonical_dirs_folded:
            if cdir_fold in canonical_files_folded:
                raise ValueError('Scan archive directory collides with file entry')
        for cname_fold in canonical_files_folded:
            parent_parts = cname_fold.split('/')[:-1]
            for i in range(1, len(parent_parts) + 1):
                if '/'.join(parent_parts[:i]) in canonical_files_folded:
                    raise ValueError('Scan archive member path collides with a file prefix')

        name_set = set(canonical_files.keys())
        if manifest_bytes is None:
            raise ValueError('Scan archive has no manifest')
        try:
            manifest = json.loads(manifest_bytes.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f'Scan archive manifest.json is not valid JSON ({exc})') from None
        if not isinstance(manifest, dict):
            raise ValueError('Scan archive manifest.json must be a JSON object')
        if manifest.get('schema') != SCHEMA:
            raise ValueError(f'Scan archive manifest schema {manifest.get("schema")!r} is not {SCHEMA}')
        manifest_scan_id = manifest.get('scan_id')
        outer_scan_id = bundle.get('scanId')
        outer_path = bundle.get('path')
        if not isinstance(manifest_scan_id, str) or not manifest_scan_id.strip():
            raise ValueError('Scan archive manifest is missing a valid scan_id')
        if not isinstance(outer_scan_id, str) or not outer_scan_id.strip():
            raise ValueError('Scan archive bundle is missing a valid string scanId')
        if outer_scan_id != manifest_scan_id:
            raise ValueError(
                f'Scan archive manifest scan_id {manifest_scan_id!r} does not match bundle scanId {outer_scan_id!r}'
            )
        if not isinstance(outer_path, str) or not outer_path.strip():
            raise ValueError('Scan archive bundle is missing a valid string path')
        outputs = manifest.get('outputs')
        if outputs is not None:
            if not isinstance(outputs, dict):
                raise ValueError('Scan archive manifest outputs must be an object')
            tables = outputs.get('tables')
            if tables is not None:
                if not isinstance(tables, dict):
                    raise ValueError('Scan archive manifest outputs.tables must be an object')
                for rel in tables:
                    if not isinstance(rel, str) or not rel:
                        raise ValueError(f'Scan archive missing declared table {rel!r}')
                    crel = _canonical_zip_member_path(rel)
                    if crel not in name_set:
                        raise ValueError(f'Scan archive missing declared table {rel!r}')
                    if (crel + '.csi') not in name_set and (crel + '.tbi') not in name_set:
                        raise ValueError(f'Scan archive missing index for table {rel!r}')
            annotated = outputs.get('annotated')
            if annotated is not None:
                if not isinstance(annotated, list):
                    raise ValueError('Scan archive manifest outputs.annotated must be a list')
                for item in annotated:
                    if not isinstance(item, dict) or not isinstance(item.get('path'), str) or not item['path']:
                        raise ValueError('Scan archive manifest has malformed annotated entry')
                    rel = item['path']
                    crel = _canonical_zip_member_path(rel)
                    if crel not in name_set:
                        raise ValueError(f'Scan archive missing declared annotated BAM {rel!r}')
                    if (crel + '.csi') not in name_set and (crel + '.bai') not in name_set:
                        raise ValueError(f'Scan archive missing index for annotated BAM {rel!r}')
        modules = manifest.get('modules')
        if modules is not None and not isinstance(modules, dict):
            raise ValueError('Scan archive manifest modules must be an object')
        reference = manifest.get('reference')
        if reference is not None:
            if not isinstance(reference, dict):
                raise ValueError('Scan archive manifest reference must be an object')
            contigs = reference.get('contigs')
            if contigs is not None:
                if not isinstance(contigs, list):
                    raise ValueError('Scan archive manifest reference.contigs must be a list')
                for pair in contigs:
                    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                        raise ValueError('Scan archive manifest reference.contigs entry is malformed')
                    int(pair[1])
        size = max(declared_size, actual_total_bytes)
    return raw, size, manifest


def restore_scans(state, session):
    """Validate every archive before extracting; rewrite references to temporary session directories."""
    fe = session.get('frontend') if isinstance(session.get('frontend'), dict) else {}
    hub = fe.get('featureHub') if isinstance(fe.get('featureHub'), dict) else {}
    raw_refs = hub.get('scans')
    refs = raw_refs if isinstance(raw_refs, list) else []
    problems, restored, used = [], [], 0
    roots = []
    raw_bundles = session.get('hub_scans')
    bundles = raw_bundles if isinstance(raw_bundles, list) else []
    for bundle in bundles:
        root = None
        try:
            raw, size, _manifest = validate_scan_archive_bundle(bundle, used_bytes=used)
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                root = tempfile.TemporaryDirectory(prefix='hub-session-scan-')
                root_path = Path(root.name)
                for e in archive.infolist():
                    if e.is_dir():
                        continue
                    cname = _canonical_zip_member_path(e.filename)
                    dest = root_path / cname
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(e, 'r') as src_fh, open(dest, 'xb') as dst_fh:
                        while True:
                            buf = src_fh.read(65536)
                            if not buf:
                                break
                            dst_fh.write(buf)
            from .registry import open_scan
            scan = open_scan(state, root.name, source='cache')
            for ref in refs:
                if isinstance(ref, dict) and ref.get('path') == bundle.get('path') and ref.get('scanId') == bundle.get('scanId'):
                    ref['path'] = str(scan.path)
                    ref['embedding'] = 'embedded'
                    ref.pop('rescanPrompt', None)
            used += size
            restored.append(scan.scan_id)
            roots.append(root)
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
            if root:
                root.cleanup()
            problems.append(dict(scanId=bundle.get('scanId') if isinstance(bundle, dict) else None, error=str(error)))
    # Keep extracted directories alive for this workspace; old roots can be released after scans were disposed.
    state._hub_session_scan_roots = roots
    return restored, problems
