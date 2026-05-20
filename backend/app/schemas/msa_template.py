from pydantic import BaseModel


class MSATemplateRead(BaseModel):
    filename: str
    label: str
    is_default: bool = False


class MSATemplateCreate(BaseModel):
    filename: str
    content: str
