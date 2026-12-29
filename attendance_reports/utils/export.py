"""One RTL workbook with the Summary and Detail sheets, built from the same calculation as the reports."""

from io import BytesIO

import frappe
from frappe import _
from frappe.permissions import can_export
from frappe.utils import cint
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from attendance_reports.attendance_reports.report.employee_attendance_detail import employee_attendance_detail
from attendance_reports.attendance_reports.report.employee_attendance_summary import (
	employee_attendance_summary,
)
from attendance_reports.utils.calculation import (
	ALLOWED_ROLES,
	MAX_DETAIL_DAYS,
	get_attendance_data,
	get_detail_rows,
	get_summary_rows,
	get_total_row,
)

REPORTS = ("Employee Attendance Summary", "Employee Attendance Detail")
NUMBER_FORMATS = {
	"Date": "yyyy-mm-dd",
	"Datetime": "yyyy-mm-dd hh:mm:ss",
	"Time": "hh:mm",
	"Float": "#,##0.00",
	"Int": "0",
}
HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
TOTAL_FILL = PatternFill("solid", fgColor="D9E1F2")
STATUS_FILLS = {
	status: PatternFill("solid", fgColor=color)
	for status, color in {
		"Present": "C6EFCE",
		"Absent": "FFC7CE",
		"Leave": "BDD7EE",
		"Half Day": "FFEB9C",
		"Holiday": "E4DFEC",
		"Incomplete": "FCD5B4",
		"No Shift": "D9D9D9",
	}.items()
}


@frappe.whitelist()
def export_excel(filters):
	check_permission()
	data = get_attendance_data(filters, MAX_DETAIL_DAYS)
	f = data.filters
	frappe.response["filename"] = f"employee_attendance_{f.from_date}_{f.to_date}.xlsx"
	frappe.response["filecontent"] = build_workbook(data)
	frappe.response["type"] = "binary"


def check_permission():
	frappe.only_for(ALLOWED_ROLES)
	for report in REPORTS:
		if not frappe.get_doc("Report", report).is_permitted():
			frappe.throw(_("You do not have access to report {0}.").format(_(report)), frappe.PermissionError)
	frappe.has_permission("Employee Checkin", "report", throw=True)
	can_export("Employee Checkin", raise_exception=True)


def build_workbook(data):
	workbook = Workbook()
	total = get_total_row(data)

	add_sheet(
		workbook.active,
		_("Summary"),
		data,
		employee_attendance_summary.get_columns(),
		get_summary_rows(data),
		total,
	)

	detail = get_detail_rows(data)
	detail_total = {
		"weekday": _("Total"),
		**{
			field: round(sum(row[field] for row in detail), 2)
			for field in ("punches", "total_hours", "late_minutes", "early_minutes", "outside_shift")
		},
	}
	add_sheet(
		workbook.create_sheet(),
		_("Detail"),
		data,
		employee_attendance_detail.get_columns(),
		detail,
		detail_total,
		show_day_status=True,
	)

	output = BytesIO()
	workbook.save(output)
	return output.getvalue()


def describe_filters(f, show_day_status):
	rows = [
		(_("From Date"), f.from_date),
		(_("To Date"), f.to_date),
		(_("Company"), f.company),
		(_("Employee"), ", ".join(f.employee)),
		(_("Department"), f.department),
		(_("Designation"), f.designation),
		(_("Shift"), f.shift),
		(_("Employee Status"), _(f.employee_status)),
		(_("Hours Method"), _(f.hours_method)),
		(_("Ignore Repeated Punches Within (Seconds)"), f.ignore_seconds),
	]
	if show_day_status:
		rows.append((_("Day Status"), _(f.day_status) if f.day_status else None))
	return [(label, value) for label, value in rows if value not in (None, "")]


def add_sheet(sheet, title, data, columns, rows, total, show_day_status=False):
	sheet.title = title[:31]
	sheet.sheet_view.rightToLeft = True

	line = 1
	for label, value in describe_filters(data.filters, show_day_status):
		write(sheet, line, 1, label).font = Font(bold=True)
		cell = write(sheet, line, 2, value, "Date" if hasattr(value, "year") else None)
		cell.alignment = Alignment(horizontal="right")
		line += 1
	for warning in data.warnings:
		write(sheet, line, 1, warning).font = Font(color="C00000")
		line += 1

	header = line + 1
	for index, column in enumerate(columns, 1):
		cell = write(sheet, header, index, column["label"])
		cell.font = Font(bold=True, color="FFFFFF")
		cell.fill = HEADER_FILL
		cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
		sheet.column_dimensions[get_column_letter(index)].width = max(column["width"] / 7, 12)
	sheet.row_dimensions[header].height = 32

	line = header
	for row in rows:
		line += 1
		for index, column in enumerate(columns, 1):
			cell = write(sheet, line, index, display_value(row, column), column["fieldtype"])
			if column["fieldname"] == "day_status" and row.status_key in STATUS_FILLS:
				cell.fill = STATUS_FILLS[row.status_key]

	last = get_column_letter(len(columns))
	sheet.freeze_panes = sheet.cell(header + 1, 1)
	# the total stays outside the filtered range, so sorting does not move it
	sheet.auto_filter.ref = f"A{header}:{last}{max(line, header)}"

	for index, column in enumerate(columns, 1):
		cell = write(sheet, line + 1, index, total.get(column["fieldname"]), column["fieldtype"])
		cell.font = Font(bold=True)
		cell.fill = TOTAL_FILL


def display_value(row, column):
	value = row.get(column["fieldname"])
	if column["fieldtype"] == "Check":
		return _("Yes") if cint(value) else _("No")
	return value


def write(sheet, row, column, value, fieldtype=None):
	cell = sheet.cell(row, column)
	if isinstance(value, str):
		cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
		# never let text such as "=1+1" become a formula
		cell.data_type = "s"
	elif value is not None:
		cell.value = value
		if fieldtype in NUMBER_FORMATS:
			cell.number_format = NUMBER_FORMATS[fieldtype]
	return cell
