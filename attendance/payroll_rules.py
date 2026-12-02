import calendar
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

from attendance import db
from attendance.models import AttendanceOverride, AttendanceRecord, Employee, Holiday, PayrollMonth, PayrollResult, SalaryRecord
from attendance.advances import advance_deduction_for_employee
from attendance.loans import loan_installment_for_employee, loan_pending_after_month_for_employee
from attendance.settings import DAILY_BONUS_RULES as BONUS_CFG
from attendance.statutory import professional_tax, statutory_for_employee, statutory_rules_for
from attendance.settings import MONTHLY_RULES as CFG
from attendance.utils import LEAVE_DAY_PRECISION, ceil_to_interval, floor_to_interval, minutes_to_duration, minutes_to_working_day_shortage, money, truncate_leave_days
from attendance.shifts import DEFAULT_SHIFT, format_threshold, shift_for_date
from attendance.weekoffs import is_week_off_for_date


LEAVE_ACCRUAL_CHANGE_MONTH = "2026-11"
FRACTIONAL_LEAVE_CREDIT_START_MONTH = "2026-11"


class UnsupportedPayrollResult:
    def __init__(self, salary_record):
        self.salary_record = salary_record

    def to_model(self):
        raw_type = self.salary_record.salary_type or "Missing Wage Type"
        message = (
            f'Payroll rules for wage type "{raw_type}" are not configured yet. '
            "Employee has not been included in automatic salary calculation."
        )
        status = "Needs Review" if not self.salary_record.normalized_salary_type else "Payroll Rules Not Configured"
        return PayrollResult(
            payroll_month=self.salary_record.payroll_month,
            employee_id=self.salary_record.employee_id,
            payroll_rule_type=self.salary_record.normalized_salary_type or None,
            calculation_status=status,
            message=message,
            final_salary=None,
            manual_adjustment=self.salary_record.adjustment,
            leave_encashment_days=getattr(self.salary_record, "leave_encashment_days", Decimal("0")) if getattr(self.salary_record, "leave_encashment_enabled", False) else Decimal("0"),
            leave_encashment_amount=getattr(self.salary_record, "leave_encashment_amount", Decimal("0")) if getattr(self.salary_record, "leave_encashment_enabled", False) else Decimal("0"),
            loan_deduction=getattr(self.salary_record, "loan", Decimal("0")),
        )


class PayrollRule:
    salary_type = None

    def calculate_employee_month(self, salary_record, attendance_records, opening_leave, holidays, overrides):
        raise NotImplementedError


