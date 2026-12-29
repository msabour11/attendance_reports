{% include "attendance_reports/public/js/attendance_filters.js" %}

frappe.query_reports["Employee Attendance Detail"] = {
	filters: attendance_reports.get_filters({ with_day_status: true }),
	formatter: attendance_reports.format_cell,
	onload: attendance_reports.add_export_button,
};
