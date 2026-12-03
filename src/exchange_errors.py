"""Translate Exchange and OAuth exceptions into stable tool errors."""

from exchangelib import errors
from oauthlib.oauth2 import OAuth2Error

from .exceptions import AuthenticationError, ExchangeBusyError, ExchangeThrottledError, ToolTimeoutError


_AUTH_ERRORS = (
    errors.UnauthorizedError,
    errors.ErrorInvalidSerializedAccessToken,
    errors.ErrorProxyTokenExpired,
    OAuth2Error,
)


def exchange_error(error: Exception) -> Exception | None:
    """Find typed failures even when a tool wrapped them with extra context."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (ExchangeBusyError, ExchangeThrottledError, ToolTimeoutError)):
            return error
        if isinstance(error, AuthenticationError):
            return error
        if isinstance(error, _AUTH_ERRORS):
            return AuthenticationError("Exchange authentication failed. Check credentials and retry.")
        if isinstance(error, errors.ErrorServerBusy):
            return ExchangeThrottledError(error.back_off)
        if isinstance(error, errors.RateLimitError):
            return ExchangeThrottledError(error.wait)
        error = error.__cause__ or error.__context__
    return None


def raise_if_exchange_error(error: Exception) -> None:
    translated = exchange_error(error)
    if translated is error:
        raise error
    if translated is not None:
        raise translated from error
