"""Typed domain errors. The API layer maps `code` to an HTTP status."""


class DomainError(Exception):
    code: str = "INTERNAL_ERROR"

    def __init__(self, message: str, **details: object) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class InvalidAmount(DomainError):
    code = "INVALID_AMOUNT"


class AmountTooLarge(DomainError):
    code = "AMOUNT_TOO_LARGE"


class UnsupportedCurrency(DomainError):
    code = "UNSUPPORTED_CURRENCY"


class AmountTooSmall(DomainError):
    code = "AMOUNT_TOO_SMALL"


class CustomerNotFound(DomainError):
    code = "CUSTOMER_NOT_FOUND"


class RatesStale(DomainError):
    code = "RATES_STALE"


class RateSourceError(DomainError):
    code = "RATE_SOURCE_ERROR"


class SameCurrency(DomainError):
    code = "SAME_CURRENCY"


class QuoteNotFound(DomainError):
    code = "QUOTE_NOT_FOUND"


class QuoteExpired(DomainError):
    code = "QUOTE_EXPIRED"


class QuoteAlreadyExecuted(DomainError):
    code = "QUOTE_ALREADY_EXECUTED"


class InsufficientFunds(DomainError):
    code = "INSUFFICIENT_FUNDS"


class IdempotencyKeyReused(DomainError):
    code = "IDEMPOTENCY_KEY_REUSED"


class MissingIdempotencyKey(DomainError):
    code = "MISSING_IDEMPOTENCY_KEY"
