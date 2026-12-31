"""Shared sanitized exceptions, independent of the authenticated client."""


class OKXError(RuntimeError):
    """Sanitized error without request or credential details."""
