"""Machine performance settings and runtime retention budgets."""
from __future__ import annotations

import os
import threading
import weakref

from services.byte_cache import ByteCache

MIB = 1024 ** 2
GIB = 1024 ** 3
MODES = ('auto', 'low', 'standard', 'high', 'custom')
CACHE_NAMES = {
    '_broad_cache': 'broad', '_working_set_cache': 'working',
    '_methylation_cache': 'direct', '_meta_profile_cache': 'profiles',
    '_track_data_cache': 'tracks', '_track_region_cache': 'track_regions',
    '_broad_read_index_cache': 'indexes', '_coverage_payload_cache': 'coverage',
}
# Bounds for user-editable Custom preset overrides: (min, max) inclusive.
CUSTOM_BOUNDS = {
    'sample_target': (500, 50_000),
    'max_working_reads': (0, 100_000),
    'decode_workers': (1, 16),
    'workers': (1, 8),
    'numeric_threads': (1, 16),
    'bam_threads': (1, 8),
    'prefetch_multiplier': (1, 30),
    'cache_budget_mib': (256, 32_768),
    'client_cohort_mib': (64, 8_192),
    'all_reads_display_cap': (500, 10_000),
    'molecule_memory_mib': (0, 512),
}
_lock = threading.RLock()
_states = weakref.WeakValueDictionary()


def clean_custom_overrides(raw, hardware: dict | None = None) -> dict:
    """Validate and clamp Custom performance preset overrides."""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError('Custom performance settings must be an object.')
    cores = max(1, int((hardware or machine_hardware()).get('cores') or 1))
    cleaned: dict[str, int] = {}
    for key, value in raw.items():
        if key not in CUSTOM_BOUNDS:
            raise ValueError(f'Unknown custom performance setting: {key!r}')
        if value is None or isinstance(value, bool):
            continue
        try:
            num = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'Custom performance setting {key!r} must be an integer.') from exc
        lo, hi = CUSTOM_BOUNDS[key]
        if key in ('decode_workers', 'workers', 'numeric_threads', 'bam_threads'):
            hi = min(hi, cores)
        cleaned[key] = max(lo, min(hi, num))
    return cleaned


def machine_hardware() -> dict:
    memory = 0
    try:
        import psutil
        memory = int(psutil.virtual_memory().total)
    except (ImportError, OSError, AttributeError, ValueError):
        pass
    if memory <= 0:
        try:
            memory = int(os.sysconf('SC_PHYS_PAGES')) * int(os.sysconf('SC_PAGE_SIZE'))
        except (AttributeError, OSError, ValueError):
            pass
    if memory <= 0 and os.name == 'nt':
        # Native fallback: psutil is optional in source and packaged installs.
        import ctypes
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32)] + [
                (name, ctypes.c_uint64) for name in ('total_physical', 'available_physical',
                    'total_page_file', 'available_page_file', 'total_virtual', 'available_virtual', 'extended')]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                memory = int(status.total_physical)
        except (AttributeError, OSError):
            pass
    memory = max(0, memory)
    return {'total_memory_bytes': memory, 'cores': os.cpu_count() or 1}


def effective_mode(mode: str, hardware: dict, browser_tier=None, custom: dict | None = None) -> str:
    if mode not in MODES:
        raise ValueError('Choose Auto, Low memory, Standard, High performance, or Custom.')
    if mode == 'custom':
        cleaned = clean_custom_overrides(custom, hardware)
        cap = cleaned.get('max_working_reads')
        budget = cleaned.get('cache_budget_mib')
        dec = cleaned.get('decode_workers')
        if (cap is not None and 0 < cap <= 2000) or (budget is not None and budget <= 512):
            return 'low'
        if (dec is not None and dec >= 4) or (budget is not None and budget >= 4096):
            return 'high'
        return effective_mode('auto', hardware, browser_tier)
    if mode != 'auto':
        return mode
    ram, cores = hardware['total_memory_bytes'], hardware['cores']
    if browser_tier == 'low' or cores <= 4 or (0 < ram <= 8 * GIB):
        return 'low'
    if ram >= 32 * GIB and cores >= 12:
        return 'high'
    return 'standard'


