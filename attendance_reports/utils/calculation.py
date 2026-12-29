"""Shared, read-only attendance calculation used by both reports and the Excel export.

Everything is fetched in bulk for the permitted employees, then worked out in memory.
Nothing here inserts, updates or commits.
"""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime
from frappe.utils.nestedset import get_descendants_of
from hrms.hr.doctype.employee_checkin.employee_checkin import calculate_working_hours

ALLOWED_ROLES = ("HR User", "HR Manager", "System Manager")
DEFAULT_REPEAT_SECONDS = 60
MAX_DETAIL_DAYS = 93
MAX_SUMMARY_DAYS = 366

HOURS_FIRST_LAST = "First to Last Punch"
HOURS_PAIRS = "Sum of IN/OUT Pairs"
HRMS_HOURS_TYPE = {
	HOURS_FIRST_LAST: "First Check-in and Last Check-out",
	HOURS_PAIRS: "Every Valid Check-in and Check-out",
}
ALTERNATING = "Alternating entries as IN and OUT during the same shift"

PRESENT, ABSENT, LEAVE, HALF_DAY = "Present", "Absent", "Leave", "Half Day"
HOLIDAY, INCOMPLETE, NO_SHIFT = "Holiday", "Incomplete", "No Shift"
PENDING = ""  # today, before the shift has ended

ATTENDANCE_STATUS = {
	"Present": PRESENT,
	"Work From Home": PRESENT,
	"Absent": ABSENT,
	"On Leave": LEAVE,
	"Half Day": HALF_DAY,
}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
ONE_DAY = timedelta(days=1)


# ---------------------------------------------------------------- filters


def normalize_filters(filters, max_days=MAX_SUMMARY_DAYS):
	f = frappe._dict(frappe.parse_json(filters) or {})
	if not (f.from_date and f.to_date):
		frappe.throw(_("From Date and To Date are required."))

	f.from_date, f.to_date = getdate(f.from_date), getdate(f.to_date)
	if f.to_date < f.from_date:
		frappe.throw(_("To Date cannot be before From Date."))
	if (f.to_date - f.from_date).days + 1 > max_days:
		frappe.throw(_("Please choose a period of {0} days or less.").format(max_days))

	employees = f.employee or []
	if isinstance(employees, str):
		employees = frappe.parse_json(employees) if employees.startswith("[") else [employees]
	f.employee = [e for e in employees if e]

	f.employee_status = f.employee_status or "Active"
	f.hours_method = f.hours_method or HOURS_FIRST_LAST
	if f.hours_method not in HRMS_HOURS_TYPE:
		frappe.throw(_("Invalid hours method."))

	seconds = f.ignore_seconds
	f.ignore_seconds = DEFAULT_REPEAT_SECONDS if seconds in (None, "") else max(cint(seconds), 0)
	return f


# ---------------------------------------------------------------- bulk fetch


def get_employees(f):
	"""frappe.get_list applies role permissions, User Permissions and company restrictions."""
	conditions = {}
	if f.employee:
		conditions["name"] = ["in", f.employee]
	if f.company:
		conditions["company"] = f.company
	if f.designation:
		conditions["designation"] = f.designation
	if f.employee_status != "All":
		conditions["status"] = f.employee_status
	if f.department:
		conditions["department"] = [
			"in",
			[f.department, *get_descendants_of("Department", f.department, ignore_permissions=True)],
		]

	fields = [
		"name",
		"employee_name",
		"department",
		"designation",
		"status",
		"company",
		"default_shift",
		"date_of_joining",
		"relieving_date",
	]
	if frappe.get_meta("Employee").has_field("holiday_list"):
		fields.append("holiday_list")
	return frappe.get_list(
		"Employee", filters=conditions, fields=fields, order_by="name", limit_page_length=0
	)


def get_checkins(names, f):
	c = frappe.qb.DocType("Employee Checkin")
	rows = (
		frappe.qb.from_(c)
		.select(c.employee, c.time, c.shift, c.shift_start, c.shift_end, c.offshift, c.device_id)
		.where(c.employee.isin(names))
		.where(c.time >= datetime.combine(f.from_date - ONE_DAY, time.min))
		.where(c.time < datetime.combine(f.to_date + 2 * ONE_DAY, time.min))
		.orderby(c.employee)
		.orderby(c.time)
	).run(as_dict=True)
	return group_by_employee(rows)


