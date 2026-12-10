from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.rbac import VerticalRef


class ObjectTypeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    owning_service: str
    display_name: str


# ---------------------------------------------------------------------------
# Verticals (per client)
# ---------------------------------------------------------------------------

class VerticalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    code: str = Field(..., min_length=1, max_length=100, pattern=r"^[a-z0-9][a-z0-9\-]*$")


class VerticalUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    status: Optional[Literal["active", "archived"]] = None


class VerticalResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    code: str
    status: str


# ---------------------------------------------------------------------------
# Field definitions
# ---------------------------------------------------------------------------

class FieldDefinitionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_type: str
    vertical_id: Optional[uuid.UUID] = Field(
        None,
        description="Deprecated (C1.5): field definitions are keyed by object_type alone; ignored.",
    )
    json_schema: dict[str, Any]
    ui_schema: Optional[dict[str, Any]] = None


class FieldDefinitionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    object_type: str
    vertical_id: Optional[uuid.UUID] = None
    version_no: int
    json_schema: dict[str, Any]
    ui_schema: Optional[dict[str, Any]] = None
    status: str
    source_pack_id: Optional[uuid.UUID] = None
    source_pack_version: Optional[int] = None


# ---------------------------------------------------------------------------
# A form's custom fields as one list: what the console's field editor reads and saves.
# Stored, they stay field definitions (see services/form_fields.py).
# ---------------------------------------------------------------------------

FormScalarFieldType = Literal[
    "text", "long_text", "number", "integer", "boolean", "date", "datetime",
    "choice", "multi_choice", "url", "email", "phone",
]
FormFieldType = Literal[
    "text", "long_text", "number", "integer", "boolean", "date", "datetime",
    "choice", "multi_choice", "url", "email", "phone", "entries",
]
CHOICE_TYPES = ("choice", "multi_choice")


class ShowWhen(BaseModel):
    """Show the field only while another input of the form holds one of these values."""

    model_config = ConfigDict(extra="forbid")

    input: str = Field(..., min_length=1, max_length=64, description="The form input to watch, e.g. 'source'")
    values: list[str] = Field(..., min_length=1)

    @field_validator("values")
    @classmethod
    def distinct_values(cls, values: list[str]) -> list[str]:
        cleaned = list(dict.fromkeys(v.strip() for v in values if v.strip()))
        if not cleaned:
            raise ValueError("Pick at least one value")
        return cleaned


class _BaseFormFieldInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(..., min_length=1, max_length=120)
    help: Optional[str] = Field(None, max_length=500)

    @field_validator("label")
    @classmethod
    def strip_label(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a label")
        return value.strip()

    @field_validator("help")
    @classmethod
    def strip_help(cls, value: Optional[str]) -> Optional[str]:
        return value.strip() or None if value else None


def _normalize_choice_and_self_rule(field: Any) -> None:
    field.options = list(dict.fromkeys(o.strip() for o in field.options if o.strip()))
    if field.type in CHOICE_TYPES and len(field.options) < 2:
        raise ValueError(f"'{field.key}': a choice list needs at least two options")
    if field.type not in CHOICE_TYPES and field.options:
        raise ValueError(f"'{field.key}': only choice fields take options")
    if field.show_when and field.show_when.input == field.key:
        raise ValueError(f"'{field.key}': a field can't depend on itself")


class FormEntryField(BaseModel):
    """One column inside an `entries` custom field."""

    key: str
    label: str
    type: FormScalarFieldType = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list, description="The choices, for choice and multi_choice only")
    help: Optional[str] = None
    show_when: Optional[ShowWhen] = None


class FormEntryFieldInput(_BaseFormFieldInput, FormEntryField):
    @model_validator(mode="after")
    def check_entry_field(self) -> "FormEntryFieldInput":
        if self.key == "custom_fields":
            raise ValueError("'custom_fields' is reserved for per-row custom fields")
        _normalize_choice_and_self_rule(self)
        return self


