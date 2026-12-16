from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


class AmcSettingItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str = Field(..., description="Stable key matching ^[a-z0-9][a-z0-9_]{0,49}$")
    label: str = Field(..., description="Display label")
    unit: Optional[str] = Field(None, description="Entitlement unit (visit, call, hour, amount, report, item)")
    counted_by: Optional[str] = Field(None, description="Entitlement source (tickets, visits, manual)")
    active: bool = Field(True, description="Whether this option can be chosen for new plans")
    sort: int = Field(0, description="Display order")


class AmcSettingsResponse(BaseModel):
    coverage_types: List[AmcSettingItem]
    entitlement_kinds: List[AmcSettingItem]
    exclusions: List[AmcSettingItem]


class AmcSettingsListUpdate(BaseModel):
    items: List[AmcSettingItem]
