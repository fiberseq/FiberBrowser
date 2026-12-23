"""Independent native geometry adapter. No map or lift-service dependency.

Merged-file name folding remains an explicit legacy provenance assumption.
The richer producer can supply qualified memberships without changing it.
"""
from dataclasses import asdict

from .calls import Call, MembershipIndex, MoleculeId, Representation, reconcile_representations
from .identity import content_id
from .model import AlleleTarget, Geometry, ResultScope, SCHEMA_VERSION, Span


def native_geometry_envelope(by_name, entries, *, dataset_id, chrom, start, end, t, ref, length,
                             target_end=None, policy=None, include_duplicates=False):
    geometry = Geometry(Span(chrom, ref, target_end if target_end is not None else ref + length if t == "D" else ref),
                        length if t == "I" else 0, "insertion" if t == "I" and target_end in (None, ref) else "deletion" if t == "D" else "replacement")
    target = AlleleTarget(content_id("frozen-geometry:v1", [dataset_id, geometry.payload()]), 1, "geometry",
                         "unresolved_reference:" + dataset_id, geometry)
    from services.sv_events import _sv_molecule_key, _sv_molecule_key_map
    mol_key_map = _sv_molecule_key_map(entries)
    index, calls = MembershipIndex(), {}
    molecule_by_name = {}
    has_declared_library = False
    for row in entries:
        if row.get('duplicate') and not include_duplicates:
            continue
        aid = row.get("analysis_id")
        canon = _sv_molecule_key(row, mol_key_map)
        if aid and (aid in by_name or canon in by_name):
            name = str(aid)
            lib_label = row.get("declared_library_id") or (
                row.get("library_id") if str(aid).startswith("alignment-record:v1:") else None
            )
            if lib_label is not None:
                has_declared_library = True
                molecule = MoleculeId("declared_source_library", str(lib_label), str(row["id"]))
            else:
                molecule = MoleculeId("legacy_merged_dataset", dataset_id, str(row["id"]))
            molecule_by_name[name] = molecule
            if canon in by_name:
                molecule_by_name[str(canon)] = molecule
            index.add(dataset_id, row.get("row_id") or name, molecule, analysis_id=name)
        elif row["id"] in by_name:
            name = str(row["id"])
            molecule = MoleculeId("legacy_merged_dataset", dataset_id, name)
            molecule_by_name[name] = molecule
            index.add(dataset_id, row.get("row_id", name), molecule, analysis_id=aid)
    # Reconcile multiple alignment records belonging to the same physical molecule explicitly
    # (e.g., two primaries in the same declared library) so geometry_counts and calls_by_molecule
    # stay exact and consistent with MembershipIndex (Round 41 H5).
    grouped_calls: dict[str, tuple[MoleculeId, list[dict]]] = {}
    for name, entry in by_name.items():
        molecule = molecule_by_name.get(str(name)) or MoleculeId("legacy_merged_dataset", dataset_id, str(name))
        grouped_calls.setdefault(molecule.key, (molecule, []))[1].append(entry)
    for mol_key, (molecule, mol_entries) in grouped_calls.items():
        alleles = {int(e.get("allele", 2)) for e in mol_entries}
        if 0 in alleles and 1 in alleles:
            geo_group = 2
            geo_ev = {"kind": "conflict", "level": "conflicting", "reason": "conflicting_molecule_alignments"}
        else:
            best = min(mol_entries, key=lambda e: int(e.get("allele", 2)))
            geo_group = int(best.get("allele", 2))
            geo_ev = best.get("evidence") or {}
        reps = [
            Representation(
                "native",
                f"native:{idx}",
                Call("unknown", (e.get("evidence") or {}).get("level"), method="geometry_only",
                     reasons=("sequence_not_assessed",)),
            )
            for idx, e in enumerate(mol_entries)
        ]
        reconciled = reconcile_representations(reps, scope="native_only")
        calls[mol_key] = {**reconciled, "molecule_id": asdict(molecule),
                          "target_id": target.target_id, "target_revision": target.revision,
                          "geometry_group": geo_group, "geometry_evidence": geo_ev,
                          "exact_assignment": "unknown"}
    scope = ResultScope("native_only", target.reference_id,
                        tiles=({"core": [start, end], "halo": None, "discovery": "loaded"},),
                        unresolved={"sequence": len(calls), "reference_identity": 1})
    return {"schema_version": SCHEMA_VERSION, "target": asdict(target), "scope": asdict(scope),
            "calls_by_molecule": calls, "membership": index.payload(),
            "policy": policy or {},
            "identity_assumption": "declared_source_library" if has_declared_library else "legacy_merged_dataset",
            "geometry_counts": [sum(c["geometry_group"] == n for c in calls.values()) for n in range(3)],
            "exact_counts": {"target": 0, "reference": 0, "unknown": len(calls)}}


def qualified_display_rows(rows, dataset):
    """Disambiguate duplicate names across explicitly declared native libraries.

    Single-library datasets retain their existing name-based display contract. This
    adapter uses already decoded SAM digests and never reopens BAM records.
    """
    from pathlib import Path
    labels = dict(getattr(dataset, 'molecule_groups', ()) or ())
    if not labels:
        return rows
    groups = {str(Path(path).expanduser().resolve()): labels.get(path) or f'{dataset.id}#{i}'
              for i, path in enumerate(dataset.paths)}
    if len(set(groups.values())) < 2:
        return rows
    result = []
    for row in rows:
        library = groups.get(row.get('library_id'))
        if library is None or not row.get('record_sha256'):
            result.append(row)
            continue
        molecule = MoleculeId('declared_source_library', library, row['id'])
        identity = content_id('alignment-record:v1', [molecule.key, row['record_sha256'], row.get('alignment_occurrence', 0)])
        next_row = {**row, 'analysis_id': identity, '_display_id': row['id'], 'declared_library_id': library}
        if next_row.get('sv'):
            sv_out = []
            for ev in next_row['sv']:
                src_sha = ev.get('_source_sha')
                if src_sha:
                    ev_copy = {k: v for k, v in ev.items() if k not in ('_source_sha', '_source_occ')}
                    ev_copy['source_analysis_id'] = content_id(
                        'alignment-record:v1', [molecule.key, src_sha, int(ev.get('_source_occ', 0))],
                    )
                    sv_out.append(ev_copy)
                else:
                    sv_out.append(ev)
            next_row['sv'] = sv_out
        if next_row.get('sv_alignments'):
            align_out = []
            for al in next_row['sv_alignments']:
                al_copy = {k: v for k, v in al.items() if k not in ('_source_sha', '_source_occ')}
                al_copy['declared_library_id'] = library
                src_sha = al.get('_source_sha')
                if src_sha:
                    al_copy['analysis_id'] = content_id(
                        'alignment-record:v1', [molecule.key, src_sha, int(al.get('_source_occ', 0))],
                    )
                elif not al_copy.get('supplementary'):
                    al_copy['analysis_id'] = identity
                align_out.append(al_copy)
            next_row['sv_alignments'] = align_out
        result.append(next_row)
    return result
