"""Pydantic request models. All coordinates are integer pixels."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class Box(BaseModel):
    """An integer pixel rectangle, origin at the top-left corner."""

    model_config = ConfigDict(extra="forbid")

    x: int = Field(..., ge=0, description="Left edge, pixels from the left")
    y: int = Field(..., ge=0, description="Top edge, pixels from the top")
    w: int = Field(..., ge=1, description="Width in pixels, at least 1")
    h: int = Field(..., ge=1, description="Height in pixels, at least 1")


class BoxList(BaseModel):
    """A whole replaceable group of boxes (keep or forbidden)."""

    model_config = ConfigDict(extra="forbid")

    boxes: list[Box]


class ApprovalRequest(BaseModel):
    """Body for crop approval. Omit ``box`` to approve the recommendation."""

    model_config = ConfigDict(extra="forbid")

    box: Box | None = None
