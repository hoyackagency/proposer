"""Offer-template services. ``Refusal`` is the one error these services raise for an answer the caller can act on."""


class Refusal(Exception):
    """A refused request: HTTP ``status``, a ``detail`` sentence, a stable ``code`` and any ``extra`` body fields."""

    def __init__(self, status: int, detail: str, code: str, **extra) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code
        self.extra = extra
