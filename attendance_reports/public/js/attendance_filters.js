// Shared by both attendance reports. Each report .js includes this file, so it is not loaded on every Desk page.
// It runs again for the second report, so everything is kept in a namespace instead of top-level const.
frappe.provide("attendance_reports");

attendance_reports.EXPORT_MAX_DAYS = 93;

attendance_reports.STATUS_COLORS = {
	Present: "green",
	Absent: "red",
	Leave: "blue",
	"Half Day": "yellow",
	Holiday: "purple",
	Incomplete: "orange",
	"No Shift": "gray",
};

attendance_reports.select_options = function (values) {
	return values.map((value) => ({ value, label: value ? __(value) : "" }));
};

attendance_reports.get_filters = function ({ with_day_status = false } = {}) {
	const link = (fieldname, label, options) => ({ fieldname, label, options, fieldtype: "Link" });

	const filters = [
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.month_start(),
			reqd: 1,
		},
		{
			fieldname: "to_date",
			label: __("To Date"),
			fieldtype: "Date",
			default: frappe.datetime.month_end(),
			reqd: 1,
		},
		link("company", __("Company"), "Company"),
		{
			fieldname: "employee",
			label: __("Employee"),
			fieldtype: "MultiSelectList",
			options: "Employee",
			get_data(txt) {
				const company = frappe.query_report.get_filter_value("company");
				return frappe.db.get_link_options("Employee", txt, company ? { company } : {});
			},
		},
		link("department", __("Department"), "Department"),
		link("designation", __("Designation"), "Designation"),
		link("shift", __("Shift"), "Shift Type"),
		{
			fieldname: "employee_status",
			label: __("Employee Status"),
			fieldtype: "Select",
			options: attendance_reports.select_options(["Active", "Inactive", "Suspended", "Left", "All"]),
			default: "Active",
		},
	];

	if (with_day_status) {
		filters.push({
			fieldname: "day_status",
			label: __("Day Status"),
			fieldtype: "Select",
			options: attendance_reports.select_options(["", ...Object.keys(attendance_reports.STATUS_COLORS)]),
		});
	}

	filters.push(
		{
			fieldname: "hours_method",
			label: __("Hours Method"),
			fieldtype: "Select",
			options: attendance_reports.select_options(["First to Last Punch", "Sum of IN/OUT Pairs"]),
			default: "First to Last Punch",
		},
		{
			// Data, not Int: the Desk does not send an Int filter whose value is 0
			fieldname: "ignore_seconds",
			label: __("Ignore Repeated Punches Within (Seconds)"),
			fieldtype: "Data",
			default: "60",
		}
	);
	return filters;
};

attendance_reports.add_export_button = function (report) {
	report.page.add_inner_button(__("Export Excel"), () => {
		const filters = report.get_filter_values(true);
		if (!filters) return;

		const days = frappe.datetime.get_day_diff(filters.to_date, filters.from_date) + 1;
		if (days < 1) {
			frappe.msgprint(__("To Date cannot be before From Date."));
			return;
		}
		if (days > attendance_reports.EXPORT_MAX_DAYS) {
			frappe.msgprint(__("Please choose a period of {0} days or less.", [attendance_reports.EXPORT_MAX_DAYS]));
			return;
		}
		open_url_post("/api/method/attendance_reports.utils.export.export_excel", {
			filters: JSON.stringify(filters),
		});
	});
};

attendance_reports.format_cell = function (value, row, column, data, default_formatter) {
	value = default_formatter(value, row, column, data);
	if (!data) return value;

	if (column.fieldname === "day_status" && data.status_key) {
		const color = attendance_reports.STATUS_COLORS[data.status_key] || "gray";
		return `<span class="indicator-pill no-indicator-dot ${color}">${value}</span>`;
	}
	if (data.is_total_row) return `<b>${value ?? ""}</b>`;
	if (column.fieldname === "hours_difference" && data.hours_difference < 0) {
		return `<span class="text-danger">${value}</span>`;
	}
	return value;
};