class MonthlyPayrollRule(PayrollRule):
    salary_type = "MONTHLY"

    def calculate_employee_month(self, salary_record, attendance_records, opening_leave=Decimal("0"), holidays=None, overrides=None):
        holidays = holidays or set()
        overrides = overrides or {}
        salary = Decimal(salary_record.salary)
        salary_days = Decimal(salary_days_for_month(salary_record.payroll_month))
        daily_rate = salary / salary_days
        hourly_rate = daily_rate / Decimal(CFG["MONTHLY_RATE_HOURS_PER_DAY"])
        quarter_rate = hourly_rate / Decimal(4)
        full_days = Decimal("0")
        half_days = Decimal("0")
        week_offs = 0
        holiday_count = 0
        leave_used = Decimal("0")
        comp_off_earned = Decimal("0")
        lop_days = Decimal("0")
        actual_total = 0
        less_minutes = 0
        late_in_total = 0
        early_out_total = 0
        less_deduction = Decimal("0")
        ot_minutes = 0
        payable_ot = 0
        ot_amount = Decimal("0")
        details = []
        needs_review = []
        employee = db.session.get(Employee, salary_record.employee_id)
        ot_ignored = bool(employee and employee.ot_ignored)
        less_hours_ignored = bool(employee and employee.less_hours_ignored)

        opening_balance = Decimal(opening_leave or 0)
        days_in_month = days_in_payroll_month(salary_record.payroll_month)
        # Looked up once per day: the month is classified several times over while
        # the leave accrual settles, and the shift cannot change between passes.
        day_shifts = {rec.date: shift_for_date(rec.employee_id, rec.date) for rec in attendance_records}

        def classify_month():
            """A fresh reading of the month, before any leave has been spent."""
            rows = []
            for rec in sorted(attendance_records, key=lambda item: item.date):
                override = overrides.get(rec.date)
                if not employed_on(employee, rec.date):
                    rows.append((rec, override, not_employed_row(employee)))
                    continue
                rows.append((rec, override, classify_monthly_attendance(rec, holidays, override, rec.employee_id, day_shifts[rec.date])))
            apply_sandwich_leave_policy(rows)
            return rows

        def settle_leave(earned):
            """Spend the opening balance and `earned` days of accrual across the month.

            Explicit leave (overrides and sandwich week offs) is booked first because
            it is already on the day; whatever the opening balance cannot redeem joins
            the earned pool, so a fraction under half a day is not stranded in each
            pass. Anything the two together cannot cover is loss of pay.
            """
            rows = classify_month()
            explicit = sum(
                (Decimal(str(row["leave_used"])) for _rec, _ov, row in rows
                 if row["status"] in EXPLICIT_LEAVE_STATUSES),
                Decimal("0"),
            )
            for_absences = max(Decimal("0"), opening_balance - explicit)
            applied = apply_leave_balance(rows, for_absences)
            apply_leave_balance(rows, earned + max(Decimal("0"), for_absences - applied))
            # Explicit leave is booked before the balance is known, so a month can
            # demand more leave than the employee holds. Withdraw the unbacked days
            # here rather than only netting them off the total, so the days, the
            # totals and the leave ledger cannot disagree.
            downgrade_unbacked_leave(rows, opening_balance + earned)
            return rows

        def accrual_for(rows):
            """Leave earned from the days that ended up paid, plus any comp off.

            Counted exactly as the month's totals are, so the basis is the same
            figure the payslip shows as total paid days. A half day worked with the
            other half taken as leave contributes 0.5 here and 0.5 through
            `leave_used`; adding its paid_day of 1 as well would count it twice.
            """
            full = sum((Decimal("1") for _r, _o, row in rows
                        if row["status"] in FULL_DAY_PRESENT_STATUSES), Decimal("0"))
            half = sum((Decimal("0.5") for _r, _o, row in rows
                        if row["status"] in {"Half Day Present", HALF_DAY_WITH_LEAVE_STATUS}), Decimal("0"))
            not_working = sum((Decimal("1") for _r, _o, row in rows
                               if row["status"] in {"Week Off", "Week Off Worked", "Holiday"}), Decimal("0"))
            taken = sum((Decimal(str(row["leave_used"])) for _r, _o, row in rows), Decimal("0"))
            comp_off = sum((comp_off_for(row) for _r, _o, row in rows), Decimal("0"))
            attendance_credit = full + half + not_working
            if (
                salary_record.payroll_month < LEAVE_ACCRUAL_CHANGE_MONTH
                and attendance_credit >= Decimal(days_in_month - 2)
            ):
                earned = Decimal(str(CFG["LEAVE_EARNED_PER_MONTH"]))
            else:
                earned = calculate_monthly_leave_earned(
                    attendance_credit + taken, days_in_month, salary_record.payroll_month
                )
            return earned + comp_off

        # The accrual is pro-rated by the days that end up paid, but how many days end
        # up paid depends on how much leave there was to spend, which is the accrual
        # itself. Settling it in one pass left the figure computed from a paid-day
        # count that predated the leave it granted, so it read low for anyone who used
        # leave and high for anyone whose leave was later withdrawn. Iterate instead:
        # spending more leave can only raise the paid-day count, which can only raise
        # the accrual, so the figure climbs and settles rather than oscillating.
        leave_earned = Decimal("0")
        classified_rows = settle_leave(leave_earned)
        for _pass in range(LEAVE_ACCRUAL_MAX_PASSES):
            recomputed = accrual_for(classified_rows)
            if recomputed == leave_earned:
                break
            leave_earned = recomputed
            classified_rows = settle_leave(leave_earned)

        for rec, override, row in classified_rows:
            shift = day_shifts[rec.date]
            actual = rec.actual_minutes or 0
            actual_total += actual
            if row["status"] == "Week Off":
                week_offs += 1
            elif row["status"] == "Week Off Worked":
                week_offs += 1
                comp_off_earned += comp_off_for(row)
            elif row["status"] == "Holiday":
                holiday_count += 1
                comp_off_earned += comp_off_for(row)
            elif row["status"] in {"Paid Leave", "Half-Day Paid Leave", "Sandwich Leave"}:
                leave_used += Decimal(str(row["leave_used"]))
            elif row["status"] == HALF_LEAVE_HALF_LOP_STATUS:
                # Half the day is paid from leave, the other half is unpaid.
                leave_used += Decimal(str(row["leave_used"]))
                lop_days += Decimal("0.5")
            elif row["status"] in FULL_DAY_PRESENT_STATUSES:
                full_days += Decimal("1")
            elif row["status"] == HALF_DAY_WITH_LEAVE_STATUS:
                half_days += Decimal("1")
                leave_used += Decimal(str(row["leave_used"]))
            elif row["status"] == "Half Day Present":
                # No leave was available to cover the unworked half, so it is unpaid.
                half_days += Decimal("1")
                lop_days += Decimal("0.5")
            elif row["status"] == "Full Day LOP":
                lop_days += Decimal("1")
            elif row["status"] == "Half Day LOP":
                lop_days += Decimal("0.5")
            elif row["status"] == ABSENT_STATUS:
                # No leave left to cover it, so the whole day is loss of pay.
                lop_days += Decimal("1")
            elif row["status"] in {"Punch Error", "Needs Review"}:
                needs_review.append(f"{rec.date}: {row['status']}")
                # Unpaid until someone sets the day, as it is for daily wage. The
                # month cannot be finalized while it is in this state.
                lop_days += Decimal("1")

            off_site = worked_elsewhere(row)
            late_in, early_out, shortage = (0, 0, 0) if (less_hours_ignored or off_site) else calculate_less_hours(rec, shift)
            shortage_amount = Decimal("0")
            rounded = row["rounded_minutes"]
            if shortage and row["status"] == "Full Day Present":
                shortage_amount = quarter_rate * Decimal(shortage // CFG["ROUNDING_INTERVAL_MINUTES"])
                less_minutes += shortage
                late_in_total += late_in
                early_out_total += early_out
                less_deduction += shortage_amount
            raw_ot, rounded_ot, ot_value = (
                calculate_day_overtime(rec, row["status"], quarter_rate, shift)
                if row["status"] in OVERTIME_STATUSES and not off_site else (0, 0, Decimal("0"))
            )
            ot_minutes += raw_ot
            if ot_ignored:
                rounded_ot = 0
                ot_value = Decimal("0")
            payable_ot += rounded_ot
            ot_amount += ot_value
            details.append({
                "date": rec.date.isoformat(),
                "day": rec.day,
                "first_punch": rec.first_punch,
                "last_punch": rec.last_punch,
                "punches": list(rec.punches_json or []),
                "raw_working_hours": rec.raw_working_hours,
                "actual_minutes": actual,
                "actual_duration": minutes_to_duration(actual),
                "rounded_minutes": rounded,
                "rounded_duration": minutes_to_duration(rounded),
                "shift": shift.label,
                "attendance_status": row["status"],
                "paid_day_value": str(row["paid_day"]),
                "late_in_minutes": late_in,
                "early_out_minutes": early_out,
                "shortage_minutes": shortage,
                "shortage_deduction": str(money(shortage_amount)),
                "raw_ot": raw_ot,
                "payable_ot": rounded_ot,
                "ot_amount": str(money(ot_value)),
                "leave_used": str(row["leave_used"]),
                "comp_off_earned": str(comp_off_for(row)),
                "holiday": rec.date in holidays,
                "week_off": is_week_off_for_date(rec.employee_id, rec.date),
                "sandwich_leave": bool(row.get("sandwich_leave")),
                "override": override.manual_status if override else "",
                "explanation": row["explanation"],
            })

        # Days outside the employment dates are deducted at the day rate, but never
        # drawn from leave and never sandwiched.
        not_employed_days = not_employed_days_in_month(employee, salary_record.payroll_month)
        lop_days += Decimal(not_employed_days)
        paid_working_days = full_days + (half_days * Decimal("0.5"))
        # leave_earned was fixed before the earned balance was applied, so that
        # allocating it cannot feed back into how much is earned.
        available_leave = opening_balance + leave_earned
        paid_leave = min(leave_used, available_leave)
        excess_leave = max(Decimal("0"), leave_used - available_leave)
        lop_days += excess_leave
        lop_deduction = (daily_rate * lop_days).quantize(Decimal("0.01"))
        closing_leave_before_encashment = (available_leave - paid_leave).quantize(LEAVE_DAY_PRECISION)
        manual = Decimal(salary_record.adjustment)
        loan = Decimal(getattr(salary_record, "loan", Decimal("0")) or 0) + loan_installment_for_employee(salary_record.employee_id, salary_record.payroll_month)
        loan_pending = loan_pending_after_month_for_employee(salary_record.employee_id, salary_record.payroll_month)
        advance = advance_deduction_for_employee(salary_record.employee_id, salary_record.payroll_month)
        payroll_month = PayrollMonth.query.filter_by(month=salary_record.payroll_month).first()
        global_leave_encashment = bool(payroll_month and payroll_month.encash_all_leaves)
        leave_encashment_days = Decimal("0")
        fractional_leave_days = Decimal("0")
        if global_leave_encashment and not getattr(salary_record, "leave_encashment_disabled", False):
            leave_encashment_days = closing_leave_before_encashment
        elif getattr(salary_record, "leave_encashment_enabled", False):
            leave_encashment_days = Decimal(getattr(salary_record, "leave_encashment_days", 0) or 0)
        elif not global_leave_encashment:
            fractional_leave_days = fractional_leave_credit_days(
                closing_leave_before_encashment, salary_record.payroll_month
            )
        if leave_encashment_days < 0:
            raise ValueError(f"Employee ID {salary_record.employee_id}: Leave encashment days cannot be negative.")
        if leave_encashment_days > closing_leave_before_encashment:
            if closing_leave_before_encashment <= 0:
                raise ValueError(f"Employee ID {salary_record.employee_id}: No leaves available for encashment.")
            raise ValueError(f"Employee ID {salary_record.employee_id}: Only {closing_leave_before_encashment} leave(s) available for encashment.")
        leave_encashment = daily_rate * leave_encashment_days
        fractional_leave_amount = daily_rate * fractional_leave_days
        closing_leave = (closing_leave_before_encashment - leave_encashment_days - fractional_leave_days).quantize(LEAVE_DAY_PRECISION)
        manual_deduction = abs(manual) if manual < 0 else Decimal("0")
        # Loss of pay reduces earned Basic. Short hours is a separate deduction.
        earned_wage_before_short_hours = salary - lop_deduction
        earned_ratio = earned_wage_before_short_hours / salary if salary else Decimal("0")
        earned_basic = max(Decimal("0"), Decimal(employee.basic_salary or 0) if employee else Decimal("0")) * earned_ratio
        # Professional tax follows earned wages after short-hours deductions.
        earned_wage = earned_wage_before_short_hours - less_deduction
        pf, esi = statutory_for_employee(
            employee,
            earned_basic=earned_basic,
            contracted_salary=salary,
            earned_gross_with_ot=earned_wage + ot_amount,
            cfg=statutory_rules_for(salary_record.payroll_month),
        )
        # Gujarat professional tax is charged on the wage actually earned, so a month
        # short enough to drop below the slab threshold attracts none.
        prof_tax = professional_tax(earned_wage)
        # TDS is not derived from anything here: it is the monthly amount entered on
        # the employee master, deducted as-is.
        tds = Decimal(employee.tds or 0) if employee else Decimal("0")
        total_deduction = (
            lop_deduction + less_deduction + loan + advance + manual_deduction
            + pf["employee"] + esi["employee"] + prof_tax + tds
        )
        total_addition = ot_amount + leave_encashment + fractional_leave_amount + (manual if manual > 0 else Decimal("0"))
        final_salary, round_off = round_net_pay(salary - total_deduction + total_addition)
        status = "Needs Review" if needs_review else "Calculated"
        return PayrollResult(
            payroll_month=salary_record.payroll_month,
            employee_id=salary_record.employee_id,
            payroll_rule_type="MONTHLY",
            calculation_status=status,
            message="; ".join(needs_review),
            full_days=full_days,
            half_days=half_days,
            paid_working_days=paid_working_days,
            week_offs=week_offs,
            holidays=holiday_count,
            paid_leaves=paid_leave,
            lop_days=lop_days,
            opening_leave=opening_leave,
            leave_earned=leave_earned,
            leave_used=leave_used + fractional_leave_days,
            closing_leave=closing_leave,
            actual_working_minutes=actual_total,
            less_hours_minutes=less_minutes,
            late_in_minutes=late_in_total,
            early_out_minutes=early_out_total,
            less_hours_deduction=money(less_deduction),
            ot_minutes=ot_minutes,
            payable_ot_minutes=payable_ot,
            ot_amount=money(ot_amount),
            pf_wage=money(pf["wage"]),
            pf_employee=money(pf["employee"]),
            pf_employer=money(pf["employer"]),
            pf_pension=money(pf["pension"]),
            pf_edli=money(pf["edli"]),
            pf_admin=money(pf["admin"]),
            esi_wage=money(esi["wage"]),
            esi_employee=money(esi["employee"]),
            esi_employer=money(esi["employer"]),
            professional_tax=money(prof_tax),
            tds=money(tds),
            lop_deduction=money(lop_deduction),
            manual_adjustment=manual,
            leave_encashment_days=leave_encashment_days,
            leave_encashment_amount=money(leave_encashment),
            fractional_leave_days=fractional_leave_days,
            fractional_leave_amount=money(fractional_leave_amount),
            loan_deduction=money(loan),
            loan_pending_amount=money(loan_pending),
            advance_deduction=money(advance),
            total_deduction=money(total_deduction),
            total_addition=money(total_addition),
            final_salary=money(final_salary),
            round_off=money(round_off),
            detail_json=details,
        )


class DailyPayrollRule(PayrollRule):
    salary_type = "DAILY"

    def calculate_employee_month(self, salary_record, attendance_records, opening_leave=Decimal("0"), holidays=None, overrides=None):
        holidays = holidays or set()
        overrides = overrides or {}
        daily_rate = Decimal(salary_record.salary)
        hourly_rate = daily_rate / Decimal(CFG["DAILY_RATE_HOURS_PER_DAY"])
        quarter_rate = hourly_rate / Decimal(4)
        full_days = Decimal("0")
        half_days = Decimal("0")
        week_offs = 0
        holiday_count = 0
        actual_total = 0
        less_minutes = 0
        late_in_total = 0
        early_out_total = 0
        less_deduction = Decimal("0")
        ot_minutes = 0
        payable_ot = 0
        ot_amount = Decimal("0")
        absence_minutes = 0
        details = []
        needs_review = []
        employee = db.session.get(Employee, salary_record.employee_id)
        ot_ignored = bool(employee and employee.ot_ignored)
        less_hours_ignored = bool(employee and employee.less_hours_ignored)
        bonus_ignored = bool(employee and employee.bonus_ignored)

        for rec in sorted(attendance_records, key=lambda item: item.date):
            override = overrides.get(rec.date)
            shift = shift_for_date(rec.employee_id, rec.date)
            if employed_on(employee, rec.date):
                row = classify_daily_attendance(rec, holidays, override, rec.employee_id, shift)
            else:
                row = not_employed_row(employee)
            actual = rec.actual_minutes or 0
            actual_total += actual
            day_absence = daily_absence_minutes(row, rec, shift)
            absence_minutes += day_absence
            if row["status"] == "Week Off":
                week_offs += 1
            elif row["status"] == "Week Off Worked":
                week_offs += 1
                if row.get("worked_day", Decimal("1")) == Decimal("1"):
                    full_days += Decimal("1")
                else:
                    half_days += Decimal("1")
            elif row["status"] == "Holiday":
                holiday_count += 1
                # Work on a holiday is paid on top of the holiday itself.
                if row.get("worked_day") == Decimal("1"):
                    full_days += Decimal("1")
                elif row.get("worked_day") == Decimal("0.5"):
                    half_days += Decimal("1")
            elif row["status"] in FULL_DAY_PRESENT_STATUSES:
                full_days += Decimal("1")
            elif row["status"] == "Half Day Present":
                # Daily wage has no leave balance, so a half day is simply half paid.
                half_days += Decimal("1")
            elif row["status"] in {"Punch Error", "Needs Review"}:
                needs_review.append(f"{rec.date}: {row['status']}")

            off_site = worked_elsewhere(row)
            late_in, early_out, shortage = (0, 0, 0) if (less_hours_ignored or off_site) else calculate_less_hours(rec, shift)
            shortage_amount = Decimal("0")
            rounded = row["rounded_minutes"]
            if shortage and row["status"] in {"Full Day Present", "Week Off Worked"}:
                shortage_amount = quarter_rate * Decimal(shortage // CFG["ROUNDING_INTERVAL_MINUTES"])
                less_minutes += shortage
                late_in_total += late_in
                early_out_total += early_out
                less_deduction += shortage_amount
            raw_ot, rounded_ot, ot_value = (
                calculate_day_overtime(rec, row["status"], quarter_rate, shift)
                if row["status"] in OVERTIME_STATUSES and not off_site else (0, 0, Decimal("0"))
            )
            ot_minutes += raw_ot
            if ot_ignored:
                rounded_ot = 0
                ot_value = Decimal("0")
            payable_ot += rounded_ot
            ot_amount += ot_value
            details.append({
                "date": rec.date.isoformat(),
                "day": rec.day,
                "first_punch": rec.first_punch,
                "last_punch": rec.last_punch,
                "punches": list(rec.punches_json or []),
                "raw_working_hours": rec.raw_working_hours,
                "actual_minutes": actual,
                "actual_duration": minutes_to_duration(actual),
                "rounded_minutes": rounded,
                "rounded_duration": minutes_to_duration(rounded),
                "shift": shift.label,
                "attendance_status": row["status"],
                "paid_day_value": str(row["paid_day"]),
                "late_in_minutes": late_in,
                "early_out_minutes": early_out,
                "shortage_minutes": shortage,
                "shortage_deduction": str(money(shortage_amount)),
                "raw_ot": raw_ot,
                "payable_ot": rounded_ot,
                "ot_amount": str(money(ot_value)),
                "leave_used": "0",
                "comp_off_earned": "0",
                "bonus_absence_minutes": day_absence,
                "holiday": rec.date in holidays,
                "week_off": is_week_off_for_date(rec.employee_id, rec.date),
                "sandwich_leave": False,
                "override": override.manual_status if override else "",
                "explanation": row["explanation"],
            })

        paid_working_days = full_days + (half_days * Decimal("0.5"))
        payable_days = paid_working_days + Decimal(holiday_count)
        gross_salary = daily_rate * payable_days
        # Attendance bonus is a percentage of the wage actually earned for the month,
        # before any deduction, so a short month scales the bonus with it. Absence is
        # still tallied for an excluded employee, so the page and slip can show what
        # the month would have earned.
        bonus_percent = Decimal("0") if bonus_ignored else daily_attendance_bonus_percent(absence_minutes)
        attendance_bonus = (gross_salary * bonus_percent) / Decimal("100")
        manual = Decimal(salary_record.adjustment)
        loan = Decimal(getattr(salary_record, "loan", Decimal("0")) or 0) + loan_installment_for_employee(salary_record.employee_id, salary_record.payroll_month)
        loan_pending = loan_pending_after_month_for_employee(salary_record.employee_id, salary_record.payroll_month)
        advance = advance_deduction_for_employee(salary_record.employee_id, salary_record.payroll_month)
        manual_deduction = abs(manual) if manual < 0 else Decimal("0")
        # Professional tax is not deducted from daily wage employees. It stays a
        # monthly wage deduction, as it is on the manual wage sheet.
        total_deduction = less_deduction + loan + advance + manual_deduction
        total_addition = ot_amount + attendance_bonus + (manual if manual > 0 else Decimal("0"))
        final_salary, round_off = round_net_pay(gross_salary - total_deduction + total_addition)
        status = "Needs Review" if needs_review else "Calculated"
        return PayrollResult(
            payroll_month=salary_record.payroll_month,
            employee_id=salary_record.employee_id,
            payroll_rule_type="DAILY",
            calculation_status=status,
            message="; ".join(needs_review),
            full_days=full_days,
            half_days=half_days,
            paid_working_days=paid_working_days,
            week_offs=week_offs,
            holidays=holiday_count,
            paid_leaves=Decimal("0"),
            lop_days=Decimal("0"),
            opening_leave=Decimal("0"),
            leave_earned=Decimal("0"),
            leave_used=Decimal("0"),
            closing_leave=Decimal("0"),
            actual_working_minutes=actual_total,
            less_hours_minutes=less_minutes,
            late_in_minutes=late_in_total,
            early_out_minutes=early_out_total,
            less_hours_deduction=money(less_deduction),
            ot_minutes=ot_minutes,
            payable_ot_minutes=payable_ot,
            ot_amount=money(ot_amount),
            absence_minutes=absence_minutes,
            attendance_bonus_percent=bonus_percent,
            attendance_bonus_amount=money(attendance_bonus),
            lop_deduction=Decimal("0"),
            manual_adjustment=manual,
            leave_encashment_days=Decimal("0"),
            leave_encashment_amount=Decimal("0"),
            loan_deduction=money(loan),
            loan_pending_amount=money(loan_pending),
            advance_deduction=money(advance),
            total_deduction=money(total_deduction),
            total_addition=money(total_addition),
            final_salary=money(final_salary),
            round_off=money(round_off),
            detail_json=details,
        )


def classify_monthly_attendance(record, holidays=None, override=None, employee_id=None, shift=None):
    holidays = holidays or set()
    shift = shift or shift_for_date(employee_id or record.employee_id, record.date)
    if override:
        status = override.manual_status
        mapping = {
            "Full Day Present": (Decimal("1"), 0),
            "Half Day Present": (Decimal("0.5"), 0),
            "Paid Leave": (Decimal("0"), Decimal("1")),
            "Half-Day Paid Leave": (Decimal("0"), Decimal("0.5")),
            "Unpaid Leave / LOP": (Decimal("0"), 0),
            "Half-Day LOP": (Decimal("0"), 0),
            "Holiday": (Decimal("0"), 0),
            "Week Off": (Decimal("0"), 0),
            "Week Off Worked": (Decimal("0"), 0),
            "Worked On-Site": (Decimal("1"), 0),
            "Work From Home": (Decimal("1"), 0),
        }
        paid_day, leave_used = mapping.get(status, (Decimal("0"), 0))
        return {"status": status, "paid_day": paid_day, "leave_used": Decimal(str(leave_used)), "rounded_minutes": record.actual_minutes or 0, "explanation": "Manual override applied."}
    if record.date in holidays:
        worked = off_day_work(record, shift)
        if worked:
            return {"status": "Holiday", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": record.actual_minutes,
                    "comp_off": worked, "worked": True,
                    "explanation": f"Worked on a holiday. {comp_off_words(worked)} earned."}
        return {"status": "Holiday", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "Holiday calendar date."}
    if is_week_off_for_date(employee_id or record.employee_id, record.date):
        worked = off_day_work(record, shift)
        if worked:
            return {"status": "Week Off Worked", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": record.actual_minutes,
                    "comp_off": worked,
                    "explanation": f"Worked on configured week off. {comp_off_words(worked)} earned."}
        return {"status": "Week Off", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "Configured week off."}
    if record.parse_status != "OK":
        # A working day with no punches at all is an absence to be settled against the
        # leave balance, not a data problem. Only real punch anomalies need a human.
        if not has_any_punch(record):
            return {"status": "Absent / Attendance Missing", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "No punches recorded on a working day."}
        return {"status": "Needs Review", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": record.warning or "Attendance needs review."}
    actual = record.actual_minutes
    if actual is None:
        return {"status": "Absent / Attendance Missing", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "No working duration was imported."}
    if actual >= shift.required_minutes:
        return {"status": "Full Day Present", "paid_day": Decimal("1"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": "Full day; hours short of the shift are charged as less hours."}
    if shift.is_full_day(actual):
        rounded = floor_to_interval(actual, CFG["ROUNDING_INTERVAL_MINUTES"])
        return {"status": "Full Day Present", "paid_day": Decimal("1"), "leave_used": Decimal("0"), "rounded_minutes": rounded, "explanation": "Full day; hours short of the shift are charged as less hours."}
    if shift.is_half_day(actual):
        return {"status": "Half Day Present", "paid_day": Decimal("0.5"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": f"Under {format_threshold(shift.full_day_minimum)} for {shift.name}, valid half-day duration."}
    if has_split_punches(record):
        return {"status": "Needs Review", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": SPLIT_PUNCH_REVIEW_EXPLANATION}
    return {"status": "Full Day LOP", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": f"Less than {format_threshold(shift.half_day_minimum)} for {shift.name} is full-day LOP."}


def classify_daily_attendance(record, holidays=None, override=None, employee_id=None, shift=None):
    holidays = holidays or set()
    shift = shift or shift_for_date(employee_id or record.employee_id, record.date)
    if override:
        status = override.manual_status
        mapping = {
            "Full Day Present": (Decimal("1"), "Manual override applied."),
            "Half Day Present": (Decimal("0.5"), "Manual override applied."),
            "Holiday": (Decimal("1"), "Manual holiday override applied."),
            "Week Off Worked": (Decimal("1"), "Manual week off worked override applied."),
            "Week Off": (Decimal("0"), "Manual week off override applied."),
            "Worked On-Site": (Decimal("1"), "Worked on-site; counted as a full working day."),
            "Work From Home": (Decimal("1"), "Worked from home; counted as a full working day."),
            "Paid Leave": (Decimal("0"), "Daily wage employees do not use leave balance."),
            "Half-Day Paid Leave": (Decimal("0"), "Daily wage employees do not use leave balance."),
            "Unpaid Leave / LOP": (Decimal("0"), "Manual unpaid day override applied."),
            "Half-Day LOP": (Decimal("0"), "Manual unpaid half-day override applied."),
        }
        paid_day, explanation = mapping.get(status, (Decimal("0"), "Manual override applied."))
        return {"status": status, "paid_day": paid_day, "leave_used": Decimal("0"), "rounded_minutes": record.actual_minutes or 0, "explanation": explanation}
    if record.date in holidays:
        worked = off_day_work(record, shift)
        if worked:
            # The holiday is paid as always, and the work on it is paid on top.
            return {"status": "Holiday", "paid_day": Decimal("1") + worked, "leave_used": Decimal("0"), "rounded_minutes": record.actual_minutes,
                    "worked": True, "worked_day": worked,
                    "explanation": f"Worked on a paid holiday; {'a full' if worked == 1 else 'a half'} day's wage is paid on top of the holiday."}
        return {"status": "Holiday", "paid_day": Decimal("1"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "Paid holiday for daily wage employee."}
    if is_week_off_for_date(employee_id or record.employee_id, record.date):
        worked = off_day_work(record, shift)
        if worked:
            return {"status": "Week Off Worked", "paid_day": worked, "leave_used": Decimal("0"), "rounded_minutes": record.actual_minutes,
                    "worked_day": worked,
                    "explanation": f"Worked on configured week off; counted as {'a full' if worked == 1 else 'a half'} working day for daily wage."}
        return {"status": "Week Off", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "Configured week off is not payable for daily wage."}
    if record.parse_status != "OK":
        if not has_any_punch(record):
            return {"status": "Absent / Attendance Missing", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "No punches recorded on a working day."}
        return {"status": "Needs Review", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": record.warning or "Attendance needs review."}
    actual = record.actual_minutes
    if actual is None:
        return {"status": "Absent / Attendance Missing", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0, "explanation": "No working duration was imported."}
    if actual >= shift.required_minutes:
        return {"status": "Full Day Present", "paid_day": Decimal("1"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": "Daily wage full day; hours short of the shift are charged as less hours."}
    if shift.is_full_day(actual):
        rounded = floor_to_interval(actual, CFG["ROUNDING_INTERVAL_MINUTES"])
        return {"status": "Full Day Present", "paid_day": Decimal("1"), "leave_used": Decimal("0"), "rounded_minutes": rounded, "explanation": "Daily wage full day; hours short of the shift are charged as less hours."}
    if shift.is_half_day(actual):
        return {"status": "Half Day Present", "paid_day": Decimal("0.5"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": "Daily half-day working duration."}
    if has_split_punches(record):
        return {"status": "Needs Review", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": SPLIT_PUNCH_REVIEW_EXPLANATION}
    return {"status": "Absent / Attendance Missing", "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": actual, "explanation": f"Less than {format_threshold(shift.half_day_minimum)} for {shift.name} is not payable for daily wage."}


def round_net_pay(amount):
    """Net pay in whole rupees, half up, with the rounding it took.

    Salary is paid in whole rupees, as the payroll office's sheet already shows it:
    67,243.75 is paid as 67,244 and 52,722.78 as 52,723.
    """
    amount = Decimal(amount)
    rounded = amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return rounded, rounded - amount


def comp_off_for(row):
    """Compensatory leave a day earns: worked week offs and holidays, by hours.

    A manual "Week Off Worked" override carries no hours to measure and earns a
    whole day, as it always has."""
    if row["status"] not in {"Week Off Worked", "Holiday"}:
        return Decimal("0")
    default = Decimal("1") if row["status"] == "Week Off Worked" else Decimal("0")
    return Decimal(row.get("comp_off", default))


def off_day_work(record, shift):
    """How much of a day was worked on a week off or holiday: 1, 0.5, or 0.

    Measured with the same thresholds as a working day, so three hours on a Sunday
    is a half day, not a full one, and pays and earns accordingly.
    """
    if record.parse_status != "OK" or record.actual_minutes is None:
        return Decimal("0")
    if shift.is_full_day(record.actual_minutes):
        return Decimal("1")
    if shift.is_half_day(record.actual_minutes):
        return Decimal("0.5")
    return Decimal("0")


def comp_off_words(days):
    return "One compensatory leave" if days == 1 else "Half a compensatory leave"


NOT_EMPLOYED_STATUS = "Not Employed"


def not_employed_row(employee):
    """A day outside the employment dates: never paid, never covered by leave."""
    return {"status": NOT_EMPLOYED_STATUS, "paid_day": Decimal("0"), "leave_used": Decimal("0"), "rounded_minutes": 0,
            "explanation": "Outside the employment dates (before the date of joining or after the last working day)."}


def employed_on(employee, day):
    if not employee:
        return True
    joined_on = getattr(employee, "joined_on", None)
    left_on = getattr(employee, "left_on", None)
    return not ((joined_on and day < joined_on) or (left_on and day > left_on))


def not_employed_days_in_month(employee, payroll_month):
    """Calendar days of the month outside the employment dates, attendance or not.

    Counted from the calendar rather than the attendance rows, so a leaver whose
    later days are simply missing from the punch sheet is still not paid for them.
    """
    year, month = (int(part) for part in payroll_month.split("-", 1))
    return sum(1 for day in range(1, calendar.monthrange(year, month)[1] + 1)
               if not employed_on(employee, date(year, month, day)))


# Statuses on which overtime can be earned: days actually worked as such. A day set
# to leave, LOP, a half day or a week off is not, whatever the punches say.
OVERTIME_STATUSES = {"Full Day Present", "Week Off Worked", "Holiday"}

ABSENT_STATUS = "Absent / Attendance Missing"
# Overrides that mean "this person worked a full day" even though the punch data
# cannot show it. Work From Home was already offered as an override but was never
# handled here, so such a day was silently neither paid nor deducted.
WORKED_ELSEWHERE_STATUSES = ("Worked On-Site", "Work From Home")
FULL_DAY_PRESENT_STATUSES = {"Full Day Present", *WORKED_ELSEWHERE_STATUSES}
HALF_LEAVE_HALF_LOP_STATUS = "Half-Day Paid Leave / Half-Day LOP"
# A half day worked, with the unworked half covered from the leave balance.
HALF_DAY_WITH_LEAVE_STATUS = "Half Day Present / Half-Day Leave"
EXPLICIT_LEAVE_STATUSES = {"Paid Leave", "Half-Day Paid Leave", "Sandwich Leave"}
# A day worked for less than the half-day minimum. It is not payable on its own, but
# the employee did turn up, so available leave covers it rather than letting them lose
# a day's pay while carrying a balance. Only the automatic classification lands here:
# a manual "Unpaid Leave / LOP" override keeps its own status and is left alone.
# How many times the accrual may be re-settled before it is taken as final. Paid
# days move in half-day steps and the accrual is capped at a full month's rate, so a
# month settles in two or three passes; the cap is a backstop, not a working limit.
LEAVE_ACCRUAL_MAX_PASSES = 6
SHORT_DAY_LOP_STATUS = "Full Day LOP"
LEAVE_COVERABLE_STATUSES = {ABSENT_STATUS, SHORT_DAY_LOP_STATUS}


# Days that are not scheduled working days, so they can never create absence for the
# daily wage attendance bonus. A week off that was worked is an extra day, not a
# short one, so it is exempt too.
BONUS_EXEMPT_STATUSES = {"Week Off", "Week Off Worked", "Holiday", "Not Employed"}
# How much of a day a status is worth when there is no punch data to measure, which
# happens when the day was set by a manual override.
BONUS_CREDIT_DAYS = {
    "Full Day Present": Decimal("1"),
    "Half Day Present": Decimal("0.5"),
    "Half-Day Paid Leave": Decimal("0.5"),
    "Half-Day LOP": Decimal("0.5"),
    "Half Day LOP": Decimal("0.5"),
    HALF_LEAVE_HALF_LOP_STATUS: Decimal("0.5"),
}


def worked_elsewhere(row):
    """True for a day recorded by override rather than by the punch machine.

    Worked On-Site and Work From Home are set by hand precisely because there are no
    punches, so the day has no measured duration. It counts as a full day, and
    neither overtime nor short hours can be derived from it.
    """
    return row["status"] in WORKED_ELSEWHERE_STATUSES


def has_any_punch(record):
    return bool(record.punches_json or record.first_punch or record.last_punch or record.raw_working_hours)


def has_split_punches(record):
    """More than one in/out pair on the day.

    A single pair under the half-day floor is a genuinely short day. Several pairs
    that add up to the same total usually mean a punch was missed in the middle, so
    the duration alone cannot decide the day and a human has to look at it.
    """
    return len(record.punches_json or []) > 2


SPLIT_PUNCH_REVIEW_EXPLANATION = (
    "Multiple punch pairs totalling less than 3 hours. Check the punches and set the day manually."
)


def daily_absence_minutes(row, record, shift=None):
    """Minutes short of a full working day, for the daily wage attendance bonus.

    The bonus notice states that late reporting and leaving early are covered by it,
    so a short day counts here even though the day itself is still paid. The shift's
    required hours apply exactly as they do for pay: at or above them the day is a
    complete day with no less hours, so it carries no absence either. Below them the
    absence is the shortfall against the shift length. Week offs and holidays are not
    working days, so they never count.
    """
    status = row["status"]
    if status in BONUS_EXEMPT_STATUSES:
        return 0
    shift = shift or shift_for_date(record.employee_id, record.date)
    full_day = shift.length
    if status in WORKED_ELSEWHERE_STATUSES:
        # Marked present without punch data by design; there is nothing to measure.
        return 0
    if has_any_punch(record):
        actual = record.actual_minutes or 0
    else:
        actual = int(Decimal(full_day) * BONUS_CREDIT_DAYS.get(status, Decimal("0")))
    if actual >= shift.required_minutes:
        return 0
    return max(0, full_day - actual)


def daily_attendance_bonus_percent(absence_minutes):
    """Bonus band for a month's total absence: 10% at zero, 5% within the allowance."""
    if absence_minutes <= 0:
        return Decimal(str(BONUS_CFG["FULL_ATTENDANCE_BONUS_PERCENT"]))
    if absence_minutes <= BONUS_CFG["PARTIAL_ATTENDANCE_MAX_ABSENCE_MINUTES"]:
        return Decimal(str(BONUS_CFG["PARTIAL_ATTENDANCE_BONUS_PERCENT"]))
    return Decimal("0")


def daily_bonus_explanation(absence_minutes, bonus_ignored=False):
    """Plain-English reason for the band a daily wage month landed in."""
    if bonus_ignored:
        return "This employee is excluded from the attendance bonus in Employee Master."
    allowance = BONUS_CFG["PARTIAL_ATTENDANCE_MAX_ABSENCE_MINUTES"]
    full_percent = BONUS_CFG["FULL_ATTENDANCE_BONUS_PERCENT"]
    partial_percent = BONUS_CFG["PARTIAL_ATTENDANCE_BONUS_PERCENT"]
    absence = minutes_to_working_day_shortage(absence_minutes)
    if absence_minutes <= 0:
        return f"No absence this month, so the full {full_percent}% attendance bonus applies."
    if absence_minutes <= allowance:
        return (
            f"Absence of {absence} is within the {minutes_to_working_day_shortage(allowance, suffix=False)} allowance, "
            f"so the {partial_percent}% attendance bonus applies."
        )
    return (
        f"Absence of {absence} is over the {minutes_to_working_day_shortage(allowance, suffix=False)} allowance, "
        "so no attendance bonus is payable."
    )


def redeemable_leave(available):
    """The part of a balance that can actually be taken as leave.

    Leave is redeemed in half-day steps, so a balance is floored to the nearest 0.5
    before it can offset an absence. A balance of 1.38 can cover 1 day, and
    a balance of 1.92 can cover 1.5 days.
    """
    available = Decimal(available or 0)
    if available <= 0:
        return Decimal("0")
    return (available * 2).to_integral_value(rounding=ROUND_DOWN) / 2


def fractional_leave_credit_days(balance, payroll_month):
    if payroll_month < FRACTIONAL_LEAVE_CREDIT_START_MONTH:
        return Decimal("0")
    return balance - redeemable_leave(balance)


def apply_leave_balance(classified_rows, available):
    """Settle unexplained absences against `available` leave, oldest day first.

    A day is covered in full while at least one leave remains. With half a day left
    the absence is split: half paid from leave, half loss of pay. Anything less
    leaves the day untouched, so it falls through to full-day LOP.

    Returns the leave consumed.
    """
    available = redeemable_leave(available)
    used = Decimal("0")
    if available <= 0:
        return used
    for _record, _override, row in classified_rows:
        # A half day worked leaves half a day unpaid. Half a leave covers it, so the
        # day is paid in full, exactly as it would for a whole day's absence.
        if row["status"] == "Half Day Present":
            if available - used >= Decimal("0.5"):
                row.update({
                    "status": HALF_DAY_WITH_LEAVE_STATUS,
                    "paid_day": Decimal("1"),
                    "leave_used": Decimal("0.5"),
                    "explanation": "Half day worked; the other half covered by available leave.",
                })
                used += Decimal("0.5")
            continue
        if row["status"] == HALF_LEAVE_HALF_LOP_STATUS:
            # A day an earlier pass could only half-cover, because the opening balance
            # ran out mid-day. The leave earned this month can finish the job: without
            # this the employee loses half a day's pay while a full day of leave sits
            # unused, since no later pass ever looks at a day again once it is split.
            if available - used >= Decimal("0.5"):
                row.update({
                    "status": "Paid Leave",
                    "paid_day": Decimal("0"),
                    "leave_used": Decimal("1"),
                    "half_lop": False,
                    "explanation": "Absent day covered by available leave balance.",
                })
                used += Decimal("0.5")
            continue
        if row["status"] not in LEAVE_COVERABLE_STATUSES:
            continue
        short_day = row["status"] == SHORT_DAY_LOP_STATUS
        remaining = available - used
        if remaining >= Decimal("1"):
            row.update({
                "status": "Paid Leave",
                "paid_day": Decimal("0"),
                "leave_used": Decimal("1"),
                "explanation": ("Worked under the half-day minimum; the day is covered by available leave balance."
                                if short_day else "Absent day covered by available leave balance."),
            })
            used += Decimal("1")
        elif remaining >= Decimal("0.5"):
            row.update({
                "status": HALF_LEAVE_HALF_LOP_STATUS,
                "paid_day": Decimal("0"),
                "leave_used": Decimal("0.5"),
                "half_lop": True,
                "explanation": "Half day covered by the remaining leave balance; the other half is loss of pay.",
            })
            used += Decimal("0.5")
        else:
            break
    return used


def downgrade_unbacked_leave(classified_rows, available):
    """Turn leave days with no balance behind them into loss of pay.

    Sandwich week offs and manual leave overrides are booked before the balance is
    known, so a month can demand more leave than the employee has. Those days were
    already charged as loss of pay in the totals, but the day still read "Paid
    Leave" and the full figure was written to the leave ledger, so the ledger did
    not balance and the detail page contradicted the paid-day count. Downgrading the
    day itself keeps every view telling the same story.

    Leave is consumed oldest day first, so the days that lose are the latest ones.
    The budget is the redeemable balance: leave is taken in half-day steps, so a
    balance of 0.67 covers half a day and the remaining 0.17 carries forward.
    """
    budget = redeemable_leave(available)
    booked = sum((Decimal(str(row["leave_used"])) for _rec, _ov, row in classified_rows), Decimal("0"))
    excess = booked - budget
    if excess <= 0:
        return Decimal("0")
    downgraded = Decimal("0")
    for _rec, _override, row in reversed(classified_rows):
        if excess <= 0:
            break
        used = Decimal(str(row["leave_used"]))
        if used <= 0:
            continue
        status = row["status"]
        if used > excess:
            # A whole day's leave with only half a day of excess: keep half of it.
            row.update({
                "status": HALF_LEAVE_HALF_LOP_STATUS,
                "paid_day": Decimal("0"),
                "leave_used": Decimal("0.5"),
                "half_lop": True,
                "explanation": "Half of this leave day had no leave balance behind it, so that half is loss of pay.",
            })
            downgraded += used - Decimal("0.5")
            excess -= used - Decimal("0.5")
            continue
        if status == HALF_DAY_WITH_LEAVE_STATUS:
            # Half the day was worked; only the leave half is withdrawn.
            row.update({
                "status": "Half Day Present",
                "paid_day": Decimal("0.5"),
                "leave_used": Decimal("0"),
                "explanation": "Half day worked; no leave balance was available for the other half, so it is loss of pay.",
            })
        elif status == HALF_LEAVE_HALF_LOP_STATUS or used == Decimal("0.5"):
            row.update({
                "status": "Half Day LOP" if status != HALF_LEAVE_HALF_LOP_STATUS else "Full Day LOP",
                "paid_day": Decimal("0"),
                "leave_used": Decimal("0"),
                "half_lop": False,
                "explanation": "No leave balance was available to cover this day, so it is loss of pay.",
            })
        else:
            row.update({
                "status": "Full Day LOP",
                "paid_day": Decimal("0"),
                "leave_used": Decimal("0"),
                "explanation": (
                    "Sandwich leave with no leave balance behind it, so the day is loss of pay."
                    if status == "Sandwich Leave"
                    else "No leave balance was available to cover this day, so it is loss of pay."
                ),
            })
        downgraded += used
        excess -= used
    return downgraded


def apply_sandwich_leave_policy(classified_rows):
    """Charge week offs that sit between two unpaid days to leave.

    The run between the two unpaid days can mix week offs and holidays: absent on
    Friday and Monday around a Saturday holiday and a Sunday off is sandwiched just
    as absence around a plain weekend is, rather than escaping because a holiday sits
    in the middle. Only the week offs in the run are charged. Holidays stay paid,
    since national and festival holidays have to be. A holiday that was worked ends
    the run, as any day worked does.
    """
    leave_like_statuses = {
        "Paid Leave",
        "Half-Day Paid Leave",
        "Unpaid Leave / LOP",
        "Full Day LOP",
        "Half Day LOP",
        "Absent / Attendance Missing",
    }

    def is_off_day(row):
        return row["status"] == "Week Off" or (row["status"] == "Holiday" and not row.get("worked"))

    index = 0
    while index < len(classified_rows):
        if not is_off_day(classified_rows[index][2]):
            index += 1
            continue
        block_start = index
        while index < len(classified_rows) and is_off_day(classified_rows[index][2]):
            index += 1
        block_end = index - 1
        # A run at either edge of the month is deliberately never sandwiched.
        # The day on the other side of it belongs to the adjacent month, which may
        # not be imported, may not be calculated, and may already be finalized, so
        # the run stays paid. This is the rule, not a gap to fill: do not reach into
        # the previous or next month to find `before`/`after`.
        # Note `block_start - 1` would silently wrap to the last day of the month.
        before = classified_rows[block_start - 1][2] if block_start > 0 else None
        after = classified_rows[index][2] if index < len(classified_rows) else None
        if before and after and before["status"] in leave_like_statuses and after["status"] in leave_like_statuses:
            for block_index in range(block_start, block_end + 1):
                sandwich_row = classified_rows[block_index][2]
                if sandwich_row["status"] != "Week Off":
                    continue
                sandwich_row.update({
                    "status": "Sandwich Leave",
                    "paid_day": Decimal("0"),
                    "leave_used": Decimal("1"),
                    "rounded_minutes": 0,
                    "sandwich_leave": True,
                    "explanation": "Sandwich leave policy applied: week off between leave/LOP days is counted as leave.",
                })


def calculate_monthly_shortage(actual_minutes, shift=None):
    """Less hours for a full day: the shortfall against the shift, rounded *up*.

    Nothing is charged at or above the shift's required hours, its length less its
    check-in and check-out grace. Below that the whole shortfall against the shift
    length is charged: on a 9-hour shift with a 10-minute check-in grace, 8h52m is
    free and 8h40m is 20 minutes short, charged as 30. Short hours round up and
    overtime rounds down; the two are deliberately asymmetric.
    """
    shift = shift or DEFAULT_SHIFT
    if actual_minutes is None or not shift.is_full_day(actual_minutes) or actual_minutes >= shift.required_minutes:
        return 0
    shortfall = shift.length - int(actual_minutes)
    return max(0, ceil_to_interval(shortfall, CFG["ROUNDING_INTERVAL_MINUTES"]))


def calculate_monthly_overtime(actual_minutes, quarter_rate=Decimal("0"), multiplier=None, shift=None):
    """Raw, payable and paid overtime on working hours.

    Paid once working time reaches the shift length plus its overtime grace, on the
    time beyond the shift length rounded down to the interval. On a 9-hour shift with
    30 minutes' grace, 9h29m earns nothing, 9h30m earns 30 minutes and 9h50m earns 45.
    """
    shift = shift or DEFAULT_SHIFT
    if actual_minutes is None or actual_minutes < shift.overtime_start:
        return 0, 0, Decimal("0")
    if multiplier is None:
        multiplier = CFG["OVERTIME_MULTIPLIER"]
    raw = actual_minutes - shift.length
    # The time beyond the shift is what is rounded down, so payable minutes are
    # always whole intervals even when the shift length is not.
    rounded_ot = max(0, floor_to_interval(raw, CFG["ROUNDING_INTERVAL_MINUTES"]))
    amount = quarter_rate * Decimal(rounded_ot // CFG["ROUNDING_INTERVAL_MINUTES"]) * Decimal(multiplier)
    return raw, rounded_ot, amount


PUNCH_CLOCK_FORMATS = ("%I:%M %p", "%I:%M:%S %p", "%H:%M", "%H:%M:%S")


def punch_clock_minutes(value):
    """Minutes after midnight for a punch such as "09:41 AM" or "18:29", else None."""
    text = str(value or "").strip().upper()
    if not text or text == "-":
        return None
    for punch_format in PUNCH_CLOCK_FORMATS:
        try:
            parsed = datetime.strptime(text, punch_format)
        except ValueError:
            continue
        return parsed.hour * 60 + parsed.minute
    return None


def check_in_out_minutes(record):
    """First and last punch as minutes after midnight, or (None, None).

    A checkout earlier on the clock than the check-in rolled past midnight, so it is
    moved into the next day rather than read as leaving before arriving.
    """
    punches = list(getattr(record, "punches_json", None) or [])
    first = punch_clock_minutes(record.first_punch or (punches[0] if punches else ""))
    last = punch_clock_minutes(record.last_punch or (punches[-1] if punches else ""))
    if first is None or last is None:
        return None, None
    if last < first:
        last += 24 * 60
    return first, last


def record_shift(record, shift=None):
    return shift or shift_for_date(record.employee_id, record.date)


def calculate_less_hours(record, shift=None):
    """Less hours for a day as (late check-in, early check-out, charged) minutes.

    The charge depends on working hours alone: see calculate_monthly_shortage. Late
    check-in and early check-out are reported beside it, in clock minutes past each
    grace, so a reviewer can see where the time went; they are not added up. Days
    under the shift's full-day minimum are half days or unpaid and carry none.
    """
    shift = record_shift(record, shift)
    actual = record.actual_minutes
    if actual is None or not shift.is_full_day(actual):
        return 0, 0, 0
    charged = calculate_monthly_shortage(actual, shift)
    first, last = check_in_out_minutes(record)
    if first is None:
        return 0, 0, charged
    late_in = first - shift.start if first > shift.start + shift.late_in_grace else 0
    early_out = shift.end - last if last < shift.end - shift.early_out_grace else 0
    return late_in, early_out, charged


def calculate_day_overtime(record, status, quarter_rate=Decimal("0"), shift=None):
    """Overtime for one day, on working hours against the day's shift."""
    shift = record_shift(record, shift)
    return calculate_monthly_overtime(record.actual_minutes, quarter_rate, shift=shift)


def days_in_payroll_month(payroll_month):
    year, month = [int(part) for part in payroll_month.split("-", 1)]
    return calendar.monthrange(year, month)[1]


def salary_days_for_month(payroll_month):
    """Days a monthly salary is spread over.

    The manual salary sheet pro-rates on the real length of the month, so a day in
    February is worth more than a day in July. SALARY_CALCULATION_DAYS overrides
    that with a fixed figure when it is set to something other than 0.
    """
    return CFG["SALARY_CALCULATION_DAYS"] or days_in_payroll_month(payroll_month)


def calculate_monthly_leave_earned(eligible_leave_days, days_in_month, payroll_month=None):
    adjusted_month = payroll_month and payroll_month >= LEAVE_ACCRUAL_CHANGE_MONTH
    divisor = days_in_month - 2 if adjusted_month else days_in_month
    if divisor <= 0:
        return Decimal("0.0")
    earn_rate = Decimal(CFG["LEAVE_EARNED_PER_MONTH"])
    earned = (Decimal(eligible_leave_days) / Decimal(divisor)) * earn_rate
    if adjusted_month:
        earned = min(earned, earn_rate)
    return truncate_leave_days(earned)


PAYROLL_RULES = {"MONTHLY": MonthlyPayrollRule(), "DAILY": DailyPayrollRule()}


def resolve_payroll_rule(normalized_salary_type):
    return PAYROLL_RULES.get(normalized_salary_type)
