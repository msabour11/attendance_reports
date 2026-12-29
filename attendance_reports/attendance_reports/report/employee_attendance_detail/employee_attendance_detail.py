import frappe
from frappe import _

from attendance_reports.utils.calculation import MAX_DETAIL_DAYS, get_attendance_data, get_detail_rows


def execute(filters=None):
	data = get_attendance_data(filters, MAX_DETAIL_DAYS)
	message = "<br>".join(frappe.utils.escape_html(w) for w in data.warnings) or None
	return get_columns(), get_detail_rows(data), message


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
		column(_("Date"), "date", "Date"),
		column(_("Weekday"), "weekday", width=90),
		column(_("Employee ID"), "employee", "Link", 190, "Employee"),
		column(_("Employee Name"), "employee_name", width=190),
		column(_("Department"), "department", "Link", 140, "Department"),
		column(_("Shift"), "shift", "Link", 120, "Shift Type"),
		column(_("Shift Start"), "shift_start", "Time", 100),
		column(_("Shift End"), "shift_end", "Time", 100),
		column(_("First Punch"), "first_punch", "Datetime", 200),
		column(_("Last Punch"), "last_punch", "Datetime", 200),
		column(_("Number of Punches"), "punches", "Int"),
		column(_("Total Hours"), "total_hours", "Float", 100),
		column(_("Late Minutes"), "late_minutes", "Int"),
		column(_("Early Exit Minutes"), "early_minutes", "Int", 130),
		column(_("Day Status"), "day_status", width=110),
		column(_("Source"), "source", width=100),
		column(_("Outside Shift"), "outside_shift", "Check", 100),
		column(_("Device ID"), "device_id", width=110),
		column(_("Notes"), "notes", width=320),
	]
