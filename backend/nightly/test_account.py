import json
import time
from datetime import UTC, datetime, timedelta
from email.header import decode_header, make_header
from email.parser import Parser
from email.policy import default
from io import BytesIO
from threading import Event
from uuid import uuid4

import httpx
import pytest
from conftest import HANG_CEILING, NIGHTLY_BULK_LIMIT
from PIL import Image
from test_journeys import (
    add_piece,
    create_outfit,
    day_before,
    make_outfit,
    new_account,
    request,
    state,
    wear,
)


@pytest.mark.local_only
def test_choose_what_to_wear_together(server):
    with new_account(server, "account_item_rules") as client:
        shirt, jeans, hat = [add_piece(client, kind) for kind in ("t-shirt", "jeans", "hat")]

        def rules_path(piece):
            return f"/items/{piece['id']}/rules"

        def add_rule(piece, kind, target):
            return request(
                client,
                "POST",
                rules_path(piece),
                expected=201,
                json={"kind": kind, **target},
            )

        def listed(piece):
            rows = request(client, "GET", rules_path(piece))
            assert [row["theirs"] for row in rows] == sorted(row["theirs"] for row in rows)
            return {
                (row["kind"], row["target_type"], (row["piece"] or {}).get("id"), row["theirs"])
                for row in rows
            }

        never = {"target_item_id": jeans["id"]}
        first = add_rule(shirt, "never", never)
        assert (first["item_id"], first["piece"]["id"]) == (shirt["id"], jeans["id"])
        paired = add_rule(shirt, "with", {"target_item_id": hat["id"]})
        add_rule(shirt, "with", {"target_type": "belt"})
        add_rule(hat, "never", {"target_type": "jeans"})
        add_rule(jeans, "with", {"target_type": "belt"})
        assert listed(shirt) == {
            ("never", None, jeans["id"], False),
            ("with", None, hat["id"], False),
            ("with", "belt", None, False),
        }
        assert listed(jeans) == {
            ("with", "belt", None, False),
            ("never", None, shirt["id"], True),
            ("never", "jeans", hat["id"], True),
        }
        assert listed(hat) == {("never", "jeans", None, False)}
        for piece, body in (
            (shirt, {"kind": "never", **never}),
            (jeans, {"kind": "never", "target_item_id": shirt["id"]}),
            (shirt, {"kind": "with", "target_type": "belt"}),
        ):
            refused = request(client, "POST", rules_path(piece), expected=409, json=body)
            assert refused["detail"]["error_code"] == "RULE_EXISTS"
        request(client, "POST", f"/items/{hat['id']}/archive", json={})
        request(client, "DELETE", f"{rules_path(shirt)}/{paired['id']}", expected=204)
        recreated = add_rule(shirt, "with", {"target_item_id": hat["id"]})
        assert recreated["piece_archived"] is True
        rows = request(client, "GET", rules_path(shirt))
        archived = {(row["piece"] or {}).get("id"): row["piece_archived"] for row in rows}
        assert archived == {jeans["id"]: False, None: False, hat["id"]: True}
        request(client, "POST", f"/items/{shirt['id']}/archive", json={})
        rows = request(client, "GET", rules_path(jeans))
        assert (
            next(row for row in rows if (row["piece"] or {}).get("id") == shirt["id"])[
                "piece_archived"
            ]
            is True
        )


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_review_closet_statistics(server, notification_stub):
    with new_account(server, "account_statistics") as client:
        empty = request(client, "GET", "/analytics")
        assert empty["insight_items"] == [{"key": "insightStartAdding", "params": {}}]
        assert empty["insights"] == ["Start by adding some items to your wardrobe!"]
        assert empty["wardrobe"] == {
            "total_items": 0,
            "items_by_status": {"ready": 0, "processing": 0, "archived": 0, "error": 0},
            "total_outfits": 0,
            "outfits_this_week": 0,
            "outfits_this_month": 0,
            "acceptance_rate": None,
            "average_rating": None,
            "total_wears": 0,
        }
        assert all(
            week["total"] == week["accepted"] == week["rejected"] == week["rate"] == 0
            for week in empty["acceptance_trend"]
        )
        for number, item_type in enumerate(
            ("jacket", "jacket", "jacket", "shirt", "shirt", "pants", "cardigan")
        ):
            piece = add_piece(client, item_type, label=str(number))
            if number < 3:
                colors = (["black", "white"], ["black", "navy"], ["black"])[number]
                request(client, "PATCH", f"/items/{piece['id']}", json={"colors": colors})
        by_color = request(client, "GET", "/items/colors")
        assert by_color[0]["color"] == "black" and by_color[0]["count"] == 3
        by_type = request(client, "GET", "/items/types")
        assert [(row["type"], row["count"]) for row in by_type[:2]] == [
            ("jacket", 3),
            ("shirt", 2),
        ]
        _, worn = create_outfit(client)
        wear(client, worn, day_before(client, 1))
        wear(client, worn, day_before(client, 2))
        processing = add_piece(client, "hat")
        httpx.post(f"{notification_stub}/hold", timeout=30, trust_env=False).raise_for_status()
        try:
            request(client, "POST", f"/items/{processing['id']}/analyze")
            assert state(client, processing)["status"] == "processing"
            analytics = request(client, "GET", "/analytics")
            assert len(analytics["never_worn"]) == 5
            assert {"key": "insightNeverWorn", "params": {"count": 7}} in analytics["insight_items"]
        finally:
            httpx.post(
                f"{notification_stub}/release", timeout=30, trust_env=False
            ).raise_for_status()
        deadline = time.monotonic() + HANG_CEILING
        while time.monotonic() < deadline:
            current = state(client, processing)
            if current["status"] == "ready":
                break
            assert current["status"] != "error", current
            Event().wait(0.1)
        else:
            pytest.fail("Clothing analysis did not finish")

    with new_account(server, "account_dismissed_weather") as client:
        for kind in ("t-shirt", "jeans", "sneakers"):
            add_piece(client, kind)
        httpx.post(
            f"{notification_stub}/reply",
            json={"content": json.dumps({"outfits": [{"items": [1, 2, 3]}]}), "failures": 0},
            timeout=30,
            trust_env=False,
        ).raise_for_status()
        try:
            outfit = request(
                client,
                "POST",
                "/outfits/suggest",
                json={"occasion": "casual", "weather_override": {"temperature": 2}},
            )
            cards = request(client, "GET", "/suggestions")
            card = next(row for row in cards if row["outfit_id"] == outfit["id"])
            request(client, "POST", f"/suggestions/{card['id']}/not-today", json={})
            request(client, "POST", "/learning/recompute")
            learning = request(client, "GET", "/learning")
            assert learning["profile"]["weather_preferences"] == [
                {"weather_type": "cold", "preferred_layers": None, "success_rate": 0.0}
            ]
        finally:
            httpx.post(
                f"{notification_stub}/reply",
                json={"content": "{}", "failures": 0},
                timeout=30,
                trust_env=False,
            ).raise_for_status()


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_edit_archive_restore_and_view_analytics(server, notification_stub):
    with new_account(server, "account_clothes") as client:
        initial = request(client, "GET", "/analytics")
        assert initial["wardrobe"]["total_wears"] == 0
        unwanted = add_piece(client, "hat")
        unwanted_path = f"/items/{unwanted['id']}"
        request(
            client,
            "PATCH",
            "/users/me/preferences",
            json={"wash_intervals": {"hat": 2, "shirt": 4}},
        )
        retyped = request(
            client, "PATCH", unwanted_path, json={"type": "shirt", "wash_interval": None}
        )
        assert retyped["effective_wash_interval"] == 4
        request(client, "DELETE", unwanted_path, expected=204)
        request(client, "GET", unwanted_path, expected=404)
        glasses = add_piece(client, "glasses")
        glasses_path = f"/items/{glasses['id']}"
        assert (
            request(client, "PATCH", glasses_path, json={"always_in_preview": True})[
                "always_in_preview"
            ]
            is True
        )
        for kind in ("shirt", "glasses"):
            changed = request(client, "PATCH", glasses_path, json={"type": kind})
            assert changed["type"] == kind and changed["always_in_preview"] is False
        request(client, "DELETE", glasses_path, expected=204)
        refused = request(
            client,
            "POST",
            "/outfits/bulk/delete",
            expected=400,
            json={"outfit_ids": [str(uuid4()) for number in range(NIGHTLY_BULK_LIMIT + 1)]},
        )
        assert str(NIGHTLY_BULK_LIMIT) in refused["detail"]
        unfamiliar = add_piece(client, "unknown", label="unfamiliar")
        reply = {
            "type": "culottes",
            "primary_color": "Charcoal",
            "colors": ["Charcoal", "gray", "Khaki", "tan"],
        }
        httpx.post(
            f"{notification_stub}/reply",
            json={"content": json.dumps(reply), "failures": 1},
            timeout=30,
            trust_env=False,
        ).raise_for_status()
        try:
            request(client, "POST", f"/items/{unfamiliar['id']}/analyze")
            deadline = time.monotonic() + HANG_CEILING
            while time.monotonic() < deadline:
                analyzed = state(client, unfamiliar)
                if analyzed["status"] == "ready":
                    break
                assert analyzed["status"] != "error", analyzed
                Event().wait(0.1)
            else:
                pytest.fail("Clothing analysis did not finish")
            assert analyzed["ai_unrecognized_type"] == "culottes"
            assert analyzed["ai_error"] is None
            assert analyzed["primary_color"] == "gray"
            assert analyzed["colors"] == ["gray", "tan"]
            assert analyzed["tagging_status"] == "tagged"
            assert analyzed["tagged_by"] == "auto" and analyzed["tagged_at"] is not None
            renamed = request(
                client, "PATCH", f"/items/{unfamiliar['id']}", json={"name": "Culottes"}
            )
            assert (renamed["tagging_status"], renamed["tagged_by"], renamed["tagged_at"]) == (
                analyzed["tagging_status"],
                analyzed["tagged_by"],
                analyzed["tagged_at"],
            )
            events = httpx.get(f"{notification_stub}/ai-events", timeout=30, trust_env=False).json()
            assert events[0] == 503 and 200 in events[1:]
        finally:
            httpx.post(
                f"{notification_stub}/reply",
                json={"content": "{}", "failures": 0},
                timeout=30,
                trust_env=False,
            ).raise_for_status()
        chinos = add_piece(client, "chinos")
        chinos_path = f"/items/{chinos['id']}"
        request(client, "PATCH", chinos_path, json={"notes": "Size: 38x30"})
        assert request(client, "GET", chinos_path)["leg_length"] == {"value": None, "guessed": True}
        request(client, "PATCH", "/users/me", json={"body_measurements": {"inseam": 81.3}})
        detail = request(client, "GET", chinos_path)
        assert detail["leg_length"] == {"value": "cropped", "guessed": True}
        assert detail["sock_height"] is None
        assert "owner_inseam_cm" not in detail
        listed = request(client, "GET", "/items")["items"]
        assert (
            next(row for row in listed if row["id"] == chinos["id"])["leg_length"]
            == detail["leg_length"]
        )
        request(client, "DELETE", chinos_path, expected=204)
        pieces, outfit = create_outfit(client)
        shirt = pieces[0]
        path = f"/items/{shirt['id']}"
        assert state(client, shirt)["indoor_only"] is False
        cotton = request(client, "PATCH", path, json={"tags": {"material": "cotton"}})
        assert cotton["tags"].get("size") is None
        assert cotton["tags"].get("care_instructions") is None
        linen = request(client, "PATCH", path, json={"tags": {"material": "linen"}})
        assert linen["tags"]["material"] == linen["material"] == "linen"
        colors = request(
            client,
            "PATCH",
            path,
            json={"colors": ["Charcoal", "gray", "Chartreuse"], "primary_color": "Khaki"},
        )
        assert (colors["colors"], colors["primary_color"]) == (["gray", "chartreuse"], "tan")
        colors = request(
            client,
            "PATCH",
            path,
            json={"colors": ["Charcoal", "gray", "Chartreuse"], "primary_color": "\u00a0\t"},
        )
        assert (colors["colors"], colors["primary_color"]) == (["gray", "chartreuse"], None)
        colors = request(
            client,
            "PATCH",
            path,
            json={"tags": {"colors": ["Charcoal", "gray"], "primary_color": "charcoal"}},
        )
        assert colors["colors"] == colors["tags"]["colors"] == ["gray"]
        assert colors["primary_color"] == "gray"
        tagged = request(
            client,
            "PATCH",
            path,
            json={
                "indoor_only": True,
                "tags": {
                    "colors": ["blue"],
                    "primary_color": "blue",
                    "size": "L",
                    "care_instructions": "Hand wash",
                    "source_url": "https://example.invalid/shirt",
                    "pattern": " Striped ",
                    "style": ["Casual"],
                },
            },
        )
        assert (tagged["tagging_status"], tagged["tagged_by"], tagged["colors"]) == (
            "tagged",
            "manual",
            ["blue"],
        )
        assert tagged["tagged_at"] is not None
        assert tagged["tags"]["size"] == "L"
        assert tagged["tags"]["care_instructions"] == "Hand wash"
        assert tagged["tags"]["source_url"] == "https://example.invalid/shirt"
        assert tagged["pattern"] == tagged["tags"]["pattern"] == "striped"
        assert tagged["style"] == tagged["tags"]["style"] == ["casual"]
        reloaded = state(client, shirt)
        assert reloaded["pattern"] == reloaded["tags"]["pattern"] == "striped"
        assert reloaded["style"] == reloaded["tags"]["style"] == ["casual"]
        assert reloaded["indoor_only"] is True
        pending = request(client, "GET", "/items", params={"tagging_status": "pending"})
        assert {item["id"] for item in pending["items"]} == {pieces[1]["id"]}
        retagged = request(client, "POST", path + "/retag")
        assert (retagged["status"], retagged["tagging_status"], retagged["tagged_by"]) == (
            "ready",
            "pending",
            None,
        )
        assert retagged["tagged_at"] is None
        edited = request(client, "PATCH", path, json={"name": "Blue shirt", "brand": "Example"})
        assert (edited["name"], edited["brand"]) == ("Blue shirt", "Example")
        assert edited["indoor_only"] is True
        assert request(client, "PATCH", path, json={"indoor_only": False})["indoor_only"] is False
        queued = request(client, "POST", path + "/analyze")
        assert queued["status"] == "queued" and queued["job_id"]
        deadline = time.monotonic() + HANG_CEILING
        while time.monotonic() < deadline:
            analyzed = state(client, shirt)
            if analyzed["status"] == "ready":
                break
            assert analyzed["status"] != "error", analyzed
            Event().wait(0.1)
        else:
            pytest.fail("Clothing analysis did not finish")
        assert (analyzed["name"], analyzed["brand"]) == ("Blue shirt", "Example")
        first_wear = wear(client, outfit, day_before(client, 1))
        assert request(client, "GET", "/analytics")["wardrobe"]["total_wears"] == 1
        second_wear = wear(client, outfit, day_before(client, 2))
        assert second_wear["wear_id"] != first_wear["wear_id"]
        assert [state(client, piece)["wear_count"] for piece in pieces] == [2, 2]
        assert request(client, "GET", "/analytics")["wardrobe"]["total_wears"] == 2
        archived = request(client, "POST", path + "/archive", json={"reason": "Does not fit"})
        assert archived["is_archived"] is True
        assert archived["archive_reason"] == "Does not fit"
        assert shirt["id"] not in [item["id"] for item in request(client, "GET", "/items")["items"]]
        restored = request(client, "POST", path + "/restore")
        assert restored["is_archived"] is False
        assert restored["archive_reason"] is None
        assert state(client, shirt)["name"] == "Blue shirt"
        request(
            client,
            "POST",
            f"/outfits/{outfit['id']}/undo-wear",
            json={"wear_id": first_wear["wear_id"]},
        )
        assert request(client, "GET", "/wears")["total"] == 1
        request(client, "POST", f"/outfits/{outfit['id']}/undo-wear", json={})
        request(client, "DELETE", f"/outfits/{outfit['id']}", expected=204)
        assert request(client, "GET", "/wears")["total"] == 0
        missing_id = str(uuid4())
        missing_path = f"/items/{missing_id}"
        request(client, "POST", missing_path + "/retag", expected=404)
        request(client, "POST", missing_path + "/cancel-analysis", expected=404)
        rejected = request(
            client, "POST", "/items/bulk/cancel-analysis", json={"item_ids": [missing_id]}
        )
        assert (rejected["cancelled"], rejected["skipped"]) == (0, 0)
        assert rejected["errors"]
        request(client, "PATCH", path, expected=422, json={"indoor_only": None})


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_update_preferences_and_reset(server, notification_stub):
    with new_account(server, "account_preferences") as client:
        assert request(client, "GET", "/users/me")["locale"] == "en"
        for attempt in range(2):
            assert (
                request(client, "POST", "/users/me/onboarding/complete")["onboarding_completed"]
                is True
            ), attempt
        profile = request(
            client,
            "PATCH",
            "/users/me",
            json={"display_name": "Nightly wearer", "timezone": "America/New_York"},
        )
        assert (profile["display_name"], profile["timezone"]) == (
            "Nightly wearer",
            "America/New_York",
        )
        path = "/users/me/preferences"
        original = request(client, "GET", path)
        for route in ("preview", "apply"):
            refused = request(
                client,
                "POST",
                f"{path}/outfit-types/{route}",
                expected=422,
                json={"outfit_identity_types": {"shirt": False}, "token": "0" * 64},
            )
            assert "shirt" in str(refused)
        assert original["suggest_underwear"] is False
        assert original["wash_intervals"] == {}
        assert original["wash_interval_defaults"]["socks"] == 1
        saved = request(
            client,
            "PATCH",
            path,
            json={"color_favorites": ["black", "navy"], "default_occasion": "smart-casual"},
        )
        assert saved["color_favorites"] == ["black", "navy"]
        assert saved["default_occasion"] == "smart-casual"
        colors = request(
            client,
            "PATCH",
            path,
            json={"color_favorites": ["Khaki", "tan", "navy"], "color_avoid": ["Charcoal"]},
        )
        assert colors["color_favorites"] == ["tan", "navy"]
        assert colors["color_avoid"] == ["gray"]
        request(
            client,
            "PATCH",
            path,
            expected=422,
            json={"color_avoid_scopes": {"gray": "sometimes"}},
        )
        request(
            client,
            "PATCH",
            path,
            json={
                "color_avoid": ["black", "red"],
                "color_avoid_scopes": {"black": "near_face", "red": "everywhere"},
            },
        )
        exported = request(client, "POST", "/items/export", json={"format": "json"})
        assert exported["profile"]["color_avoid"] == ["black", "red"]
        assert exported["profile"]["color_avoid_scopes"] == {
            "black": "near_face",
            "red": "everywhere",
        }
        skill = client.post("/api/v1/items/export", json={"format": "skill"})
        assert skill.status_code == 200, skill.text
        assert "- Colors to avoid: black (near the face only), red" in skill.text
        assert "avoided colors never" not in skill.text
        assert "avoid only on pieces worn near the face" in " ".join(skill.text.split())
        hours = {"active_start_hour": 10, "active_end_hour": 17}
        request(client, "PATCH", path, json=hours)
        request(client, "PATCH", path, json={"suggest_underwear": True})
        loaded = request(client, "GET", path)
        assert loaded["suggest_underwear"] is True
        assert loaded["color_favorites"] == ["tan", "navy"]
        assert (loaded["active_start_hour"], loaded["active_end_hour"]) == (10, 17)
        request(client, "PATCH", "/users/me", json={"location_lat": 40, "location_lon": -74})
        add_piece(client, "pants")
        add_piece(client, "sneakers")
        picture = BytesIO()
        Image.new("RGB", (64, 64), "purple").save(picture, format="JPEG")
        purchase = request(
            client,
            "POST",
            "/considering/upload",
            expected=201,
            files={"image": ("underwear.jpg", picture.getvalue(), "image/jpeg")},
            data={"metadata": json.dumps({"name": "Nightly underwear"})},
        )
        underwear_id = purchase["item"]["id"]
        deadline = time.monotonic() + HANG_CEILING
        while time.monotonic() < deadline:
            pending = request(client, "GET", f"/considering/{underwear_id}")["item"]
            if pending["status"] == "ready":
                break
            assert pending["status"] != "error", pending
            Event().wait(0.1)
        else:
            pytest.fail("Wishlist item analysis did not finish")
        before = request(client, "GET", "/analytics")
        shelf_outfit = request(
            client,
            "POST",
            "/outfits/suggestions",
            expected=201,
            json={"items": [underwear_id], "occasion": "casual"},
        )
        request(client, "POST", f"/outfits/{shelf_outfit['id']}/feedback", json={"rating": 5})
        after = request(client, "GET", "/analytics")
        assert after["wardrobe"]["total_outfits"] == before["wardrobe"]["total_outfits"]
        assert after["wardrobe"]["average_rating"] == before["wardrobe"]["average_rating"]
        assert after["acceptance_trend"] == before["acceptance_trend"]
        request(client, "PATCH", f"/items/{underwear_id}", json={"type": "underwear"})
        reply = {"outfits": [{"items": [1, 2, 3]}]}
        httpx.post(
            f"{notification_stub}/reply",
            json={"content": json.dumps(reply), "failures": 0},
            timeout=30,
            trust_env=False,
        ).raise_for_status()
        try:
            outfits = request(
                client, "POST", f"/considering/{underwear_id}/suggestions", expected=201, json={}
            )
            assert outfits
            assert all(
                underwear_id in [item["id"] for item in outfit["items"]] for outfit in outfits
            )
        finally:
            httpx.post(
                f"{notification_stub}/reply",
                json={"content": "{}", "failures": 0},
                timeout=30,
                trust_env=False,
            ).raise_for_status()
        for invalid in (None, "yes"):
            request(client, "PATCH", path, expected=422, json={"suggest_underwear": invalid})
        cleared = request(
            client, "PATCH", path, json={"active_start_hour": None, "active_end_hour": None}
        )
        assert cleared["active_start_hour"] is None and cleared["active_end_hour"] is None
        request(client, "PATCH", path, json={"active_start_hour": 0, "active_end_hour": 23})
        modes = {"socks": "manual"}
        request(client, "PATCH", path, json={"laundry_modes": modes})
        request(client, "PATCH", path, json={"wash_intervals": {"socks": 2, "underwear": 3}})
        changed = request(client, "PATCH", path, json={"wash_intervals": {"underwear": 3}})
        assert changed["wash_intervals"] == {"underwear": 3}
        assert changed["laundry_modes"] == modes
        endpoint = {
            "name": "local",
            "url": f"{notification_stub}/v1",
            "vision_model": "nightly",
            "text_model": "nightly",
            "enabled": True,
        }
        configured = request(client, "PATCH", path, json={"ai_endpoints": [endpoint]})
        assert [saved_endpoint["name"] for saved_endpoint in configured["ai_endpoints"]] == [
            "local"
        ]
        connected = request(
            client, "POST", path + "/test-ai-endpoint", json={"url": endpoint["url"]}
        )
        assert connected["status"] == "connected"
        assert connected["available_models"] == ["nightly"]
        refused = request(
            client,
            "POST",
            path + "/test-ai-endpoint",
            json={"url": "ftp://example.invalid/model"},
        )
        assert refused == {"status": "error", "error": "invalid_address"}
        reset = request(client, "POST", path + "/reset")
        assert reset["suggest_underwear"] is False
        assert reset["color_favorites"] == []
        assert reset["default_occasion"] == "casual"
        assert reset["active_start_hour"] is None and reset["active_end_hour"] is None
        assert reset["color_avoid"] == [] and reset["color_avoid_scopes"] == {}
        assert reset["wash_intervals"] == {} and reset["laundry_modes"] == {}
        schedule = request(
            client,
            "POST",
            "/notifications/schedules",
            expected=201,
            json={
                "day_of_week": 0,
                "notification_time": "07:00",
                "occasion": reset["default_occasion"],
                "enabled": False,
            },
        )
        assert schedule["occasion"] == reset["default_occasion"]
        request(client, "DELETE", f"/notifications/schedules/{schedule['id']}")

    with new_account(server, "account_preview_preferences") as client:
        _, outfit = create_outfit(client)
        picture = BytesIO()
        Image.new("RGB", (1800, 2400), "blue").save(picture, format="JPEG")
        request(
            client,
            "PUT",
            "/users/me/preview-photo",
            files={"image": ("reference.jpg", picture.getvalue(), "image/jpeg")},
        )
        preview_path = f"/outfits/{outfit['id']}/preview"
        preview = request(client, "POST", preview_path)
        plan = {"add": ["Look happy"], "change": [], "drop": [], "restore": [], "shirts": None}
        httpx.post(
            f"{notification_stub}/reply",
            json={"content": json.dumps(plan), "failures": 0},
            timeout=30,
            trust_env=False,
        ).raise_for_status()
        try:
            request(
                client,
                "POST",
                preview_path + "/feedback",
                json={
                    "kind": "comment",
                    "note": "Look happy",
                    "preview_created_at": preview["created_at"],
                },
            )
            deadline = time.monotonic() + HANG_CEILING
            while time.monotonic() < deadline:
                preferences = request(client, "GET", "/users/me/preferences")["preview_preferences"]
                if preferences["learning"]["added"] == 1:
                    break
                assert not preferences["learning"]["failed"], preferences
                Event().wait(0.1)
            else:
                pytest.fail("Preview note was not learned")
            assert preferences["lines"] == ["Look happy"]
            saved = request(
                client,
                "PATCH",
                "/users/me/preferences",
                json={"preview_preferences": preferences},
            )["preview_preferences"]
            assert saved["learning"]["added"] is None
        finally:
            httpx.post(
                f"{notification_stub}/reply",
                json={"content": "{}", "failures": 0},
                timeout=30,
                trust_env=False,
            ).raise_for_status()


