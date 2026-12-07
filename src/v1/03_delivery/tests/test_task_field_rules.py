"""
Field rules checked without the API: number conditions and one problem per wrong column.
"""
import pytest

from exceptions import TaskAttributesInvalidError
from schemas.task_types import TaskField
from services.task_profiles import clean_attributes, missing_on_submit

WEIGHT_RULE = TaskField(
    key="heavy_note",
    label="Why so heavy",
    type="text",
    required=True,
    show_when={"input": "weight", "values": ["1", "2.5"]},
)
WEIGHT = TaskField(key="weight", label="Weight", type="number")


def test_a_number_condition_matches_by_value():
    # 1.0 is stored by JSON clients as a float; the rule was typed as "1".
    with pytest.raises(TaskAttributesInvalidError):
        clean_attributes([WEIGHT, WEIGHT_RULE], {"weight": 1.0}, enforce_required=True)
    with pytest.raises(TaskAttributesInvalidError):
        clean_attributes([WEIGHT, WEIGHT_RULE], {"weight": 2.5}, enforce_required=True)
    # Not one of the values: the field stays hidden and isn't needed.
    assert clean_attributes([WEIGHT, WEIGHT_RULE], {"weight": 3}, enforce_required=True) == {"weight": 3}


def test_a_text_condition_still_matches_as_text():
    scope = TaskField(key="scope", label="Scope", type="choice", options=["a", "b"])
    detail = TaskField(
        key="detail", label="Detail", type="text", required_on_submit=True, show_when={"input": "scope", "values": ["b"]}
    )
    assert missing_on_submit([scope, detail], {"scope": "a"}) == []
    assert [i["field"] for i in missing_on_submit([scope, detail], {"scope": "b"})] == ["attributes.detail"]


def test_a_wrong_required_column_is_reported_once():
    findings = TaskField(
        key="findings",
        label="Findings",
        type="entries",
        fields=[
            {"key": "url", "label": "URL", "type": "url", "required": True},
            {"key": "note", "label": "Note", "type": "text"},
        ],
    )
    with pytest.raises(TaskAttributesInvalidError) as caught:
        clean_attributes([findings], {"findings": [{"url": "not a link", "note": "x"}]}, enforce_required=True)
    fields = [issue["field"] for issue in caught.value.details]
    assert fields.count("attributes.findings.0.url") == 1


def test_a_missing_required_column_is_still_reported():
    findings = TaskField(
        key="findings",
        label="Findings",
        type="entries",
        fields=[
            {"key": "url", "label": "URL", "type": "url", "required": True},
            {"key": "note", "label": "Note", "type": "text"},
        ],
    )
    with pytest.raises(TaskAttributesInvalidError) as caught:
        clean_attributes([findings], {"findings": [{"note": "x"}]}, enforce_required=True)
    assert [issue["field"] for issue in caught.value.details] == ["attributes.findings.0.url"]
