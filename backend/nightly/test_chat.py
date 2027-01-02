import time
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from uuid import uuid4

import httpx
import pytest
from chat_app import SILENT_MESSAGE, WISHLIST_PHOTO_MESSAGE
from conftest import HANG_CEILING
from PIL import Image, ImageDraw
from test_journeys import add_piece, new_account, request

CHATS = "/api/v1/chats"


def chat_request(client, method, path, expected=200, **kwargs):
    response = client.request(method, path, **kwargs)
    assert response.status_code == expected, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json() if response.content else None


def wait_for_page(client, path, ready, read=chat_request):
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        page = read(client, "GET", path)
        if ready(page):
            return page
        Event().wait(0.1)
    pytest.fail(f"Chat did not reach the expected state: {page}")


@pytest.mark.local_only
def test_chat_retry_resume_stop_and_restart(server, restart_server, local_ai):
    with new_account(server, "chat_owner") as owner, new_account(server, "chat_other") as other:
        chat_id = str(uuid4())
        chat = f"{CHATS}/{chat_id}"
        events_path = f"{chat}/events"
        create = {"id": chat_id, "connection_kind": "scripted"}
        for _attempt in range(2):
            assert chat_request(owner, "POST", CHATS, 201, json=create) == create
        assert chat_request(owner, "GET", CHATS) == [
            {**create, "first_message": None, "last_message_at": None}
        ]
        assert chat_request(owner, "GET", events_path) == {
            "latest_turn": None,
            "events": [],
            "next_after": 0,
            "has_more": False,
        }
        assert chat_request(other, "GET", CHATS) == []
        chat_request(other, "POST", CHATS, 404, json={**create, "connection_kind": "harborwall"})

        for invalid in ("", "   ", "bad\x00message", "é" * 8193):
            chat_request(
                owner,
                "POST",
                f"{chat}/messages",
                422,
                json={"client_message_id": str(uuid4()), "message": invalid},
            )
        chat_request(owner, "POST", f"{chat}/messages", 422, json={"client_message_id": "invalid"})

        def send(message, chat_path=chat):
            body = {"client_message_id": str(uuid4()), "message": message}
            response = chat_request(owner, "POST", f"{chat_path}/messages", 202, json=body)
            return f"{chat_path}/turns/{response['turn_id']}", body, response

        first_message = "Hello " + "é" * 80
        first, body, result = send(first_message)
        assert chat_request(owner, "POST", f"{chat}/messages", 202, json=body) == result
        for method, path, kwargs in (
            ("GET", chat, {}),
            ("DELETE", chat, {}),
            ("POST", f"{chat}/messages", {"json": body}),
            ("GET", events_path, {}),
            ("POST", f"{first}/stop", {}),
        ):
            chat_request(other, method, path, 404, **kwargs)
        assert chat_request(other, "POST", CHATS, 201, json=create) == create
        assert chat_request(other, "GET", chat)["turns"] == []
        assert chat_request(owner, "GET", chat)["turns"][0]["id"] == result["turn_id"]
        chat_request(owner, "GET", f"{first}/events", 404)

        def finished(page, turn_id):
            return page["latest_turn"] == {"id": turn_id, "status": "finished"}

        wait_for_page(owner, events_path, lambda page: finished(page, result["turn_id"]))
        first_summary = chat_request(owner, "GET", CHATS)[0]
        assert first_summary["first_message"] == first_message[:80]
        assert first_summary["last_message_at"] is not None

        second_message = "A second question"
        _, _, second = send(second_message)
        wait_for_page(owner, events_path, lambda page: finished(page, second["turn_id"]))
        cursor = 0
        payloads = []
        skipped = 0
        while True:
            page = chat_request(owner, "GET", events_path, params={"after": cursor, "limit": 1})
            assert finished(page, second["turn_id"])
            assert page["next_after"] > cursor
            cursor = page["next_after"]
            skipped += int(not page["events"])
            payloads.extend(
                (event["turn_id"], event["kind"], event["payload"]) for event in page["events"]
            )
            if not page["has_more"]:
                break
        assert skipped == 2
        assert payloads == [
            (turn_id, kind, payload)
            for turn_id, message in (
                (result["turn_id"], first_message),
                (second["turn_id"], second_message),
            )
            for kind, payload in (
                ("user_message", {"text": message}),
                ("status", {"text": "Started"}),
                ("tool_call", {"name": "look_up", "call_id": "lookup"}),
                ("text", {"text": "Scripted reply"}),
                ("turn_done", {"status": "finished"}),
            )
        ]
        caught_up = chat_request(owner, "GET", events_path, params={"after": cursor})
        assert (caught_up["events"], caught_up["next_after"], caught_up["has_more"]) == (
            [],
            cursor,
            False,
        )

        for final in ("stopped", "interrupted"):
            silent, _, accepted = send(SILENT_MESSAGE)
            silent_id = accepted["turn_id"]
            wait_for_page(
                owner,
                events_path,
                lambda page, turn_id=silent_id: (
                    page["latest_turn"] == {"id": turn_id, "status": "running"}
                    and any(
                        event["kind"] == "status" and event["turn_id"] == turn_id
                        for event in page["events"]
                    )
                ),
            )
            if final == "stopped":
                for _attempt in range(2):
                    chat_request(owner, "POST", f"{silent}/stop", 204)
            else:
                restart_server()
            page = wait_for_page(
                owner,
                events_path,
                lambda page, turn_id=silent_id, expected=final: (
                    page["latest_turn"] == {"id": turn_id, "status": expected}
                ),
            )
            assert [
                event["payload"]
                for event in page["events"]
                if event["kind"] == "turn_done" and event["turn_id"] == silent_id
            ] == [{"status": final}]

        own_id = str(uuid4())
        assert chat_request(owner, "POST", CHATS, 409, json={"id": own_id}) == {
            "detail": "not_configured"
        }
        pieces = [add_piece(owner, item_type) for item_type in ("t-shirt", "jeans")]
        day = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
        settings_path = "/api/v1/users/me/chat-connections/own_key"
        chat_request(
            owner,
            "PUT",
            settings_path,
            json={
                "address": "https://models.example/own-key",
                "model": "example",
                "key": "nightly-test-key",
            },
        )
        chat_request(owner, "POST", CHATS, 201, json={"id": own_id})
        image = BytesIO()
        Image.new("RGB", (20, 30), "blue").save(image, "JPEG")
        own_message = {"client_message_id": str(uuid4()), "message": f"what do I wear on {day}?"}
        own_path = f"{CHATS}/{own_id}/messages"
        for invalid in (b"not a picture", image.getvalue()[:30]):
            chat_request(
                owner,
                "POST",
                own_path,
                422,
                data=own_message,
                files={"photos": ("invalid.jpg", invalid, "image/jpeg")},
            )
        assert chat_request(owner, "GET", f"{CHATS}/{own_id}/events")["events"] == []
        own_turn = chat_request(
            owner,
            "POST",
            own_path,
            202,
            data=own_message,
            files={"photos": ("jacket.jpg", image.getvalue(), "image/jpeg")},
        )
        assert (
            chat_request(
                owner,
                "POST",
                own_path,
                202,
                data=own_message,
                files={"photos": ("jacket.jpg", image.getvalue(), "image/jpeg")},
            )
            == own_turn
        )
        own_events_path = f"{CHATS}/{own_id}/events"
        page = wait_for_page(
            owner,
            own_events_path,
            lambda page: (
                page["latest_turn"]["id"] == own_turn["turn_id"]
                and page["latest_turn"]["status"] not in ("queued", "running")
            ),
        )
        assert finished(page, own_turn["turn_id"])
        photo_ids = page["events"][0]["payload"]["photo_ids"]
        assert len(photo_ids) == 1
        photo_path = f"{CHATS}/{own_id}/photos/{photo_ids[0]}"
        photo_response = owner.get(photo_path)
        assert photo_response.status_code == 200
        assert photo_response.headers["Cache-Control"] == "private, no-store"
        assert other.get(photo_path).status_code == 404
        assert [event["kind"] for event in page["events"]] == [
            "user_message",
            "tool_call",
            "tool_call",
            "tool_call",
            "card",
            "text",
            "turn_done",
        ]
        card = next(event for event in page["events"] if event["kind"] == "card")
        assert set(card["payload"]["card"]["piece_ids"]) == {piece["id"] for piece in pieces}
        plan = chat_request(owner, "POST", f"{CHATS}/cards/{card['id']}/plan", 201)
        listed = chat_request(owner, "GET", "/api/v1/suggestions", params={"date": day})
        assert any(row["id"] == plan["id"] and row["origin"] == "manual" for row in listed)
        _, _, piece_turn = send("Add this photo to my closet", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner,
            own_events_path,
            lambda page: (
                page["latest_turn"]["id"] == piece_turn["turn_id"]
                and page["latest_turn"]["status"] not in ("queued", "running")
            ),
        )
        assert finished(page, piece_turn["turn_id"])
        piece_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == piece_turn["turn_id"] and event["kind"] == "card"
        )
        piece_result = chat_request(owner, "POST", f"{CHATS}/cards/{piece_card['id']}/log")
        assert piece_result["status"] == "created"
        assert chat_request(owner, "POST", f"{CHATS}/cards/{piece_card['id']}/log") == piece_result
        assert (
            request(owner, "GET", f"/items/{piece_result['item_id']}")["id"]
            == piece_result["item_id"]
        )
        _, _, photo_turn = send("Add this photo to my Nightly t-shirt", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner,
            own_events_path,
            lambda page: (
                page["latest_turn"]["id"] == photo_turn["turn_id"]
                and page["latest_turn"]["status"] not in ("queued", "running")
            ),
        )
        assert finished(page, photo_turn["turn_id"])
        photo_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == photo_turn["turn_id"] and event["kind"] == "card"
        )
        saved_photo = chat_request(owner, "POST", f"{CHATS}/cards/{photo_card['id']}/log")
        assert saved_photo["item_id"] == pieces[0]["id"]
        assert chat_request(owner, "POST", f"{CHATS}/cards/{photo_card['id']}/log") == saved_photo
        assert len(request(owner, "GET", f"/items/{pieces[0]['id']}")["additional_images"]) == 1

        transparent = Image.new("RGBA", (240, 310), (19, 22, 28, 0))
        draw = ImageDraw.Draw(transparent)
        draw.polygon(
            [
                (83, 30),
                (25, 75),
                (12, 230),
                (60, 242),
                (74, 144),
                (72, 278),
                (162, 278),
                (161, 144),
                (180, 242),
                (228, 230),
                (215, 75),
                (151, 30),
            ],
            fill=(30, 83, 55, 255),
        )
        draw.line((118, 42, 118, 278), fill=(210, 170, 100, 255), width=4)
        original = BytesIO()
        transparent.save(original, "PNG")
        upload = ("green-jacket.png", original.getvalue(), "image/png")
        before = request(owner, "GET", "/items")["total"]
        page_piece = request(
            owner,
            "POST",
            "/items",
            expected=201,
            files={"image": upload},
            data={"skip_ai": "true"},
        )
        known = chat_request(
            owner,
            "POST",
            own_path,
            202,
            files={"photos": upload},
            data={"client_message_id": str(uuid4()), "message": "Add this photo to my closet"},
        )
        page = wait_for_page(owner, own_events_path, lambda page: finished(page, known["turn_id"]))
        duplicate_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == known["turn_id"] and event["kind"] == "card"
        )
        duplicate = chat_request(owner, "POST", f"{CHATS}/cards/{duplicate_card['id']}/log")
        assert duplicate["status"] == "duplicate" and duplicate["item_id"] == page_piece["id"]
        assert request(owner, "GET", "/items")["total"] == before + 1
        print(
            "Known photo: page upload 201, chat duplicate matched the page item, one added piece."
        )

        worn_day = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
        _, _, wear_turn = send(f"I wore these on {worn_day}", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner, own_events_path, lambda page: finished(page, wear_turn["turn_id"])
        )
        wear_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == wear_turn["turn_id"] and event["kind"] == "card"
        )
        assert wear_card["payload"]["card"]["kind"] == "wear"
        wear = chat_request(owner, "POST", f"{CHATS}/cards/{wear_card['id']}/log")
        listed = request(
            owner, "GET", "/wears", params={"date_from": worn_day, "date_to": worn_day}
        )
        assert any(row["wear_id"] == wear["wear_id"] for row in listed["wears"])
        _, _, rate_turn = send("Rate yesterday's outfit 4", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner, own_events_path, lambda page: finished(page, rate_turn["turn_id"])
        )
        rate_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == rate_turn["turn_id"] and event["kind"] == "card"
        )
        result = chat_request(owner, "POST", f"{CHATS}/cards/{rate_card['id']}/log")
        assert result["outfit_id"] == wear["outfit_id"]
        assert chat_request(owner, "POST", f"{CHATS}/cards/{rate_card['id']}/log") == result
        rated = request(owner, "GET", f"/outfits/{wear['outfit_id']}/feedback")
        assert rated["rating"] == 4
        image = BytesIO()
        Image.new("RGB", (600, 900), "blue").save(image, "JPEG")
        request(
            owner,
            "PUT",
            "/users/me/preview-photo",
            files={"image": ("front.jpg", image.getvalue(), "image/jpeg")},
        )
        _, _, picture_turn = send("Show me in these pieces", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner, own_events_path, lambda page: finished(page, picture_turn["turn_id"])
        )
        picture_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == picture_turn["turn_id"] and event["kind"] == "card"
        )
        assert picture_card["payload"]["card"]["kind"] == "picture"
        drawing = f"{CHATS}/cards/{picture_card['id']}"
        assert chat_request(owner, "POST", f"{drawing}/log")["status"] == "running"
        picture = wait_for_page(
            owner, f"{drawing}/result", lambda result: result["status"] != "running"
        )
        assert picture["status"] == "ready" and picture["may_have_paid"]
        assert chat_request(owner, "POST", f"{drawing}/log") == picture
        assert owner.get(picture["image_url"].replace("/photos", "/api/v1", 1)).status_code == 200
        for item_type in ("t-shirt", "jeans", "sneakers"):
            add_piece(owner, item_type, label="day suggestions")
        request(
            owner,
            "PATCH",
            "/users/me",
            json={"location_lat": 40.72, "location_lon": -74.01, "timezone": "UTC"},
        )
        httpx.post(
            f"{local_ai}/reply",
            json={"content": '{"outfits":[{"items":[1,2]}]}'},
            timeout=HANG_CEILING,
            trust_env=False,
        ).raise_for_status()
        suggestion_day = (datetime.now(UTC).date() + timedelta(days=2)).isoformat()
        _, _, suggestion_turn = send(f"New options for {suggestion_day}", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner, own_events_path, lambda page: finished(page, suggestion_turn["turn_id"])
        )
        suggestion_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == suggestion_turn["turn_id"] and event["kind"] == "card"
        )
        assert suggestion_card["payload"]["card"]["kind"] == "day_suggestions"
        generating = f"{CHATS}/cards/{suggestion_card['id']}"
        assert chat_request(owner, "POST", f"{generating}/log")["status"] == "running"
        generated = wait_for_page(
            owner, f"{generating}/result", lambda result: result["status"] != "running"
        )
        assert generated["status"] == "ready" and generated["may_have_paid"], generated
        assert chat_request(owner, "POST", f"{generating}/log") == generated
        listed = request(owner, "GET", "/suggestions", params={"date": suggestion_day})
        assert [row["id"] for row in listed] == generated["suggestion_ids"]

        wishlist_image = BytesIO()
        jacket = Image.new("RGB", (64, 64), "orange")
        ImageDraw.Draw(jacket).polygon([(4, 18), (28, 2), (49, 24), (62, 63)], fill="black")
        jacket.save(wishlist_image, "JPEG")
        wishlist_turn = chat_request(
            owner,
            "POST",
            own_path,
            202,
            files={"photos": ("wishlist.jpg", wishlist_image.getvalue(), "image/jpeg")},
            data={"client_message_id": str(uuid4()), "message": WISHLIST_PHOTO_MESSAGE},
        )
        page = wait_for_page(
            owner, own_events_path, lambda page: finished(page, wishlist_turn["turn_id"])
        )
        wishlist_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == wishlist_turn["turn_id"] and event["kind"] == "card"
        )
        assert wishlist_card["payload"]["card"]["kind"] == "wishlist_photo_create"
        photo_log = f"{CHATS}/cards/{wishlist_card['id']}/log"
        wanted = chat_request(owner, "POST", photo_log)
        assert wanted["status"] == "created"
        assert chat_request(owner, "POST", photo_log) == wanted
        purchase = wait_for_page(
            owner,
            f"/considering/{wanted['item_id']}",
            lambda piece: piece["item"]["status"] == "ready",
            read=request,
        )
        assert purchase["price"] == "89.00" and purchase["planned_size"] == "M"
        _, _, check_turn = send("Should I buy the orange jacket?", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner, own_events_path, lambda page: finished(page, check_turn["turn_id"])
        )
        check_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == check_turn["turn_id"] and event["kind"] == "card"
        )
        check_path = f"{CHATS}/cards/{check_card['id']}"
        assert check_card["payload"]["card"]["kind"] == "buy_check"
        assert chat_request(owner, "POST", f"{check_path}/log")["status"] == "running"
        checked = wait_for_page(
            owner, f"{check_path}/result", lambda result: result["status"] != "running"
        )
        assert checked["answer"]["status"] == "insufficient" and not checked["may_have_paid"]
        assert chat_request(owner, "POST", f"{check_path}/log") == checked

        httpx.post(
            f"{local_ai}/reply",
            json={"content": '{"items":[1,2,3]}'},
            timeout=HANG_CEILING,
            trust_env=False,
        ).raise_for_status()
        _, _, trip_turn = send(f"Plan a trip to Paris on {suggestion_day}", f"{CHATS}/{own_id}")
        page = wait_for_page(
            owner, own_events_path, lambda page: finished(page, trip_turn["turn_id"])
        )
        trip_card = next(
            event
            for event in page["events"]
            if event["turn_id"] == trip_turn["turn_id"] and event["kind"] == "card"
        )
        assert trip_card["payload"]["card"]["kind"] == "trip_plan"
        trip_path = f"{CHATS}/cards/{trip_card['id']}"
        assert chat_request(owner, "POST", f"{trip_path}/log")["status"] == "running"
        planned = wait_for_page(
            owner, f"{trip_path}/result", lambda result: result["status"] != "running"
        )
        assert planned["status"] == "ready" and planned["days"][0]["outfit_id"], planned
        assert chat_request(owner, "POST", f"{trip_path}/log") == planned
        (trip,) = request(owner, "GET", "/trips")
        assert trip["days"][0]["outfit_id"] == planned["days"][0]["outfit_id"]

        chat_request(
            owner,
            "PUT",
            settings_path,
            json={"address": "https://other.example/v1", "model": "example", "key": "test-key"},
        )
        chat_request(owner, "POST", CHATS, 201, json={"id": own_id})
        _, _, changed_turn = send("Hello again", f"{CHATS}/{own_id}")
        failed = wait_for_page(
            owner,
            f"{own_events_path}?after={page['next_after']}",
            lambda page: page["latest_turn"] == {"id": changed_turn["turn_id"], "status": "failed"},
        )
        assert failed["events"][-1]["payload"] == {"code": "not_configured"}
        assert [row["id"] for row in chat_request(owner, "GET", CHATS)] == [own_id, chat_id]

        _, _, newest = send("After the restart")
        wait_for_page(owner, events_path, lambda page: finished(page, newest["turn_id"]))
        for _empty in range(50):
            chat_request(owner, "POST", CHATS, 201, json={"id": str(uuid4())})
        summaries = chat_request(owner, "GET", CHATS)
        assert len(summaries) == 50
        assert [row["id"] for row in summaries[:2]] == [chat_id, own_id]
        assert summaries[0]["first_message"] == first_summary["first_message"]
        assert (
            datetime.fromisoformat(summaries[0]["last_message_at"])
            > datetime.fromisoformat(summaries[1]["last_message_at"])
            > datetime.fromisoformat(first_summary["last_message_at"])
        )
        assert all(row["last_message_at"] is None for row in summaries[2:])
        chat_request(owner, "DELETE", f"{CHATS}/{own_id}", 204)
        assert owner.get(photo_path).status_code == 404
        chat_request(owner, "DELETE", chat, 204)
        chat_request(owner, "GET", chat, 404)