@pytest.mark.local_only
def test_manage_notification_schedule(server, notification_stub):
    with new_account(server, "account_notifications") as client:
        settings_path = "/notifications/settings"
        assert request(client, "GET", settings_path) == []
        defaults = request(client, "GET", "/notifications/defaults/ntfy")
        assert "server" in defaults and "has_token" in defaults
        email = request(
            client,
            "POST",
            settings_path,
            expected=201,
            json={"channel": "email", "config": {"address": "nightly@example.com"}},
        )
        assert request(client, "POST", f"{settings_path}/{email['id']}/test")["success"] is True
        request(client, "DELETE", f"{settings_path}/{email['id']}")
        for channel, config, expected in (
            ("expo_push", {"push_token": "nope"}, 400),
            ("mattermost", {"webhook_url": "https://example.invalid/api/abc"}, 400),
            ("mattermost", {"webhook_url": "http://example.invalid/hooks/abc"}, 422),
            ("ntfy", {"server": "ftp://example.invalid", "topic": "nightly"}, 422),
        ):
            request(
                client,
                "POST",
                settings_path,
                expected=expected,
                json={"channel": channel, "config": config},
            )
        setting = request(
            client,
            "POST",
            settings_path,
            expected=201,
            json={
                "channel": "ntfy",
                "config": {"server": notification_stub + "/", "topic": "nightly-notifications"},
                "enabled": True,
                "priority": 1,
            },
        )
        setting_path = f"{settings_path}/{setting['id']}"
        assert setting["enabled"] is True
        assert request(client, "POST", setting_path + "/test")["success"] is True
        messages = httpx.get(f"{notification_stub}/messages", trust_env=False).json()
        assert "This is a test notification from Twill." in messages
        path = "/notifications/schedules"
        assert request(client, "GET", path) == []
        created = request(
            client,
            "POST",
            path,
            expected=201,
            json={
                "day_of_week": 0,
                "notification_time": "07:00",
                "occasion": "work",
                "notify": False,
                "notify_day_before": False,
            },
        )
        schedule_path = f"{path}/{created['id']}"
        assert (created["day_of_week"], created["notification_time"], created["occasion"]) == (
            0,
            "07:00",
            "work",
        )
        assert (created["notify"], created["notify_day_before"]) == (False, False)
        updated_setting = request(
            client, "PATCH", setting_path, json={"enabled": False, "priority": 5}
        )
        assert (updated_setting["enabled"], updated_setting["priority"]) == (False, 5)
        request(client, "DELETE", setting_path)
        assert request(client, "GET", settings_path) == []
        updated = request(
            client,
            "PATCH",
            schedule_path,
            json={
                "day_of_week": 2,
                "notification_time": "09:30",
                "occasion": "casual",
                "enabled": False,
                "notify": True,
                "notify_day_before": True,
            },
        )
        assert updated["notify"] is True
        assert (updated["day_of_week"], updated["notification_time"], updated["enabled"]) == (
            2,
            "09:30",
            False,
        )
        assert (updated["occasion"], updated["notify_day_before"]) == ("casual", True)
        assert request(client, "GET", schedule_path)["day_of_week"] == 2
        muted = request(client, "PATCH", schedule_path, json={"notify": False})
        assert muted["notify"] is False
        assert request(client, "GET", schedule_path)["notify"] is False
        assert request(client, "PATCH", schedule_path, json={"occasion": "work"})["notify"] is False
        assert request(client, "PATCH", schedule_path, json={"notify": True})["notify"] is True
        assert request(client, "PATCH", schedule_path, json={"notify": False})["notify"] is False
        wedding = request(
            client,
            "POST",
            path,
            expected=201,
            json={"day_of_week": 6, "notification_time": "07:00", "occasion": "wedding"},
        )
        assert (wedding["day_of_week"], wedding["notification_time"], wedding["occasion"]) == (
            6,
            "07:00",
            "wedding",
        )
        assert wedding["notify"] is True
        for invalid in (None, "invalid"):
            request(
                client,
                "POST",
                path,
                expected=422,
                json={"day_of_week": 5, "notification_time": "20:00", "notify": invalid},
            )
        request(
            client,
            "POST",
            path,
            expected=422,
            json={"day_of_week": 5, "notification_time": "09:00", "occasion": "space-walk"},
        )
        request(client, "DELETE", f"{path}/{wedding['id']}")
        request(client, "DELETE", schedule_path)
        assert request(client, "GET", path) == []


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_scheduled_notification_on_a_planned_day(server, notification_stub):
    with (
        new_account(server, "account_scheduled_notification") as client,
        new_account(server, "account_scheduled_email") as email_client,
        new_account(server, "account_scheduled_expo") as expo_client,
        new_account(server, "account_scheduled_chat") as chat_client,
    ):
        request(
            client,
            "PATCH",
            "/users/me",
            json={"timezone": "UTC", "location_lat": 40, "location_lon": -74},
        )
        request(
            client,
            "PATCH",
            "/users/me/preferences",
            json={"active_start_hour": 12, "active_end_hour": 14, "options_per_day": 1},
        )
        pieces = [add_piece(client, kind) for kind in ("t-shirt", "jeans", "sneakers")]
        outfit = make_outfit(client, pieces[:2])
        channels = (
            (email_client, "email", {"address": "nightly-scheduled@example.com"}),
            (expo_client, "expo_push", {"push_token": "ExponentPushToken[nightly]"}),
            (chat_client, "mattermost", {"webhook_url": f"{notification_stub}/hooks/nightly"}),
        )
        channel_settings = []
        for other, channel, config in channels:
            request(
                other,
                "PATCH",
                "/users/me",
                json={"timezone": "UTC", "location_lat": 40, "location_lon": -74},
            )
            request(
                other,
                "PATCH",
                "/users/me/preferences",
                json={"active_start_hour": 12, "active_end_hour": 14, "options_per_day": 1},
            )
            for kind in ("t-shirt", "jeans", "sneakers"):
                add_piece(other, kind)
            channel_settings.append(
                request(
                    other,
                    "POST",
                    "/notifications/settings",
                    expected=201,
                    json={"channel": channel, "config": config},
                )
            )
        send_at = datetime.now(UTC) + timedelta(minutes=1)
        target = send_at.date() + timedelta(days=1)
        planned = request(
            client,
            "POST",
            "/suggestions/plan",
            expected=201,
            json={"outfit_id": outfit["id"], "date": target.isoformat()},
        )
        setting = request(
            client,
            "POST",
            "/notifications/settings",
            expected=201,
            json={
                "channel": "ntfy",
                "config": {"server": notification_stub, "topic": "nightly-notifications"},
            },
        )
        reply = {
            "outfits": [
                {"items": [1, 2, 3], "reasoning": "Light layers", "styling_tip": "Roll sleeves"}
            ]
        }
        httpx.post(
            f"{notification_stub}/reply",
            json={"content": json.dumps(reply), "failures": 0},
            timeout=30,
            trust_env=False,
        ).raise_for_status()
        schedule = request(
            client,
            "POST",
            "/notifications/schedules",
            expected=201,
            json={
                "day_of_week": target.weekday(),
                "notification_time": send_at.strftime("%H:%M"),
                "occasion": "casual",
                "notify_day_before": True,
            },
        )
        other_schedules = [
            request(
                other,
                "POST",
                "/notifications/schedules",
                expected=201,
                json={
                    "day_of_week": target.weekday() if channel == "email" else send_at.weekday(),
                    "notification_time": send_at.strftime("%H:%M"),
                    "occasion": "casual",
                    "notify_day_before": channel == "email",
                },
            )
            for other, channel, config in channels
        ]
        try:
            deadline = time.monotonic() + HANG_CEILING
            while time.monotonic() < deadline:
                history = request(client, "GET", "/notifications/history")
                sent = [row for row in history if row["status"] == "sent"]
                channel_history = [
                    request(other, "GET", "/notifications/history") for other, _, _ in channels
                ]
                if sent and all(
                    any(row["status"] == "sent" for row in rows) for rows in channel_history
                ):
                    break
                Event().wait(0.5)
            else:
                pytest.fail("Scheduled notification was not sent")
            [notification] = sent
            assert notification["channel"] == "ntfy"
            assert notification["sent_at"] is not None
            assert notification["suggestion_id"] and notification["outfit_id"]
            cards = request(client, "GET", "/suggestions", params={"date": target.isoformat()})
            assert [card["origin"] for card in cards] == ["manual", "scheduled"]
            assert cards[0]["id"] == planned["id"]
            scheduled = next(card for card in cards if card["id"] == notification["suggestion_id"])
            assert scheduled["outfit_id"] == notification["outfit_id"]
            deliveries = httpx.get(
                f"{notification_stub}/deliveries", timeout=30, trust_env=False
            ).json()
            [delivery] = [
                row
                for row in deliveries
                if row["click"]
                and row["click"].endswith(f"/dashboard/outfits/{notification['outfit_id']}")
            ]
            assert "Light layers" in delivery["body"]
            assert delivery["click"].endswith(f"/dashboard/outfits/{notification['outfit_id']}")
            assert delivery["title"].startswith("=?UTF-8?B?")
            title = str(make_header(decode_header(delivery["title"])))
            assert title == "Tomorrow's Casual Outfit - 13°C"
            push_rows = httpx.get(f"{notification_stub}/pushes", timeout=30, trust_env=False).json()
            [expo] = [row["payload"] for row in push_rows if row["path"].startswith("/--/")]
            [chat] = [row["payload"] for row in push_rows if row["path"] == "/hooks/nightly"]
            expo_sent = next(row for row in channel_history[1] if row["status"] == "sent")
            chat_sent = next(row for row in channel_history[2] if row["status"] == "sent")
            assert expo["to"] == "ExponentPushToken[nightly]"
            assert expo["title"] == "Today's Casual Outfit - 12°C"
            assert expo["body"] == "Light layers • Tip: Roll sleeves"
            assert expo["data"] == {
                "outfit_id": expo_sent["outfit_id"],
                "suggestion_id": expo_sent["suggestion_id"],
                "screen": "history",
            }
            assert (
                chat["text"]
                == "Good morning, Nightly journey! Here's your outfit suggestion for today:"
            )
            [attachment] = chat["attachments"]
            assert attachment["title"] == "Today's Outfit: Casual | 12°C sunny"
            assert attachment["title_link"].endswith(f"/dashboard/outfits/{chat_sent['outfit_id']}")
            assert "Light layers" in attachment["text"]
            mail_rows = httpx.get(f"{notification_stub}/mail", timeout=30, trust_env=False).json()
            [mail] = [
                Parser(policy=default).parsestr(row)
                for row in mail_rows
                if "nightly-scheduled@example.com" in row
            ]
            assert mail["Subject"] == "Tomorrow's Outfit: Casual"
            html = mail.get_body(preferencelist=("html",)).get_content()
            assert "Tomorrow's Outfit: Casual" in html and "13°C, sunny (forecast)" in html
        finally:
            request(client, "DELETE", f"/notifications/schedules/{schedule['id']}")
            request(client, "DELETE", f"/notifications/settings/{setting['id']}")
            for entry, other_schedule, other_setting in zip(
                channels, other_schedules, channel_settings, strict=True
            ):
                other = entry[0]
                request(other, "DELETE", f"/notifications/schedules/{other_schedule['id']}")
                request(other, "DELETE", f"/notifications/settings/{other_setting['id']}")
            httpx.post(
                f"{notification_stub}/reply",
                json={"content": "{}", "failures": 0},
                timeout=30,
                trust_env=False,
            ).raise_for_status()


@pytest.mark.local_only
def test_family_shares_a_worn_outfit(server):
    with new_account(server, "account_family_owner") as owner:
        with new_account(server, "account_family_member") as member:
            family = request(owner, "POST", "/families", expected=201, json={"name": "Home"})
            joined = request(
                member, "POST", "/families/join", json={"invite_code": family["invite_code"]}
            )
            assert joined["family_id"] == family["id"]
            pieces, outfit = create_outfit(owner)
            wear(owner, outfit, day_before(owner, 1))
            owner_id = request(owner, "GET", "/users/me")["id"]
            feed = request(member, "GET", f"/families/members/{owner_id}/wears")
            assert feed["total"] == 1
            assert feed["entries"][0]["outfit_id"] == outfit["id"]
            assert {item["id"] for item in feed["entries"][0]["items"]} == {
                piece["id"] for piece in pieces
            }
            request(member, "POST", "/families/me/leave")
