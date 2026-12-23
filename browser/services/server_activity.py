"""Lock-free, in-memory registry of active long-running server operations.

Every slow backend step (startup position / BAM open / index, genome/GTF load,
working-set build, compact read loads, SV summary, peak scan, clustering fit,
refill pass, pop-out materialization, sort, exports, hub/assoc/nuc/consensus/
pipeline jobs) registers itself here via :func:`track_activity` or
:func:`track_phase_or_activity`.

Design invariants:
- ``GET /api/activity`` NEVER acquires ``state_lock``, ``reference_lock``,
  BAM reader locks, or any session-creation lock, and NEVER dispatches to a
  worker threadpool. Snapshots are read lock-free from an immutable tuple
  reference swapped atomically on mutations.
- Mutation lock ``_reg_lock`` is a pure leaf lock (held only for microsecond
  dict/tuple updates, never nested with any other lock).
- High-frequency progress updates inside read loops are coalesced (~50 ms
  minimum interval unless phase, lock-wait state, or completion changes).
- Thread-local current-activity stack allows lock wrappers (BAM reader lock,
  OrderedLock, cluster state lock, singleflight waits, read-priority waits)
  to annotate ``waiting_on_lock`` automatically without threading handles
  through every helper signature.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import itertools
import os
import secrets
import threading
import time
from typing import Any, Iterable, Iterator, Optional
import weakref

_UNSET: Any = object()

# Canonical server operation kinds covered by the server-activity guard test.
CORE_OPERATION_KINDS: frozenset[str] = frozenset({
    "initial_position",
    "genome_load",
    "gtf_load",
    "bam_open",
    "working_set",
    "reads_compact",
    "sv_summary",
    "scan_peaks",
    "cluster_fit",
    "refill",
    "popout_materialize",
    "sort_reads",
    "export",
    "hub_scan",
    "hub_assoc",
    "nuc_job",
    "consensus_job",
    "pipeline_job",
    "library_scan",
    "analysis",
})

# Minimum interval between snapshot rebuilds when only `done` increments.
PROGRESS_THROTTLE_S = 0.05

# Test-only artificial delay env var: "kind:ms,kind2:ms" (e.g. "initial_position:2000,reads_compact:1800").
TEST_SLOW_OPS_ENV = "FIBERBROWSER_TEST_SLOW_OPS"


@dataclass(frozen=True)
class _ActivityRecord:
    id: str
    kind: str
    label: str
    state_key: Optional[int]
    dataset: Optional[str]
    datasets: tuple[str, ...]
    panel: Optional[str]
    panels: tuple[str, ...]
    started: float
    started_ms: int
    started_mono: float
    phase: Optional[str] = None
    done: Optional[int] = None
    total: Optional[int] = None
    unit: Optional[str] = None
    waiting_on_lock: Optional[str] = None
    background: bool = False

    def to_dict(self, now_mono: float) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "dataset": self.dataset,
            "datasets": list(self.datasets),
            "panel": self.panel,
            "panels": list(self.panels),
            "started": self.started,
            "started_ms": self.started_ms,
            "elapsed_ms": max(0, int((now_mono - self.started_mono) * 1000)),
            "phase": self.phase,
            "done": self.done,
            "total": self.total,
            "unit": self.unit,
            "waiting_on_lock": self.waiting_on_lock,
            "background": self.background,
        }


_STATE_TOKEN_LOCK = threading.Lock()
_STATE_TOKEN_COUNTER = itertools.count(1)
_FALLBACK_STATE_TOKENS: "weakref.WeakKeyDictionary[Any, int]" = weakref.WeakKeyDictionary()

# Operation kinds safe to expose to remote viewers (never owner-only pipelines, file opens, or local scans).
_REMOTE_SAFE_KINDS: frozenset[str] = frozenset({
    "working_set",
    "reads_compact",
    "sv_summary",
    "scan_peaks",
    "cluster_fit",
    "refill",
    "sort_reads",
    "analysis",
})


def unwrap_owner_state(state: Any) -> Any:
    """Unwrap panel GenomeView and reference contexts to the owning BrowserState."""
    cur = state
    for _ in range(4):
        if cur is None:
            return None
        d = getattr(cur, "__dict__", None)
        if not isinstance(d, dict):
            break
        nxt = d.get("_genome_base") or d.get("_activity_owner")
        if nxt is None or nxt is cur:
            break
        cur = nxt
    return cur


def state_key_for(state: Any) -> Optional[int]:
    """Monotonic, non-reusable integer scope key for a BrowserState.

    Never uses ``id(state)`` so garbage-collected states whose memory address is
    reused by Python can never inherit a former owner's activities.
    """
    cur = unwrap_owner_state(state)
    if cur is None:
        return None
    d = getattr(cur, "__dict__", None)
    if isinstance(d, dict):
        tok = d.get("_activity_state_token")
        if isinstance(tok, int):
            return tok
        with _STATE_TOKEN_LOCK:
            tok = d.get("_activity_state_token")
            if not isinstance(tok, int):
                tok = next(_STATE_TOKEN_COUNTER)
                d["_activity_state_token"] = tok
            return tok
    with _STATE_TOKEN_LOCK:
        try:
            tok = _FALLBACK_STATE_TOKENS.get(cur)
            if tok is None:
                tok = next(_STATE_TOKEN_COUNTER)
                _FALLBACK_STATE_TOKENS[cur] = tok
            return tok
        except TypeError:
            return id(cur)


def dataset_label_for(state: Any, dataset_id: Optional[str]) -> Optional[str]:
    """Best human-readable label for a dataset id without acquiring locks or I/O."""
    if not dataset_id or state is None:
        return None
    datasets = getattr(state, "datasets", None)
    if isinstance(datasets, dict):
        ds = datasets.get(dataset_id)
        if ds is not None:
            label = getattr(ds, "label", None)
            if label:
                return str(label)
    return str(dataset_id)


def _normalize_datasets(dataset: Optional[str], datasets: Optional[Iterable[str]]) -> tuple[Optional[str], tuple[str, ...]]:
    seen: list[str] = []
    if dataset:
        ds_str = str(dataset)
        if ds_str not in seen:
            seen.append(ds_str)
    if datasets:
        for item in datasets:
            if not item:
                continue
            ds_str = str(item)
            if ds_str not in seen:
                seen.append(ds_str)
    primary = seen[0] if seen else None
    return primary, tuple(seen)


class ActivityHandle:
    """Mutable handle to one registered server activity."""

    __slots__ = ("id", "kind", "_registry", "_ended", "_last_progress_mono", "_lock_wait_stack")

    def __init__(self, registry: "ServerActivityRegistry", activity_id: str, kind: str) -> None:
        self.id = activity_id
        self.kind = kind
        self._registry = registry
        self._ended = False
        self._last_progress_mono = 0.0
        self._lock_wait_stack: list[str] = []

    def update(
        self,
        *,
        label: Any = _UNSET,
        phase: Any = _UNSET,
        done: Any = _UNSET,
        total: Any = _UNSET,
        unit: Any = _UNSET,
        waiting_on_lock: Any = _UNSET,
        dataset: Any = _UNSET,
        datasets: Any = _UNSET,
        panel: Any = _UNSET,
        panels: Any = _UNSET,
        background: Any = _UNSET,
    ) -> None:
        if self._ended:
            return
        self._registry._update(
            self.id,
            label=label,
            phase=phase,
            done=done,
            total=total,
            unit=unit,
            waiting_on_lock=waiting_on_lock,
            dataset=dataset,
            datasets=datasets,
            panel=panel,
            panels=panels,
            background=background,
        )

    def set_progress(
        self,
        done: int,
        total: Any = _UNSET,
        *,
        unit: Any = _UNSET,
        phase: Any = _UNSET,
        force: bool = False,
    ) -> None:
        """Update numeric progress with lightweight throttling for hot loops.

        Passing ``total=None`` explicitly clears any previously set denominator
        (e.g. when a read count exceeds an initial index estimate), whereas
        omitting ``total`` keeps the existing denominator.
        """
        if self._ended:
            return
        now = time.monotonic()
        done_i = max(0, int(done))
        if total is _UNSET:
            total_arg: Any = _UNSET
            total_i: Optional[int] = None
        elif total is None:
            total_arg = None
            total_i = None
        else:
            total_i = max(0, int(total))
            total_arg = total_i
        is_terminal = total_i is not None and done_i >= total_i
        if (
            not force
            and phase is _UNSET
            and total is not None
            and done_i > 0
            and not is_terminal
            and (now - self._last_progress_mono) < PROGRESS_THROTTLE_S
        ):
            return
        self._last_progress_mono = now
        self._registry._update(
            self.id,
            done=done_i,
            total=total_arg,
            unit=unit,
            phase=phase,
        )

    def snapshot_record(self) -> Optional[_ActivityRecord]:
        return self._registry._get(self.id)

    def end(self) -> None:
        if self._ended:
            return
        self._ended = True
        self._registry._end(self.id)


class ServerActivityRegistry:
    """Process-wide registry of running server activities with lock-free snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.server_id = secrets.token_hex(8)
        self._rev = 0
        self._global_rev = 0
        self._scope_revs: dict[int, int] = {}
        self._entries: dict[str, _ActivityRecord] = {}
        # Immutable (rev, global_rev, scope_revs, tuple) replaced atomically under self._lock; readers never lock.
        self._snapshot_state: tuple[int, int, dict[int, int], tuple[_ActivityRecord, ...]] = (0, 0, {}, ())

    @property
    def _snapshot(self) -> tuple[_ActivityRecord, ...]:
        return self._snapshot_state[3]

    def _publish_locked(self, affected_scope: Any = _UNSET) -> None:
        self._rev += 1
        if affected_scope is _UNSET:
            self._global_rev += 1
            for k in list(self._scope_revs):
                self._scope_revs[k] += 1
        elif affected_scope is None:
            self._global_rev += 1
        else:
            self._scope_revs[affected_scope] = self._scope_revs.get(affected_scope, 0) + 1
            if len(self._scope_revs) > 4096:
                active_scopes = {r.state_key for r in self._entries.values() if r.state_key is not None}
                for k in list(self._scope_revs):
                    if k not in active_scopes:
                        del self._scope_revs[k]
                        if len(self._scope_revs) <= 2048:
                            break
        self._snapshot_state = (self._rev, self._global_rev, dict(self._scope_revs), tuple(self._entries.values()))

    def revision(self) -> int:
        return self._snapshot_state[0]

    def begin(
        self,
        kind: str,
        label: str,
        *,
        state: Any = None,
        state_key: Optional[int] = None,
        dataset: Optional[str] = None,
        datasets: Optional[Iterable[str]] = None,
        panel: Optional[str] = None,
        panels: Optional[Iterable[str]] = None,
        phase: Optional[str] = None,
        done: Optional[int] = None,
        total: Optional[int] = None,
        unit: Optional[str] = None,
        waiting_on_lock: Optional[str] = None,
        background: bool = False,
    ) -> ActivityHandle:
        now_wall = time.time()
        now_mono = time.monotonic()
        primary_ds, all_ds = _normalize_datasets(dataset, datasets)
        primary_panel, all_panels = _normalize_datasets(panel, panels)
        skey = state_key if state_key is not None else state_key_for(state)
        with self._lock:
            activity_id = f"srv-{secrets.token_hex(6)}"
            while activity_id in self._entries:
                activity_id = f"srv-{secrets.token_hex(6)}"
            rec = _ActivityRecord(
                id=activity_id,
                kind=str(kind),
                label=str(label),
                state_key=skey,
                dataset=primary_ds,
                datasets=all_ds,
                panel=primary_panel,
                panels=all_panels,
                started=now_wall,
                started_ms=int(now_wall * 1000),
                started_mono=now_mono,
                phase=str(phase) if phase is not None else None,
                done=int(done) if done is not None else None,
                total=int(total) if total is not None else None,
                unit=str(unit) if unit is not None else None,
                waiting_on_lock=str(waiting_on_lock) if waiting_on_lock is not None else None,
                background=bool(background),
            )
            self._entries[activity_id] = rec
            self._publish_locked(skey)
        return ActivityHandle(self, activity_id, rec.kind)

    def _get(self, activity_id: str) -> Optional[_ActivityRecord]:
        for rec in self._snapshot_state[3]:
            if rec.id == activity_id:
                return rec
        return None

    def _update(
        self,
        activity_id: str,
        *,
        label: Any = _UNSET,
        phase: Any = _UNSET,
        done: Any = _UNSET,
        total: Any = _UNSET,
        unit: Any = _UNSET,
        waiting_on_lock: Any = _UNSET,
        dataset: Any = _UNSET,
        datasets: Any = _UNSET,
        panel: Any = _UNSET,
        panels: Any = _UNSET,
        background: Any = _UNSET,
    ) -> None:
        with self._lock:
            cur = self._entries.get(activity_id)
            if cur is None:
                return
            changes: dict[str, Any] = {}
            if label is not _UNSET and label is not None:
                changes["label"] = str(label)
            if phase is not _UNSET:
                changes["phase"] = None if phase is None else str(phase)
            if done is not _UNSET:
                changes["done"] = None if done is None else max(0, int(done))
            if total is not _UNSET:
                changes["total"] = None if total is None else max(0, int(total))
            if unit is not _UNSET:
                changes["unit"] = None if unit is None else str(unit)
            if waiting_on_lock is not _UNSET:
                changes["waiting_on_lock"] = None if waiting_on_lock is None else str(waiting_on_lock)
            if dataset is not _UNSET or datasets is not _UNSET:
                next_ds = cur.dataset if dataset is _UNSET else dataset
                next_dss = cur.datasets if datasets is _UNSET else datasets
                primary_ds, all_ds = _normalize_datasets(next_ds, next_dss)
                changes["dataset"] = primary_ds
                changes["datasets"] = all_ds
            if panel is not _UNSET or panels is not _UNSET:
                next_p = cur.panel if panel is _UNSET else panel
                next_ps = cur.panels if panels is _UNSET else panels
                primary_p, all_ps = _normalize_datasets(next_p, next_ps)
                changes["panel"] = primary_p
                changes["panels"] = all_ps
            if background is not _UNSET:
                changes["background"] = bool(background)
            if not changes:
                return
            updated = replace(cur, **changes)
            if updated == cur:
                return
            self._entries[activity_id] = updated
            self._publish_locked(updated.state_key)

    def _end(self, activity_id: str) -> None:
        with self._lock:
            cur = self._entries.pop(activity_id, None)
            if cur is None:
                return
            self._publish_locked(cur.state_key)

    def snapshot_with_rev(
        self,
        *,
        state_key: Optional[int] = None,
        include_global: bool = True,
        include_background: bool = False,
        all_states: bool = False,
        allowed_kinds: Optional[frozenset[str]] = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Atomic lock-free ``(rev, activities)`` snapshot (oldest first)."""
        total_rev, global_rev, scope_revs, records = self._snapshot_state
        if all_states or state_key is None:
            rev = total_rev
        else:
            rev = scope_revs.get(state_key, 0) + (global_rev if include_global else 0)
        if not records:
            return rev, []
        now_mono = time.monotonic()
        out: list[dict[str, Any]] = []
        for rec in records:
            if rec.background and not include_background:
                continue
            if allowed_kinds is not None and rec.kind not in allowed_kinds:
                continue
            if not all_states and state_key is not None:
                if rec.state_key is None:
                    if not include_global:
                        continue
                elif rec.state_key != state_key:
                    continue
            out.append(rec.to_dict(now_mono))
        return rev, out

    def snapshot(
        self,
        *,
        state_key: Optional[int] = None,
        include_global: bool = True,
        include_background: bool = False,
        all_states: bool = False,
    ) -> list[dict[str, Any]]:
        """Lock-free snapshot of currently running server activities (oldest first)."""
        return self.snapshot_with_rev(
            state_key=state_key,
            include_global=include_global,
            include_background=include_background,
            all_states=all_states,
        )[1]

    def clear(self) -> None:
        """Clear all entries (for tests)."""
        with self._lock:
            self._entries.clear()
            self._publish_locked()


_registry = ServerActivityRegistry()
_thread_local = threading.local()


def get_registry() -> ServerActivityRegistry:
    return _registry


def _stack() -> list[ActivityHandle]:
    stack = getattr(_thread_local, "stack", None)
    if stack is None:
        stack = _thread_local.stack = []
    return stack


def current_activity() -> Optional[ActivityHandle]:
    """Innermost active server activity on this worker thread, or None."""
    stack = getattr(_thread_local, "stack", None)
    if not stack:
        return None
    for idx in range(len(stack) - 1, -1, -1):
        if not stack[idx]._ended:
            return stack[idx]
    return None


def _test_slow_ms(kind: str) -> int:
    raw = os.environ.get(TEST_SLOW_OPS_ENV, "").strip()
    if not raw:
        return 0
    for token in raw.split(","):
        part = token.strip()
        if not part or ":" not in part:
            continue
        k, val = part.split(":", 1)
        k = k.strip()
        if k == kind or k == "*":
            try:
                ms = int(val.strip())
                if ms > 0:
                    return ms
            except ValueError:
                continue
    return 0


def maybe_test_delay(
    kind: str,
    handle: Optional[ActivityHandle] = None,
    *,
    steps: int = 4,
    total: Optional[int] = None,
    unit: Optional[str] = None,
    phases: Optional[tuple[str, ...]] = None,
) -> None:
    """Test-only hook enabled strictly by ``FIBERBROWSER_TEST_SLOW_OPS``.

    No-op in production. When enabled in Playwright/pytest tests, sleeps in small
    increments while emitting real phase/progress updates on ``handle``.
    """
    ms = _test_slow_ms(kind)
    if ms <= 0:
        return
    target = handle or current_activity()
    n = max(1, int(steps))
    chunk = (ms / 1000.0) / n
    for i in range(n):
        if target is not None:
            patch_phase = phases[min(i, len(phases) - 1)] if phases else _UNSET
            if total is not None and total > 0:
                done = max(1, int(round(((i + 1) / n) * total))) if i < n - 1 else total
                target.set_progress(done, total, unit=unit if unit is not None else _UNSET, phase=patch_phase, force=True)
            elif patch_phase is not _UNSET:
                target.update(phase=patch_phase)
        time.sleep(chunk)


@contextmanager
def adopt_activity(handle: Optional[ActivityHandle]) -> Iterator[Optional[ActivityHandle]]:
    """Attach an already-begun ActivityHandle to this worker thread's stack and end it on exit."""
    if handle is None:
        yield None
        return
    stack = _stack()
    stack.append(handle)
    try:
        yield handle
    finally:
        for i in range(len(stack) - 1, -1, -1):
            if stack[i] is handle:
                del stack[i]
                break
        handle.end()


@contextmanager
def track_activity(
    kind: str,
    label: str,
    *,
    state: Any = None,
    state_key: Optional[int] = None,
    dataset: Optional[str] = None,
    datasets: Optional[Iterable[str]] = None,
    panel: Optional[str] = None,
    panels: Optional[Iterable[str]] = None,
    phase: Optional[str] = None,
    done: Optional[int] = None,
    total: Optional[int] = None,
    unit: Optional[str] = None,
    background: bool = False,
) -> Iterator[ActivityHandle]:
    """Register a running server operation for the duration of a ``with`` block."""
    handle = _registry.begin(
        kind,
        label,
        state=state,
        state_key=state_key,
        dataset=dataset,
        datasets=datasets,
        panel=panel,
        panels=panels,
        phase=phase,
        done=done,
        total=total,
        unit=unit,
        background=background,
    )
    stack = _stack()
    stack.append(handle)
    try:
        yield handle
    finally:
        for i in range(len(stack) - 1, -1, -1):
            if stack[i] is handle:
                del stack[i]
                break
        handle.end()


@contextmanager
def track_phase_or_activity(
    kind: str,
    label: str,
    *,
    phase: Optional[str] = None,
    state: Any = None,
    dataset: Optional[str] = None,
    datasets: Optional[Iterable[str]] = None,
    panel: Optional[str] = None,
    panels: Optional[Iterable[str]] = None,
    done: Optional[int] = None,
    total: Optional[int] = None,
    unit: Optional[str] = None,
    background: bool = False,
) -> Iterator[ActivityHandle]:
    """Attach as a phase to the thread's current activity when one exists for a
    compatible scope; otherwise register a standalone server activity.

    Keeps nested helpers (BAM open, working-set build, SV summary, speculative
    projection warm-up) from creating duplicate rows or leaking incompatible
    outer progress denominators into inner phases, while still registering them
    whenever they are invoked directly.
    """
    parent = current_activity()
    if parent is not None:
        prev = parent.snapshot_record()
        if prev is not None:
            same_dataset = (
                not dataset
                or not prev.datasets
                or str(dataset) in prev.datasets
            )
            if same_dataset:
                patch_phase = phase or label.rstrip("….")
                # Reset incompatible outer progress counters (e.g. "2 panels") while
                # entering a sub-phase (e.g. decoding reads), and restore on exit.
                parent.update(
                    phase=patch_phase,
                    done=done,
                    total=total,
                    unit=unit,
                )
                try:
                    yield parent
                finally:
                    parent.update(
                        phase=prev.phase,
                        done=prev.done,
                        total=prev.total,
                        unit=prev.unit,
                    )
                return
    with track_activity(
        kind,
        label,
        state=state,
        dataset=dataset,
        datasets=datasets,
        panel=panel,
        panels=panels,
        phase=phase,
        done=done,
        total=total,
        unit=unit,
        background=background,
    ) as handle:
        yield handle


@contextmanager
def waiting_on_lock(reason: str = "Waiting for another job…") -> Iterator[None]:
    """Annotate the current thread's active server activity while waiting on a lock."""
    handle = current_activity()
    if handle is None:
        yield
        return
    handle._lock_wait_stack.append(reason)
    handle.update(waiting_on_lock=reason)
    try:
        yield
    finally:
        if handle._lock_wait_stack:
            handle._lock_wait_stack.pop()
        prev = handle._lock_wait_stack[-1] if handle._lock_wait_stack else None
        handle.update(waiting_on_lock=prev)


def update_current_progress(
    done: int,
    total: Any = _UNSET,
    *,
    unit: Any = _UNSET,
    phase: Any = _UNSET,
    force: bool = False,
) -> None:
    """Update progress on the current thread's activity if one is registered."""
    handle = current_activity()
    if handle is not None:
        handle.set_progress(done, total, unit=unit, phase=phase, force=force)


def update_current_phase(phase: Optional[str]) -> None:
    """Update phase on the current thread's activity if one is registered."""
    handle = current_activity()
    if handle is not None:
        handle.update(phase=phase)


# Sentinel indicating a visitor/session with no active state yet.
_NO_PUBLIC_SESSION = -1


def _peek_session(manager: Any, key: str) -> Any:
    """Lock-free dict peek on SessionManager/SandboxManager/WorkspaceManager/MemberStateManager."""
    if manager is None or not key:
        return None
    sessions = getattr(manager, "sessions", None)
    if isinstance(sessions, dict):
        return sessions.get(key)
    return None


def is_isolated_runtime() -> bool:
    """True when sessions are isolated across users/visitors/workspaces/sandboxes."""
    from services.runtime import current_sandbox_id, current_workspace_id, get_lab_mode, get_public_mode
    from state.runtime_state import get_session_manager
    if current_workspace_id() is not None or current_sandbox_id() is not None:
        return True
    if get_lab_mode() or get_public_mode():
        return True
    sm = get_session_manager()
    return sm is not None and bool(getattr(sm, "enabled", False))


def peek_request_state(request: Any) -> tuple[Any, Optional[int], bool]:
    """Peek at the request's existing BrowserState WITHOUT taking state/BAM/session
    locks and WITHOUT creating or forking a session.

    Returns ``(state_or_None, state_key, include_global)``.
    Isolated modes (workspaces, sandboxes, lab servers, session-isolated public
    servers) always set ``include_global=False`` so unscoped activities never
    leak across users or workspaces.
    """
    from services.runtime import current_lab_user, current_sandbox_id, current_workspace_id, get_lab_mode
    from state.runtime_state import get_browser_state, get_session_manager

    workspace_id = current_workspace_id()
    if workspace_id is not None:
        from state.workspace import get_workspace_manager
        mgr = get_workspace_manager()
        if mgr is not None:
            if get_lab_mode():
                user = current_lab_user()
                owners = getattr(mgr, "owners", None)
                if user is None or not isinstance(owners, dict) or owners.get(workspace_id) != user.name:
                    return None, _NO_PUBLIC_SESSION, False
            st = _peek_session(mgr, workspace_id)
            if st is not None:
                return st, state_key_for(st), False
        return None, _NO_PUBLIC_SESSION, False

    sandbox_id = current_sandbox_id()
    if sandbox_id is not None:
        from state.sandbox import get_sandbox_manager
        st = _peek_session(get_sandbox_manager(), sandbox_id)
        if st is not None:
            return st, state_key_for(st), False
        return None, _NO_PUBLIC_SESSION, False

    if get_lab_mode():
        user = current_lab_user()
        if user is not None:
            from services.lab.members import get_member_manager
            st = _peek_session(get_member_manager(), "member:" + user.name)
            if st is not None:
                return st, state_key_for(st), False
            return None, _NO_PUBLIC_SESSION, False
        # Anonymous public-catalog visitor on a lab server: resolve their cookie session only.
        sm = get_session_manager()
        if sm is not None and getattr(sm, "enabled", False) and request is not None:
            sid = request.cookies.get("fiberhmm_sid")
            st = _peek_session(sm, sid) if sid else None
            if st is not None:
                return st, state_key_for(st), False
        return None, _NO_PUBLIC_SESSION, False

    sm = get_session_manager()
    if sm is not None and getattr(sm, "enabled", False):
        if request is not None:
            sid = request.cookies.get("fiberhmm_sid")
            st = _peek_session(sm, sid) if sid else None
            if st is not None:
                return st, state_key_for(st), False
        return None, _NO_PUBLIC_SESSION, False

    # Support FastAPI dependency overrides in unit tests (zero-arg lambdas returning a BrowserState).
    if request is not None:
        app = getattr(request, "app", None)
        overrides = getattr(app, "dependency_overrides", None)
        if isinstance(overrides, dict):
            from state.dependencies import get_state as _dep_get_state
            fn = overrides.get(_dep_get_state)
            if callable(fn):
                try:
                    st = fn()
                    if st is not None:
                        return st, state_key_for(st), True
                except TypeError:
                    pass

    base = get_browser_state()
    if base is None:
        return None, None, True
    return base, state_key_for(base), True


def resolve_request_state_key(request: Any) -> tuple[Optional[int], bool]:
    """Peek at ``(state_key, include_global)`` without locks or session creation."""
    _, state_key, include_global = peek_request_state(request)
    return state_key, include_global


def list_activities_for_state(
    state: Any = None,
    *,
    include_background: bool = False,
    include_global: Optional[bool] = None,
) -> list[dict[str, Any]]:
    """Lock-free activity list scoped to ``state``."""
    if state is None:
        return _registry.snapshot(all_states=True, include_background=include_background)
    inc_global = (not is_isolated_runtime()) if include_global is None else bool(include_global)
    return _registry.snapshot(
        state_key=state_key_for(state),
        include_global=inc_global,
        include_background=include_background,
    )


def activity_response_payload(
    request: Any = None,
    *,
    include_background: bool = False,
) -> dict[str, Any]:
    """Build the JSON payload for ``GET /api/activity`` with zero locks and zero I/O."""
    from services.remote_access import current_request_is_remote
    is_remote = current_request_is_remote()
    state_key, include_global = resolve_request_state_key(request)
    if is_remote:
        include_global = False
        include_background = False
    rev, items = _registry.snapshot_with_rev(
        state_key=state_key,
        include_global=include_global,
        include_background=include_background,
        allowed_kinds=_REMOTE_SAFE_KINDS if is_remote else None,
    )
    return {
        "activities": items,
        "rev": rev,
        "server_id": _registry.server_id,
        "server_time_ms": int(time.time() * 1000),
    }
