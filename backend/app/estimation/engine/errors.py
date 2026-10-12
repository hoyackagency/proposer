"""Errors raised instead of returning a guessed number."""


class EstimationError(ValueError):
    """The inputs cannot be estimated mechanically. ``status`` is the run status it implies."""

    def __init__(self, message: str, status: str = "failed"):
        super().__init__(message)
        self.status = status
