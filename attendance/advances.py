from decimal import Decimal

from attendance.loans import add_months, month_ym
from attendance.models import AdvanceSalary


def deduction_month_for_advance(advance):
    return advance.deduction_month or month_ym(add_months(advance.advance_date.replace(day=1), 1))


def advances_for_payroll_month(employee_id, month):
    advances = AdvanceSalary.query.filter_by(employee_id=employee_id).order_by(AdvanceSalary.advance_date.asc(), AdvanceSalary.id.asc()).all()
    return [advance for advance in advances if deduction_month_for_advance(advance) == month]


def advance_deduction_for_employee(employee_id, month):
    return sum((Decimal(advance.amount or 0) for advance in advances_for_payroll_month(employee_id, month)), Decimal("0.00")).quantize(Decimal("0.01"))
