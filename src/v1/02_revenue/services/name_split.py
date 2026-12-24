from typing import Optional


def split_name(full_name: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """`Asha Rao Nair` -> (`Asha`, `Rao Nair`); one word is a first name only."""
    parts = (full_name or "").split(None, 1)
    if not parts:
        return None, None
    return parts[0], parts[1] if len(parts) > 1 else None
