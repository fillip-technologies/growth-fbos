"""
Bank and gateway statement import: start -> check rows in batches -> run in one transaction.

All parsing is performed server-side from strings using `Decimal` (never `float`), supporting
Indian number formatting (e.g. `1,23,456.00`, `(1,234.00)`, trailing `Dr`/`Cr`, `₹`).

Statement lines carry no journal entry of their own; nothing posts on import.
"""
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import re
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    BankImportHasErrorsError,
    BankImportNotFoundError,
    BankImportStateError,
    MoneyAccountInUseError,
    ValidationFailedError,
)
from finance.money import ZERO
from models.banking import BankImport, BankImportRow, BankTransaction
from models.finance import utcnow
from schemas.banking import (
    BankImportCreate,
    BankImportResponse,
    BankImportRowInput,
    BankImportRowResponse,
    ImportFieldFormat,
    ImportProblem,
    StatementImportFormat,
)
from schemas.common import PageMeta
from services import money_accounts

MAX_BATCH_ROWS = 500
MAX_FILE_ROWS = 20_000

DATE_FORMATS: dict[str, str] = {
    "DD/MM/YYYY": "%d/%m/%Y",
    "DD-MM-YYYY": "%d-%m-%Y",
    "DD-Mon-YYYY": "%d-%b-%Y",
    "DD/MM/YY": "%d/%m/%y",
    "YYYY-MM-DD": "%Y-%m-%d",
}

FORMAT = StatementImportFormat(
    fields=[
        ImportFieldFormat(key="date", label="Transaction date", required=True, description="Date of the statement entry"),
        ImportFieldFormat(key="description", label="Description / narration", required=True, description="Narration or particulars"),
        ImportFieldFormat(key="reference", label="Reference / UTR", required=False, description="UTR, cheque number, or gateway id"),
        ImportFieldFormat(key="debit", label="Debit / withdrawal", required=False, description="Money going out"),
        ImportFieldFormat(key="credit", label="Credit / deposit", required=False, description="Money coming in"),
        ImportFieldFormat(key="amount", label="Amount", required=False, description="Single amount column (signed or with Dr/Cr)"),
        ImportFieldFormat(key="dr_cr", label="Dr / Cr", required=False, description="Indicator column saying Dr (out) or Cr (in)"),
        ImportFieldFormat(key="balance", label="Running balance", required=False, description="Balance after this line"),
        ImportFieldFormat(key="value_date", label="Value date", required=False, description="Value date if different from transaction date"),
    ],
    date_formats=list(DATE_FORMATS.keys()),
    amount_styles=["debit+credit", "amount", "amount+dr_cr"],
    max_batch_rows=MAX_BATCH_ROWS,
)

_ALLOWED_FIELDS = {field.key for field in FORMAT.fields}
_DEBIT_TOKENS = {"dr", "dr.", "d", "debit", "withdrawal", "out"}
_CREDIT_TOKENS = {"cr", "cr.", "c", "credit", "deposit", "in"}
_DASH_BLANKS = {"", "-", "–", "—", "nil", "na", "n/a"}
_CURRENCY_RE = re.compile(r"(?i)(?:inr|rs\.?|₹)")
_MARKER_PREFIX_RE = re.compile(r"(?i)^(dr\.?|cr\.?)\s+")
_MARKER_SUFFIX_RE = re.compile(r"(?i)\s*(dr\.?|cr\.?)$")
_SPACE_RE = re.compile(r"\s+")
_CENT = Decimal("0.01")


# --------------------------------------------------------------------------- pure parsers


def _clean_text(value: Optional[str]) -> str:
    if value is None:
        return ""
    return _SPACE_RE.sub(" ", str(value).replace("\xa0", " ").strip())


def normalise_key_text(text: str) -> str:
    return _SPACE_RE.sub(" ", text.strip()).lower()