class FormCategory(BaseModel):
    """One collapsible / assignable card on a form, stored in `ui_schema['ui:categories']`."""

    key: str
    label: str
    description: Optional[str] = None
    show_for_kinds: list[str] = Field(default_factory=list)
    team_unit_id: Optional[uuid.UUID] = None


class FormCategoryInput(FormCategory):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    show_for_kinds: list[str] = Field(default_factory=list, max_length=50)
    team_unit_id: Optional[uuid.UUID] = None

    @field_validator("label")
    @classmethod
    def strip_category_label(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a category label")
        return value.strip()

    @field_validator("description")
    @classmethod
    def strip_category_description(cls, value: Optional[str]) -> Optional[str]:
        return value.strip() or None if value else None

    @field_validator("show_for_kinds")
    @classmethod
    def clean_kinds(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))


class FormField(BaseModel):
    """One custom field of a form."""

    key: str
    label: str
    type: FormFieldType = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list, description="The choices, for choice and multi_choice only")
    help: Optional[str] = None
    category: Optional[str] = None
    vertical_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="Deprecated (C1.5): fields are keyed by object_type alone; ignored on save and always empty on read.",
    )
    show_when: Optional[ShowWhen] = None
    fields: list[FormEntryField] = Field(default_factory=list, description="Sub-fields per row, for entries only")
    allow_custom_fields: bool = False


