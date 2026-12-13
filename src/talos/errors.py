"""Safe diagnostics: messages never contain raw provider errors or bodies."""


class ConfigurationError(ValueError):
    """Invalid local configuration or command input."""


class AuthenticationError(RuntimeError):
    """Credentials are unavailable or rejected."""


class OperationError(RuntimeError):
    """A recipe step failed or the observed state is unsafe."""
