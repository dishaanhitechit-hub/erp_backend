"""
Quantities of sale orders, claims, certified bills and uncertified statements can be negative (a deduction, or the
correction of an earlier bill). "How much is left" and "not more than" then count from 0 towards the line's own sign:
claimed 10 can be certified from 0 to 10, claimed -5 from 0 to -5.
"""
from decimal import Decimal

ZERO, TOL = Decimal("0"), Decimal("0.0001")


def rest(total, used):
    """What is left of `total`, never past 0: rest(10, 4) = 6, rest(-5, -2) = -3, rest(10, 12) = 0."""
    left = total - used
    return max(left, ZERO) if total > 0 else min(left, ZERO) if total < 0 else ZERO


def cap(qty, limit):
    """`qty`, but not beyond `limit`: cap(12, 10) = 10, cap(-7, -5) = -5."""
    return min(qty, limit) if limit > 0 else max(qty, limit) if limit < 0 else ZERO


def clamp(qty, limit):
    """The part of `qty` that lies between 0 and `limit`."""
    return cap(qty, limit) if qty * limit > 0 else ZERO


def within(qty, limit):
    """Does `qty` lie between 0 and `limit`?"""
    return min(limit, ZERO) - TOL <= qty <= max(limit, ZERO) + TOL
