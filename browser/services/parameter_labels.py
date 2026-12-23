"""Plain-language labels for the FiberHMM parameter schemas the panels render.

FiberHMM 3.3.1+ ships short labels, help, an ``advanced`` flag (False = shown without expanding Advanced),
``choice_labels`` and ``GROUP_LABELS`` itself. With an older FiberHMM installed, ``with_plain_labels`` fills
the same wording in from ``parameter_labels.json`` so the panels read the same either way. Display only:
parameter keys, defaults, ranges and choices are never touched.
"""
from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _table() -> dict:
    return json.loads((Path(__file__).with_name('parameter_labels.json')).read_text(encoding='utf-8'))


def with_plain_labels(schema: str, groups: dict, group_labels: dict | None = None) -> tuple[dict, dict]:
    """``(groups, group_labels)`` with plain wording.

    A control that already carries ``advanced`` (a FiberHMM that ships its own wording) is left as it is; one
    without it takes the table's label, help, advanced flag and choice labels when the table has its key, and
    otherwise is marked advanced. ``group_labels`` from FiberHMM win over the table's.
    """
    table = _table().get(schema, {})
    known = table.get('controls', {})
    out = copy.deepcopy(groups)
    for group, controls in out.items():
        for control in controls:
            if 'advanced' in control:
                continue
            plain = known.get(f"{group}.{control.get('name')}")
            if plain:
                control.update({k: v for k, v in plain.items() if k in ('label', 'help', 'advanced', 'choice_labels')})
            control.setdefault('advanced', True)
    # FiberHMM before 3.3 has no CpG mask choice (input.use_m5c): its on/off switch is then the Basic CpG control.
    inputs = {c.get('name'): c for c in out.get('input', [])}
    if schema == 'consensus' and 'use_m5c' not in inputs and 'ddda_m5c_correction' in inputs \
            and 'advanced' not in next(c for c in groups['input'] if c.get('name') == 'ddda_m5c_correction'):
        inputs['ddda_m5c_correction']['advanced'] = False
    return out, {**table.get('group_labels', {}), **(group_labels or {})}
