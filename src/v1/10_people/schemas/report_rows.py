from typing import Any, Optional

from pydantic import BaseModel


class ReportRowsResponse(BaseModel):
    """One page of leave rows for Insight reports (reason intentionally omitted)."""

    rows: list[dict[str, Any]]
    next_after: Optional[str] = None
