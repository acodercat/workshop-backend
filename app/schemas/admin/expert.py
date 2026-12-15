"""Request / response models for the console's expert list."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.models.expert import ExpertStatus


class ExpertResponse(BaseModel):
    """One expert, in any status, with its canonical display text.

    ``sort_order`` is read-only here: ``scripts/upload_expert.py`` writes it
    from the file on every upload, so a value set in the console would be
    lost on the next one.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    display_name: str
    title: str
    skills: list[str]
    sort_order: int
    status: ExpertStatus
    updated_at: datetime


class ExpertUpdate(BaseModel):
    """Move an expert through its lifecycle — the one thing the upload
    script leaves to whoever runs it."""

    status: ExpertStatus
