"""
Editing commitments: total amount (price), down payment (its own payable schedule line) and
balloon. Unpaid lines are rebuilt on edit; paid ones (and their transactions) are kept.
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from budgeting.store import TransactionFS
from tests.helpers import B, create_account, create_group

pytestmark = pytest.mark.django_db


def _create(api, **extra):
    body = {
        "name": "Car", "amount": "25000", "total_amount": "30000", "start_date": "2026-10-05",
        "term_months": 36, "frequency": "monthly", "payment_amount": "600", "balloon": "3400",
        "currency": "USD", **extra,
    }
    r = api.post(B + "/commitments/", body, format="json")
    assert r.status_code == 201, r.content
    return r.json()["id"]


def _detail(api, cid):
    return api.get("%s/commitments/%s/" % (B, cid)).json()


def _patch(api, cid, **data):
    return api.patch("%s/commitments/%s/" % (B, cid), data, format="json")


def _down_lines(d):
    return [l for l in d["schedule"] if l["kind"] == "down_payment"]


def _installments(d):
    return sorted((l for l in d["schedule"] if l["kind"] == "installment"), key=lambda l: l["sequence"])


def _pay_line(api, cid, line_id, **data):
    return api.post("%s/commitments/%s/schedule/%s/pay/" % (B, cid, line_id), data, format="json")


def test_create_defaults_down_payment_from_total_and_adds_its_line(api):
    cid = _create(api)
    d = _detail(api, cid)
    assert Decimal(str(d["total_amount"])) == Decimal("30000")
    assert Decimal(str(d["down_payment"])) == Decimal("5000")
    assert d["down_payment_paid"] is False

    dp = _down_lines(d)
    assert len(dp) == 1
    assert dp[0]["due_date"] == "2026-10-05"
    assert Decimal(str(dp[0]["amount"])) == Decimal("5000")
    assert dp[0]["sequence"] == 0 and dp[0]["label"] == "Down payment"

    inst = _installments(d)
    assert len(inst) == 36
    assert Decimal(str(inst[-1]["amount"])) == Decimal("4000")  # 600 + 3400 balloon
    assert d["payments_total"] == 37


def test_explicit_down_payment_and_date_are_kept(api):
    cid = _create(api, down_payment="6000", down_payment_date="2026-09-20")
    d = _detail(api, cid)
    assert Decimal(str(d["down_payment"])) == Decimal("6000")
    dp = _down_lines(d)
    assert dp[0]["due_date"] == "2026-09-20"
    assert Decimal(str(dp[0]["amount"])) == Decimal("6000")


def test_no_total_means_no_down_payment_line(api):
    cid = _create(api, total_amount="0")
    d = _detail(api, cid)
    assert Decimal(str(d["down_payment"])) == Decimal("0")
    assert _down_lines(d) == []
    assert d["payments_total"] == 36


def test_paying_down_payment_records_a_transaction(api, user):
    group = create_group(api, "Transport")
    create_account(api, "Card")
    cid = _create(api, category_id=group)
    dp = _down_lines(_detail(api, cid))[0]

    r = _pay_line(api, cid, dp["id"], payment_date="2026-10-05")
    assert r.status_code == 200, r.content
    txn = TransactionFS.get(r.json()["transaction_id"])
    assert txn.amount == Decimal("5000")
    assert txn.description == "Down payment — Car"
    assert txn.commitment_id == cid and txn.schedule_line_id == dp["id"]

    d = _detail(api, cid)
    assert d["down_payment_paid"] is True
    assert d["payments_completed"] == 1


def test_editing_terms_rebuilds_unpaid_lines_and_keeps_paid_down_payment(api, user):
    group = create_group(api, "Transport")
    create_account(api, "Card")
    cid = _create(api, category_id=group)
    dp = _down_lines(_detail(api, cid))[0]
    txn_id = _pay_line(api, cid, dp["id"]).json()["transaction_id"]

    r = _patch(api, cid, payment_amount="650", balloon="1600", term_months=36)
    assert r.status_code == 200, r.content
    d = _detail(api, cid)
    dps = _down_lines(d)
    assert len(dps) == 1 and dps[0]["id"] == dp["id"] and dps[0]["status"] == "paid"
    assert TransactionFS.get(txn_id) is not None
    inst = _installments(d)
    assert len(inst) == 36
    assert Decimal(str(inst[0]["amount"])) == Decimal("650")
    assert Decimal(str(inst[-1]["amount"])) == Decimal("2250")

    # A paid down payment survives even when the down payment is later set to 0.
    _patch(api, cid, down_payment="0")
    assert [l["id"] for l in _down_lines(_detail(api, cid))] == [dp["id"]]


def test_editing_down_payment_amount_date_and_removing_it(api):
    cid = _create(api)
    r = _patch(api, cid, down_payment="7000", down_payment_date="2026-09-01")
    assert r.status_code == 200, r.content
    dp = _down_lines(_detail(api, cid))
    assert len(dp) == 1
    assert Decimal(str(dp[0]["amount"])) == Decimal("7000")
    assert dp[0]["due_date"] == "2026-09-01"

    _patch(api, cid, down_payment="0")
    d = _detail(api, cid)
    assert _down_lines(d) == []
    assert d["payments_total"] == 36


def test_all_fields_can_be_edited(api):
    cid = _create(api)
    r = _patch(
        api, cid, name="Family car", amount="20000", total_amount="26000", currency="SAR",
        start_date="2026-11-01", term_months=12, frequency="quarterly", payment_amount="1000",
        balloon="16000", reminder_enabled=False, reminder_days_before=7,
    )
    assert r.status_code == 200, r.content
    d = _detail(api, cid)
    assert d["name"] == "Family car"
    assert Decimal(str(d["amount"])) == Decimal("20000")
    assert Decimal(str(d["total_amount"])) == Decimal("26000")
    assert d["currency"] == "SAR" and d["frequency"] == "quarterly" and d["term_months"] == 12
    assert d["reminder_enabled"] is False and d["reminder_days_before"] == 7
    inst = _installments(d)
    assert len(inst) == 4
    assert inst[0]["due_date"] == "2026-11-01"
    assert Decimal(str(inst[-1]["amount"])) == Decimal("17000")


@pytest.mark.parametrize("field", ["down_payment", "balloon", "total_amount"])
def test_negative_amounts_are_rejected(api, field):
    cid = _create(api)
    r = _patch(api, cid, **{field: "-1"})
    assert r.status_code == 400 and field in r.json()


def test_firestore_dedupe_keeps_down_payment_line():
    from budgeting.firestore_models import CommitmentScheduleLineFS

    deleted = []

    def line(pk, seq, kind="installment", due="2026-10-05", amount="100"):
        from datetime import date as d
        return SimpleNamespace(
            pk=pk, sequence=seq, kind=kind, due_date=d.fromisoformat(due), amount=Decimal(amount),
            status="outstanding", paid_date=None, delete=lambda pk=pk: deleted.append(pk),
        )

    lines = [
        line("dp", 0, kind="down_payment", amount="100"),
        # A legacy line with no sequence and the same date/amount must not swallow the down payment.
        line("legacy", 0, amount="100"),
        line("i1", 1),
    ]
    out = CommitmentScheduleLineFS._dedupe_and_cleanup(lines)
    assert {l.pk for l in out} == {"dp", "legacy", "i1"}
    assert deleted == []