def mode_limits(mode: str, hardware: dict, custom: dict | None = None) -> dict:
    cores = max(1, int(hardware.get('cores') or 1))
    ram = max(0, int(hardware.get('total_memory_bytes') or 0))
    if mode == 'low':
        budgets = (128, 64, 128, 16, 8, 8, 16, 16)
        limits = dict(cache_bytes={key: value * MIB for key, value in zip(CACHE_NAMES.values(), budgets)},
                      max_working_reads=2000, sample_target=1000, prefetch_multiplier=1,
                      margin_fraction=0, workers=1, decode_workers=1, numeric_threads=1,
                      reader_handles=32, bam_threads=1,
                      client_cohort_bytes=128 * MIB, client_expansion_bytes=16 * MIB,
                      all_reads_display_cap=1000, molecule_memory_bytes=0)
    elif mode == 'high':
        # At 64 GiB, retain at most 12 GiB across the main server caches.
        scale = max(1, min(4, ram / (16 * GIB)))
        budgets = (1024, 512, 1024, 128, 64, 64, 128, 128)
        limits = dict(cache_bytes={key: int(value * MIB * scale) for key, value in zip(CACHE_NAMES.values(), budgets)},
                      max_working_reads=0, sample_target=4000, prefetch_multiplier=20,
                      margin_fraction=1, workers=min(4, cores),
                      decode_workers=min(8 if ram >= 64 * GIB else 4, cores),
                      numeric_threads=min(8, cores),
                      reader_handles=min(256, int(64 * scale)), bam_threads=min(8, cores),
                      client_cohort_bytes=max(3 * GIB, int(2 * GIB * scale)),
                      client_expansion_bytes=256 * MIB,
                      all_reads_display_cap=5000, molecule_memory_bytes=192 * MIB)
    else:
        budgets = (1024, 512, 2048, 128, 64, 64, 128, 128)
        limits = dict(cache_bytes={key: value * MIB for key, value in zip(CACHE_NAMES.values(), budgets)},
                      max_working_reads=0, sample_target=4000, prefetch_multiplier=10,
                      margin_fraction=0.5, workers=min(2, cores), decode_workers=1,
                      numeric_threads=min(4, cores),
                      reader_handles=128, bam_threads=min(4, cores),
                      client_cohort_bytes=2 * GIB, client_expansion_bytes=128 * MIB,
                      all_reads_display_cap=2000, molecule_memory_bytes=64 * MIB)
    cleaned = clean_custom_overrides(custom, hardware)
    if cleaned:
        if 'sample_target' in cleaned:
            limits['sample_target'] = cleaned['sample_target']
        if 'max_working_reads' in cleaned:
            limits['max_working_reads'] = cleaned['max_working_reads']
        if 'decode_workers' in cleaned:
            limits['decode_workers'] = cleaned['decode_workers']
        if 'workers' in cleaned:
            limits['workers'] = cleaned['workers']
        if 'numeric_threads' in cleaned:
            limits['numeric_threads'] = cleaned['numeric_threads']
        if 'bam_threads' in cleaned:
            limits['bam_threads'] = cleaned['bam_threads']
        if 'prefetch_multiplier' in cleaned:
            limits['prefetch_multiplier'] = cleaned['prefetch_multiplier']
            limits['margin_fraction'] = 0 if cleaned['prefetch_multiplier'] <= 1 else (0.5 if cleaned['prefetch_multiplier'] <= 10 else 1)
        if 'cache_budget_mib' in cleaned:
            cur_total = max(1, sum(limits['cache_bytes'].values()))
            target_bytes = cleaned['cache_budget_mib'] * MIB
            ratio = target_bytes / cur_total
            limits['cache_bytes'] = {
                key: max(4 * MIB, int(val * ratio))
                for key, val in limits['cache_bytes'].items()
            }
        if 'client_cohort_mib' in cleaned:
            limits['client_cohort_bytes'] = cleaned['client_cohort_mib'] * MIB
        if 'all_reads_display_cap' in cleaned:
            limits['all_reads_display_cap'] = cleaned['all_reads_display_cap']
        if 'molecule_memory_mib' in cleaned:
            limits['molecule_memory_bytes'] = cleaned['molecule_memory_mib'] * MIB
    limits['cache_budget_mib'] = int(round(sum(limits['cache_bytes'].values()) / MIB))
    return limits


def ensure_caches(state, limits):
    for attr, name in CACHE_NAMES.items():
        cache = getattr(state, attr, None)
        if isinstance(cache, ByteCache):
            cache.resize(limits['cache_bytes'][name])
        else:
            from services.byte_cache import shared_cache
            replacement = shared_cache(name, limits['cache_bytes'][name])
            if cache:
                replacement.update(cache)
            setattr(state, attr, replacement)