def validate_mapping(raw_mapping: dict[str, Optional[str]]) -> tuple[dict[str, str], str]:
    """Validate mapping keys, required fields, and return (clean_mapping, amount_style)."""
    clean: dict[str, str] = {}
    for key, column in raw_mapping.items():
        if key not in _ALLOWED_FIELDS:
            raise ValidationFailedError("mapping", f"unknown field '{key}'")
        if column is not None and str(column).strip():
            clean[key] = str(column).strip()

    for required in ("date", "description"):
        if required not in clean:
            raise ValidationFailedError("mapping", f"'{required}' must be mapped")

    has_debit = "debit" in clean
    has_credit = "credit" in clean
    has_amount = "amount" in clean
    has_dr_cr = "dr_cr" in clean

    if has_debit and has_credit and not has_amount and not has_dr_cr:
        return clean, "debit+credit"
    if has_amount and not has_debit and not has_credit and not has_dr_cr:
        return clean, "amount"
    if has_amount and has_dr_cr and not has_debit and not has_credit:
        return clean, "amount+dr_cr"
    raise ValidationFailedError(
        "mapping",
        "map exactly one amount style: debit+credit, amount, or amount+dr_cr",
    )


def amount_style_of(mapping: dict) -> str:
    if "debit" in mapping and "credit" in mapping:
        return "debit+credit"
    if "amount" in mapping and "dr_cr" in mapping:
        return "amount+dr_cr"
    return "amount"


def parse_date_value(raw: Optional[str], date_format: str) -> Optional[date]:
    text = _clean_text(raw)
    if not text:
        return None
    if date_format == "DD-Mon-YYYY":
        # Normalize month abbreviation case (e.g. OCT -> Oct) for strptime %b.
        parts = text.split("-")
        if len(parts) == 3:
            text = f"{parts[0]}-{parts[1].title()}-{parts[2]}"
    try:
        return datetime.strptime(text, DATE_FORMATS[date_format]).date()
    except ValueError:
        return None


def parse_indian_decimal(raw: Optional[str]) -> tuple[Optional[Decimal], Optional[str], Optional[str]]:
    """
    Parse a statement amount string strictly as Decimal.

    Returns (amount_or_none_if_blank, marker_dr_cr_or_none, error_message_or_none).
    Handles `1,23,456.00`, `(1,234.00)`, trailing/leading `Dr`/`Cr`, and `₹` / `INR` / `Rs.`.
    """
    text = _clean_text(raw)
    if text.lower() in _DASH_BLANKS:
        return None, None, None

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    marker: Optional[str] = None
    suffix_match = _MARKER_SUFFIX_RE.search(text)
    if suffix_match:
        token = suffix_match.group(1).lower().rstrip(".")
        marker = token
        text = text[: suffix_match.start()].strip()
    else:
        prefix_match = _MARKER_PREFIX_RE.match(text)
        if prefix_match:
            token = prefix_match.group(1).lower().rstrip(".")
            marker = token
            text = text[prefix_match.end() :].strip()

    text = _CURRENCY_RE.sub("", text).replace(",", "").replace(" ", "").strip()
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    if text.startswith("+"):
        text = text[1:].strip()
    if text.lower() in _DASH_BLANKS:
        return None, marker, None

    try:
        value = Decimal(text)
    except InvalidOperation:
        return None, marker, f"cannot read amount '{raw}'"

    if not value.is_finite():
        return None, marker, f"invalid amount '{raw}'"
    if negative:
        value = -abs(value)
    if value % _CENT != ZERO:
        return None, marker, "amount has more than 2 decimal places"
    return value.quantize(_CENT), marker, None


def compute_fingerprint(
    money_account_id: uuid.UUID,
    txn_date: date,
    direction: str,
    amount: Decimal,
    reference: Optional[str],
    description: str,
    occurrence: int,
) -> str:
    key_text = normalise_key_text(reference if reference else description)
    payload = f"{money_account_id}|{txn_date.isoformat()}|{direction}|{amount:.2f}|{key_text}|{occurrence}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_dr_cr(raw: Optional[str]) -> Optional[str]:
    token = _clean_text(raw).lower()
    if token in _DEBIT_TOKENS:
        return "out"
    if token in _CREDIT_TOKENS:
        return "in"
    return None


