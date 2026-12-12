"""Dictation: one short recording in, the words it said out."""

from pydantic import BaseModel


class SpeechTranscript(BaseModel):
    text: str
