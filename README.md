# Attendance Reports

Two read-only Script Reports for Frappe HR, calculated from raw Employee Checkins:

- **Employee Attendance Summary**: one row per employee
- **Employee Attendance Detail**: one row per employee per day

Both have an **Export Excel** button that downloads one workbook with both sheets.
All rules live in `attendance_reports/utils/calculation.py`.

    bench --site <site> install-app attendance_reports
    bench --site <site> run-tests --app attendance_reports   # empty test site only