def get_attendance(names, f):
	a = frappe.qb.DocType("Attendance")
	rows = (
		frappe.qb.from_(a)
		.select(
			a.name,
			a.employee,
			a.attendance_date,
			a.status,
			a.shift,
			a.leave_type,
			a.half_day_status,
			a.working_hours,
			a.in_time,
			a.out_time,
		)
		.where(a.docstatus == 1)
		.where(a.employee.isin(names))
		.where(a.attendance_date.between(f.from_date, f.to_date))
		.orderby(a.name)
	).run(as_dict=True)
	result = defaultdict(list)
	for row in rows:
		result[(row.employee, row.attendance_date)].append(row)
	return result


def get_leaves(names, f):
	"""{(employee, date): leave} for approved and submitted Leave Applications."""
	la = frappe.qb.DocType("Leave Application")
	lt = frappe.qb.DocType("Leave Type")
	rows = (
		frappe.qb.from_(la)
		.left_join(lt)
		.on(lt.name == la.leave_type)
		.select(
			la.employee,
			la.leave_type,
			la.from_date,
			la.to_date,
			la.half_day,
			la.half_day_date,
			lt.include_holiday,
		)
		.where((la.docstatus == 1) & (la.status == "Approved"))
		.where(la.employee.isin(names))
		.where((la.from_date <= f.to_date) & (la.to_date >= f.from_date))
	).run(as_dict=True)

	leaves = {}
	for row in rows:
		half_date = (row.half_day_date or row.from_date) if row.half_day else None
		for day in date_range(max(row.from_date, f.from_date), min(row.to_date, f.to_date)):
			leaves[(row.employee, day)] = frappe._dict(
				leave_type=row.leave_type, is_half=day == half_date, include_holiday=row.include_holiday
			)
	return leaves


def get_shift_assignments(names, f):
	sa = frappe.qb.DocType("Shift Assignment")
	rows = (
		frappe.qb.from_(sa)
		.select(sa.employee, sa.shift_type, sa.start_date, sa.end_date)
		.where((sa.docstatus == 1) & (sa.status == "Active"))
		.where(sa.employee.isin(names))
		.where(sa.start_date <= f.to_date + ONE_DAY)
		.where(sa.end_date.isnull() | (sa.end_date >= f.from_date - ONE_DAY))
		.orderby(sa.start_date, order=frappe.qb.desc)
	).run(as_dict=True)
	return group_by_employee(rows)


def get_shift_types():
	rows = frappe.get_all(
		"Shift Type",
		fields=[
			"name",
			"start_time",
			"end_time",
			"holiday_list",
			"begin_check_in_before_shift_start_time",
			"allow_check_out_after_shift_end_time",
			"working_hours_threshold_for_half_day",
			"working_hours_threshold_for_absent",
			"enable_late_entry_marking",
			"late_entry_grace_period",
			"enable_early_exit_marking",
			"early_exit_grace_period",
		],
	)
	return {row.name: row for row in rows}


def group_by_employee(rows):
	result = defaultdict(list)
	for row in rows:
		result[row.employee].append(row)
	return result


def date_range(start, end):
	while start <= end:
		yield start
		start += ONE_DAY