def _parse_row(
    values: dict[str, Optional[str]],
    *,
    style: str,
    date_format: str,
    has_balance: bool,
    today: date,
) -> tuple[Optional[dict], list[dict]]:
    problems: list[dict] = []

    raw_date = values.get("date")
    txn_date = parse_date_value(raw_date, date_format)
    if txn_date is None:
        problems.append({"severity": "error", "field": "date", "issue": f"invalid date '{raw_date or ''}' (expected {date_format})"})
    # Allow server UTC date + 1 day so statements downloaded early IST (before 05:30) pass.
    elif txn_date > today + timedelta(days=1):
        problems.append({"severity": "error", "field": "date", "issue": "date cannot be in the future"})

    value_date: Optional[date] = None
    raw_value_date = values.get("value_date")
    if _clean_text(raw_value_date):
        value_date = parse_date_value(raw_value_date, date_format)
        if value_date is None:
            problems.append({"severity": "error", "field": "value_date", "issue": f"invalid value date '{raw_value_date}'"})

    description = _clean_text(values.get("description"))
    if not description:
        problems.append({"severity": "error", "field": "description", "issue": "description is required"})
    elif len(description) > 500:
        description = description[:500]

    reference_text = _clean_text(values.get("reference"))
    reference = reference_text[:120] if reference_text else None

    direction: Optional[str] = None
    amount: Optional[Decimal] = None

    if style == "debit+credit":
        debit_val, _, debit_err = parse_indian_decimal(values.get("debit"))
        credit_val, _, credit_err = parse_indian_decimal(values.get("credit"))
        if debit_err:
            problems.append({"severity": "error", "field": "debit", "issue": debit_err})
        if credit_err:
            problems.append({"severity": "error", "field": "credit", "issue": credit_err})
        debit_amt = debit_val if debit_val is not None else ZERO
        credit_amt = credit_val if credit_val is not None else ZERO
        if debit_err is None and credit_err is None:
            if debit_amt < ZERO:
                problems.append({"severity": "error", "field": "debit", "issue": "debit amount cannot be negative"})
            if credit_amt < ZERO:
                problems.append({"severity": "error", "field": "credit", "issue": "credit amount cannot be negative"})
            if debit_amt > ZERO and credit_amt > ZERO:
                problems.append({"severity": "error", "field": "amount", "issue": "row has both debit and credit"})
            elif debit_amt == ZERO and credit_amt == ZERO:
                problems.append({"severity": "error", "field": "amount", "issue": "amount cannot be zero"})
            elif debit_amt > ZERO:
                direction, amount = "out", debit_amt
            else:
                direction, amount = "in", credit_amt
    elif style == "amount+dr_cr":
        amt_val, inline_marker, amt_err = parse_indian_decimal(values.get("amount"))
        if amt_err:
            problems.append({"severity": "error", "field": "amount", "issue": amt_err})
        col_dir = _parse_dr_cr(values.get("dr_cr"))
        if col_dir is None:
            if inline_marker == "dr":
                col_dir = "out"
            elif inline_marker == "cr":
                col_dir = "in"
            else:
                problems.append({"severity": "error", "field": "dr_cr", "issue": "expected Dr or Cr"})
        if amt_err is None:
            if amt_val is None or amt_val == ZERO:
                problems.append({"severity": "error", "field": "amount", "issue": "amount cannot be zero"})
            elif col_dir is not None:
                direction, amount = col_dir, abs(amt_val)
    else:  # signed amount (or inline Dr/Cr)
        amt_val, marker, amt_err = parse_indian_decimal(values.get("amount"))
        if amt_err:
            problems.append({"severity": "error", "field": "amount", "issue": amt_err})
        elif amt_val is None or amt_val == ZERO:
            problems.append({"severity": "error", "field": "amount", "issue": "amount cannot be zero"})
        elif marker == "dr":
            direction, amount = "out", abs(amt_val)
        elif marker == "cr":
            direction, amount = "in", abs(amt_val)
        elif amt_val < ZERO:
            direction, amount = "out", abs(amt_val)
        else:
            direction, amount = "in", amt_val

    balance_after: Optional[Decimal] = None
    if has_balance and _clean_text(values.get("balance")):
        bal_val, bal_marker, bal_err = parse_indian_decimal(values.get("balance"))
        if bal_err:
            problems.append({"severity": "warning", "field": "balance", "issue": bal_err})
        elif bal_val is not None:
            if bal_marker == "dr":
                balance_after = -abs(bal_val)
            elif bal_marker == "cr":
                balance_after = abs(bal_val)
            else:
                balance_after = bal_val

    if any(p["severity"] == "error" for p in problems):
        return None, problems

    parsed = {
        "txn_date": txn_date.isoformat(),
        "value_date": value_date.isoformat() if value_date else None,
        "direction": direction,
        "amount": f"{amount:.2f}",
        "description": description,
        "reference": reference,
        "balance_after": f"{balance_after:.2f}" if balance_after is not None else None,
    }
    return parsed, problems


