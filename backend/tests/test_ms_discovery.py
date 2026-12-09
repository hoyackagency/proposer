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


def test_uncovered_driver_is_asked_after_the_used_ones_and_never_required():
    source = fx.raw(); source["drivers"].insert(0, {"key": "printers", "label": "Printers", "unit": "printer",
                                                    "classification": "custom", "covered": False})
    schema = discovery_schema(fx.config(source), [])
    assert list(schema["properties"]) == ["users", "endpoints", "licenses", "sites", "printers"]
    assert schema["required"] == ["users", "endpoints", "licenses", "sites"]
    assert schema["properties"]["printers"] == {"$ref": "#/$defs/QuantityInput", "title": "Printers", "x-unit": "printer",
                                                "x-classification": "custom", "x-covered": False}
    assert "x-covered" not in schema["properties"]["users"]