class Holidays:
	"""Holiday list order: employee, then shift, then company.

	Newer hrms versions keep the lists in Holiday List Assignment; it is used first when it exists.
	"""

	def __init__(self, employees, f):
		self.f = f
		self.used = defaultdict(set)
		self.company_list = dict(
			frappe.get_all("Company", fields=["name", "default_holiday_list"], as_list=True)
		)
		self.assignments = defaultdict(list)
		if frappe.db.exists("DocType", "Holiday List Assignment"):
			hla = frappe.qb.DocType("Holiday List Assignment")
			targets = [e.name for e in employees] + list({e.company for e in employees if e.company})
			for row in (
				frappe.qb.from_(hla)
				.select(hla.assigned_to, hla.holiday_list, hla.from_date)
				.where((hla.docstatus == 1) & hla.assigned_to.isin(targets) & (hla.from_date <= f.to_date))
				.orderby(hla.from_date, order=frappe.qb.desc)
			).run(as_dict=True):
				self.assignments[row.assigned_to].append(row)

		h = frappe.qb.DocType("Holiday")
		self.days = defaultdict(set)
		for parent, day in (
			frappe.qb.from_(h)
			.select(h.parent, h.holiday_date)
			.where((h.parenttype == "Holiday List") & h.holiday_date.between(f.from_date, f.to_date))
		).run():
			self.days[parent].add(day)

	def assigned(self, target, day):
		return next((r.holiday_list for r in self.assignments.get(target, ()) if r.from_date <= day), None)

	def is_holiday(self, employee, shift, day):
		holiday_list = (
			self.assigned(employee.name, day)
			or employee.get("holiday_list")
			or (shift and shift.holiday_list)
			or self.assigned(employee.company, day)
			or self.company_list.get(employee.company)
		)
		self.used[holiday_list or ""].add(employee.name)
		return day in self.days.get(holiday_list, ())

	def warnings(self):
		# short periods can legitimately have no holiday
		if (self.f.to_date - self.f.from_date).days < 6:
			return []
		messages = []
		for name, employees in sorted(self.used.items()):
			if name and not self.days.get(name):
				messages.append(
					_("Holiday List {0} has no dates in this period ({1} employees).").format(
						name, len(employees)
					)
				)
			elif not name:
				messages.append(_("{0} employees have no Holiday List.").format(len(employees)))
		if messages:
			messages.append(_("Their weekly offs may be counted as Absent."))
		return messages


# ---------------------------------------------------------------- shifts and punches


def shift_times(shift, day):
	"""start, end and accepted window of a shift that starts on the given day"""
	midnight = datetime.combine(day, time.min)
	start, end = midnight + shift.start_time, midnight + shift.end_time
	if end <= start:
		end += ONE_DAY
	return frappe._dict(shift=shift, start=start, end=end, **shift_window(shift, start, end))


def shift_window(shift, start, end):
	return {
		"window_start": start - timedelta(minutes=cint(shift.begin_check_in_before_shift_start_time)),
		"window_end": end + timedelta(minutes=cint(shift.allow_check_out_after_shift_end_time)),
	}


def drop_repeated(punches, seconds):
	"""Split punches into (kept, ignored). A punch within `seconds` of the last kept one is a repeat."""
	kept, ignored = [], []
	for punch in punches:
		if kept and seconds and (punch.time - kept[-1].time).total_seconds() <= seconds:
			ignored.append(punch)
		else:
			kept.append(punch)
	return kept, ignored


class EmployeeShifts:
	def __init__(self, employee, assignments, shift_types):
		self.employee = employee
		self.assignments = assignments
		self.shift_types = shift_types
		self.cache = {}

	def on(self, day):
		"""Expected shift: active Shift Assignment, then default_shift"""
		if day not in self.cache:
			name = next(
				(
					a.shift_type
					for a in self.assignments
					if a.start_date <= day and (not a.end_date or a.end_date >= day)
				),
				self.employee.default_shift,
			)
			shift = self.shift_types.get(name)
			self.cache[day] = shift_times(shift, day) if shift else None
		return self.cache[day]

	def day_of(self, punch):
		"""The day a punch belongs to, which for a night shift is the day the shift started"""
		if punch.shift and punch.shift_start:
			return punch.shift_start.date()

		day = punch.time.date()
		previous, current, following = self.on(day - ONE_DAY), self.on(day), self.on(day + ONE_DAY)
		if previous:
			if previous.end.date() == day:
				# night shift: split the free time between its end and the next start in the middle
				next_start = current.start if current else previous.start + ONE_DAY
				if punch.time < previous.end + max(next_start - previous.end, timedelta()) / 2:
					return day - ONE_DAY
			elif punch.time <= previous.window_end:
				return day - ONE_DAY
		if (
			following
			and punch.time >= following.window_start
			and not (current and punch.time <= current.window_end)
		):
			return day + ONE_DAY
		return day


def is_outside(punch, times):
	if punch.offshift or not punch.shift or not times:
		return True
	return not (times.window_start <= punch.time <= times.window_end)


# ---------------------------------------------------------------- one day