def _signed_delta(parsed: dict) -> Decimal:
    amt = Decimal(parsed["amount"])
    return amt if parsed["direction"] == "in" else -amt


def _detect_balance_order(valid_rows: list[BankImportRow]) -> str:
    """Detect whether the statement is oldest-first ('asc') or newest-first ('desc')."""
    asc_matches = 0
    desc_matches = 0
    for prev_row, curr_row in zip(valid_rows, valid_rows[1:]):
        prev_bal_str = prev_row.parsed.get("balance_after")
        curr_bal_str = curr_row.parsed.get("balance_after")
        if prev_bal_str is None or curr_bal_str is None:
            continue
        prev_bal = Decimal(prev_bal_str)
        curr_bal = Decimal(curr_bal_str)
        if prev_bal + _signed_delta(curr_row.parsed) == curr_bal:
            asc_matches += 1
        if curr_bal + _signed_delta(prev_row.parsed) == prev_bal:
            desc_matches += 1
    if desc_matches > asc_matches:
        return "desc"
    if asc_matches > desc_matches:
        return "asc"
    if valid_rows:
        first_d = valid_rows[0].parsed["txn_date"]
        last_d = valid_rows[-1].parsed["txn_date"]
        if first_d > last_d:
            return "desc"
    return "asc"


def _statement_order(valid_rows: list[BankImportRow], has_balance: bool) -> str:
    """Detect whether the statement is oldest-first ('asc') or newest-first ('desc')."""
    if has_balance:
        return _detect_balance_order(valid_rows)
    if valid_rows:
        first_d = valid_rows[0].parsed["txn_date"]
        last_d = valid_rows[-1].parsed["txn_date"]
        if first_d > last_d:
            return "desc"
    return "asc"


def _row_has_severity(row: BankImportRow, severity: str) -> bool:
    return any(p.get("severity") == severity for p in (row.problems or []))


def _strip_recomputed_problems(problems: list[dict]) -> list[dict]:
    """Drop problems recomputed across all rows of the import (duplicate + running balance)."""
    return [
        p for p in problems
        if p.get("severity") != "duplicate"
        and not (p.get("severity") == "warning" and p.get("field") == "balance" and p.get("issue", "").startswith("Running balance"))
    ]


# --------------------------------------------------------------------------- DB operations


async def get_import(session: AsyncSession, organization_id: uuid.UUID, import_id: uuid.UUID) -> BankImport:
    job = await session.get(BankImport, import_id)
    if job is None or job.organization_id != organization_id:
        raise BankImportNotFoundError()
    return job


def _build_import_warnings(job: BankImport) -> list[str]:
    warnings: list[str] = []
    if job.rows_warning > 0:
        warnings.append(f"{job.rows_warning} row(s) have balance warnings; check before importing.")
    return warnings


def to_response(job: BankImport) -> BankImportResponse:
    return BankImportResponse(
        id=job.id,
        money_account_id=job.money_account_id,
        file_name=job.file_name,
        mapping=job.mapping,
        date_format=job.date_format,
        status=job.status,
        rows_total=job.rows_total,
        rows_new=job.rows_new,
        rows_duplicate=job.rows_duplicate,
        rows_error=job.rows_error,
        rows_warning=job.rows_warning,
        first_date=job.first_date,
        last_date=job.last_date,
        closing_balance=job.closing_balance,
        started_by=job.started_by,
        created_at=job.created_at,
        imported_at=job.imported_at,
        warnings=_build_import_warnings(job),
    )


def row_response(row: BankImportRow) -> BankImportRowResponse:
    return BankImportRowResponse(
        id=row.id,
        row_no=row.row_no,
        values=row.values,
        parsed=row.parsed,
        problems=[ImportProblem.model_validate(p) for p in (row.problems or [])],
        duplicate_of_id=row.duplicate_of_id,
    )


