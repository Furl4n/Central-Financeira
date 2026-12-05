from datetime import datetime, timezone
from decimal import Decimal

from fastapi.testclient import TestClient

from app import payables
from app.api import create_app
from app.sync import synchronize


def bill(external_id, total, payments=(), due_date="2026-12-01"):
    return {
        "id": external_id,
        "dueDate": due_date,
        "totalAmount": Decimal(total),
        "totalAmountCurrencyCode": "BRL",
        "payments": [{"paymentDate": "2026-11-19", "amount": Decimal(amount)} for amount in payments],
    }


def result(engine):
    with TestClient(create_app(engine)) as client:
        response = client.get("/payables")
        assert response.status_code == 200
        return response.json()


def test_subtracts_payments_and_excludes_settled_bills(engine, fake_client):
    fake_client.snapshot["bills"]["card"] = [
        bill("partial", "100.10", ["20.03", "30.02"]),
        bill("paid", "200", ["200"]),
        bill("overpaid", "10", ["15"]),
    ]
    synchronize(engine, fake_client, "item")
    data = result(engine)
    assert data["totals"] == [{"currency": "BRL", "amount": "100.17"}]  # 50.05 + 50.12
    assert data["statement_count"] == 1
    assert data["pending_purchase_count"] == 1
    assert data["boletos_available"] is False
    assert data["estimated"] is True


def test_linked_and_unresolved_bill_transactions_are_not_counted_twice(engine, fake_client):
    fake_client.snapshot["bills"]["card"] = [bill("bill", "50.12")]
    fake_client.snapshot["transactions"]["card"][0]["creditCardMetadata"]["billId"] = "bill"
    synchronize(engine, fake_client, "item")
    assert result(engine)["totals"] == [{"currency": "BRL", "amount": "50.12"}]
    fake_client.snapshot["transactions"]["card"][0]["creditCardMetadata"]["billId"] = "not-fetched"
    synchronize(engine, fake_client, "item")
    assert result(engine)["totals"] == [{"currency": "BRL", "amount": "50.12"}]


def test_current_statement_uses_latest_closed_bill_instead_of_historical_residue(engine, fake_client):
    fake_client.snapshot["bills"]["card"] = [
        bill("old", "70.005", ["70"], due_date="2026-11-20"),
        bill("latest", "100", ["20"]),
        {**bill("future", "200", due_date="2099-02-01"), "billClosingDate": "2099-01-20"},
    ]
    synchronize(engine, fake_client, "item")
    assert result(engine)["current_statement"] == {
        "status": "closed",
        "due_date": "2026-12-01",
        "totals": [{"currency": "BRL", "amount": "80"}],
    }


def test_current_statement_falls_back_to_open_without_future_installments(engine, fake_client):
    paid = bill("paid", "100", ["60"])
    paid["payments"][0]["valueType"] = "FULL_PAYMENT"
    fake_client.snapshot["bills"]["card"] = [
        bill("old", "70", due_date="2026-11-20"),
        paid,
    ]
    transactions = fake_client.snapshot["transactions"]["card"]
    transactions.append({**transactions[0], "id": "future", "date": "2099-01-01T12:00:00Z"})
    synchronize(engine, fake_client, "item")
    assert result(engine)["current_statement"] == {
        "status": "open",
        "due_date": None,
        "totals": [{"currency": "BRL", "amount": "50.12"}],
    }


def test_current_statement_ignores_fraction_of_a_cent(engine, fake_client):
    fake_client.snapshot["bills"]["card"] = [bill("residue", "100.005", ["100"])]
    synchronize(engine, fake_client, "item")
    assert result(engine)["current_statement"]["status"] == "open"


def test_open_statement_includes_imported_installments_in_the_current_due_month(
    engine, fake_client, monkeypatch
):
    class BillingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 5, 12, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(payables, "datetime", BillingClock)
    transactions = fake_client.snapshot["transactions"]["card"]
    original = transactions[0]
    for id_, date, installment in (
        ("current-installment", "2026-12-14T12:00:00Z", 2),
        ("next-installment", "2027-01-14T12:00:00Z", 3),
        ("future-purchase", "2026-12-14T12:00:00Z", 1),
    ):
        transactions.append({
            **original,
            "id": id_,
            "date": date,
            "creditCardMetadata": {**original["creditCardMetadata"], "installmentNumber": installment},
        })
    synchronize(engine, fake_client, "item")
    assert result(engine)["current_statement"]["totals"] == [{"currency": "BRL", "amount": "100.24"}]


def test_refunds_offset_only_unbilled_same_currency_and_payment_is_not_subtracted_twice(engine, fake_client):
    original = fake_client.snapshot["transactions"]["card"][0]
    # PAGAMENTO can denote a purchase; only PAGAMENTO_FATURA is excluded.
    original["operationType"] = "PAGAMENTO"
    fake_client.snapshot["transactions"]["card"].extend(
        [
            {
                **original,
                "id": "refund",
                "type": "CREDIT",
                "amount": Decimal("-10.01"),
                "operationType": "ESTORNO",
            },
            {
                **original,
                "id": "payment",
                "type": "CREDIT",
                "amount": Decimal("-100"),
                "operationType": "PAGAMENTO_FATURA",
            },
            {**original, "id": "usd", "currencyCode": "USD", "amount": Decimal("9.99")},
        ]
    )
    synchronize(engine, fake_client, "item")
    assert result(engine)["totals"] == [
        {"currency": "BRL", "amount": "40.11"},
        {"currency": "USD", "amount": "9.99"},
    ]


def test_no_data_is_not_zero_and_bank_payments_are_not_boleto_debts(engine, fake_client):
    assert result(engine)["totals"] == []
    fake_client.snapshot["transactions"]["card"] = []
    fake_client.snapshot["transactions"]["bank"][0].update(status="PENDING", operationType="BOLETO")
    synchronize(engine, fake_client, "item")
    assert result(engine)["totals"] == [{"currency": "BRL", "amount": "0"}]


def test_foreign_purchase_uses_bank_conversion_when_available(engine, fake_client):
    tx = fake_client.snapshot["transactions"]["card"][0]
    tx.update(currencyCode="USD", amount=Decimal("10"), amountInAccountCurrency=Decimal("57.23"))
    synchronize(engine, fake_client, "item")
    assert result(engine)["totals"] == [{"currency": "BRL", "amount": "57.23"}]
    # Zero is a reported converted amount too, not a missing conversion.
    tx["amountInAccountCurrency"] = Decimal(0)
    synchronize(engine, fake_client, "item")
    assert result(engine)["totals"] == [{"currency": "BRL", "amount": "0"}]
