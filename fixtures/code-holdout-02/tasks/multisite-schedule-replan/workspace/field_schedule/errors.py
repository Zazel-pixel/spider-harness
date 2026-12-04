class ScheduleError(Exception):
    """Public errors have an operator-facing category."""

    def __init__(self, category, detail):
        super().__init__(detail)
        self.category = category
