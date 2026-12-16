"""Per-organization AMC settings (coverage types, entitlement kinds, exclusions)."""

import re
import uuid
from typing import Iterable, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import AmcSettingInUseError, AmcSettingsInvalidError
from models.amc import AmcPlan, AmcPlanVersion, AmcSettingsItem
from schemas.amc import AmcSettingItem, AmcSettingsListUpdate, AmcSettingsResponse

KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_]{0,49}$")

LIST_SLUGS: dict[str, str] = {
    "coverage-types": "coverage_type",
    "entitlement-kinds": "entitlement_kind",
    "exclusions": "exclusion",
}

ENTITLEMENT_UNITS = frozenset({"visit", "call", "hour", "amount", "report", "item"})
ENTITLEMENT_COUNTED_BY = frozenset({"tickets", "visits", "manual"})

DEFAULT_SETTINGS: dict[str, list[dict[str, object]]] = {
    "coverage_type": [
        {"key": "comprehensive", "label": "Comprehensive (labour and parts)"},
        {"key": "labour_only", "label": "Labour only (parts billed)"},
        {"key": "software_support", "label": "Software support"},
    ],
    "entitlement_kind": [
        {"key": "preventive_visit", "label": "Preventive visit", "unit": "visit", "counted_by": "visits"},
        {"key": "breakdown_call", "label": "Breakdown call", "unit": "call", "counted_by": "tickets"},
        {"key": "remote_support_hour", "label": "Remote support hour", "unit": "hour", "counted_by": "manual"},
        {"key": "parts_cover", "label": "Parts cover", "unit": "amount", "counted_by": "manual"},
        {"key": "health_report", "label": "Health report", "unit": "report", "counted_by": "manual"},
    ],
    "exclusion": [
        {"key": "consumables", "label": "Consumables"},
        {"key": "physical_damage", "label": "Physical or liquid damage"},
        {"key": "misuse", "label": "Misuse or unauthorised repair"},
        {"key": "upgrades", "label": "Upgrades and new installations"},
        {"key": "relocation", "label": "Moving equipment"},
        {"key": "power_issues", "label": "Damage from power problems"},
    ],
}


def _validate_items(list_name: str, items: list[AmcSettingItem]) -> list[AmcSettingItem]:
    if not items or len(items) > 100:
        raise AmcSettingsInvalidError("Provide between 1 and 100 items.", field="items")

    seen_keys: set[str] = set()
    cleaned: list[AmcSettingItem] = []
    for item in items:
        key = item.key.strip()
        if not KEY_PATTERN.match(key):
            raise AmcSettingsInvalidError(
                f"Key '{item.key}' must start with a lowercase letter or digit and use only a-z, 0-9 or _.",
                field="key",
            )
        if key in seen_keys:
            raise AmcSettingsInvalidError(f"Duplicate key '{key}'.", field="key")
        seen_keys.add(key)

        label = item.label.strip()
        if not label or len(label) > 120:
            raise AmcSettingsInvalidError(f"Label for '{key}' must be 1 to 120 characters.", field="label")

        if list_name == "entitlement_kind":
            if item.unit not in ENTITLEMENT_UNITS:
                raise AmcSettingsInvalidError(
                    f"Entitlement kind '{key}' needs a valid unit ({', '.join(sorted(ENTITLEMENT_UNITS))}).",
                    field="unit",
                )
            if item.counted_by not in ENTITLEMENT_COUNTED_BY:
                raise AmcSettingsInvalidError(
                    f"Entitlement kind '{key}' needs counted_by ({', '.join(sorted(ENTITLEMENT_COUNTED_BY))}).",
                    field="counted_by",
                )
            unit = item.unit
            counted_by = item.counted_by
        else:
            if item.unit is not None or item.counted_by is not None:
                raise AmcSettingsInvalidError(
                    f"Only entitlement kinds can set unit or counted_by (got on '{key}').",
                    field="unit" if item.unit is not None else "counted_by",
                )
            unit = None
            counted_by = None

        cleaned.append(
            AmcSettingItem(
                key=key,
                label=label,
                unit=unit,
                counted_by=counted_by,
                active=item.active,
                sort=item.sort,
            )
        )
    return cleaned


async def _keys_in_use(session: AsyncSession, org_id: uuid.UUID, list_name: str) -> set[str]:
    """Return setting keys referenced by any AMC plan version of this organization."""
    rows = (
        await session.execute(
            select(AmcPlanVersion.terms)
            .join(AmcPlan, AmcPlan.id == AmcPlanVersion.plan_id)
            .where(AmcPlan.organization_id == org_id)
        )
    ).scalars().all()

    used: set[str] = set()
    for terms in rows:
        if not isinstance(terms, dict):
            continue
        if list_name == "coverage_type":
            if key := terms.get("coverage_type"):
                used.add(str(key))
        elif list_name == "entitlement_kind":
            for ent in terms.get("entitlements") or []:
                if isinstance(ent, dict) and ent.get("kind"):
                    used.add(str(ent["kind"]))
        elif list_name == "exclusion":
            for key in terms.get("exclusions") or []:
                if key:
                    used.add(str(key))
    return used


