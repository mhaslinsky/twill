import time
from threading import Event
from uuid import uuid4

import pytest
from chat_app import SILENT_MESSAGE
from conftest import HANG_CEILING
from test_journeys import new_account

CHATS = "/api/v1/chats"


def chat_request(client, method, path, expected=200, **kwargs):
    response = client.request(method, path, **kwargs)
    assert response.status_code == expected, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json() if response.content else None


def wait_for_page(client, path, ready):
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        page = chat_request(client, "GET", path)
        if ready(page):
            return page
        Event().wait(0.1)
    pytest.fail(f"Chat did not reach the expected state: {page}")


@pytest.mark.local_only
def test_chat_retry_resume_stop_and_restart(server, restart_server):
    with new_account(server, "chat_owner") as owner, new_account(server, "chat_other") as other:
        chat_id = str(uuid4())
        chat = f"{CHATS}/{chat_id}"
        create = {"id": chat_id, "connection_kind": "scripted"}
        for _attempt in range(2):
            assert chat_request(owner, "POST", CHATS, 201, json=create) == create
        assert chat_request(owner, "GET", CHATS) == [create]
        assert chat_request(other, "GET", CHATS) == []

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

        first, body, result = send("Hello")
        assert chat_request(owner, "POST", f"{chat}/messages", 202, json=body) == result
        for method, path, kwargs in (
            ("GET", chat, {}),
            ("DELETE", chat, {}),
            ("POST", f"{chat}/messages", {"json": body}),
            ("GET", f"{first}/events", {}),
            ("POST", f"{first}/stop", {}),
        ):
            chat_request(other, method, path, 404, **kwargs)
        assert chat_request(other, "POST", CHATS, 201, json=create) == create
        assert chat_request(other, "GET", chat)["turns"] == []
        assert chat_request(owner, "GET", chat)["turns"][0]["id"] == result["turn_id"]

        events_path = f"{first}/events"
        wait_for_page(owner, events_path, lambda page: page["status"] == "finished")
        cursor = 0
        payloads = []
        skipped = 0
        while True:
            page = chat_request(owner, "GET", events_path, params={"after": cursor, "limit": 1})
            assert page["next_after"] > cursor
            cursor = page["next_after"]
            skipped += int(not page["events"])
            payloads.extend((event["kind"], event["payload"]) for event in page["events"])
            if not page["has_more"]:
                break
        assert skipped == 1
        assert payloads == [
            ("user_message", {"text": "Hello"}),
            ("status", {"text": "Started"}),
            ("tool_call", {"name": "look_up", "call_id": "lookup"}),
            ("text", {"text": "Scripted reply"}),
            ("turn_done", {"status": "finished"}),
        ]
        caught_up = chat_request(owner, "GET", events_path, params={"after": cursor})
        assert (caught_up["events"], caught_up["next_after"], caught_up["has_more"]) == (
            [],
            cursor,
            False,
        )

        for final in ("stopped", "interrupted"):
            silent, _, _ = send(SILENT_MESSAGE)
            silent_events = f"{silent}/events"
            wait_for_page(
                owner,
                silent_events,
                lambda page: any(event["kind"] == "status" for event in page["events"]),
            )
            if final == "stopped":
                for _attempt in range(2):
                    chat_request(owner, "POST", f"{silent}/stop", 204)
            else:
                restart_server()
            page = wait_for_page(
                owner, silent_events, lambda page, expected=final: page["status"] == expected
            )
            assert [
                event["payload"] for event in page["events"] if event["kind"] == "turn_done"
            ] == [{"status": final}]
        chat_request(owner, "DELETE", chat, 204)
        chat_request(owner, "GET", chat, 404)

        chat_request(
            owner,
            "PUT",
            "/api/v1/users/me/chat-connections/own_key",
            json={
                "address": "https://models.example/v1",
                "model": "example",
                "key": "nightly-test-key",
            },
        )
        own_id = str(uuid4())
        chat_request(owner, "POST", CHATS, 201, json={"id": own_id})
        own_turn, _, _ = send("Hello", f"{CHATS}/{own_id}")
        failed = wait_for_page(owner, f"{own_turn}/events", lambda page: page["status"] == "failed")
        assert failed["events"][-1]["payload"] == {"code": "not_configured"}
