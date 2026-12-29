"""Run only on an empty test site: bench --site <test site> run-tests --app attendance_reports"""

import json
import time as clock
from datetime import date, datetime, time, timedelta
from io import BytesIO
from unittest.mock import patch

import frappe
from frappe.desk.query_report import run
from frappe.tests.utils import FrappeTestCase
from openpyxl import load_workbook

from attendance_reports.attendance_reports.report.employee_attendance_detail import employee_attendance_detail
from attendance_reports.attendance_reports.report.employee_attendance_summary import (
	employee_attendance_summary,
)
from attendance_reports.utils import calculation
from attendance_reports.utils.export import export_excel

COMPANY = "_Test Attendance Reports"
DAY, NIGHT = "_AR Day", "_AR Night"
PUNCH_TABLES = ("Employee Checkin", "Attendance", "Leave Application", "Shift Assignment", "Employee")


def insert_raw(doctype, **values):
	"""Store a document without its validations, so each case controls exactly what is saved"""
	doc = frappe.get_doc({"doctype": doctype, "name": frappe.generate_hash(length=12), **values})
	doc.db_insert()
	return doc


class TestAttendanceReports(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for abbr, company in (("_TAR", COMPANY), ("_TAR2", f"{COMPANY} 2")):
			if not frappe.db.exists("Company", company):
				insert_raw(
					"Company",
					name=company,
					company_name=company,
					abbr=abbr,
					default_currency="EGP",
					country="Egypt",
				)
		# Fridays of March 2026
		insert_raw("Holiday List", name="_AR Fridays", holiday_list_name="_AR Fridays")
		for day in (6, 13, 20, 27):
			insert_raw(
				"Holiday",
				parent="_AR Fridays",
				parenttype="Holiday List",
				parentfield="holidays",
				holiday_date=date(2026, 3, day),
				weekly_off=1,
			)
		common = {
			"holiday_list": "_AR Fridays",
			"allow_check_out_after_shift_end_time": 60,
			"enable_late_entry_marking": 1,
			"late_entry_grace_period": 10,
		}
		insert_raw(
			"Shift Type",
			**{**common, "name": DAY, "start_time": "08:00:00", "end_time": "16:00:00"},
			begin_check_in_before_shift_start_time=15,
		)
		insert_raw(
			"Shift Type",
			**{**common, "name": NIGHT, "start_time": "20:00:00", "end_time": "08:00:00"},
			begin_check_in_before_shift_start_time=60,
		)
		insert_raw("Leave Type", name="_AR Annual", leave_type_name="_AR Annual")

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("attendance_case")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="attendance_case")

	# ------------------------------------------------------------ helpers

	def employee(self, shift=DAY, **values):
		name = "_AR-" + frappe.generate_hash(length=8)
		insert_raw(
			"Employee",
			**{
				"name": name,
				"employee": name,
				"employee_name": name,
				"first_name": name,
				"company": COMPANY,
				"status": "Active",
				"default_shift": shift,
				"date_of_joining": "2020-01-01",
				**values,
			},
		)
		return name

	def punch(self, employee, *times, shift=None, offshift=0, start=None, end=None):
		for value in times:
			insert_raw(
				"Employee Checkin",
				employee=employee,
				time=f"2026-03-{value}",
				shift=shift,
				offshift=offshift,
				shift_start=start,
				shift_end=end,
				device_id="123",
			)

	def attendance(self, employee, day, status, **values):
		insert_raw(
			"Attendance",
			employee=employee,
			attendance_date=f"2026-03-{day}",
			status=status,
			company=COMPANY,
			docstatus=1,
			**values,
		)

	def leave(self, employee, start, end, **values):
		insert_raw(
			"Leave Application",
			**{
				"employee": employee,
				"from_date": f"2026-03-{start}",
				"to_date": f"2026-03-{end}",
				"leave_type": "_AR Annual",
				"status": "Approved",
				"docstatus": 1,
				**values,
			},
		)

	def filters(self, employee, start=2, end=2, **values):
		return {
			"from_date": f"2026-03-{start:02}",
			"to_date": f"2026-03-{end:02}",
			"employee": employee if isinstance(employee, list) else [employee],
			**values,
		}

	def detail(self, *args, **kwargs):
		return employee_attendance_detail.execute(self.filters(*args, **kwargs))[1]

	def day(self, *args, **kwargs):
		rows = self.detail(*args, **kwargs)
		self.assertEqual(len(rows), 1)
		return rows[0]

	def summary(self, *args, **kwargs):
		return employee_attendance_summary.execute(self.filters(*args, **kwargs))[1]

	# ------------------------------------------------------------ cases from the brief

	def test_normal_day(self):
		emp = self.employee()
		self.punch(emp, "02 08:30:00", "02 15:45:00", shift=DAY)
		row = self.day(emp)
		self.assertEqual((row.status_key, row.punches, row.total_hours), ("Present", 2, 7.25))
		self.assertEqual((row.late_minutes, row.early_minutes, row.outside_shift), (30, 15, 0))
		self.assertEqual((row.shift_start, row.shift_end), (time(8), time(16)))
		self.assertEqual((row.expected_hours, row.source), (8, "Checkin"))

	def test_late_within_grace_is_not_late(self):
		emp = self.employee()
		self.punch(emp, "02 08:10:00", "02 16:00:00", shift=DAY)
		self.assertEqual(self.day(emp).late_minutes, 0)

	def test_one_punch(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", shift=DAY)
		row = self.day(emp)
		self.assertEqual((row.status_key, row.punches, row.total_hours), ("Incomplete", 1, 0))
		total = self.summary(emp)[0]
		self.assertEqual((total.incomplete_days, total.present_days, total.absent_days), (1, 0, 0))

	def test_single_exit_punch_is_not_late(self):
		emp = self.employee()
		self.punch(emp, "02 15:50:00", shift=DAY)
		self.assertEqual(self.day(emp).late_minutes, 0)

	def test_double_press(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", "02 08:00:04", "02 08:00:50", "02 16:00:00", "02 16:00:03", shift=DAY)
		row = self.day(emp)
		self.assertEqual((row.punches, row.total_hours), (2, 8))
		self.assertIn("3 repeated punches ignored", row.notes)
		self.assertEqual(self.day(emp, ignore_seconds="0").punches, 5)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp}), 5)

	def test_double_press_alone_is_incomplete(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", "02 08:00:04", shift=DAY)
		self.assertEqual(self.day(emp).status_key, "Incomplete")

	def test_hours_methods(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", "02 12:00:00", "02 13:00:00", "02 16:00:00", shift=DAY)
		self.assertEqual(self.day(emp).total_hours, 8)
		self.assertEqual(self.day(emp, hours_method="Sum of IN/OUT Pairs").total_hours, 7)

	def test_night_shift_across_midnight(self):
		emp = self.employee(NIGHT)
		# nothing saved on the checkins, so the day comes from default_shift
		self.punch(emp, "02 20:05:00", "03 08:02:00", "03 19:55:00", "04 07:00:00", offshift=1)
		rows = self.detail(emp, 2, 3)
		self.assertEqual([r.date.day for r in rows], [2, 3])
		self.assertEqual([r.punches for r in rows], [2, 2])
		self.assertEqual([r.total_hours for r in rows], [11.95, 11.08])
		self.assertEqual(rows[0].last_punch, datetime(2026, 3, 3, 8, 2))
		self.assertEqual([r.early_minutes for r in rows], [0, 60])

	def test_night_shift_uses_saved_shift_start(self):
		emp = self.employee(DAY)
		self.punch(
			emp,
			"02 20:00:00",
			"03 08:00:00",
			shift=NIGHT,
			start="2026-03-02 20:00:00",
			end="2026-03-03 08:00:00",
		)
		first, second = self.detail(emp, 2, 3)
		self.assertEqual((first.shift, first.total_hours, first.outside_shift), (NIGHT, 12, 0))
		self.assertEqual((second.shift, second.status_key), (DAY, "Absent"))

	def test_punch_outside_window_is_counted_and_flagged(self):
		emp = self.employee()
		self.punch(emp, "02 07:00:00", "02 18:30:00", offshift=1)
		row = self.day(emp)
		self.assertEqual((row.status_key, row.total_hours, row.outside_shift), ("Present", 11.5, 1))
		self.assertEqual(self.summary(emp)[0].outside_shift_days, 1)

	def test_no_shift(self):
		emp = self.employee(shift=None)
		self.punch(emp, "02 09:00:00", "02 17:00:00", offshift=1)
		worked, idle = self.detail(emp, 2, 3)
		self.assertEqual((worked.status_key, worked.total_hours, worked.expected_hours), ("Present", 8, 0))
		self.assertEqual((idle.status_key, idle.working_day), ("No Shift", 0))

	def test_shift_assignment_wins_over_default_shift(self):
		emp = self.employee(DAY)
		insert_raw(
			"Shift Assignment",
			employee=emp,
			shift_type=NIGHT,
			start_date="2026-03-02",
			end_date="2026-03-02",
			status="Active",
			docstatus=1,
		)
		self.assertEqual([r.shift for r in self.detail(emp, 2, 3)], [NIGHT, DAY])

	def test_holiday(self):
		emp = self.employee()
		self.assertEqual(self.day(emp, 6, 6).status_key, "Holiday")
		self.attendance(emp, "06", "Absent")
		self.assertEqual(self.day(emp, 6, 6).status_key, "Holiday")
		self.assertEqual(self.summary(emp, 6, 6)[0].working_days, 0)

	def test_worked_holiday(self):
		emp = self.employee()
		self.punch(emp, "06 08:00:00", "06 12:00:00", shift=DAY)
		row = self.summary(emp, 5, 7)[0]
		self.assertEqual((row.holidays, row.worked_holidays, row.present_days), (1, 1, 0))
		self.assertEqual((row.total_hours, row.average_hours, row.expected_hours), (4, 0, 16))

	def test_leave(self):
		emp = self.employee()
		self.leave(emp, "02", "03")
		self.leave(emp, "04", "04", half_day=1, half_day_date="2026-03-04")
		self.leave(emp, "05", "05", status="Open", docstatus=0)
		self.punch(emp, "04 08:00:00", "04 12:00:00", shift=DAY)
		self.assertEqual(
			[r.status_key for r in self.detail(emp, 2, 5)], ["Leave", "Leave", "Half Day", "Absent"]
		)
		row = self.summary(emp, 2, 5)[0]
		self.assertEqual((row.leave_days, row.present_days, row.absent_days), (2.5, 0.5, 1))
		self.assertEqual((row.working_days, row.expected_hours), (4, 12))

	def test_joined_and_left_mid_period(self):
		joined = self.employee(date_of_joining="2026-03-04")
		self.assertEqual([r.date.day for r in self.detail(joined, 2, 5)], [4, 5])

		left = self.employee(relieving_date="2026-03-03", status="Left")
		self.assertEqual(self.detail(left, 2, 5), [])
		self.punch(left, "05 08:00:00", "05 16:00:00", shift=DAY)
		rows = self.detail(left, 2, 5, employee_status="All")
		self.assertEqual([r.date.day for r in rows], [2, 3, 5])
		self.assertIn("After relieving date", rows[-1].notes)

	def test_employee_filter_accepts_several(self):
		one, two, three = (self.employee() for _i in range(3))
		names = {r.employee for r in self.detail([one, two])}
		self.assertEqual(names, {one, two})
		everyone = {r.employee for r in self.detail([], company=COMPANY)}
		self.assertTrue({one, two, three} <= everyone)
		as_text = self.filters([one, two])
		as_text["employee"] = json.dumps(as_text["employee"])
		self.assertEqual(len(employee_attendance_detail.execute(as_text)[1]), 2)

	def test_attendance_conflict(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", "02 16:00:00", shift=DAY)
		self.attendance(emp, "02", "Absent")
		self.attendance(
			emp,
			"03",
			"Present",
			working_hours=6,
			in_time="2026-03-03 08:00:00",
			out_time="2026-03-03 14:00:00",
		)
		conflict, no_punches = self.detail(emp, 2, 3)
		self.assertEqual((conflict.status_key, conflict.source), ("Absent", "Attendance"))
		self.assertIn("Attendance says Absent, punches say Present", conflict.notes)
		self.assertEqual((no_punches.status_key, no_punches.total_hours), ("Present", 6))
		self.assertIn("Attendance says Present, punches say Absent", no_punches.notes)

	# ------------------------------------------------------------ time, limits, access

	def test_future_and_unfinished_days(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", "02 10:00:00", shift=DAY)
		idle = self.employee()
		with patch.object(calculation, "now_datetime", return_value=datetime(2026, 3, 2, 11)):
			row = self.day(emp, 2, 5)
			self.assertEqual((row.status_key, row.early_minutes, row.expected_hours), ("Present", 0, 2))
			self.assertIn("Shift not finished", row.notes)
			self.assertEqual((self.day(idle, 2, 5).status_key, self.day(idle, 2, 5).absent), ("", 0))

	def test_filter_validation(self):
		emp = self.employee()
		for start, end in (("2026-03-05", "2026-03-01"), ("2026-01-01", "2026-12-31"), (None, "2026-03-01")):
			with self.assertRaises(frappe.ValidationError):
				employee_attendance_detail.execute({"from_date": start, "to_date": end, "employee": [emp]})

	def test_day_status_filter(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", "02 16:00:00", shift=DAY)
		self.assertEqual([r.date.day for r in self.detail(emp, 2, 4, day_status="Absent")], [3, 4])

	def test_filters_are_not_sql(self):
		self.employee()
		self.assertEqual(self.detail("x' OR '1'='1"), [])

	def test_summary_equals_detail(self):
		one, two = self.employee(), self.employee(NIGHT)
		self.punch(one, "02 08:20:00", "02 16:00:00", "03 08:00:00", "06 09:00:00", "06 11:00:00", shift=DAY)
		self.punch(two, "02 20:00:00", "03 06:00:00", offshift=1)
		self.leave(two, "04", "05")
		*rows, total = self.summary([one, two], 1, 31)
		detail = self.detail([one, two], 1, 31)
		for row in rows:
			days = [d for d in detail if d.employee == row.employee]
			self.assertAlmostEqual(row.total_hours, sum(d.total_hours for d in days), 2)
			self.assertEqual(row.late_entries, sum(1 for d in days if d.late_minutes))
			parts = row.present_days + row.absent_days + row.leave_days + row.incomplete_days
			self.assertEqual(row.working_days, parts)
			self.assertEqual(row.working_days + row.holidays, 31)
		self.assertAlmostEqual(total.total_hours, sum(r.total_hours for r in rows), 2)

	def make_user(self, *roles):
		email = f"{frappe.generate_hash(length=8)}@example.com"
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "AR", "send_welcome_email": 0}
		).insert(ignore_permissions=True)
		user.add_roles(*roles)
		return email

	def test_user_permissions_limit_company(self):
		mine, other = self.employee(), self.employee(company=f"{COMPANY} 2")
		user = self.make_user("HR User")
		frappe.get_doc(
			{"doctype": "User Permission", "user": user, "allow": "Company", "for_value": COMPANY}
		).insert(ignore_permissions=True)
		frappe.set_user(user)
		self.assertEqual({r.employee for r in self.detail([mine, other])}, {mine})

		# through the Desk endpoint, which filters rows again; the total row must survive
		result = run("Employee Attendance Summary", self.filters([mine, other]))["result"]
		self.assertEqual([r["employee"] for r in result], [mine, ""])

		export_excel(json.dumps(self.filters([mine, other])))
		for title, column in (("Summary", 0), ("Detail", 2)):
			# the filter lines above the header repeat what the user typed, so look at the data column only
			cells = [row[column] for row in self.sheet_values(title)]
			self.assertIn(mine, cells)
			self.assertNotIn(other, cells)

	def test_hr_roles_can_open_and_export(self):
		# every linked column needs a value, because Frappe only checks the DocTypes that appear in rows
		insert_raw("Department", name="_AR Dept", department_name="_AR Dept", company=COMPANY)
		insert_raw("Designation", name="_AR Designation", designation_name="_AR Designation")
		emp = self.employee(department="_AR Dept", designation="_AR Designation")
		self.punch(emp, "02 08:00:00", "02 16:00:00", shift=DAY)
		# System Manager alone cannot read Employee in HRMS, and the reports do not bypass that
		for roles in (["HR User"], ["HR Manager"], ["System Manager", "HR User"]):
			with self.subTest(roles=roles):
				frappe.set_user("Administrator")
				frappe.set_user(self.make_user(*roles))
				for report in ("Employee Attendance Summary", "Employee Attendance Detail"):
					self.assertEqual(run(report, self.filters(emp))["result"][0]["employee"], emp)
				export_excel(json.dumps(self.filters(emp)))

	def test_other_roles_are_blocked(self):
		emp = self.employee()
		frappe.set_user(self.make_user("Employee"))
		with self.assertRaises(frappe.PermissionError):
			run("Employee Attendance Detail", self.filters(emp))
		with self.assertRaises(frappe.PermissionError):
			export_excel(json.dumps(self.filters(emp)))

	def test_reports_do_not_write(self):
		emp = self.employee()
		self.punch(emp, "02 08:00:00", "02 08:00:03", "02 16:00:00", shift=DAY)
		before = {table: frappe.db.get_all(table, fields=["*"], order_by="name") for table in PUNCH_TABLES}
		with patch.object(frappe.db, "commit", side_effect=AssertionError("commit called")):
			self.detail(emp, 1, 31)
			self.summary(emp, 1, 31)
			export_excel(json.dumps(self.filters(emp, 1, 31)))
		after = {table: frappe.db.get_all(table, fields=["*"], order_by="name") for table in PUNCH_TABLES}
		self.assertEqual(before, after)

	# ------------------------------------------------------------ Excel and speed

	def sheet_values(self, title):
		sheet = load_workbook(BytesIO(frappe.response["filecontent"]))[title]
		return [[cell.value for cell in row] for row in sheet.iter_rows()]

	def test_excel(self):
		emp = self.employee(employee_name="=1+1")
		self.punch(emp, "02 08:30:00", "02 16:00:00", shift=DAY)
		export_excel(json.dumps(self.filters(emp, 2, 3)))
		self.assertEqual(frappe.response["type"], "binary")

		workbook = load_workbook(BytesIO(frappe.response["filecontent"]))
		self.assertEqual(workbook.sheetnames, ["Summary", "Detail"])
		for sheet in workbook:
			self.assertTrue(sheet.sheet_view.rightToLeft)
			self.assertTrue(sheet.auto_filter.ref and sheet.freeze_panes)

		sheet = workbook["Detail"]
		header = int(sheet.freeze_panes[1:]) - 1
		labels = {cell.value: cell.column for cell in sheet[header]}

		def cell(label, line=header + 1):
			return sheet.cell(line, labels[label])

		self.assertEqual(cell("Date").value, datetime(2026, 3, 2))
		self.assertEqual(cell("First Punch").value, datetime(2026, 3, 2, 8, 30))
		self.assertEqual(cell("Shift Start").value, time(8))
		self.assertEqual(cell("Total Hours").value, 7.5)
		self.assertEqual(cell("Late Minutes").value, 30)
		self.assertEqual((cell("Employee Name").value, cell("Employee Name").data_type), ("=1+1", "s"))
		self.assertEqual(cell("Total Hours", header + 3).value, 7.5)

	def test_speed_150_employees_31_days(self):
		employees = [self.employee(DAY if i % 5 else NIGHT) for i in range(150)]
		rows, fields = [], ["name", "employee", "time", "shift", "offshift", "creation", "modified"]
		now = datetime.now()
		for index, emp in enumerate(employees):
			start = datetime(2026, 3, 1, 8 if index % 5 else 20)
			for day in range(31):
				for hours in (0, 0.001, 4, 8):
					stamp = start + timedelta(days=day, hours=hours)
					rows.append((frappe.generate_hash(length=14), emp, stamp, None, 1, now, now))
		frappe.db.bulk_insert("Employee Checkin", fields, rows)

		for execute in (employee_attendance_summary.execute, employee_attendance_detail.execute):
			started = clock.perf_counter()
			result = execute(self.filters(employees, 1, 31))[1]
			seconds = clock.perf_counter() - started
			print(f"\n{execute.__module__.split('.')[-1]}: {len(result)} rows in {seconds:.2f}s")
			self.assertLess(seconds, 5)
