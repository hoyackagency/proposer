from app.schemas.gov import StrictModel


class ActivationWrite(StrictModel):
    enabled: bool


class OfferingTemplateRead(StrictModel):
    key: str
    name: str
    description: str
    estimation_model: str
    version: str
    sample_keys: list[str]
    enabled: bool


class OfferingTemplateDetail(OfferingTemplateRead):
    configuration_schema: dict