def apply_mode(state, mode='auto', browser_tier=None, *, custom=None, invalidate=True) -> dict:
    """Apply immediately; old in-flight decodes cannot repopulate retained caches."""
    with _lock:
        try:
            _states[id(state)] = state
        except TypeError:  # Lightweight state doubles need not support weak references.
            pass
        hardware = machine_hardware()
        cleaned_custom = clean_custom_overrides(custom, hardware) if mode == 'custom' else {}
        effective = effective_mode(mode, hardware, browser_tier, cleaned_custom)
        base_preset = effective if mode != 'custom' else effective_mode('auto', hardware, browser_tier)
        limits = mode_limits(base_preset, hardware, cleaned_custom if mode == 'custom' else None)
        if not hasattr(state, '_configured_max_working_reads'):
            state._configured_max_working_reads = int(getattr(state, 'max_working_reads', 0) or 0)
        configured = state._configured_max_working_reads
        cap = limits['max_working_reads']
        state.max_working_reads = min(configured, cap) if configured and cap else configured or cap
        limits['max_working_reads'] = state.max_working_reads
        previous = getattr(state, 'performance', None)
        state.performance = dict(mode=mode, effective=effective, custom=cleaned_custom, hardware=hardware, **limits)
        state.config['prefetch_multiplier'] = limits['prefetch_multiplier']
        if invalidate and previous != state.performance:
            from services.dataset_generation import bump_dataset_generation
            from services.read_stream import cancel_prefetches
            from services.working_sets import _broad_cache_sync
            cancel_prefetches()
            cache_lock, _inflight = _broad_cache_sync(state)
            with cache_lock:
                for dataset_id in getattr(state, 'datasets', {}):
                    bump_dataset_generation(state, dataset_id)
                for attr in CACHE_NAMES:
                    cache = getattr(state, attr, None)
                    if cache is not None:
                        cache.clear()
                for attr in ('_named_rows_cache', '_named_sv_memo'):
                    state.__dict__.pop(attr, None)
        ensure_caches(state, limits)
        from services.compact_read_loader import configure_sv_memo
        configure_sv_memo((16 if effective == 'low' else 96) * MIB)
        from services.sv_molecules import configure_molecule_memory_bytes
        configure_molecule_memory_bytes(limits['molecule_memory_bytes'])
        from services.byte_cache import configure_shared_caches
        configure_shared_caches(limits['cache_bytes'])
        from services.background_work import configure_workers
        configure_workers(limits['workers'], limits['numeric_threads'])
        from services.file_handles import handles
        from services.bam_handles import configure_bam_threads
        handles.resize(limits['reader_handles'])
        configure_bam_threads(limits['bam_threads'])
        return diagnostics(state)


def apply_machine_mode(state, mode='auto', browser_tier=None, *, custom=None):
    """A machine preference also updates workspaces that are already open."""
    with _lock:
        hardware = machine_hardware()
        cleaned_custom = clean_custom_overrides(custom, hardware) if mode == 'custom' else {}
        effective_mode(mode, hardware, browser_tier, cleaned_custom)
        states = {id(current): current for current in list(_states.values())}
        states[id(state)] = state
        for current in states.values():
            apply_mode(current, mode, browser_tier, custom=cleaned_custom)
        return diagnostics(state)


def initialize(state):
    from services.app_settings import load
    perf = load().get('performance', {})
    mode = perf.get('mode', 'auto')
    custom = perf.get('custom') if mode == 'custom' else None
    apply_mode(state, mode if mode in MODES else 'auto', custom=custom, invalidate=False)


def release_caches(state):
    """Discard reproducible views while retaining the user's analysis results."""
    from services.working_sets import _broad_cache_sync
    from services.dataset_generation import bump_dataset_generation
    lock, _inflight = _broad_cache_sync(state)
    with lock:
        for dataset_id in getattr(state, 'datasets', {}):
            bump_dataset_generation(state, dataset_id)
        for attr in CACHE_NAMES:
            cache = getattr(state, attr, None)
            if cache is not None:
                cache.clear()
        for attr in ('_named_rows_cache', '_named_sv_memo'):
            state.__dict__.pop(attr, None)
    from services.compact_read_loader import clear_sv_memo
    clear_sv_memo()


def diagnostics(state) -> dict:
    result = dict(state.performance)
    from services.file_handles import handles
    result['readers'] = handles.diagnostics()
    from services.byte_cache import shared_cache_diagnostics
    result['shared_caches'] = shared_cache_diagnostics()
    result['caches'] = {name: {'budget_bytes': cache.max_bytes, 'retained_bytes': cache.retained_bytes,
                             'entries': len(cache)}
                        for attr, name in CACHE_NAMES.items()
                        if isinstance(cache := getattr(state, attr, None), ByteCache)}
    return result
