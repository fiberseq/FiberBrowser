"""Features (footprint classes, plugin packs' kinds) as things the read panel clusters, sorts and filters on."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException

from state.dependencies import get_state

router = APIRouter(tags=["features"])


@router.post('/api/features/states')
async def feature_states(request: dict, state=Depends(get_state)):
    """Per-read states ('1' member, '0' not, '.' not evaluated) of the selected features, per dataset and read name."""
    from services.feature_states import feature_states as compute
    if not isinstance(request, dict):
        raise HTTPException(status_code=422, detail='Request must be an object')
    try:
        policy = request.get('policy')
        if policy is not None:
            from services.variant_policy import parse_policy
            policy = parse_policy(policy)
        # Graph insertions named by their graph feature: the graph carrier rule (async helper), read once here.
        from services.variant_states import graph_scope, prefetch_graph
        hits = [f.get('hub_hit') for f in (request.get('features') or []) if isinstance(f, dict) and isinstance(f.get('hub_hit'), dict)]
        graph = await prefetch_graph(state, hits, policy) if hits else None
        with graph_scope(graph):
            return await asyncio.to_thread(compute, state, request.get('features'), policy,
                                           request.get('population') or 'current', request.get('view'))
    except KeyError as error:
        raise HTTPException(status_code=404, detail='The run of a selected feature is not in this session') from error
    except ValueError as error:
        status = getattr(error, 'status', None)
        if isinstance(status, int) and status != 422:   # the carrier façade's refusals (403 for remote viewers, ...)
            raise HTTPException(status_code=status, detail=str(error)) from error
        raise HTTPException(status_code=422, detail=str(error)) from error
    except TypeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
