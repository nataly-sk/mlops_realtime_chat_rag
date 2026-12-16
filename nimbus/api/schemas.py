from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field

Service = Literal["upload", "auth", "search"]


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: Service
    subject: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=1000)
    priority: Literal["P2", "P3"]


class Account(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class ServiceStatus(BaseModel):
    service_id: Service
    region: str
    status: str
    incident_id: str | None
    description: str


class TicketResult(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: Service
    subject: str
    description: str
    priority: str
    status: str


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=1000)
    idempotency_key: str = Field(min_length=1, max_length=100)


class Fact(BaseModel):
    value: str = Field(min_length=1, max_length=300)


class Confirm(BaseModel):
    proposal: UUID
    idempotency_key: str = Field(min_length=1, max_length=100)
