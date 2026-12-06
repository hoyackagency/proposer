from app.offer_templates.contracts import QuantityInput
from app.offer_templates.managed_services.discovery import discovery_schema
from tests import managed_services_fixtures as fx


def test_ac09_telecom_question_is_asked_only_when_the_telecom_component_is_selected():
    c = fx.config(fx.extended())
    base = discovery_schema(c, [])
    assert list(base["properties"]) == ["users", "endpoints", "licenses", "sites"] == base["required"]
    assert "phone_seats" in discovery_schema(c, ["voip"])["properties"]


def test_schema_shape_unit_classification_and_required():
    source = fx.extended(); source["drivers"][3]["required"] = False
    schema = discovery_schema(fx.config(source), ["voip"])
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert (schema["type"], schema["additionalProperties"]) == ("object", False)
    assert schema["properties"]["endpoints"] == {"$ref": "#/$defs/QuantityInput", "title": "Managed endpoints",
                                                 "x-unit": "device", "x-classification": "endpoint"}
    assert schema["required"] == ["users", "endpoints", "licenses", "phone_seats"]
    assert schema["$defs"]["QuantityInput"] == QuantityInput.model_json_schema()
