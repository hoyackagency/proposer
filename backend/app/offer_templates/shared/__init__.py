"""Shared pricing rules. Decimal only; a rule refuses bad input with RuleError and never guesses."""


class RuleError(ValueError):
    """``code`` is the stable snake_case code a calculator copies into an Issue."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
