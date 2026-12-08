"""delivery.performance.read: in the catalog, and not in the member preset (someone else's performance is private)."""
from services.permission_catalog import PERMISSION_CATALOG, member_permission_codes

CODE = "delivery.performance.read"


def test_performance_code_is_in_the_catalog():
    assert CODE in {code for code, _, _ in PERMISSION_CATALOG}


def test_members_do_not_see_other_peoples_performance():
    members = set(member_permission_codes([code for code, _, _ in PERMISSION_CATALOG]))
    assert CODE not in members
    assert "delivery.task.read" in members  # the ordinary read still joins the preset
