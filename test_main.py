import asyncio
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from main import (
    CreateTransactionSchema,
    Currency,
    MockPaymentGateway,
    PaymentDeclinedError,
    TransactionService,
    app,
    get_transaction_service,
)

CARD = "4111111111111111"
DECLINED_CARD = "4000000000000002"


@pytest.fixture
def client():
    service = TransactionService(MockPaymentGateway())
    app.dependency_overrides[get_transaction_service] = lambda: service
    yield TestClient(app)
    app.dependency_overrides.clear()


def payload(**overrides):
    return {
        "merchant_id": 123,
        "amount": "10.50",
        "currency": "EUR",
        "card_number": CARD,
        **overrides,
    }


def test_create_returns_transaction_with_masked_card(client):
    response = client.post("/payments", json=payload())

    assert response.status_code == 201
    assert response.json() == {
        "transaction_id": 1,
        "merchant_id": 123,
        "amount": "10.50",
        "currency": "EUR",
        "card_number": "************1111",
    }


def test_read_returns_created_transaction(client):
    client.post("/payments", json=payload())
    created = client.post("/payments", json=payload(currency="USD")).json()

    response = client.get(f"/payments/{created['transaction_id']}")

    assert created["transaction_id"] == 2
    assert response.status_code == 200
    assert response.json() == created


def test_read_unknown_transaction_is_404(client):
    response = client.get("/payments/999")

    assert response.status_code == 404
    assert response.json() == {"detail": "Transaction not found"}


def test_read_non_positive_id_is_422(client):
    assert client.get("/payments/0").status_code == 422


@pytest.mark.parametrize(
    "overrides",
    [
        {"merchant_id": 0},
        {"amount": "0"},
        {"amount": "-1"},
        {"amount": "1.001"},
        {"currency": "GBP"},
        {"card_number": "1234567812345678"},  # fails Luhn
        {"card_number": "411111111111"},  # 12 digits
        {"card_number": "41111111111111111115"},  # 20 digits
        {"card_number": "4111 1111 1111 1111"},
        {"card_number": "４１１１１１１１１１１１１１１１"},  # non-ASCII digits
    ],
)
def test_create_rejects_invalid_input(client, overrides):
    response = client.post("/payments", json=payload(**overrides))

    assert response.status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        payload(card_number="4111111111111112"),
        payload(merchant_id=0),
        {"card_number": CARD},  # missing fields echo the whole body by default
    ],
)
def test_validation_errors_do_not_echo_card_number(client, body):
    response = client.post("/payments", json=body)

    assert response.status_code == 422
    assert body["card_number"] not in response.text


class RecordingGateway:
    def __init__(self, approves):
        self.approves = approves
        self.calls = []

    async def authorize(self, merchant_id, amount, currency, card_number):
        self.calls.append((merchant_id, amount, currency, card_number))
        return self.approves


def test_create_authorizes_the_payment_with_the_gateway():
    gateway = RecordingGateway(approves=True)
    service = TransactionService(gateway)

    asyncio.run(service.create(CreateTransactionSchema(**payload())))

    assert gateway.calls == [(123, Decimal("10.50"), Currency.EUR, CARD)]


def test_create_does_not_store_a_declined_payment():
    service = TransactionService(RecordingGateway(approves=False))

    with pytest.raises(PaymentDeclinedError):
        asyncio.run(service.create(CreateTransactionSchema(**payload())))

    assert service.get(1) is None


def test_declined_payment_is_402(client):
    response = client.post("/payments", json=payload(card_number=DECLINED_CARD))

    assert response.status_code == 402
    assert response.json() == {"detail": "Payment declined"}
    assert client.get("/payments/1").status_code == 404
