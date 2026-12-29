from collections import OrderedDict

import frappe
from frappe import _

from attendance_reports.utils.calculation import (
	MAX_SUMMARY_DAYS,
	get_attendance_data,
	get_summary_rows,
	get_total_row,
)

MONTHLY_CHART_AFTER_DAYS = 62


def execute(filters=None):
	data = get_attendance_data(filters, MAX_SUMMARY_DAYS)
	rows = get_summary_rows(data)
	if not rows:
		return get_columns(), [], None

	total = get_total_row(data)
	message = "<br>".join(frappe.utils.escape_html(w) for w in data.warnings) or None
	return get_columns(), [*rows, total], message, get_chart(data), get_cards(rows, total)


def get_columns():
	def column(label, fieldname, fieldtype="Data", width=110, options=None):
		return {
			"label": label,
			"fieldname": fieldname,
			"fieldtype": fieldtype,
			"width": width,
			"options": options,
		}

	return [
		column(_("Employee ID"), "employee", "Link", 190, "Employee"),
		column(_("Employee Name"), "employee_name", width=190),
		column(_("Department"), "department", "Link", 140, "Department"),
		# Designation and Company are not Links: Frappe blocks the whole report when a role cannot
		# read a linked DocType. HR Manager alone cannot read Designation, nor HR User Company.
		column(_("Designation"), "designation", width=130),
		column(_("Employee Status"), "employee_status", width=110),
		column(_("Company"), "company", width=140),
		column(_("Default Shift"), "default_shift", "Link", 120, "Shift Type"),
		column(_("Shifts Attended"), "shifts_attended", width=140),
		column(_("First Attendance"), "first_attendance", "Date"),
		column(_("Last Attendance"), "last_attendance", "Date"),
		column(_("Working Days"), "working_days", "Float"),
		column(_("Present Days"), "present_days", "Float"),
		column(_("Absent Days"), "absent_days", "Float"),
		column(_("Leave Days"), "leave_days", "Float"),
		column(_("Holidays / Weekly Offs"), "holidays", "Int", 130),
		column(_("Days Worked on a Holiday"), "worked_holidays", "Int", 150),
		column(_("Incomplete Days"), "incomplete_days", "Int", 120),
		column(_("Days with Punches Outside Shift"), "outside_shift_days", "Int", 180),
		column(_("Late Entries"), "late_entries", "Int"),
		column(_("Early Exits"), "early_exits", "Int"),
		column(_("Total Hours"), "total_hours", "Float"),
		column(_("Average Hours per Present Day"), "average_hours", "Float", 170),
		column(_("Expected Hours"), "expected_hours", "Float", 120),
		column(_("Hours Difference"), "hours_difference", "Float", 120),
	]


def get_cards(rows, total):
	def card(label, value, indicator, datatype="Float"):
		return {"label": label, "value": value, "indicator": indicator, "datatype": datatype}

	return [
		card(_("Employees"), len(rows), "Blue", "Int"),
		card(_("Present Days"), total.present_days, "Green"),
		card(_("Absent Days"), total.absent_days, "Red"),
		card(_("Leave Days"), total.leave_days, "Blue"),
		card(_("Incomplete Days"), total.incomplete_days, "Orange", "Int"),
		card(_("Late Entries"), total.late_entries, "Orange", "Int"),
		card(_("Total Hours"), total.total_hours, "Blue"),
	]


def get_chart(data):
	f = data.filters
	if (f.to_date - f.from_date).days >= MONTHLY_CHART_AFTER_DAYS:
		label_format = "%Y-%m"
	elif (f.from_date.year, f.from_date.month) == (f.to_date.year, f.to_date.month):
		label_format = "%d"  # short enough to show every day of a month
	else:
		label_format = "%d/%m"
	fields = ("present", "absent", "leave", "incomplete")
	groups = OrderedDict()
	for day in sorted(data.days, key=lambda d: d.date):
		totals = groups.setdefault(day.date.strftime(label_format), dict.fromkeys(fields, 0))
		for field in fields:
			totals[field] += day[field]

	labels = (_("Present"), _("Absent"), _("Leave"), _("Incomplete"))
	return {
		"data": {
			"labels": list(groups),
			"datasets": [
				{"name": label, "values": [g[field] for g in groups.values()]}
				for label, field in zip(labels, fields, strict=True)
			],
		},
		"type": "bar",
		"barOptions": {"stacked": 1},
		"axisOptions": {"xIsSeries": 1},
		"colors": ["#28a745", "#e24c4c", "#4299e1", "#ed8936"],
	}