class DayCalculator:
	def __init__(self, f, now):
		self.f = f
		self.now = now
		self.filters_type = HRMS_HOURS_TYPE[f.hours_method]

	def calculate(self, employee, day, shifts, punches, repeated, records, leave, holidays):
		"""Return one row for an employee and day, or None when the day should not be listed."""
		notes = []
		outside_employment = self.outside_employment(employee, day)
		if outside_employment and not punches:
			records = [r for r in records if r.status != "Absent"]
			leave = None
			if not records:
				return None
		if day > self.now.date() and not (punches or records or leave):
			return None

		attendance = pick_attendance(records)
		times = self.resolve_shift(day, shifts, punches, attendance, notes)
		shift = times.shift if times else None
		is_holiday = holidays.is_holiday(employee, shift, day)
		unfinished = bool(times and self.now < times.end) or (not times and day >= self.now.date())

		hours, first, last = 0.0, None, None
		if punches:
			hours, first, last = calculate_working_hours(punches, ALTERNATING, self.filters_type)
		status, on_leave = self.status_from_punches(
			punches, hours, shift, leave, is_holiday, unfinished and bool(times)
		)

		source = "Checkin"
		if attendance:
			source = "Attendance"
			status, on_leave = self.status_from_attendance(
				attendance, status, on_leave, is_holiday, punches, notes
			)
			if len(punches) < 2 and (attendance.in_time or attendance.working_hours):
				hours = flt(attendance.working_hours)
				first = first or attendance.in_time
				last = attendance.out_time
			if len(records) > 1:
				notes.append(_("{0} Attendance records on this day").format(len(records)))

		if status == INCOMPLETE:
			hours = 0.0
		worked = bool(punches or first or hours)
		late, early = self.late_and_early(times, first, last, status, on_leave, is_holiday, unfinished)
		outside = any(is_outside(p, times) for p in punches)

		if len(punches) == 1:
			notes.append(_("One punch only"))
		if repeated:
			notes.append(_("{0} repeated punches ignored").format(repeated))
		if self.f.hours_method == HOURS_PAIRS and len(punches) > 2 and len(punches) % 2:
			notes.append(_("Last punch has no pair"))
		if outside:
			notes.append(_("Punches outside the shift"))
		if punches and not shift:
			notes.append(_("No shift assigned"))
		if outside_employment:
			notes.append(outside_employment)
		if is_holiday and worked:
			notes.append(_("Worked on a holiday"))
		if on_leave and (leave or attendance):
			leave_type = (leave and leave.leave_type) or (attendance and attendance.leave_type)
			if leave_type:
				notes.append(_("Leave: {0}").format(_(leave_type)))
		if unfinished and times:
			notes.append(_("Shift not finished"))

		row = frappe._dict(
			date=day,
			weekday=_(WEEKDAYS[day.weekday()]),
			employee=employee.name,
			employee_name=employee.employee_name,
			department=employee.department,
			company=employee.company,
			shift=shift.name if shift else None,
			shift_start=times.start.time() if times else None,
			shift_end=times.end.time() if times else None,
			first_punch=first,
			last_punch=last,
			punches=len(punches),
			total_hours=flt(hours, 2),
			late_minutes=late,
			early_minutes=early,
			status_key=status,
			source=_(source),
			outside_shift=cint(outside),
			device_id=", ".join(sorted({p.device_id for p in punches if p.device_id})),
			notes="; ".join(notes),
			is_holiday=cint(is_holiday),
			worked=worked,
			is_incomplete=cint(status == INCOMPLETE),
		)
		self.add_day_fractions(row, status, on_leave, attendance, punches, unfinished)
		self.add_expected_hours(row, times, unfinished)
		return row

	@staticmethod
	def outside_employment(employee, day):
		if employee.date_of_joining and day < employee.date_of_joining:
			return _("Before joining date")
		if employee.relieving_date and day > employee.relieving_date:
			return _("After relieving date")
		return None

	@staticmethod
	def resolve_shift(day, shifts, punches, attendance, notes):
		"""checkin.shift, then Shift Assignment, then default_shift, then the Attendance shift"""
		saved = Counter(p.shift for p in punches if p.shift in shifts.shift_types)
		if saved:
			if len(saved) > 1:
				notes.append(_("Punches on more than one shift: {0}").format(", ".join(sorted(saved))))
			name = saved.most_common(1)[0][0]
			shift = shifts.shift_types[name]
			# the times saved on the checkin stay right even if the Shift Type was edited later
			punch = next((p for p in punches if p.shift == name and p.shift_start and p.shift_end), None)
			if punch:
				start, end = punch.shift_start, punch.shift_end
				return frappe._dict(shift=shift, start=start, end=end, **shift_window(shift, start, end))
			return shift_times(shift, day)

		if times := shifts.on(day):
			return times
		if attendance and attendance.shift in shifts.shift_types:
			return shift_times(shifts.shift_types[attendance.shift], day)
		return None

	@staticmethod
	def status_from_punches(punches, hours, shift, leave, is_holiday, unfinished):
		"""(status, leave fraction) without looking at Attendance"""
		if leave and (not is_holiday or leave.include_holiday):
			return (HALF_DAY, 0.5) if leave.is_half else (LEAVE, 1)
		if is_holiday:
			return HOLIDAY, 0
		if len(punches) == 1:
			return INCOMPLETE, 0
		if punches:
			if shift and not unfinished:
				if hours < flt(shift.working_hours_threshold_for_absent):
					return ABSENT, 0
				if hours < flt(shift.working_hours_threshold_for_half_day):
					return HALF_DAY, 0
			return PRESENT, 0
		if not shift:
			return NO_SHIFT, 0
		return (PENDING if unfinished else ABSENT), 0

	@staticmethod
	def status_from_attendance(attendance, calculated, on_leave, is_holiday, punches, notes):
		status = ATTENDANCE_STATUS.get(attendance.status, attendance.status)
		half_leave = status == HALF_DAY and bool(attendance.leave_type)
		leave_fraction = 1 if status == LEAVE else (0.5 if half_leave else 0)

		claims_work = status in (PRESENT, HALF_DAY) and not half_leave
		if (
			status != calculated
			and (punches or claims_work)
			and not (is_holiday and status == PRESENT and punches)
		):
			notes.append(
				_("Attendance says {0}, punches say {1}").format(
					_(status), _(calculated) if calculated else "-"
				)
			)

		if is_holiday and status == ABSENT:
			return HOLIDAY, 0
		return status, leave_fraction

	def late_and_early(self, times, first, last, status, on_leave, is_holiday, unfinished):
		if not times or is_holiday or on_leave or status not in (PRESENT, HALF_DAY, INCOMPLETE):
			return 0, 0

		shift, late, early = times.shift, 0, 0
		# a single punch near the end of the shift is a forgotten entry, not a late one
		missed_entry = status == INCOMPLETE and first and first - times.start > times.end - first
		if first and not missed_entry:
			grace = cint(shift.late_entry_grace_period) if shift.enable_late_entry_marking else 0
			minutes = int((first - times.start).total_seconds() // 60)
			late = minutes if minutes > grace else 0
		if last and last != first and status != INCOMPLETE and not unfinished:
			grace = cint(shift.early_exit_grace_period) if shift.enable_early_exit_marking else 0
			minutes = int((times.end - last).total_seconds() // 60)
			early = minutes if minutes > grace else 0
		return late, early

	@staticmethod
	def add_day_fractions(row, status, on_leave, attendance, punches, unfinished):
		"""present + absent + leave + incomplete = working day"""
		row.present = row.absent = row.leave = row.incomplete = 0
		if status == LEAVE:
			row.leave = 1
		elif row.is_holiday:
			pass
		elif status == PRESENT:
			row.present = 1
		elif status == ABSENT:
			row.absent = 1
		elif status == INCOMPLETE:
			row.incomplete = 1
		elif status == HALF_DAY:
			if not on_leave:
				row.present = row.absent = 0.5
			else:
				row.leave = 0.5
				if punches or (attendance and attendance.half_day_status == "Present"):
					row.present = 0.5
				elif not unfinished:
					row.absent = 0.5
		row.working_day = row.present + row.absent + row.leave + row.incomplete

	@staticmethod
	def add_expected_hours(row, times, unfinished):
		row.expected_hours = 0.0
		if times and not row.is_holiday:
			shift_hours = (times.end - times.start).total_seconds() / 3600
			row.expected_hours = flt(shift_hours * (row.working_day - row.leave), 2)
			if unfinished:
				# do not show a shortage for a shift that is still running
				row.expected_hours = min(row.expected_hours, row.total_hours)


def pick_attendance(records):
	"""One employee can have several records on a day when they work several shifts"""
	order = ("Present", "Work From Home", "Half Day", "On Leave", "Absent")
	return min(records, key=lambda r: order.index(r.status) if r.status in order else 9, default=None)


# ---------------------------------------------------------------- entry points


def get_attendance_data(filters, max_days=MAX_SUMMARY_DAYS):
	"""Return filters, employees, day rows and warnings. Both reports and the export start here."""
	f = normalize_filters(filters, max_days)
	employees = get_employees(f)
	result = frappe._dict(filters=f, employees=employees, days=[], warnings=[])
	if not employees:
		return result

	names = [e.name for e in employees]
	checkins = get_checkins(names, f)
	attendance = get_attendance(names, f)
	leaves = get_leaves(names, f)
	assignments = get_shift_assignments(names, f)
	shift_types = get_shift_types()
	holidays = Holidays(employees, f)
	calculator = DayCalculator(f, get_datetime(now_datetime()))
	dates = list(date_range(f.from_date, f.to_date))

	for employee in employees:
		shifts = EmployeeShifts(employee, assignments.get(employee.name, []), shift_types)
		kept, ignored = drop_repeated(checkins.get(employee.name, []), f.ignore_seconds)
		punches_by_day, repeated_by_day = defaultdict(list), Counter()
		for punch in kept:
			punches_by_day[shifts.day_of(punch)].append(punch)
		for punch in ignored:
			repeated_by_day[shifts.day_of(punch)] += 1

		for day in dates:
			key = (employee.name, day)
			row = calculator.calculate(
				employee,
				day,
				shifts,
				punches_by_day.get(day, []),
				repeated_by_day[day],
				attendance.get(key, []),
				leaves.get(key),
				holidays,
			)
			if row and (not f.shift or row.shift == f.shift):
				result.days.append(row)

	result.warnings = holidays.warnings()
	return result


def get_detail_rows(data):
	"""Day rows for display, with the Day Status filter applied"""
	wanted = data.filters.day_status
	rows = [row for row in data.days if not wanted or row.status_key == wanted]
	for row in rows:
		row.day_status = _(row.status_key) if row.status_key else ""
	return rows


def get_summary_rows(data):
	"""One row per employee, added up from the same day rows as the Detail report"""
	days_by_employee = group_by_employee(data.days)
	rows = []
	for employee in data.employees:
		days = days_by_employee.get(employee.name)
		if days:
			rows.append(summarize(employee, days))
	return rows


def summarize(employee, days):
	attended = [d for d in days if d.worked]
	row = frappe._dict(
		employee=employee.name,
		employee_name=employee.employee_name,
		department=employee.department,
		designation=employee.designation,
		company=employee.company,
		employee_status=_(employee.status),
		default_shift=employee.default_shift,
		shifts_attended=", ".join(sorted({d.shift for d in attended if d.shift})),
		first_attendance=attended[0].date if attended else None,
		last_attendance=attended[-1].date if attended else None,
	)
	return add_totals(row, days)


def add_totals(row, days):
	def total(field):
		return flt(sum(d[field] for d in days), 2)

	row.update(
		working_days=total("working_day"),
		present_days=total("present"),
		absent_days=total("absent"),
		leave_days=total("leave"),
		holidays=cint(total("is_holiday")),
		worked_holidays=sum(1 for d in days if d.is_holiday and d.worked),
		incomplete_days=cint(total("incomplete")),
		outside_shift_days=cint(total("outside_shift")),
		late_entries=sum(1 for d in days if d.late_minutes),
		early_exits=sum(1 for d in days if d.early_minutes),
		total_hours=total("total_hours"),
		expected_hours=total("expected_hours"),
	)
	present_hours = sum(d.total_hours for d in days if d.present and not d.is_holiday)
	row.average_hours = flt(present_hours / row.present_days, 2) if row.present_days else 0.0
	row.hours_difference = flt(row.total_hours - row.expected_hours, 2)
	return row


def get_total_row(data):
	row = frappe._dict(employee="", employee_name=_("Total"), is_total_row=1, bold=1)
	return add_totals(row, data.days)
