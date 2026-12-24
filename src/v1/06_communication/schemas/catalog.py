from typing import Literal, Optional

from pydantic import BaseModel


class EventDefResponse(BaseModel):
    code: str
    module: str
    label: str
    description: str
    audience: Literal["staff", "customer", "both"]
    default_channels: list[str]
    default_customer_channels: list[str]
    default_recipients: list[str]
    variables: list[str]
    locked_default: bool
    available_recipients: list[str]
    raised: bool
    customer_raised: bool
    blocked_customer_channels: list[str]
    allowed_channels: Optional[list[str]] = None


class CatalogModule(BaseModel):
    module: str
    label: str
    events: list[EventDefResponse]


class CatalogResponse(BaseModel):
    modules: list[CatalogModule]
