"""Contribution mode: dynamic (from free space) or static (a fixed amount)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from .. import autofill
from .. import runtime as rt
from .. import settings
from ..schemas import ContributionRequest

router = APIRouter()


@router.get("/api/contribution")
async def get_contribution():
    cfg = await asyncio.to_thread(autofill.load_config, rt.DATA_DIR)
    return {**cfg, "state": dict(autofill.state)}


@router.put("/api/contribution")
async def put_contribution(req: ContributionRequest):
    patch = req.model_dump(exclude_unset=True)
    if not patch:
        raise HTTPException(status_code=400, detail="no contribution settings provided")
    try:
        keys = autofill.validate_patch(patch)
        await asyncio.to_thread(settings.save_settings, rt.DATA_DIR, keys)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    autofill.wake()
    rt._clear_snapshot_cache()
    cfg = await asyncio.to_thread(autofill.load_config, rt.DATA_DIR)
    return {"ok": True, **cfg}
