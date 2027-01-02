import json
from pathlib import Path

from jsonschema import Draft202012Validator

from app.services.harborwall_definition import DEFINITION_PATH, build_definition


def test_shipped_setup_matches_twill_and_the_import_schema():
    definition = json.loads(DEFINITION_PATH.read_text(encoding="utf-8"))
    built = build_definition()
    assert "offer_piece_from_photo" not in built["systemPrompt"]
    assert "offer_wishlist_from_photo" not in built["systemPrompt"]
    assert "offer_photo_for_piece" not in built["systemPrompt"]
    assert definition == built, (
        "Twill's Harborwall setup changed. Bump DEFINITION_VERSION and run "
        "python -m app.services.harborwall_definition from backend/."
    )
    # trig-point/cairn@871e4c9acfb9254b53a0682dfd0a2cb15017e8fa, app-surface-v1/schemas.json
    schema_path = Path(__file__).parent / "fixtures/harborwall/app-definition-schema.json"
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(definition)
