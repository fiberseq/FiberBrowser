"""Where each record of a region starts in its BAM, so a named load seeks to its named records (cold refill).

A named-read load (``read_sampling.named_decode``: a cluster refill's visible clusters) passes over every record of
the region that is not named, before reading its tags. The first such load at a region notes, as it scans, where
each record it is given begins (the BGZF virtual offset after the record before it) and who it is (name, start,
end, flag). A later named load of the same file and region then reads only its named records, in file order, by
seeking to them: the same records, in the same order, as the scan would hand it (the scan's other records are
passed over on their names before anything is counted: ``compact_read_loader.eligible_segment``).

Each record read through a seek is checked against its noted identity; any difference (or a file that changed)
abandons the seek before a record is handed on, and the load scans as before. A region index is kept only from a
scan that ran to its end, and only per (file path, size, mtime, contig, start, end).
"""
from __future__ import annotations

import os
import threading
from array import array
from collections import OrderedDict
from contextlib import nullcontext
from contextvars import ContextVar
from typing import List, Optional, Sequence, Tuple

# Named records' entries for a load decoded in another process (services/parallel_reads.decode_bam_partition):
# the parent's index, already reduced to the named records.
named_record_offsets: ContextVar[Optional["NamedOffsets"]] = ContextVar("named_record_offsets", default=None)

#: Regions kept (least recently used dropped first), and the largest region noted (records).
MAX_REGIONS = 4
MAX_RECORDS = 3_000_000
#: Records read past a seek point before the noted record must have come (records the region iterator skipped:
#: they start before the region and end before it).
MAX_FORWARD = 200_000

_lock = threading.Lock()
_regions: "OrderedDict[tuple, RegionOffsets]" = OrderedDict()
_capture_enabled = True


class RegionOffsets:
    """Every record a region's fetch yielded, in order: its seek point (None for the first) and identity."""

    __slots__ = ("names", "seek", "starts", "ends", "flags")

    def __init__(self):
        self.names: List[str] = []
        self.seek = array("q")      # -1: none (the first record: read through the region's fetch)
        self.starts = array("q")
        self.ends = array("q")
        self.flags = array("l")

    def __len__(self):
        return len(self.names)

    def named(self, keep) -> "NamedOffsets":
        """The entries of the records whose names ``keep`` accepts, in file order."""
        out = NamedOffsets()
        names, seek, starts, ends, flags = self.names, self.seek, self.starts, self.ends, self.flags
        for i, name in enumerate(names):
            if keep(name):
                out.names.append(name)
                out.seek.append(seek[i])
                out.starts.append(starts[i])
                out.ends.append(ends[i])
                out.flags.append(flags[i])
        return out


class NamedOffsets(RegionOffsets):
    """A region's entries reduced to a load's named records (picklable for the decode workers)."""

    __slots__ = ()

    def __getstate__(self):
        return (self.names, self.seek, self.starts, self.ends, self.flags)

    def __setstate__(self, state):
        self.names, self.seek, self.starts, self.ends, self.flags = state


def file_key(path: str, chrom: str, start: int, end: int) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.realpath(path), st.st_size, st.st_mtime_ns, str(chrom), int(start), int(end))


def lookup(path: str, chrom: str, start: int, end: int) -> Optional[RegionOffsets]:
    key = file_key(path, chrom, start, end)
    if key is None:
        return None
    with _lock:
        found = _regions.get(key)
        if found is not None:
            _regions.move_to_end(key)
        return found


def _store(key: tuple, offsets: RegionOffsets) -> None:
    with _lock:
        _regions[key] = offsets
        _regions.move_to_end(key)
        while len(_regions) > MAX_REGIONS:
            _regions.popitem(last=False)


def clear() -> None:
    with _lock:
        _regions.clear()


def set_capture(enabled: bool) -> None:
    """Tests and benchmarks: note (True, the default) or never note region offsets."""
    global _capture_enabled
    _capture_enabled = bool(enabled)


def _leased(bam):
    from services.file_handles import SharedHandle
    return bam.lease() if isinstance(bam, SharedHandle) else nullcontext(bam)


def capturing_fetch(bam, path: str, chrom: str, start: int, end: int):
    """``bam.fetch(chrom, start, end)``, noting each record's seek point and identity; the region's offsets are
    kept when the fetch runs to its end (a load that stops early keeps nothing)."""
    key = file_key(path, chrom, start, end) if _capture_enabled else None
    if key is None:
        yield from bam.fetch(chrom, start, end)
        return
    offsets = RegionOffsets()
    names, seek, starts, ends, flags = offsets.names, offsets.seek, offsets.starts, offsets.ends, offsets.flags
    with _leased(bam) as raw:
        iterator = raw.fetch(chrom, start, end)
        tell = raw.tell
        point = -1
        noting = True
        try:
            for record in iterator:
                if noting:
                    names.append(record.query_name)
                    seek.append(point)
                    starts.append(record.reference_start)
                    ends.append(record.reference_end if record.reference_end is not None else -1)
                    flags.append(record.flag)
                    point = tell()
                    if len(names) > MAX_RECORDS:
                        noting = False
                        offsets = None
                        names = seek = starts = ends = flags = None
                yield record
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()
    if offsets is not None and noting and file_key(path, chrom, start, end) == key:
        _store(key, offsets)


def _same(record, entries: RegionOffsets, i: int) -> bool:
    end = record.reference_end if record.reference_end is not None else -1
    return (record.query_name == entries.names[i] and record.reference_start == entries.starts[i]
            and end == entries.ends[i] and record.flag == entries.flags[i])


def seek_named(bam, chrom: str, start: int, end: int, entries: RegionOffsets) -> Optional[list]:
    """The named records, in file order, read by seeking (None: a record differs from its entry; scan instead)."""
    if not len(entries):
        return []
    out = []
    with _leased(bam) as raw:
        i = 0
        if entries.seek[0] < 0:
            iterator = raw.fetch(chrom, start, end)
            try:
                record = next(iterator, None)
            finally:
                close = getattr(iterator, "close", None)
                if close is not None:
                    close()
            if record is None or not _same(record, entries, 0):
                return None
            out.append(record)
            i = 1
        position = None
        for i in range(i, len(entries)):
            point = entries.seek[i]
            if point < 0:
                return None
            if position != point:
                raw.seek(point)
            for _ in range(MAX_FORWARD):
                try:
                    record = next(raw)
                except StopIteration:
                    return None
                if _same(record, entries, i):
                    break
            else:
                return None
            out.append(record)
            position = raw.tell()
    return out


def region_records(bam, path: str, chrom: str, start: int, end: int, *, named: bool, keep=None,
                   in_process: bool = True):
    """The records a load reads for ``chrom:start-end``: a named load's named records by seeking when the region's
    offsets are known (from the decode workers' parent, or noted here), else the region's fetch (noting offsets
    for a later named load when ``named`` and ``in_process``)."""
    if named and keep is not None:
        entries = named_record_offsets.get()
        if entries is None and in_process:
            region = lookup(path, chrom, start, end)
            entries = region.named(keep) if region is not None else None
        if entries is not None:
            records = seek_named(bam, chrom, start, end, entries)
            if records is not None:
                return iter(records)
        if in_process:
            return capturing_fetch(bam, path, chrom, start, end)
    return bam.fetch(chrom, start, end)
