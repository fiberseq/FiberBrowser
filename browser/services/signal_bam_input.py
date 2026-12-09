"""Filtered regional inputs for inference loaders that do not accept a predicate."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from pathlib import Path
import tempfile
import weakref

from services.signal_evidence import active_signal_filters, record_keeps_signal, signal_header, signal_filter_key


def _lift_hidden_by_path(datasets) -> dict:
    """Each input BAM's ex-supplementary rule (services.graph_lift), for unrepaired lifts only."""
    from services.graph_lift import lift_hidden_predicate
    from services.remote_sources.opening import open_alignment_file
    hidden = {}
    for dataset in datasets:
        paths = dataset["paths"]
        for path in ([paths] if isinstance(paths, str) else paths):
            try:
                with open_alignment_file(path, "rb") as bam:
                    predicate = lift_hidden_predicate(bam.header)
            except Exception:
                predicate = None
            if predicate is not None:
                hidden[str(path)] = predicate
    return hidden


@contextmanager
def filtered_bam_inputs(datasets, region):
    """Preserve complete records in scratch BAMs, before the engine samples them:
    the signal filters' records, and an unrepaired graph lift's ex-supplementaries
    (hidden from the read track, so never inference evidence either). A dataset's
    ``exclude_read_names`` (molecules deduplicated into another dataset,
    services/consensus_molecules.py) are left out of its inputs. Min footprints
    applies as in the read track (the request's: uncalled records and records with
    fewer footprint calls than the threshold are left out; bam_tags.record_passes_call_rule),
    so Find classes reads the reads the view shows."""
    from services.signal_evidence import read_policy_key, request_hide_uncalled, request_min_footprints
    from services.bam_tags import read_has_footprint_calls, record_passes_call_rule, record_passes_read_policy
    hide_uncalled, min_footprints = request_hide_uncalled(), request_min_footprints()
    # Min footprints, and the read track's duplicate / QC-fail toggles (hidden unless shown).
    call_rule = hide_uncalled or min_footprints > 0 or bool(read_policy_key())
    lift_hidden = _lift_hidden_by_path(datasets)
    if not any(signal_filter_key()) and not lift_hidden and not call_rule \
            and not any(d.get("exclude_read_names") for d in datasets):
        yield datasets, {}
        return
    import pysam
    from services.remote_sources.opening import open_alignment_file
    from services.background_work import checkpoint
    from utils.chrom import resolve_reference_name

    with tempfile.TemporaryDirectory(prefix="fiberbrowser-signal-") as folder:
        replacements, inputs = {}, []
        kept = uncalled = fewer = 0
        for dataset in datasets:
            paths = dataset["paths"]
            paths = [paths] if isinstance(paths, str) else paths
            excluded = dataset.get("exclude_read_names") or ()
            selected = []
            for path in paths:
                # The resolved folder: loaders record resolved paths (/var is /private/var on macOS).
                target = str(Path(folder).resolve() / f"input-{len(replacements)}.bam")
                hidden = lift_hidden.get(str(path))
                with open_alignment_file(path, "rb") as bam:
                    provenance = signal_header(bam.header)
                    chrom = resolve_reference_name(region["chrom"], bam.references)
                    if chrom is None:
                        raise ValueError(f"Chromosome {region['chrom']} is not in the signal input")
                    with pysam.AlignmentFile(target, "wb", header=bam.header) as out:
                        for i, read in enumerate(bam.fetch(chrom, max(0, region["start"]), region["end"])):
                            if not i & 255:
                                checkpoint()
                            if hidden is not None and hidden(read):
                                continue
                            if excluded and read.query_name in excluded:
                                continue
                            if call_rule and not record_passes_read_policy(read):
                                continue
                            if call_rule and not record_passes_call_rule(read, hide_uncalled, min_footprints):
                                if read_has_footprint_calls(read):
                                    fewer += 1
                                else:
                                    uncalled += 1
                                continue
                            if record_keeps_signal(read, provenance):
                                kept += 1
                                out.write(read)
                pysam.index(target)
                replacements[target] = str(path) if "://" in str(path) else str(Path(path).resolve())
                selected.append(target)
            inputs.append({k: v for k, v in dataset.items() if k != "exclude_read_names"} | {"paths": selected})
        if not kept and (uncalled or fewer):
            parts = ([f"{uncalled:,} without footprint calls"] if uncalled else []) + \
                ([f"{fewer:,} with fewer than {min_footprints} footprint calls"] if fewer else [])
            raise ValueError(f"Min footprints hid every read in this region ({', '.join(parts)}). Lower Min footprints, "
                             "or choose All reads, including uncalled, to use them.")
        yield inputs, replacements


def restore_source_paths(value, replacements):
    """Keep provenance tied to the original files after a temporary input load."""
    if isinstance(value, dict):
        return {k: restore_source_paths(v, replacements) for k, v in value.items()}
    if isinstance(value, list):
        return [restore_source_paths(v, replacements) for v in value]
    if isinstance(value, tuple):
        return tuple(restore_source_paths(v, replacements) for v in value)
    if isinstance(value, str):
        for temporary, original in replacements.items():
            if value == temporary or value.endswith(":" + temporary):
                return value[:-len(temporary)] + original
    return value


def load_signal_bam_payload(loader, datasets, region, options, progress):
    """The native loader sees only retained records; source identity stays original."""
    stack = ExitStack()
    try:
        inputs, replacements = stack.enter_context(filtered_bam_inputs(datasets, region))
        payload = loader(inputs, region, options, progress)
        if not replacements:
            return payload
        filters = active_signal_filters()
        from services.signal_evidence import request_hide_uncalled, request_min_footprints
        def decorate(body):
            body = restore_source_paths(body, replacements)
            for source in body.get("input_files", []):
                if "://" not in source["path"]:
                    stat = Path(source["path"]).stat()
                    source.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns)
            body["signal_filters"] = filters
            # Min footprints as the run read its records (recorded with the result, part of its identity).
            body["read_call_rule"] = {"hide_uncalled": request_hide_uncalled(), "min_footprints": request_min_footprints()}
            return body
        if hasattr(payload, "refine"):
            from fiberhmm.inference.consensus.loader_sampling import SampledPayload
            def refine(requirements):
                payload.refine(requirements)
                return decorate(payload)
            wrapped = SampledPayload(decorate(payload), refine)
            # Refinement opens the same filtered files again. Keep them for the
            # lifetime of this payload, including pooled member refinements.
            cleanup = stack.pop_all()
            weakref.finalize(wrapped, cleanup.close)
            return wrapped
        return decorate(payload)
    finally:
        stack.close()


def load_signal_region_evidence(loader, path, chrom, start, end, **options):
    """The same record gate for an individual evidence loader in a mixed run."""
    with filtered_bam_inputs([dict(paths=[path])], dict(chrom=chrom, start=start, end=end)) as (inputs, replacements):
        reads = loader(inputs[0]["paths"][0], chrom, start, end, **options)
        for read in reads:
            if replacements:
                read.library_id = restore_source_paths(read.library_id, replacements)
        return reads
