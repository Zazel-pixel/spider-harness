class StockError(ValueError):
    """A business-rule rejection with a stable machine-readable reason."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
