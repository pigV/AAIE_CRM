"""Synthetic reviewed amounts for consumer tests on pre-review database schemas.

The full review lifecycle is tested separately in test_coe_deferral_invoice_flow.
"""
from pathlib import Path
from unittest.mock import patch


def add_courses(db):
    schema = Path(__file__).resolve().parents[1] / "migrations/20261120_052_school_course_tuition.sql"
    db.executescript(schema.read_text())


def reviewed_amounts(test, db):
    """Scope the review stub to this fixture. Only explicitly supplied reviews can match."""
    records = {}
    def lookup(connection, component, year, period, contract, revision, simulation, *, grade=None):
        if connection is not db:
            return None
        row = records.get((component, year, period, contract, revision, simulation))
        return row if row and (grade is None or grade == row["grade"]) else None

    for module in ("commission_tuition", "k12_annual"):
        mocked = patch("revenue." + module + ".confirmed_basis", lookup)
        mocked.start()
        test.addCleanup(mocked.stop)

    def confirm(component, cents, contract, revision, *, year=2026, period="year_1", grade="Year 8", basis="paid"):
        row = dict(uid="review-" + component + str(cents), component=component, cents=cents, year=year,
                   period=period, contract_uid=contract, contract_revision=revision, grade=grade,
                   basis=basis, source_type="confirmed_contract_tuition", clause_reference="Synthetic clause 1")
        records[component, year, period, contract, revision, True] = row
        return row
    return confirm


def formal_review(test, db, forecast):
    add_courses(db)
    rule = forecast["rule"]["rule_uid"]
    year = int(forecast["commencement"]["actual_commencement_date"][:4])
    forecast["tuition_review"] = reviewed_amounts(test, db)(
        forecast["component_uid"], forecast["tuition"]["tuition_cents"], rule, rule, year=year)
