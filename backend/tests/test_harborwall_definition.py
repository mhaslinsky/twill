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
    assert {tool["name"] for tool in definition["tools"]}.isdisjoint(
        {
            "chat_photos",
            "offer_inspiration_add",
            "offer_piece_from_photo",
            "offer_photo_for_piece",
            "offer_wishlist_from_photo",
        }
    )
    assert definition == built, (
        "Twill's Harborwall setup changed. Bump DEFINITION_VERSION and run "
        "python -m app.services.harborwall_definition from backend/."
    )
    # trig-point/cairn@f2a109177e47adb826e8861b85c8b940ef866a26, app-surface-v1/schemas.json
    schema_path = Path(__file__).parent / "fixtures/harborwall/app-definition-schema.json"
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(definition)
