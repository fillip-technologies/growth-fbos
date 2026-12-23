"""A return's sections as an Excel workbook, one sheet each, for checking the figures by eye."""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font


def build(sheets: list[tuple[str, list[dict]]]) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets:
        sheet = workbook.create_sheet(title[:31])
        columns = list(dict.fromkeys(key for row in rows for key in row))
        sheet.append(columns or ["Nothing to report"])
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for row in rows:
            sheet.append([row.get(column) for column in columns])
        # Text that starts with "=" must stay text, never a formula.
        for cells in sheet.iter_rows(min_row=2):
            for cell in cells:
                if cell.data_type == "f":
                    cell.data_type = "s"
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
