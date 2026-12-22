"""Shared numeric rules for executor and report observations."""

from math import isfinite


def number(value, integer=True):
    if type(value) is int and 0 <= value < 2**63:
        return value
    if not integer and type(value) is float and isfinite(value) and value >= 0:
        return value
    return None


def complete(values):
    values = list(values)
    return sum(values) if values and None not in values else None
