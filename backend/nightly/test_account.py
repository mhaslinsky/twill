import time
from threading import Event

import httpx
import pytest
from conftest import HANG_CEILING
from test_journeys import add_piece, create_outfit, day_before, new_account, request, state, wear


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_edit_archive_restore_and_view_analytics(server):
    with new_account(server, "account_clothes") as client:
        initial = request(client, "GET", "/analytics")
        assert initial["wardrobe"]["total_wears"] == 0
        unwanted = add_piece(client, "hat")
        unwanted_path = f"/items/{unwanted['id']}"
        request(client, "DELETE", unwanted_path, expected=204)
        request(client, "GET", unwanted_path, expected=404)
        pieces, outfit = create_outfit(client)
        shirt = pieces[0]
        path = f"/items/{shirt['id']}"
        edited = request(client, "PATCH", path, json={"name": "Blue shirt", "brand": "Example"})
        assert (edited["name"], edited["brand"]) == ("Blue shirt", "Example")
        assert request(client, "POST", path + "/analyze")["status"] == "queued"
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
        wear(client, outfit, day_before(client, 1))
        assert request(client, "GET", "/analytics")["wardrobe"]["total_wears"] == 1
        wear(client, outfit, day_before(client, 2))
        assert request(client, "GET", "/analytics")["wardrobe"]["total_wears"] == 2
        archived = request(client, "POST", path + "/archive", json={"reason": "Does not fit"})
        assert archived["is_archived"] is True
        assert archived["archive_reason"] == "Does not fit"
        assert shirt["id"] not in [item["id"] for item in request(client, "GET", "/items")["items"]]
        restored = request(client, "POST", path + "/restore")
        assert restored["is_archived"] is False
        assert restored["archive_reason"] is None
        assert state(client, shirt)["name"] == "Blue shirt"


@pytest.mark.local_only
def test_update_preferences_and_reset(server):
    with new_account(server, "account_preferences") as client:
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
        assert original["suggest_underwear"] is False
        saved = request(
            client,
            "PATCH",
            path,
            json={"color_favorites": ["black", "navy"], "default_occasion": "smart-casual"},
        )
        assert saved["color_favorites"] == ["black", "navy"]
        assert saved["default_occasion"] == "smart-casual"
        request(client, "PATCH", path, json={"suggest_underwear": True})
        loaded = request(client, "GET", path)
        assert loaded["suggest_underwear"] is True
        assert loaded["color_favorites"] == ["black", "navy"]
        reset = request(client, "POST", path + "/reset")
        assert reset["suggest_underwear"] is False
        assert reset["color_favorites"] == []
        assert reset["default_occasion"] == "casual"


@pytest.mark.local_only
def test_manage_notification_schedule(server, notification_stub):
    with new_account(server, "account_notifications") as client:
        settings_path = "/notifications/settings"
        assert request(client, "GET", settings_path) == []
        setting = request(
            client,
            "POST",
            settings_path,
            expected=201,
            json={
                "channel": "ntfy",
                "config": {"server": notification_stub, "topic": "nightly-notifications"},
                "enabled": True,
                "priority": 1,
            },
        )
        setting_path = f"{settings_path}/{setting['id']}"
        assert setting["enabled"] is True
        assert request(client, "POST", setting_path + "/test")["success"] is True
        messages = httpx.get(f"{notification_stub}/messages", trust_env=False).json()
        assert "This is a test notification from Twill." in messages
        updated_setting = request(
            client, "PATCH", setting_path, json={"enabled": False, "priority": 5}
        )
        assert (updated_setting["enabled"], updated_setting["priority"]) == (False, 5)
        request(client, "DELETE", setting_path)
        assert request(client, "GET", settings_path) == []
        path = "/notifications/schedules"
        assert request(client, "GET", path) == []
        created = request(
            client,
            "POST",
            path,
            expected=201,
            json={"day_of_week": 0, "notification_time": "07:00", "occasion": "work"},
        )
        schedule_path = f"{path}/{created['id']}"
        assert (created["day_of_week"], created["notification_time"], created["occasion"]) == (
            0,
            "07:00",
            "work",
        )
        updated = request(
            client,
            "PATCH",
            schedule_path,
            json={
                "day_of_week": 2,
                "notification_time": "09:30",
                "occasion": "casual",
                "enabled": False,
                "notify_day_before": True,
            },
        )
        assert (updated["day_of_week"], updated["notification_time"], updated["enabled"]) == (
            2,
            "09:30",
            False,
        )
        assert (updated["occasion"], updated["notify_day_before"]) == ("casual", True)
        assert request(client, "GET", schedule_path)["day_of_week"] == 2
        request(client, "DELETE", schedule_path)
        assert request(client, "GET", path) == []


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