def _check_in_use(
    list_name: str,
    in_use: set[str],
    existing: Iterable[AmcSettingsItem],
    new_items: list[AmcSettingItem],
) -> None:
    if not in_use:
        return
    existing_by_key = {row.key: row for row in existing}
    new_by_key = {item.key: item for item in new_items}
    blocked: list[str] = []
    for key in sorted(in_use):
        if key not in new_by_key:
            blocked.append(key)
            continue
        if list_name == "entitlement_kind":
            prev = existing_by_key.get(key)
            nxt = new_by_key[key]
            if prev is not None and (prev.unit != nxt.unit or prev.counted_by != nxt.counted_by):
                blocked.append(key)
    if blocked:
        raise AmcSettingInUseError(blocked)


class AmcSettingsService:
    @staticmethod
    async def ensure_seeded(session: AsyncSession, org_id: uuid.UUID) -> None:
        existing_any = (
            await session.execute(
                select(AmcSettingsItem.id).where(AmcSettingsItem.organization_id == org_id).limit(1)
            )
        ).first()
        if existing_any is not None:
            return
        rows: list[AmcSettingsItem] = []
        for list_name, entries in DEFAULT_SETTINGS.items():
            for idx, entry in enumerate(entries):
                rows.append(
                    AmcSettingsItem(
                        organization_id=org_id,
                        list_name=list_name,
                        key=str(entry["key"]),
                        label=str(entry["label"]),
                        unit=entry.get("unit"),  # type: ignore[arg-type]
                        counted_by=entry.get("counted_by"),  # type: ignore[arg-type]
                        active=True,
                        sort=idx,
                    )
                )
        session.add_all(rows)
        await session.flush()

    @staticmethod
    async def get_settings(session: AsyncSession, org_id: uuid.UUID) -> AmcSettingsResponse:
        await AmcSettingsService.ensure_seeded(session, org_id)
        rows = (
            await session.execute(
                select(AmcSettingsItem)
                .where(AmcSettingsItem.organization_id == org_id)
                .order_by(AmcSettingsItem.sort.asc(), AmcSettingsItem.key.asc())
            )
        ).scalars().all()
        grouped: dict[str, list[AmcSettingItem]] = {
            "coverage_type": [],
            "entitlement_kind": [],
            "exclusion": [],
        }
        for row in rows:
            if row.list_name in grouped:
                grouped[row.list_name].append(AmcSettingItem.model_validate(row))
        return AmcSettingsResponse(
            coverage_types=grouped["coverage_type"],
            entitlement_kinds=grouped["entitlement_kind"],
            exclusions=grouped["exclusion"],
        )

    @staticmethod
    async def replace_list(
        session: AsyncSession,
        org_id: uuid.UUID,
        list_slug: str,
        payload: AmcSettingsListUpdate,
    ) -> AmcSettingsResponse:
        list_name: Optional[str] = LIST_SLUGS.get(list_slug)
        if list_name is None:
            raise AmcSettingsInvalidError(
                f"Unknown AMC settings list '{list_slug}'. Use coverage-types, entitlement-kinds or exclusions.",
                field="list",
            )
        cleaned = _validate_items(list_name, payload.items)
        await AmcSettingsService.ensure_seeded(session, org_id)

        existing = list(
            (
                await session.execute(
                    select(AmcSettingsItem).where(
                        AmcSettingsItem.organization_id == org_id,
                        AmcSettingsItem.list_name == list_name,
                    )
                )
            )
            .scalars()
            .all()
        )
        in_use = await _keys_in_use(session, org_id, list_name)
        _check_in_use(list_name, in_use, existing, cleaned)

        await session.execute(
            delete(AmcSettingsItem).where(
                AmcSettingsItem.organization_id == org_id,
                AmcSettingsItem.list_name == list_name,
            )
        )
        await session.flush()

        session.add_all(
            [
                AmcSettingsItem(
                    organization_id=org_id,
                    list_name=list_name,
                    key=item.key,
                    label=item.label,
                    unit=item.unit,
                    counted_by=item.counted_by,
                    active=item.active,
                    sort=item.sort,
                )
                for item in cleaned
            ]
        )
        await session.flush()
        return await AmcSettingsService.get_settings(session, org_id)
