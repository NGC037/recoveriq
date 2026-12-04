from decimal import Decimal
from datetime import date
from typing import Literal, Union, Annotated
from uuid import UUID
from pydantic import BaseModel, Field

class VisitCreate(BaseModel):
    client_event_id: UUID
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    accuracy_meters: float | None = Field(default=None, ge=0.0)
    is_mock_location: bool = False
    outcome: Literal[
        "MET_BORROWER",
        "DOOR_LOCKED",
        "REFUSED_TO_PAY",
        "DISPUTE_RAISED",
        "HARDSHIP_REPORTED",
        "SAFETY_SOS_EMERGENCY",
    ]
    is_sos_triggered: bool = False

class NoteCreate(BaseModel):
    client_event_id: UUID
    language: Literal["en", "hi", "mr"] = "hi"
    raw_text: str = Field(min_length=1, max_length=2000)

class PTPCreate(BaseModel):
    promised_amount: Decimal = Field(gt=Decimal("0.00"), max_digits=14, decimal_places=2)
    promised_date: date

class OfflineVisitEvent(BaseModel):
    type: Literal["VISIT"]
    case_id: str
    client_event_id: UUID
    expected_version: int | None = Field(default=None, ge=1)
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    accuracy_meters: float | None = Field(default=None, ge=0.0)
    is_mock_location: bool = False
    outcome: Literal[
        "MET_BORROWER",
        "DOOR_LOCKED",
        "REFUSED_TO_PAY",
        "DISPUTE_RAISED",
        "HARDSHIP_REPORTED",
        "SAFETY_SOS_EMERGENCY",
    ] = "MET_BORROWER"

class OfflineNoteEvent(BaseModel):
    type: Literal["NOTE"]
    case_id: str
    client_event_id: UUID
    expected_version: int | None = Field(default=None, ge=1)
    language: Literal["en", "hi", "mr"] = "hi"
    raw_text: str = Field(min_length=1, max_length=2000)

OfflineEventItem = Annotated[
    Union[OfflineVisitEvent, OfflineNoteEvent],
    Field(discriminator="type")
]

class OfflineSyncBatch(BaseModel):
    events: list[OfflineEventItem] = Field(min_length=1, max_length=100)