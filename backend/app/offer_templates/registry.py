"""The commercial-template registry. It fails closed: an unknown key or version raises, never a default."""
import importlib

from app.offer_templates.contracts import OfferTemplate

BUILTIN_MODULES: tuple[str, ...] = (
    "app.offer_templates.managed_services.template",
    "app.offer_templates.software_development.template",
)
_TEMPLATES: dict[str, OfferTemplate] = {}


class UnknownTemplate(LookupError):
    def __init__(self, key: str, version: str | None = None) -> None:
        self.key = key
        self.version = version
        suffix = f" version '{version}'" if version is not None else ""
        super().__init__(f"commercial template '{key}'{suffix} is not available")


def register(template: OfferTemplate) -> OfferTemplate:
    if not isinstance(template, OfferTemplate):
        raise TypeError(f"{template!r} is not an OfferTemplate")
    held = _TEMPLATES.get(template.key)
    if held is not None and held is not template:
        raise ValueError(f"commercial template '{template.key}' is already registered")
    _TEMPLATES[template.key] = template
    return template


def _load_builtins() -> None:
    for module in BUILTIN_MODULES:
        importlib.import_module(module)


def get_template(key: str, version: str | None = None) -> OfferTemplate:
    _load_builtins()
    template = _TEMPLATES.get(key)
    if template is None or (version is not None and template.version != version):
        raise UnknownTemplate(key, version)
    return template


def list_templates() -> list[OfferTemplate]:
    _load_builtins()
    return [_TEMPLATES[key] for key in sorted(_TEMPLATES)]
