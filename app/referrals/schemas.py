from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class Attachment(BaseModel):
    type: Literal["lab", "prescription", "document", "summary"]
    id: str | None = None


class External(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    specialty: str | None = Field(default=None, max_length=80)
    contact: str = Field(min_length=3, max_length=160)

    @field_validator("name", "contact")
    @classmethod
    def _strip(cls, v):
        v = v.strip()
        if len(v) < 2:
            raise ValueError("cannot be blank")
        return v


class ReferralIn(BaseModel):
    patient_id: str
    to_doctor_id: str | None = None
    external: External | None = None
    reason: str = Field(min_length=3, max_length=300)
    urgency: Literal["routine", "soon", "urgent"] = "routine"
    note: str = Field(min_length=3, max_length=2000)
    note_machine_drafted: bool = False
    note_confirmed: bool = False
    attachments: list[Attachment] = Field(default_factory=list, max_length=30)
    summary_confirmed: bool = False
    access_days: int = Field(default=30, ge=1, le=90)

    @field_validator("reason", "note")
    @classmethod
    def _strip(cls, v):
        v = v.strip()
        if len(v) < 3:
            raise ValueError("cannot be blank")
        return v

    @model_validator(mode="after")
    def _one_target(self):
        if bool(self.to_doctor_id) == bool(self.external):
            raise ValueError("give either to_doctor_id or external, not both and not neither")
        return self


class DraftNoteIn(BaseModel):
    patient_id: str


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class CompleteIn(BaseModel):
    reply_text: str = Field(min_length=3, max_length=3000)

    @field_validator("reply_text")
    @classmethod
    def _strip(cls, v):
        v = v.strip()
        if len(v) < 3:
            raise ValueError("cannot be blank")
        return v


class AcceptIn(BaseModel):
    access_days: int | None = Field(default=None, ge=1, le=90)
