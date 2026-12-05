"""Estimated known card commitments, never a DDA lookup or a payment instruction."""

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models import Account, CardStatement, Transaction


def card_payables(session):
    # Each statement is included once; linked purchases must not be added again.
    totals = defaultdict(lambda: Decimal(0))
    closed_by_due_date = defaultdict(lambda: defaultdict(Decimal))
    open_totals = defaultdict(Decimal)
    now = datetime.now(timezone.utc)
    billing_timezone = ZoneInfo("America/Sao_Paulo")
    today = now.astimezone(billing_timezone).date()
    statement_count = 0
    pending_count = 0
    accounts = list(session.scalars(select(Account).where(Account.type == "CREDIT")))
    for account in accounts:
        statements = session.scalars(
            select(CardStatement)
            .where(CardStatement.account_id == account.id)
            .order_by(CardStatement.due_date.desc(), CardStatement.id)
        )
        latest_closed_due_date = None
        for statement in statements:
            paid = sum((Decimal(str(payment["amount"])) for payment in statement.payments), Decimal(0))
            remaining = max(statement.total_amount - paid, Decimal(0))
            if remaining > 0:
                totals[statement.currency] += remaining
                statement_count += 1
            if statement.closing_date is not None and statement.closing_date > today:
                continue
            if latest_closed_due_date is None:
                latest_closed_due_date = statement.due_date
            reported_paid_in_full = any(
                payment.get("value_type") == "FULL_PAYMENT" for payment in statement.payments
            )
            if (
                statement.due_date == latest_closed_due_date
                and remaining >= Decimal("0.01")
                and not reported_paid_in_full
            ):
                closed_by_due_date[statement.due_date][statement.currency] += remaining
        # Keep refunds within the same account and currency; never offset another card's debt.
        unbilled = defaultdict(lambda: Decimal(0))
        open_cycle = defaultdict(Decimal)
        for tx in session.scalars(
            select(Transaction).where(
                Transaction.account_id == account.id,
                Transaction.status == "PENDING",
                Transaction.statement_id.is_(None),
                Transaction.external_bill_id.is_(None),
            )
        ):
            if tx.operation_type == "PAGAMENTO_FATURA":
                continue  # Evidence of settlement is already in statement.payments.
            currency = tx.currency
            amount = tx.raw_amount
            if tx.currency != account.currency and tx.amount_in_account_currency is not None:
                currency = account.currency
                amount = tx.amount_in_account_currency
            signed_amount = abs(amount) if tx.direction == "DEBIT" else -abs(amount)
            unbilled[currency] += signed_amount
            occurred_at = tx.occurred_at
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=timezone.utc)
            posting_date = occurred_at.astimezone(billing_timezone).date()
            # Subsequent installments can carry a future posting date in their due month.
            installment_in_current_month = (
                tx.installment_number is not None
                and tx.installment_number > 1
                and (posting_date.year, posting_date.month) == (today.year, today.month)
            )
            if occurred_at <= now or installment_in_current_month:
                open_cycle[currency] += signed_amount
            if tx.direction == "DEBIT":
                pending_count += 1
        for currency, amount in unbilled.items():
            totals[currency] += max(amount, Decimal(0))
        for currency, amount in open_cycle.items():
            open_totals[currency] += max(amount, Decimal(0))
    # Distinguish a known zero in a connected card's currency from missing card data.
    for account in accounts:
        totals[account.currency] += Decimal(0)
    due_date = min(closed_by_due_date, default=None)
    current_totals = closed_by_due_date[due_date] if due_date else open_totals
    return {
        "totals": [{"currency": currency, "amount": amount} for currency, amount in sorted(totals.items())],
        "statement_count": statement_count,
        "pending_purchase_count": pending_count,
        "boletos_available": False,
        "estimated": True,
        "current_statement": {
            "status": "closed" if due_date else "open",
            "due_date": due_date,
            "totals": [
                {"currency": currency, "amount": amount}
                for currency, amount in sorted(current_totals.items())
            ],
        } if current_totals else None,
    }
