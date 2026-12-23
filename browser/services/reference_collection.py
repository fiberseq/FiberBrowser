"""Multiple explicitly paired references with disjoint chromosome namespaces."""
import os
import pysam
from services.fasta_handles import ThreadLocalFasta
from services.gene_annotations import load_gtf
from utils.chrom import normalize_chrom_name, build_chrom_map


class ReferenceCollection:
    def __init__(self, handles):
        self.handles = list(handles)
        self.by_name = {}
        normalized = set()
        for handle in self.handles:
            for name in handle.references:
                key = normalize_chrom_name(name)
                if key in normalized:
                    raise ValueError(f'Chromosome {name} occurs in multiple FASTAs. Use distinct contig names for haplotypes/assemblies.')
                normalized.add(key)
                self.by_name[name] = handle
        self.references = tuple(self.by_name)
        self.lengths = tuple(self.get_reference_length(name) for name in self.references)
        self.nreferences = len(self.references)

    def fetch(self, reference=None, start=None, end=None, **kwargs):
        return self.by_name[reference].fetch(reference, start, end, **kwargs)

    def get_reference_length(self, reference):
        return self.by_name[reference].get_reference_length(reference)

    def close(self):
        for handle in self.handles:
            handle.close()


def stage_reference_pairs_off_lock(pairs) -> dict:
    """Validate and open all reference pair FASTAs, indices, and GTF annotations strictly OFF locks (R15-M05)."""
    from routers.genome import _merge_gtf_data
    if not pairs:
        raise ValueError('Add at least one FASTA reference')
    handles, annotations, manifest = [], None, []
    try:
        for i, pair in enumerate(pairs):
            fasta = os.path.abspath(os.path.expanduser(pair['fasta']))
            if not os.path.isfile(fasta):
                raise ValueError(f'FASTA not found: {fasta}')
            if not os.path.isfile(fasta + '.fai'):
                from services.lab.paths import confine_sidecar
                confine_sidecar(fasta + '.fai')  # a lab server: never into a read-only data root
                pysam.faidx(fasta)
            handles.append(ThreadLocalFasta(fasta))
            annotation = pair.get('annotation')
            if annotation:
                annotation = os.path.abspath(os.path.expanduser(annotation))
                if not os.path.isfile(annotation):
                    raise ValueError(f'Annotation not found: {annotation}')
                data = load_gtf(annotation)
                annotation_chroms = set(data['transcripts'].get('norm_chrom', []))
                reference_chroms = {normalize_chrom_name(name) for name in handles[-1].references}
                if annotation_chroms and not annotation_chroms <= reference_chroms:
                    raise ValueError(f'Annotation chromosomes absent from paired FASTA: {sorted(annotation_chroms - reference_chroms)[:5]}')
                # Transcript identifiers may recur across haplotype files.
                for key in ('transcripts', 'exons'):
                    if 'transcript_id' in data[key]:
                        data[key]['transcript_id'] = data[key]['transcript_id'].map(lambda value: f'reference-{i}:{value}')
                data['tx_by_chrom'] = {name: group for name, group in data['transcripts'].groupby('norm_chrom')} if len(data['transcripts']) else {}
                annotations = _merge_gtf_data(annotations, data)
            manifest.append(dict(fasta=fasta, annotation=annotation))
        reference = ReferenceCollection(handles)
    except Exception:
        for handle in handles:
            try:
                handle.close()
            except Exception:
                pass
        raise
    return {
        "reference": reference,
        "annotations": annotations,
        "manifest": manifest,
        "gtf_path": os.pathsep.join(pair['annotation'] for pair in manifest if pair['annotation']) or None,
    }


def dispose_staged_reference_pairs(staged) -> None:
    """Close staged reference handles strictly off-lock when installation is aborted (R15-M05)."""
    if isinstance(staged, dict) and staged.get("reference") is not None:
        try:
            staged["reference"].close()
        except Exception:
            pass


def install_staged_reference_pairs_locked(state, staged: dict) -> tuple[dict, object]:
    """Pure in-memory publication of staged reference pairs under ``reference_write_lock`` (R15-M05).

    Returns ``(response_dict, retired_fasta_handle)`` so the caller closes ``retired_fasta_handle`` off-lock.
    """
    reference = staged["reference"]
    annotations = staged["annotations"]
    manifest = staged["manifest"]
    old_fasta = getattr(state, "fasta", None)
    state.fasta = reference
    state.fasta_path = manifest[0]['fasta']
    # Plasmids loaded before belong to the previous reference (and would
    # shadow a same-named contig of this one); circular flags follow it.
    state.plasmid_sequences = {}
    state.plasmid_metadata = {}
    state._reset_circular_chroms_for_reference(reference)
    state.reference_pairs = manifest
    # The new contigs first: the annotations record the lengths of the
    # reference they were loaded against (so a later switch can drop them).
    state.chroms = [
        state._chrom_info_with_circular_flags(name, reference.get_reference_length(name))
        for name in reference.references
    ]
    state.chrom_map = build_chrom_map(state.chroms)
    state.gtf_data = annotations
    state.gtf_path = staged["gtf_path"]
    state.current_genome = None
    state.fasta_error = None
    result = dict(
        success=True,
        pairs=manifest,
        sequences=reference.nreferences,
        gene_count=len(annotations['transcripts']) if annotations else 0,
    )
    return result, (old_fasta if old_fasta is not reference else None)


def load_reference_pairs(state, pairs):
    """Load a reference collection, staging all filesystem/faidx/GTF I/O strictly OFF locks (R15-M05)."""
    from contextlib import nullcontext
    from services.genome_loading import _close_handle_off_lock, reference_lock
    staged = stage_reference_pairs_off_lock(pairs)
    retired_fasta = None
    try:
        lock_ctx = nullcontext() if getattr(state, "_is_staged_candidate", False) else reference_lock(state)
        with lock_ctx:
            result, retired_fasta = install_staged_reference_pairs_locked(state, staged)
            staged = None
        return result
    finally:
        if staged is not None:
            dispose_staged_reference_pairs(staged)
        if retired_fasta is not None:
            _close_handle_off_lock(state, retired_fasta)
