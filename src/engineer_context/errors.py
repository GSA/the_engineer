"""Provider failures, kept importable without transport dependencies."""


class ProviderError(ValueError):
    def __init__(self, status, reason, details=None):
        self.status = status
        self.reason = reason
        self.details = dict(details) if isinstance(details, dict) else {}
        super().__init__(reason)