async def start_import(
    session: AsyncSession,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    money_account_id: uuid.UUID,
    body: BankImportCreate,
) -> BankImportResponse:
    account, ledger = await money_accounts.get_money_account_pair(session, organization_id, money_account_id)
    if not ledger.is_active:
        raise MoneyAccountInUseError("This account is switched off; turn it back on before importing statements")
    clean_mapping, _ = validate_mapping(body.mapping)

    # Save mapping on the account for the next import.
    account.statement_mapping = {"mapping": clean_mapping, "date_format": body.date_format}
    account.version += 1

    job = BankImport(
        id=uuid.uuid4(),
        organization_id=organization_id,
        money_account_id=account.id,
        file_name=body.file_name.strip(),
        mapping=clean_mapping,
        date_format=body.date_format,
        status="checking",
        started_by=user_id,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return to_response(job)


async def _recompute_import(session: AsyncSession, job: BankImport) -> list[BankImportRow]:
    all_rows = list(
        (
            await session.execute(
                select(BankImportRow)
                .where(BankImportRow.import_id == job.id)
                .order_by(BankImportRow.row_no)
            )
        ).scalars().all()
    )

    occurrences: Counter[tuple[str, str, str, str]] = Counter()
    valid_rows: list[BankImportRow] = []
    candidate_fps: list[str] = []
    # Keep computed state separately so unchanged rows are not marked dirty / UPDATEd.
    computed_parsed: dict[uuid.UUID, dict] = {}
    computed_problems: dict[uuid.UUID, list[dict]] = {}
    computed_dup: dict[uuid.UUID, Optional[uuid.UUID]] = {}

    for row in all_rows:
        base_problems = _strip_recomputed_problems(list(row.problems or []))
        computed_problems[row.id] = base_problems
        computed_dup[row.id] = None
        if row.parsed is not None and not any(p["severity"] == "error" for p in base_problems):
            parsed = dict(row.parsed)
            key_text = normalise_key_text(parsed.get("reference") or parsed["description"])
            occ_key = (parsed["txn_date"], parsed["direction"], parsed["amount"], key_text)
            occ = occurrences[occ_key]
            occurrences[occ_key] += 1
            fp = compute_fingerprint(
                job.money_account_id,
                date.fromisoformat(parsed["txn_date"]),
                parsed["direction"],
                Decimal(parsed["amount"]),
                parsed.get("reference"),
                parsed["description"],
                occ,
            )
            parsed["fingerprint"] = fp
            parsed["occurrence"] = occ
            computed_parsed[row.id] = parsed
            valid_rows.append(row)
            candidate_fps.append(fp)

    # Look up existing fingerprints on this account.
    existing_by_fp: dict[str, uuid.UUID] = {}
    for start in range(0, len(candidate_fps), 500):
        chunk = candidate_fps[start : start + 500]
        matches = (
            await session.execute(
                select(BankTransaction.fingerprint, BankTransaction.id).where(
                    BankTransaction.money_account_id == job.money_account_id,
                    BankTransaction.fingerprint.in_(chunk),
                )
            )
        ).all()
        for fp, txn_id in matches:
            existing_by_fp[fp] = txn_id

    for row in valid_rows:
        fp = computed_parsed[row.id]["fingerprint"]
        if fp in existing_by_fp:
            computed_dup[row.id] = existing_by_fp[fp]
            computed_problems[row.id].append({"severity": "duplicate", "field": "row", "issue": "already imported"})

    # Running balance check (warning only).
    closing_balance: Optional[Decimal] = None
    if valid_rows and "balance" in (job.mapping or {}):
        order = _detect_balance_order(valid_rows)
        for prev_row, curr_row in zip(valid_rows, valid_rows[1:]):
            prev_parsed = computed_parsed[prev_row.id]
            curr_parsed = computed_parsed[curr_row.id]
            prev_bal_str = prev_parsed.get("balance_after")
            curr_bal_str = curr_parsed.get("balance_after")
            if prev_bal_str is None or curr_bal_str is None:
                continue
            prev_bal = Decimal(prev_bal_str)
            curr_bal = Decimal(curr_bal_str)
            if order == "asc":
                expected = prev_bal + _signed_delta(curr_parsed)
                if expected != curr_bal:
                    computed_problems[curr_row.id].append({
                        "severity": "warning",
                        "field": "balance",
                        "issue": f"Running balance mismatch: expected {expected:.2f}, found {curr_bal:.2f}",
                    })
            else:
                expected_prev = curr_bal + _signed_delta(prev_parsed)
                if expected_prev != prev_bal:
                    computed_problems[curr_row.id].append({
                        "severity": "warning",
                        "field": "balance",
                        "issue": f"Running balance mismatch against previous row: expected {expected_prev:.2f}, found {prev_bal:.2f}",
                    })
        end_row = valid_rows[-1] if order == "asc" else valid_rows[0]
        end_bal_str = computed_parsed[end_row.id].get("balance_after")
        if end_bal_str is not None:
            closing_balance = Decimal(end_bal_str)

    # Write back only rows whose computed state actually changed.
    for row in all_rows:
        if row.id in computed_parsed and row.parsed != computed_parsed[row.id]:
            row.parsed = computed_parsed[row.id]
        if row.duplicate_of_id != computed_dup[row.id]:
            row.duplicate_of_id = computed_dup[row.id]
        if row.problems != computed_problems[row.id]:
            row.problems = computed_problems[row.id]

    dates = [date.fromisoformat(computed_parsed[row.id]["txn_date"]) for row in valid_rows]
    job.rows_total = len(all_rows)
    job.rows_error = sum(1 for row in all_rows if any(p.get("severity") == "error" for p in computed_problems[row.id]))
    job.rows_duplicate = sum(1 for row in all_rows if computed_dup[row.id] is not None)
    job.rows_new = sum(
        1 for row in all_rows
        if not any(p.get("severity") == "error" for p in computed_problems[row.id]) and computed_dup[row.id] is None
    )
    job.rows_warning = sum(1 for row in all_rows if any(p.get("severity") == "warning" for p in computed_problems[row.id]))
    job.first_date = min(dates) if dates else None
    job.last_date = max(dates) if dates else None
    job.closing_balance = closing_balance
    job.status = "checked"
    return all_rows


async def check_rows(
    session: AsyncSession,
    organization_id: uuid.UUID,
    import_id: uuid.UUID,
    batch: list[BankImportRowInput],
) -> tuple[BankImportResponse, list[BankImportRowResponse]]:
    job = await get_import(session, organization_id, import_id)
    if job.status in ("imported", "failed"):
        raise BankImportStateError("This statement import is already finished")
    if len(batch) > MAX_BATCH_ROWS:
        raise ValidationFailedError("rows", f"at most {MAX_BATCH_ROWS} rows per batch")

    existing_count = await session.scalar(
        select(func.count(BankImportRow.id)).where(BankImportRow.import_id == job.id)
    )
    batch_row_nos = [item.row_no for item in batch]
    if len(batch_row_nos) != len(set(batch_row_nos)):
        raise ValidationFailedError("rows", "duplicate row_no in batch")

    existing_rows = {
        row.row_no: row
        for row in (
            await session.execute(
                select(BankImportRow).where(
                    BankImportRow.import_id == job.id,
                    BankImportRow.row_no.in_(batch_row_nos),
                )
            )
        ).scalars().all()
    }
    new_count = len(batch_row_nos) - len(existing_rows)
    if (existing_count or 0) + new_count > MAX_FILE_ROWS:
        raise ValidationFailedError("rows", f"at most {MAX_FILE_ROWS} rows per import")

    style = amount_style_of(job.mapping or {})
    has_balance = "balance" in (job.mapping or {})
    today = date.today()

    for item in batch:
        raw_values = {k: ("" if v is None else str(v)) for k, v in item.values.items()}
        parsed, problems = _parse_row(
            raw_values,
            style=style,
            date_format=job.date_format or "DD/MM/YYYY",
            has_balance=has_balance,
            today=today,
        )
        row = existing_rows.get(item.row_no)
        if row is None:
            row = BankImportRow(
                id=uuid.uuid4(),
                import_id=job.id,
                row_no=item.row_no,
                values=raw_values,
                parsed=parsed,
                problems=problems,
                duplicate_of_id=None,
            )
            session.add(row)
        else:
            row.values = raw_values
            row.parsed = parsed
            row.problems = problems
            row.duplicate_of_id = None

    try:
        await session.flush()
        recomputed = await _recompute_import(session, job)
        by_no = {row.row_no: row for row in recomputed}
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise BankImportStateError("Another request is checking rows for this import; try again.") from exc
    return to_response(job), [row_response(by_no[item.row_no]) for item in batch]


async def list_import_rows(
    session: AsyncSession,
    organization_id: uuid.UUID,
    import_id: uuid.UUID,
    *,
    problem: Optional[str] = None,
    page: int = 1,
    limit: int = 50,
) -> tuple[list[BankImportRowResponse], PageMeta]:
    job = await get_import(session, organization_id, import_id)
    rows = list(
        (
            await session.execute(
                select(BankImportRow)
                .where(BankImportRow.import_id == job.id)
                .order_by(BankImportRow.row_no)
            )
        ).scalars().all()
    )
    if problem == "error":
        rows = [r for r in rows if _row_has_severity(r, "error")]
    elif problem == "warning":
        rows = [r for r in rows if _row_has_severity(r, "warning")]
    elif problem == "duplicate":
        rows = [r for r in rows if r.duplicate_of_id is not None]
    elif problem == "new":
        rows = [r for r in rows if not _row_has_severity(r, "error") and r.duplicate_of_id is None]

    total = len(rows)
    start = (page - 1) * limit
    slice_rows = rows[start : start + limit]
    meta = PageMeta(
        next_cursor=None,
        has_more=(start + len(slice_rows)) < total,
        limit=limit,
        total=total,
        page=page,
    )
    return [row_response(r) for r in slice_rows], meta


async def run_import(
    session: AsyncSession,
    organization_id: uuid.UUID,
    import_id: uuid.UUID,
    *,
    skip_errors: bool,
    user_id: Optional[uuid.UUID] = None,
) -> BankImportResponse:
    job = await get_import(session, organization_id, import_id)
    if job.status == "imported":
        return to_response(job)
    if job.status != "checked":
        raise BankImportStateError("Check statement rows before running the import")
    if job.rows_error > 0 and not skip_errors:
        raise BankImportHasErrorsError(job.rows_error)

    rows = list(
        (
            await session.execute(
                select(BankImportRow)
                .where(BankImportRow.import_id == job.id)
                .order_by(BankImportRow.row_no)
            )
        ).scalars().all()
    )

    valid_rows = [row for row in rows if row.parsed is not None and not _row_has_severity(row, "error")]
    order = _statement_order(valid_rows, has_balance="balance" in (job.mapping or {}))
    ordered_valid = list(reversed(valid_rows)) if order == "desc" else valid_rows
    seq_by_row_id = {row.id: seq for seq, row in enumerate(ordered_valid)}

    to_insert = [row for row in ordered_valid if row.duplicate_of_id is None]
    inserted_ids: list[uuid.UUID] = []
    for row in to_insert:
        parsed = row.parsed
        txn_id = uuid.uuid4()
        inserted_ids.append(txn_id)
        session.add(
            BankTransaction(
                id=txn_id,
                organization_id=organization_id,
                money_account_id=job.money_account_id,
                txn_date=date.fromisoformat(parsed["txn_date"]),
                value_date=date.fromisoformat(parsed["value_date"]) if parsed.get("value_date") else None,
                direction=parsed["direction"],
                amount=Decimal(parsed["amount"]),
                description=parsed["description"],
                reference=parsed.get("reference"),
                balance_after=Decimal(parsed["balance_after"]) if parsed.get("balance_after") is not None else None,
                fingerprint=parsed["fingerprint"],
                import_id=job.id,
                statement_seq=seq_by_row_id[row.id],
                status="unreviewed",
                version=1,
            )
        )

    job.status = "imported"
    job.imported_at = utcnow()
    try:
        await session.flush()
        if inserted_ids:
            from services import bank_rules

            await bank_rules.apply_rules(
                session,
                organization_id,
                account_id=job.money_account_id,
                txn_ids=inserted_ids,
                user_id=user_id,
                commit=False,
            )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise BankImportStateError("Some statement lines were already imported; check the file again.") from exc
    await session.refresh(job)
    return to_response(job)
