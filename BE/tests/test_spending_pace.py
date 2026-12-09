"""
Commitments in the budget (optional) and fixed spending left out of the spending pace.
"""
from datetime import date
from decimal import Decimal

import pytest

from tests.helpers import B, add_expense, create_account, create_category, create_group, set_budget

pytestmark = pytest.mark.django_db


def _month_start():
    t = date.today()
    return date(t.year, t.month, 1)


def _commitment(api, name, payment, **extra):
    r = api.post(B + "/commitments/", {
        "name": name, "amount": str(payment * 3), "start_date": _month_start().isoformat(),
        "term_months": 3, "frequency": "monthly", "payment_amount": str(payment), "currency": "USD",
        **extra,
    }, format="json")
    assert r.status_code == 201, r.content
    return r.json()["id"]


def _pay(api, cid, amount):
    r = api.post(B + "/transactions/", {
        "date": date.today().isoformat(), "direction": "expense", "description": "x",
        "amount": str(amount), "currency": "USD", "commitment_id": cid,
    }, format="json")
    assert r.status_code == 201, r.content
    return r.json()


def _dashboard(api):
    t = date.today()
    r = api.get(B + "/dashboard/", {"year": t.year, "month": t.month, "report_currency": "USD"})
    assert r.status_code == 200, r.content
    return r.json()


def _rows(dash):
    return {r["category_id"]: r for r in dash["report"]["rows"]}


def _settings(api, **payload):
    r = api.patch(B + "/settings/", payload, format="json")
    assert r.status_code == 200, r.content
    return r.json()


def _d(value):
    return Decimal(str(value))


def test_commitments_stay_out_of_the_budget_by_default(api, user):
    transport, fuel = create_category(api, "Transport", "Fuel")
    set_budget(api, fuel, 500)
    _commitment(api, "Car loan", 100, category_id=transport)

    dash = _dashboard(api)
    row = _rows(dash)["group:" + transport]
    assert _d(row["forecast"]) == 500
    assert _d(row["forecast_commitments"]) == 0
    assert dash["budget_settings"] == {"commitments_in_budget": False, "fixed_group_ids": []}
    assert "group:_commitments_" not in _rows(dash)


def test_commitments_in_budget_adds_installments_to_their_category(api, user):
    create_account(api, "Card")
    transport, fuel = create_category(api, "Transport", "Fuel")
    set_budget(api, fuel, 500)
    loan = _commitment(api, "Car loan", 100, category_id=transport)
    _commitment(api, "Phone", 50)  # no category: goes to the Commitments row
    assert _settings(api, commitments_in_budget=True)["commitments_in_budget"] is True

    rows = _rows(_dashboard(api))
    row = rows["group:" + transport]
    assert _d(row["forecast"]) == 600
    assert _d(row["forecast_commitments"]) == 100
    loose = rows["group:_commitments_"]
    assert _d(loose["forecast"]) == 50 and _d(loose["actual"]) == 0

    _pay(api, loan, 100)
    dash = _dashboard(api)
    row = _rows(dash)["group:" + transport]
    assert _d(row["actual"]) == 100 and _d(row["actual_commitments"]) == 100
    # The day-to-day budget leaves the installments out.
    assert _d(dash["report"]["variable_forecast"]) == 500
    assert _d(dash["report"]["variable_actual"]) == 0
    # No utilization alert for the Commitments row.
    assert not [a for a in dash["open_alerts"] if a["category_id"] == "group:_commitments_"]


def test_spending_split_leaves_fixed_spending_out_of_the_daily_rate(api, user):
    card = create_account(api, "Card")
    family, transfer = create_category(api, "Family", "Transfer")
    food, groceries = create_category(api, "Food", "Groceries")
    transport = create_group(api, "Transport")
    set_budget(api, transfer, 4000)
    set_budget(api, groceries, 1000)
    loan = _commitment(api, "Car loan", 100, category_id=transport)
    _commitment(api, "Phone", 50)  # outstanding, due this month
    _settings(api, fixed_group_ids=[family])

    add_expense(api, card, transfer, 3750)
    add_expense(api, card, groceries, 200)
    _pay(api, loan, 100)

    dash = _dashboard(api)
    pace = dash["pace"]
    assert _d(pace["fixed_spent"]) == 3850  # family transfer + loan payment
    assert _d(pace["variable_spent"]) == 200
    # Phone installment still due + what is left of the Family budget.
    assert _d(pace["fixed_due"]) == 50 + 250
    assert _rows(dash)["group:" + family]["is_fixed"] is True
    assert _d(pace["variable_forecast"]) == 1000
    assert _d(pace["variable_actual"]) == 200


def test_settings_validate_input(api, user, make_user, client_for):
    mine = create_group(api, "Rent")
    theirs = create_group(client_for(make_user()), "Private")
    saved = _settings(api, fixed_group_ids=[mine, theirs, mine])
    assert saved["fixed_group_ids"] == [mine]
    assert api.get(B + "/settings/").json()["fixed_group_ids"] == [mine]

    assert api.patch(B + "/settings/", {"commitments_in_budget": "yes"}, format="json").status_code == 400
    assert api.patch(B + "/settings/", {"fixed_group_ids": "x"}, format="json").status_code == 400
    # Saving the locale preferences keeps the budget settings.
    from api.user_preferences import save_user_preferences

    save_user_preferences(user, {"timezone": "Asia/Riyadh"})
    assert api.get(B + "/settings/").json()["fixed_group_ids"] == [mine]
