from decimal import Decimal, InvalidOperation

from flask import Blueprint, flash, redirect, render_template, request, url_for

from attendance import db
from attendance.authentication import current_username, login_required
from attendance.holidays import HOLIDAY_TYPES, normalize_holiday_type
from attendance.models import AuditLog, Holiday, PayrollMonth
from attendance.payroll_rules import LEAVE_ACCRUAL_CHANGE_MONTH, days_in_payroll_month
from attendance.utils import LEAVE_DAY_PRECISION, display_month, is_valid_payroll_month, parse_csv_date
from attendance.wage_groups import MONTHLY, is_group_finalized

bp = Blueprint("holidays", __name__, url_prefix="/holidays")


@bp.route("", methods=["GET", "POST"])
@login_required
def index():
    if request.method == "POST":
        holiday_id = request.form.get("id")
        if request.form.get("action") == "delete":
            holiday = db.session.get(Holiday, holiday_id)
            detail = f"{holiday.date}: {holiday.name}" if holiday else f"Holiday ID {holiday_id}"
            Holiday.query.filter_by(id=holiday_id).delete()
            db.session.add(AuditLog(actor=current_username(), action="Holiday Deleted", detail=detail))
        else:
            date_value = parse_csv_date(request.form.get("date"))
            holiday = db.session.get(Holiday, holiday_id) if holiday_id else Holiday()
            action = "Holiday Updated" if holiday_id else "Holiday Created"
            holiday.date = date_value
            holiday.name = request.form.get("name", "").strip()
            holiday.holiday_type = normalize_holiday_type(request.form.get("holiday_type"))
            holiday.notes = request.form.get("notes", "").strip()
            db.session.add(holiday)
            db.session.add(AuditLog(actor=current_username(), action=action, detail=f"{holiday.date}: {holiday.name}; {HOLIDAY_TYPES[holiday.holiday_type]}"))
        db.session.commit()
        flash("Holiday calendar updated.", "success")
        return redirect(url_for("holidays.index"))
    return render_template("holidays.html", holidays=Holiday.query.order_by(Holiday.date.desc()).all(), holiday_types=HOLIDAY_TYPES)


@bp.route("/force-leaves", methods=["GET", "POST"])
@login_required
def force_leaves():
    if request.method == "POST":
        month = request.form.get("month", "")
        if not is_valid_payroll_month(month) or month < LEAVE_ACCRUAL_CHANGE_MONTH:
            flash("Select a payroll month from November 2026 onward.", "danger")
            return redirect(url_for("holidays.force_leaves"))
        try:
            days = Decimal(request.form.get("days", "").strip())
        except InvalidOperation:
            days = Decimal("NaN")
        month_days = days_in_payroll_month(month)
        if not days.is_finite() or not 0 <= days <= month_days or days != days.quantize(LEAVE_DAY_PRECISION):
            flash(f"Enter Force Leaves from 0 to {month_days} days with up to two decimal places.", "danger")
            return redirect(url_for("holidays.force_leaves"))

        db.session.execute(db.text("BEGIN IMMEDIATE"))
        payroll = db.session.get(PayrollMonth, month)
        if not payroll or payroll.status != "DRAFT" or is_group_finalized(payroll, MONTHLY):
            db.session.rollback()
            flash("Force Leaves can only be edited for a draft month with Monthly payroll open.", "danger")
            return redirect(url_for("holidays.force_leaves"))
        if payroll.force_leave_days != days:
            db.session.add(AuditLog(
                actor=current_username(), action="Force Leaves Updated",
                detail=f"{month}: {payroll.force_leave_days:.2f} to {days:.2f} days",
            ))
            payroll.force_leave_days = days
            db.session.commit()
            flash("Force Leaves saved. Recalculate Monthly payroll to apply the change.", "success")
        else:
            db.session.commit()
        return redirect(url_for("holidays.force_leaves"))

    months = PayrollMonth.query.filter(PayrollMonth.month >= LEAVE_ACCRUAL_CHANGE_MONTH).order_by(PayrollMonth.month.desc())
    return render_template("force_leaves.html", rows=[
        {
            "month": payroll.month, "label": display_month(payroll.month),
            "days": payroll.force_leave_days, "max_days": days_in_payroll_month(payroll.month),
            "editable": payroll.status == "DRAFT" and not is_group_finalized(payroll, MONTHLY),
        }
        for payroll in months
    ])
