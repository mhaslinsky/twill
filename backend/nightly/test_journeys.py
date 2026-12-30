from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from PIL import Image, ImageDraw


def request(client, method, path, expected=200, **kwargs):
    response = client.request(method, f"/api/v1{path}", **kwargs)
    assert response.status_code == expected, response.text
    return response.json() if response.content else None


@contextmanager
def new_account(server):
    identifier = uuid4().hex
    with httpx.Client(base_url=server, timeout=30, trust_env=False) as client:
        user = request(
            client,
            "POST",
            "/auth/sync",
            json={
                "external_id": f"nightly-{identifier}",
                "email": f"nightly-{identifier}@example.com",
                "display_name": "Nightly journey",
            },
        )
        assert user["is_new_user"] is True
        client.headers["Authorization"] = f"Bearer {user['access_token']}"
        try:
            yield client
        finally:
            outfits = request(client, "GET", "/outfits")["outfits"]
            for outfit in outfits:
                request(
                    client,
                    "DELETE",
                    f"/outfits/{outfit['id']}",
                    expected=204,
                    params={"undo_wears": "true"},
                )
            pieces = request(client, "GET", "/items")["items"]
            for piece in pieces:
                request(client, "DELETE", f"/items/{piece['id']}", expected=204)


@pytest.fixture
def account(server):
    with new_account(server) as client:
        yield client


def add_piece(client, item_type):
    image = BytesIO()
    color = (100, 150, 200) if item_type == "t-shirt" else (200, 150, 100)
    picture = Image.new("RGB", (50, 50), color)
    if item_type == "jeans":
        ImageDraw.Draw(picture).rectangle((0, 0, 25, 25), fill="white")
    picture.save(image, format="JPEG")
    piece = request(
        client,
        "POST",
        "/items",
        expected=201,
        data={"type": item_type, "name": f"Nightly {item_type}", "skip_ai": "true"},
        files={"image": (f"{uuid4().hex}.jpg", image.getvalue(), "image/jpeg")},
    )
    return request(client, "PATCH", f"/items/{piece['id']}", json={"wash_interval": 1})


def create_outfit(client):
    pieces = [add_piece(client, item_type) for item_type in ("t-shirt", "jeans")]
    outfit = request(
        client,
        "POST",
        "/outfits/studio",
        expected=201,
        json={"items": [piece["id"] for piece in pieces], "occasion": "casual"},
    )
    return pieces, outfit


def state(client, piece):
    return request(client, "GET", f"/items/{piece['id']}")


def test_wear_and_undo(account):
    pieces, outfit = create_outfit(account)
    day = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    worn = request(account, "POST", f"/outfits/{outfit['id']}/wore", json={"date": day})
    assert worn["already_logged"] is False
    wears = request(account, "GET", "/wears")
    assert wears["total"] == 1
    assert wears["wears"][0]["local_date"] == day
    assert wears["wears"][0]["outfit"]["id"] == outfit["id"]
    assert request(account, "GET", "/outfits")["total"] == 1
    for piece in pieces:
        seen = state(account, piece)
        assert seen["wear_count"] == 1
        assert seen["wears_since_wash"] == 1
        assert seen["needs_wash"] is True
        assert len(request(account, "GET", f"/items/{piece['id']}/history")) == 1
    again = request(account, "POST", f"/outfits/{outfit['id']}/wore", json={"date": day})
    assert again["already_logged"] is True
    assert request(account, "GET", "/wears")["total"] == 1
    request(account, "POST", f"/wears/{worn['wear_id']}/undo", json={})
    assert request(account, "GET", "/wears")["total"] == 0
    for piece in pieces:
        seen = state(account, piece)
        assert seen["wear_count"] == 0
        assert seen["wears_since_wash"] == 0
        assert seen["needs_wash"] is False
        assert request(account, "GET", f"/items/{piece['id']}/history") == []


def test_wash_still_clean_and_undo(account):
    pieces, outfit = create_outfit(account)
    day = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    worn = request(account, "POST", f"/outfits/{outfit['id']}/wore", json={"date": day})
    shirt, jeans = pieces
    washed = request(account, "POST", f"/items/{shirt['id']}/wash", json={})
    assert washed["wear_count"] == 1
    assert washed["wears_since_wash"] == 0
    assert washed["needs_wash"] is False
    clean = request(account, "POST", f"/items/{jeans['id']}/still-clean")
    assert clean["wear_count"] == 1
    assert clean["wears_since_wash"] == 1
    assert clean["needs_wash"] is False
    assert len(request(account, "GET", f"/items/{shirt['id']}/wash-history")) == 1
    assert request(account, "GET", f"/items/{jeans['id']}/wash-history") == []
    conflict = account.post(f"/api/v1/wears/{worn['wear_id']}/undo", json={})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["error_code"] == "WASH_SINCE_WEAR"
    request(
        account,
        "POST",
        f"/wears/{worn['wear_id']}/undo",
        json={"washed_item_ids": [shirt["id"]]},
    )
    assert request(account, "GET", "/wears")["total"] == 0
    for piece in pieces:
        seen = state(account, piece)
        assert seen["wear_count"] == 0
        assert seen["wears_since_wash"] == 0
        assert seen["needs_wash"] is False
    assert len(request(account, "GET", f"/items/{shirt['id']}/wash-history")) == 1


def test_two_accounts_can_run_journeys_together(server):
    ready = Barrier(2, timeout=30)

    def journey(run):
        with new_account(server) as client:
            ready.wait()
            run(client)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(journey, run)
            for run in (test_wear_and_undo, test_wash_still_clean_and_undo)
        ]
        for future in futures:
            future.result()
