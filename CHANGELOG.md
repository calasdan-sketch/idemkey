# Changelog

## 0.1.2 (unreleased)

- **BREAKING:** the default `retry_on` is now `(RetryableError,)`.
  `TimeoutError` is no longer retried inside the wrapper by default, because an
  in-wrapper retry calls your function again, and a timeout is often "ran, but
  the response was lost". Pass `retry_on=(TimeoutError, RetryableError)` to
  restore the old behaviour.
