from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


def build_daily_patient_resource_template():
    """Build an Excel template matching the daily mapping JSON fields."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Daily Mappings"
    sheet.append(["date", "patient_id", "patient_name", "resource_name", "variant", "quantity"])
    sheet.append(["2026-12-06", 907, "Ananth Shetty T H", "Diaper Svaach Basic Sticker XL", None, 2])
    sheet.append(["2026-12-16", 907, "Ananth Shetty T H", "Underpad Svaach Eco", None, 1])
    sheet.append(["2026-12-16", 900, "Anamika Rao", "Gloves Nitrile Svaach - M", 2, 2])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="245575")
    for index, width in enumerate([16, 16, 26, 42, 14, 14], start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    guide = workbook.create_sheet("Instructions")
    for line in [
        "Daily patient resource mappings",
        "Replace or delete the sample rows before use. Keep the header names unchanged.",
        "Use one mapping per row. Enter dates as YYYY-MM-DD.",
        "patient_id is the patient database ID. patient_name must match that patient.",
        "resource_name must match an active catalog resource.",
        "variant is the resource variant database ID. Leave blank for null.",
        "quantity must be a positive number.",
        "Convert rows to JSON and POST to /api/billing/patient-resources/bulk-import/.",
        "The import endpoint accepts JSON. Reimporting creates additional items.",
    ]:
        guide.append([line])
    guide.column_dimensions["A"].width = 100
    guide["A1"].font = Font(bold=True, size=14)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
