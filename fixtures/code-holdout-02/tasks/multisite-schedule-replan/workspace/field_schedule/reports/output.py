"""Publish the CSV and JSON files after rendering both."""

from ..errors import ScheduleError


def publish(plan, delta, plan_text, delta_text, inputs=()):
    targets = {plan.resolve(), delta.resolve()}
    if len(targets) != 2 or targets & {path.resolve() for path in inputs}:
        raise ScheduleError("invalid", "output paths must be distinct and outside the input files")
    plan.write_text(plan_text, encoding="utf-8")
    delta.write_text(delta_text, encoding="utf-8")
