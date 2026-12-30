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
def new_account(server, identifier):
    email = f"nightly-{identifier}@example.com"
    with httpx.Client(base_url=server, timeout=30, trust_env=False) as client:
        response = client.post(
            "/api/v1/auth/sync",
            json={
                "external_id": f"nightly-{identifier}",
                "email": email,
                "display_name": "Nightly journey",
            },
        )
        if response.status_code != 200:
            pytest.fail(
                f"Could not sign in to nightly account {identifier} (HTTP {response.status_code})"
            )
        user = response.json()
        assert user["email"] == email
        client.headers["Authorization"] = f"Bearer {user['access_token']}"
        try:
            clear_account(client)
            yield client
        finally:
            clear_account(client)


def clear_account(client):
    for path, key, filters in (
        ("/outfits", "outfits", {}),
        ("/items", "items", {"is_archived": "false"}),
        ("/items", "items", {"is_archived": "true"}),
    ):
        while True:
            page = request(client, "GET", path, params=filters)
            rows = page[key]
            if not rows:
                assert page["total"] == 0, page
                break
            for row in rows:
                params = {"undo_wears": "true"} if key == "outfits" else {}
                request(client, "DELETE", f"{path}/{row['id']}", expected=204, params=params)
    assert request(client, "GET", "/wears")["total"] == 0


@pytest.fixture
def account(server, request):
    with new_account(server, request.node.name.removeprefix("test_")) as client:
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


@pytest.mark.no_ai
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


@pytest.mark.no_ai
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


@pytest.mark.no_ai
def test_two_accounts_can_run_journeys_together(server):
    ready = Barrier(2, timeout=30)

    def journey(run):
        with new_account(server, f"parallel-{run.__name__.removeprefix('test_')}") as client:
            ready.wait()
            run(client)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(journey, run)
            for run in (test_wear_and_undo, test_wash_still_clean_and_undo)
        ]
        for future in futures:
            future.result()
