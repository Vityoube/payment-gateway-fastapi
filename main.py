import enum
from datetime import datetime, tzinfo, timezone
from decimal import Decimal
from typing import Annotated, Protocol

from fastapi import Depends, FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PositiveInt, model_validator


def passes_luhn(card_number: str) -> bool:
    total = 0
    for position, char in enumerate(reversed(card_number)):
        digit = int(char)
        if position % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def validate_card_number(card_number: str) -> str:
    if not (card_number.isascii() and card_number.isdigit() and 13 <= len(card_number) <= 19):
        raise ValueError("Card number must be 13 to 19 digits")
    if not passes_luhn(card_number):
        raise ValueError("Card number is not valid")
    return card_number


def mask_card(card_number: str) -> str:
    return "*" * 12 + card_number[-4:]


class Currency(enum.Enum):
    EUR = "EUR"
    USD = "USD"

class TransactionStatus(enum.Enum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    CANCELED = "CANCELED"
    FAILED = "FAILED"

    def __str__(self) -> str:
        return self.value

class Transaction:
    def __init__(self, transaction_id: int, merchant_id: int, amount: Decimal, currency: Currency, card_number: str):
        self.transaction_id = transaction_id
        self.merchant_id = merchant_id
        self.amount = amount
        self.currency = currency
        self.card_number = mask_card(card_number)
        self.status = TransactionStatus.PENDING
        self.created_date = datetime.now()

    def __str__(self):
        return f"Transaction: ID={self.transaction_id}"


class Base(BaseModel):
    pass


class CreateTransactionSchema(Base):
    merchant_id: PositiveInt
    amount: Annotated[Decimal, Field(gt=0, decimal_places=2)]
    currency: Currency
    card_number: Annotated[str, AfterValidator(validate_card_number)]


class TransactionSchema(Base):
    model_config = ConfigDict(from_attributes=True)

    transaction_id: PositiveInt
    merchant_id: PositiveInt
    amount: Decimal
    currency: Currency
    card_number: str
    status: TransactionStatus
    created_date: datetime

class ReadTransactionsSchemaRequest(Base):
    merchant_id: PositiveInt | None = Field(default=None, description="ID of Merchant")
    status: TransactionStatus | None = Field(default=None, description="Transaction Status")
    from_date: datetime | None = Field(validation_alias="from", default=None)
    to_date: datetime | None = Field(validation_alias="to", default=None)

    @model_validator(mode="after")
    def verify_request(self) -> "ReadTransactionsSchemaRequest":
        if self.to_date is not None and self.from_date is not None and self.to_date <= self.from_date:
            raise ValueError("To date must be greater than from date")
        return self

class ReadTransactionsSchemaResponse(Base):
    model_config = ConfigDict(from_attributes=True)

    transactions: list[TransactionSchema]


class PaymentGateway(Protocol):
    async def authorize(self, merchant_id: int, amount: Decimal, currency: Currency, card_number: str) -> bool: ...


class MockPaymentGateway:

    DECLINED_CARD = "4000000000000002"

    async def authorize(self, merchant_id: int, amount: Decimal, currency: Currency, card_number: str) -> bool:
        return card_number != self.DECLINED_CARD


class PaymentDeclinedError(Exception):
    pass

class TransactionNotFoundError(Exception):
    def __init__(self, transaction_id: int) -> None:
        self.transaction_id = transaction_id
        super().__init__(f"Transaction {transaction_id} not found")

class TransactionCannotBeRefundedError(Exception):
    def __init__(self, transaction_id: int, status: TransactionStatus) -> None:
        self.transaction_id = transaction_id
        self.status = status
        super().__init__(f"Transaction {transaction_id} is in status that cannot be refunded: {status}")


class TransactionService:

    def __init__(self, gateway: PaymentGateway):
        self._gateway = gateway
        self._transactions: dict[int, Transaction] = {}

    async def create(self, data: CreateTransactionSchema) -> Transaction:
        approved = await self._gateway.authorize(data.merchant_id, data.amount, data.currency, data.card_number)
        if not approved:
            raise PaymentDeclinedError
        transaction = Transaction(
            transaction_id=len(self._transactions) + 1,
            merchant_id=data.merchant_id,
            amount=data.amount,
            currency=data.currency,
            card_number=data.card_number,
        )
        self._transactions[transaction.transaction_id] = transaction
        return transaction

    def get(self, transaction_id: int) -> Transaction:
        transaction = self._transactions.get(transaction_id)
        if transaction is None:
            raise TransactionNotFoundError(transaction_id)
        return transaction

    def refund(self, transaction_id: int) -> Transaction:
        transaction = self.get(transaction_id)
        if transaction.status != TransactionStatus.PENDING:
            raise TransactionCannotBeRefundedError(transaction_id, transaction.status)
        transaction.status = TransactionStatus.CANCELED
        return transaction

    def filter(self, filter_request: ReadTransactionsSchemaRequest) -> list[Transaction]:
        return [transaction for transaction in self._transactions.values()
                if (filter_request.status is None or filter_request.status == transaction.status)
                and (filter_request.merchant_id is None or filter_request.merchant_id == transaction.merchant_id)
                and (filter_request.from_date is None
                     or transaction.created_date.replace(tzinfo = timezone.utc) >= filter_request.from_date.replace(tzinfo = timezone.utc))
                and (filter_request.to_date is None
                     or transaction.created_date.replace(tzinfo = timezone.utc) <= filter_request.to_date.replace(tzinfo = timezone.utc))]

transaction_service = TransactionService(MockPaymentGateway())


def get_transaction_service() -> TransactionService:
    return transaction_service


TransactionServiceDep = Annotated[TransactionService, Depends(get_transaction_service)]

app = FastAPI()


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})

@app.exception_handler(TransactionNotFoundError)
async def handle_transaction_not_found_error(_: Request, exc: TransactionNotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": f"Transaction not found by id: {exc.transaction_id}"})

@app.exception_handler(PaymentDeclinedError)
async def handle_payment_declined_error(_: Request, exc: PaymentDeclinedError) -> JSONResponse:
    return JSONResponse(status_code=402, content={"detail": "Payment declined"})

@app.exception_handler(TransactionCannotBeRefundedError)
async def handle_transaction_cannot_be_refunded_error(_: Request, exc: TransactionCannotBeRefundedError) -> JSONResponse:
    return JSONResponse(status_code=412, content={"detail": f"Transaction {exc.transaction_id} cannot be refunded because of status {exc.status}"})

@app.post("/payments", status_code=status.HTTP_201_CREATED, response_model=TransactionSchema)
async def create_transaction(request: CreateTransactionSchema, service: TransactionServiceDep):
    return await service.create(request)


@app.get("/payments/{transaction_id}", response_model=TransactionSchema)
async def get_transaction(transaction_id: PositiveInt, service: TransactionServiceDep):
    return service.get(transaction_id)

@app.post("/payments/{transaction_id}/refund", status_code=status.HTTP_200_OK, response_model=TransactionSchema)
async def refund_transaction(transaction_id: PositiveInt, service: TransactionServiceDep):
    return service.refund(transaction_id)

@app.get("/payments", status_code=status.HTTP_200_OK, response_model=ReadTransactionsSchemaResponse)
async def read_transactions(filter_request: ReadTransactionsSchemaRequest, service: TransactionServiceDep):
    return {
        "transactions": service.filter(filter_request)
    }