class FormFieldInput(_BaseFormFieldInput, FormField):
    category: Optional[str] = Field(None, min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    fields: list[FormEntryFieldInput] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def check_rules(self) -> "FormFieldInput":
        _normalize_choice_and_self_rule(self)
        self.vertical_ids = list(dict.fromkeys(self.vertical_ids))
        if self.type == "entries":
            if not self.fields:
                raise ValueError(f"'{self.key}': an entries field needs at least one sub-field")
            sub_keys = [sf.key for sf in self.fields]
            duplicates = sorted({k for k in sub_keys if sub_keys.count(k) > 1})
            if duplicates:
                raise ValueError(f"'{self.key}': sub-field keys used twice: {', '.join(duplicates)}")
        else:
            if self.fields:
                raise ValueError(f"'{self.key}': only entries fields take sub-fields")
            if self.allow_custom_fields:
                raise ValueError(f"'{self.key}': only entries fields take allow_custom_fields")
        return self


class FormFieldsUpdate(BaseModel):
    """The form's whole list of custom fields and optional categories, in order; it replaces the live one."""

    model_config = ConfigDict(extra="forbid")

    categories: list[FormCategoryInput] = Field(default_factory=list, max_length=50)
    fields: list[FormFieldInput] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def unique_keys(self) -> "FormFieldsUpdate":
        cat_keys = [c.key for c in self.categories]
        cat_duplicates = sorted({k for k in cat_keys if cat_keys.count(k) > 1})
        if cat_duplicates:
            raise ValueError(f"Category keys used twice: {', '.join(cat_duplicates)}")
        valid_categories = set(cat_keys)

        keys = [f.key for f in self.fields]
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        if duplicates:
            raise ValueError(f"Field keys used twice: {', '.join(duplicates)}")
        entries_keys = {f.key for f in self.fields if f.type == "entries"}
        for field in self.fields:
            if field.category is not None and field.category not in valid_categories:
                raise ValueError(f"'{field.key}': unknown category '{field.category}'")
            if field.show_when and field.show_when.input in entries_keys:
                raise ValueError(f"'{field.key}': a field cannot depend on entries field '{field.show_when.input}'")
        return self


class FormFieldsResponse(BaseModel):
    object_type: str
    revision: int = Field(..., description="Send it back in If-Match when saving; 0 before the first save")
    categories: list[FormCategory] = Field(default_factory=list)
    fields: list[FormField]
    notes: list[str] = Field(
        default_factory=list,
        description="Fields left out because another live list already has a field with the same key",
    )


# ---------------------------------------------------------------------------
# Vertical pack content: a list of typed sections. Only "custom_fields" exists today;
# new section types (workflows, work templates) join the `PackSection` union.
# ---------------------------------------------------------------------------

PackFieldType = Literal["text", "number", "integer", "boolean", "date", "choice"]


class PackField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(..., min_length=1, max_length=120)
    type: PackFieldType
    required: bool = False
    options: list[str] = Field(default_factory=list, description="Choices, for type 'choice' only")

    @field_validator("label")
    @classmethod
    def strip_label(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a label")
        return value.strip()

    @model_validator(mode="after")
    def check_options(self) -> "PackField":
        self.options = list(dict.fromkeys(o.strip() for o in self.options if o.strip()))
        if self.type == "choice" and len(self.options) < 2:
            raise ValueError(f"'{self.key}': a choice list needs at least two options")
        if self.type != "choice" and self.options:
            raise ValueError(f"'{self.key}': only choice fields take options")
        return self


class CustomFieldsSection(BaseModel):
    """Custom fields added to one business object type (work unit, deal, invoice…)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["custom_fields"]
    object_type: str
    fields: list[PackField] = Field(..., min_length=1)

    @model_validator(mode="after")
    def unique_keys(self) -> "CustomFieldsSection":
        keys = [f.key for f in self.fields]
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        if duplicates:
            raise ValueError(f"Field keys used twice: {', '.join(duplicates)}")
        return self


PackSection = CustomFieldsSection


class PackContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sections: list[PackSection] = Field(default_factory=list)

    @model_validator(mode="after")
    def one_section_per_object_type(self) -> "PackContent":
        types = [s.object_type for s in self.sections]
        duplicates = sorted({t for t in types if types.count(t) > 1})
        if duplicates:
            raise ValueError(f"Only one custom fields section per record type: {', '.join(duplicates)}")
        return self


# ---------------------------------------------------------------------------
# Vertical packs
# ---------------------------------------------------------------------------

class VerticalPackCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vertical_id: Optional[uuid.UUID] = Field(
        None,
        description="Deprecated (C1.5): field sets are not tied to a vertical; ignored.",
    )
    code: str = Field(..., min_length=1, max_length=100, pattern=r"^[a-z0-9][a-z0-9\-]*$")
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=2000)
    content: PackContent = Field(default_factory=PackContent, description="Content of the first draft (version 1)")


class VerticalPackUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vertical_id: Optional[uuid.UUID] = Field(
        None,
        description="Deprecated (C1.5): field sets are not tied to a vertical; ignored.",
    )
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=2000)


class PackVersionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: PackContent


class PackVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version_no: int
    status: Literal["draft", "published"]
    revision: int
    content: PackContent
    created_at: str = Field(..., description="ISO 8601 UTC")
    published_at: Optional[str] = Field(None, description="ISO 8601 UTC")


PlanAction = Literal["create", "update", "unchanged", "retire"]


class PackPlanItem(BaseModel):
    """What installing a version does to one record type's custom fields."""

    object_type: str
    action: PlanAction
    added_fields: list[str] = Field(default_factory=list)
    removed_fields: list[str] = Field(default_factory=list)
    changed_fields: list[str] = Field(default_factory=list)
    field_definition_id: Optional[uuid.UUID] = None


class PackInstallationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    organization_id: uuid.UUID
    version_no: int
    status: str
    results: list[PackPlanItem] = Field(default_factory=list)
    installed_at: str = Field(..., description="ISO 8601 UTC")


class VerticalPackResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: Optional[str] = None
    vertical: Optional[VerticalRef] = None
    versions: list[PackVersionResponse]
    latest_published_version: Optional[int] = None
    draft_version: Optional[int] = None
    installation: Optional[PackInstallationResponse] = Field(
        None, description="This pack's installation in the organization the request acts in"
    )


class PackInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_no: int = Field(..., ge=1)


class PackPreviewResponse(BaseModel):
    version_no: int
    installed_version_no: Optional[int] = None
    items: list[PackPlanItem]
