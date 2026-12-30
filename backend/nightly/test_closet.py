import json
import random
import time
from io import BytesIO
from threading import Event

import pytest
from PIL import Image, ImageDraw
from test_journeys import account as account
from test_journeys import request


def photo(color):
    image = Image.new("RGB", (80, 120), color)
    drawing = ImageDraw.Draw(image)
    generator = random.Random(color)
    for row in range(6):
        for column in range(4):
            shade = generator.randrange(256)
            drawing.rectangle(
                (column * 20, row * 20, column * 20 + 19, row * 20 + 19), fill=(shade, shade, shade)
            )
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def wait_for_ready(client, path):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        item = request(client, "GET", path)
        if "item" in item:
            item = item["item"]
        if item["status"] == "ready":
            return item
        assert item["status"] != "error", item
        Event().wait(0.1)
    pytest.fail(f"Item did not become ready: {path}")


def photo_size(client, item, field="image_url"):
    response = client.get(item[field].replace("/photos/", "/api/v1/", 1))
    assert response.status_code == 200, response.text
    return Image.open(BytesIO(response.content)).size


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_add_and_rotate_photo(account):
    empty = request(account, "GET", "/items")
    assert empty["total"] == 0
    assert empty["items"] == []
    item = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("shirt.jpg", photo("blue"), "image/jpeg")},
        data={"type": "shirt", "name": "Blue shirt", "indoor_only": "true", "skip_ai": "true"},
    )
    item_id = item["id"]
    detail = request(account, "GET", f"/items/{item_id}")
    assert (detail["id"], detail["name"], detail["indoor_only"]) == (item_id, "Blue shirt", True)
    assert photo_size(account, detail) == (80, 120)
    rotated = request(account, "POST", f"/items/{item_id}/rotate", params={"direction": "cw"})
    assert photo_size(account, rotated) == (120, 80)
    for field in ("image_url", "medium_url", "thumbnail_url"):
        assert rotated[field] != detail[field]
        width, height = photo_size(account, rotated, field)
        assert width > height
    assert photo_size(account, request(account, "GET", f"/items/{item_id}")) == (120, 80)
    assert request(account, "GET", "/items")["total"] == 1
    detection = request(account, "POST", f"/items/{item_id}/detect-garments")
    assert detection["garments"] == []
    split = request(
        account,
        "POST",
        f"/items/{item_id}/split",
        expected=201,
        json={"boxes": [{"left": 0, "top": 0, "width": 0.5, "height": 1}]},
    )
    assert split["source_id"] == item_id
    assert len(split["item_ids"]) == 1
    assert request(account, "GET", f"/items/{item_id}")["is_archived"] is True
    crop = wait_for_ready(account, f"/items/{split['item_ids'][0]}")
    assert photo_size(account, crop)[0] < 120


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_import_photos_and_complete_analysis(account):
    progress = request(account, "GET", "/items/tagging-progress")
    assert progress["batch_total"] == progress["batch_completed"] == 0
    assert progress["current"] == progress["recent"] == progress["failures"] == []
    assert progress["avg_duration_seconds"] is None
    assert progress["eta_seconds"] is None
    single = request(
        account,
        "POST",
        "/items",
        expected=201,
        files={"image": ("blue.jpg", photo("blue"), "image/jpeg")},
    )
    assert single["status"] == "processing"
    assert single["tagging_status"] == "pending"
    assert single["tagged_by"] is None and single["tagged_at"] is None
    wait_for_ready(account, f"/items/{single['id']}")
    files = [
        ("images", ("red.jpg", photo("red"), "image/jpeg")),
        ("images", ("green.jpg", photo("green"), "image/jpeg")),
    ]
    result = request(account, "POST", "/items/bulk", expected=201, files=files)
    assert (result["total"], result["successful"], result["failed"]) == (2, 2, 0), result
    items = [entry["item"] for entry in result["results"]]
    assert all(entry["success"] for entry in result["results"])
    assert all(
        not entry["duplicate"] and entry["existing_item_id"] is None for entry in result["results"]
    )
    for item in items:
        assert item["status"] == "processing"
        assert item["tagging_status"] == "pending"
        ready = wait_for_ready(account, f"/items/{item['id']}")
        assert ready["tagged_by"] == "auto"
    listed = request(account, "GET", "/items")
    assert listed["total"] == 3
    assert {item["id"] for item in listed["items"]} == {
        single["id"],
        *(item["id"] for item in items),
    }
    duplicate = request(account, "POST", "/items/bulk", expected=201, files=[files[0]])
    assert duplicate["results"][0]["success"] is False
    assert duplicate["results"][0]["error_code"] == "duplicate"


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_wishlist_to_wardrobe(account):
    saved = request(
        account,
        "POST",
        "/considering/upload",
        expected=201,
        files={"image": ("coat.jpg", photo("purple"), "image/jpeg")},
        data={"metadata": json.dumps({"name": "Coat", "price": "49.95", "currency": "USD"})},
    )
    item_id = saved["item"]["id"]
    wait_for_ready(account, f"/considering/{item_id}")
    assert request(account, "GET", "/items")["total"] == 0
    assert request(account, "GET", "/considering")[0]["price"] == "49.95"
    edited = request(account, "PATCH", f"/considering/{item_id}", json={"notes": " Fits jeans. "})
    assert edited["item"]["notes"] == "Fits jeans."
    assert edited["item"]["name"] == "Coat"
    cleared = request(account, "PATCH", f"/considering/{item_id}", json={"notes": ""})
    assert cleared["item"]["notes"] is None
    passed = request(
        account, "POST", f"/considering/{item_id}/passed", json={"reason": "Too narrow"}
    )
    assert passed["passed_reason"] == "Too narrow"
    assert (
        request(account, "GET", "/considering", params={"state": "passed"})[0]["state"] == "passed"
    )
    restored = request(account, "POST", f"/considering/{item_id}/restore")
    assert restored["state"] == "considering"
    bought = request(account, "POST", f"/considering/{item_id}/bought")
    assert bought["item"]["id"] == item_id
    assert request(account, "GET", "/considering") == []
    assert request(account, "GET", f"/items/{item_id}")["name"] == "Coat"
    assert request(account, "GET", "/items")["total"] == 1
