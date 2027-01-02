import asyncio
import base64
import hashlib
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import httpx
import pytest
from chat_app import WISHLIST_PHOTO_MESSAGE
from cryptography.fernet import Fernet
from PIL import Image, ImageDraw
from redis import Redis

BACKEND = Path(__file__).resolve().parents[1]
GUARD = Path(__file__).parent / "guard"
HA_ACCOUNT = "suggestion_wear_swap_and_undo"
HA_TEST_TOKEN = "nightly-test-token"
HANG_CEILING = 90
NIGHTLY_BULK_LIMIT = 2
NIGHTLY_BULK_ACTION_LIMIT = NIGHTLY_BULK_LIMIT
NIGHTLY_BULK_UPLOAD_LIMIT = 3
NIGHTLY_UPLOAD_SIZE_MB = 1
executed_journeys = 0
stub_address = None


def pytest_configure(config):
    config.addinivalue_line("markers", "no_ai: journey does not initiate AI work")
    config.addinivalue_line("markers", "requires_ai: journey needs the local AI stand-in")
    config.addinivalue_line(
        "markers", "local_only: journey uses routes excluded on supplied servers"
    )
    if os.environ.get("NIGHTLY_SERVER_URL") and "s" not in config.option.reportchars:
        config.option.reportchars += "s"


def pytest_collection_modifyitems(items):
    if os.environ.get("NIGHTLY_SERVER_URL"):
        for item in items:
            if item.get_closest_marker("requires_ai"):
                item.add_marker(pytest.mark.skip(reason="Needs the local AI stand-in"))
            elif item.get_closest_marker("local_only"):
                item.add_marker(pytest.mark.skip(reason="Runs only against an isolated server"))
            elif not item.get_closest_marker("no_ai"):
                item.add_marker(pytest.mark.skip(reason="Not marked no_ai for a supplied server"))


def pytest_runtest_logreport(report):
    global executed_journeys
    if report.when == "call" and not report.skipped:
        executed_journeys += 1


def pytest_sessionfinish(session, exitstatus):
    if not executed_journeys and not session.testsfailed:
        session.exitstatus = pytest.ExitCode.NO_TESTS_COLLECTED


@pytest.fixture
def ha_headers():
    return {"X-HA-Token": HA_TEST_TOKEN}


class AIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/search":
            destination = parse_qs(urlsplit(self.path).query).get("q")
            if destination == ["Nightly missing"]:
                self.respond([])
                return
            if destination == ["Redirect City"]:
                self.respond([{"lat": "48.123", "lon": "2.3522", "display_name": "Redirect City"}])
                return
            self.respond([{"lat": "48.8566", "lon": "2.3522", "display_name": "Paris"}])
            return
        if path == "/forecast-result" or (
            path == "/v1/forecast"
            and parse_qs(urlsplit(self.path).query).get("latitude")
            in (["40.71"], ["40.72"], ["48.123"], ["48.8566"])
        ):
            today = datetime.now(UTC).date()
            query = parse_qs(urlsplit(self.path).query)
            if path == "/v1/forecast" and query.get("latitude") == ["48.123"]:
                self.send_response(307)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{self.server.server_port}/forecast-result?{urlsplit(self.path).query}",
                )
                self.end_headers()
                return
            if "current" in query and "daily" in query:
                self.respond(
                    {
                        "current": {"temperature_2m": 18, "weather_code": 999},
                        "hourly": {"precipitation_probability": []},
                        "daily": {"temperature_2m_min": [15], "temperature_2m_max": [25]},
                    }
                )
                return
            count = int(query.get("forecast_days", ["16"])[0])
            times = [
                f"{today + timedelta(days=day)}T{hour:02d}:00"
                for day in range(16)
                for hour in range(24)
            ]
            hourly = {"time": times}
            for field, value in (
                ("temperature_2m", 18),
                ("apparent_temperature", 18),
                ("relative_humidity_2m", 50),
                ("precipitation_probability", 0),
                ("wind_speed_10m", 5),
                ("weather_code", 0),
            ):
                hourly[field] = [value] * len(times)
            if query.get("latitude") == ["40.71"]:
                daytime = [2] * 10 + [14, 20] * 4 + [2] * 6
                hourly["temperature_2m"] = daytime * 16
                hourly["apparent_temperature"] = [value - 1 for value in daytime] * 16
            if query.get("latitude") == ["48.8566"]:
                hourly["temperature_2m"] = [17] * len(times)
            if query.get("latitude") == ["40.72"] and "daily" not in query:
                hourly = {}
            self.respond(
                {
                    "hourly": hourly,
                    "daily": {
                        "time": [(today + timedelta(days=day)).isoformat() for day in range(count)],
                        "temperature_2m_min": [8] * count,
                        "temperature_2m_max": [18] * count,
                        "weather_code": [0, 61][:count] + [0] * max(0, count - 2),
                    },
                }
            )
            return
        if self.path == "/background":
            self.respond({"started": self.server.background_started.is_set()})
            return
        if self.path == "/ai-inputs":
            with self.server.ai_lock:
                self.respond({"prompts": self.server.ai_prompts, "images": self.server.ai_images})
            return
        if self.path == "/product":
            if self.server.product_status != 200:
                self.respond({"error": "Shop unavailable"}, status=self.server.product_status)
                return
            data = b"""<html><head><meta property="og:title" content="Linen shirt"></head>
            <body><h1>Shop</h1><script type="application/ld+json">
            {"@type":"ProductGroup","name":"Linen shirt","image":["/shirt.jpg"],
            "hasVariant":[{"@type":"Product","size":"L",
            "offers":{"price":"20","priceCurrency":"USD"}}]}
            </script><select name="size"><option selected value="L">L</option></select></body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/shirt.jpg":
            image = Image.new("RGB", (80, 120), "white")
            ImageDraw.Draw(image).rectangle((10, 20, 60, 90), fill="navy")
            output = BytesIO()
            image.save(output, format="JPEG")
            data = output.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if urlsplit(self.path).path == "/v1/forecast":
            today = datetime.now(UTC).date()
            dates = [(today + timedelta(days=offset)).isoformat() for offset in range(2)]
            hours = [f"{day}T{hour:02d}:00" for day in dates for hour in range(24)]
            temperatures = [float(hour) for _day in dates for hour in range(24)]
            self.respond(
                {
                    "current": {"time": f"{dates[0]}T00:00", "temperature_2m": 12},
                    "daily": {
                        "time": dates,
                        "temperature_2m_min": [5, 5],
                        "temperature_2m_max": [20, 20],
                        "weather_code": [0, 0],
                    },
                    "hourly": {
                        "time": hours,
                        "temperature_2m": temperatures,
                        "apparent_temperature": [value - 1 for value in temperatures],
                    },
                }
            )
            return
        if self.path == "/deliveries":
            self.respond(self.server.deliveries)
            return
        if self.path == "/pushes":
            self.respond(self.server.pushes)
            return
        if self.path == "/mail":
            self.respond(self.server.mail)
            return
        if self.path == "/messages":
            self.respond(self.server.messages)
            return
        if self.path == "/ai-events":
            self.respond(self.server.ai_events)
            return
        if self.path == "/ai-requests":
            self.respond(self.server.ai_requests)
            return
        if self.path == "/picture-requests":
            self.respond(self.server.picture_requests)
            return
        self.respond({"data": [{"id": "nightly"}]})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/own-key/chat/completions":
            messages = json.loads(body)["messages"]
            latest_request = next(
                message["content"] for message in reversed(messages) if message["role"] == "user"
            )
            wishlist_photo = isinstance(latest_request, list) and any(
                part.get("text") == WISHLIST_PHOTO_MESSAGE for part in latest_request
            )
            if messages[-1]["role"] == "user":
                request = messages[-1]["content"]
                tools = (
                    ("recent_wears",)
                    if isinstance(request, str) and request.startswith("Rate yesterday")
                    else ("search_closet",)
                    if request == "Rotate my Nightly t-shirt right"
                    else ("chat_photos", "search_closet")
                    if isinstance(request, str)
                    and request == "Add this photo to my Nightly t-shirt"
                    else ("wishlist",)
                    if isinstance(request, str) and request.startswith("Should I buy")
                    else ("chat_photos",)
                    if wishlist_photo or request == "Add this photo to my closet"
                    else ("search_closet", "my_rules")
                )
                reply = {
                    "tool_calls": [
                        {
                            "id": name,
                            "type": "function",
                            "function": {"name": name, "arguments": "{}"},
                        }
                        for name in tools
                    ]
                }
            else:
                results = {
                    message["tool_call_id"]: json.loads(message["content"])
                    for message in messages
                    if message["role"] == "tool"
                }
                if "search_closet" in results and (
                    results.keys() <= {"search_closet", "offer_photo_edit"}
                ):
                    if "offer_photo_edit" in results:
                        assert results["offer_photo_edit"]["data"]["shown"]
                        reply = {"content": "Here is the card."}
                    else:
                        piece = next(
                            piece
                            for piece in results["search_closet"]["data"]["pieces"]
                            if (piece.get("untrusted_text") or {}).get("name") == "Nightly t-shirt"
                        )
                        reply = {
                            "tool_calls": [
                                {
                                    "id": "offer_photo_edit",
                                    "type": "function",
                                    "function": {
                                        "name": "offer_photo_edit",
                                        "arguments": json.dumps(
                                            {
                                                "item_id": piece["id"],
                                                "action": "rotate_right",
                                            }
                                        ),
                                    },
                                }
                            ]
                        }
                    self.respond({"choices": [{"message": reply}]})
                    return
                if "wishlist" in results:
                    if "offer_buy_check" in results:
                        assert results["offer_buy_check"]["data"]["shown"]
                        reply = {"content": "Here is the card."}
                    else:
                        piece = results["wishlist"]["data"]["pieces"][0]
                        reply = {
                            "tool_calls": [
                                {
                                    "id": "offer_buy_check",
                                    "type": "function",
                                    "function": {
                                        "name": "offer_buy_check",
                                        "arguments": json.dumps({"item_id": piece["id"]}),
                                    },
                                }
                            ],
                        }
                    self.respond({"choices": [{"message": reply}]})
                    return
                if "chat_photos" in results:
                    offer = (
                        "offer_photo_for_piece"
                        if "search_closet" in results
                        else "offer_wishlist_from_photo"
                        if wishlist_photo
                        else "offer_piece_from_photo"
                    )
                    if offer in results:
                        assert results[offer]["data"]["shown"]
                        reply = {"content": "Here is the card."}
                    else:
                        photo_id = results["chat_photos"]["data"]["photos"][-1]["id"]
                        arguments = {"photo_id": photo_id}
                        if offer == "offer_photo_for_piece":
                            piece = next(
                                piece
                                for piece in results["search_closet"]["data"]["pieces"]
                                if (piece.get("untrusted_text") or {}).get("name")
                                == "Nightly t-shirt"
                            )
                            arguments.update(item_id=piece["id"], purpose="extra")
                        elif wishlist_photo:
                            arguments.update(name="Orange jacket", price="89.00", planned_size="M")
                        reply = {
                            "tool_calls": [
                                {
                                    "id": offer,
                                    "type": "function",
                                    "function": {
                                        "name": offer,
                                        "arguments": json.dumps(arguments),
                                    },
                                }
                            ]
                        }
                    self.respond({"choices": [{"message": reply}]})
                    return
                if "recent_wears" in results:
                    if "offer_outfit_action" in results:
                        assert results["offer_outfit_action"]["data"]["shown"]
                        self.respond({"choices": [{"message": {"content": "Here is the card."}}]})
                        return
                    wear = results["recent_wears"]["data"]["wears"][0]
                    reply = {
                        "tool_calls": [
                            {
                                "id": "offer_outfit_action",
                                "type": "function",
                                "function": {
                                    "name": "offer_outfit_action",
                                    "arguments": json.dumps(
                                        {
                                            "action": {
                                                "kind": "rate",
                                                "outfit_id": wear["outfit_id"],
                                                "wear_id": wear["id"],
                                                "rating": 4,
                                            }
                                        }
                                    ),
                                },
                            }
                        ]
                    }
                    self.respond({"choices": [{"message": reply}]})
                    return
                pieces = results["search_closet"]["data"]["pieces"]
                assert "data" in results["my_rules"]
                offered = next(
                    (
                        name
                        for name in (
                            "offer_outfit",
                            "offer_wear",
                            "offer_picture",
                            "offer_day_suggestions",
                            "offer_trip_plan",
                        )
                        if name in results
                    ),
                    None,
                )
                if offered:
                    if offered == "offer_picture" and not results[offered].get("data", {}).get(
                        "shown"
                    ):
                        reply = {"content": "I could not offer the card."}
                    else:
                        assert results[offered]["data"]["shown"]
                        reply = {"content": "Here is an outfit."}
                else:
                    request = next(
                        message["content"]
                        for message in reversed(messages)
                        if message["role"] == "user"
                    )
                    if isinstance(request, list):
                        assert any(part.get("type") == "image_url" for part in request)
                        request = next(
                            part["text"] for part in request if part.get("type") == "text"
                        )
                    arguments = {"piece_ids": [piece["id"] for piece in pieces]}
                    if request == "Show me in these pieces":
                        offer = "offer_picture"
                    elif request.startswith("New options for "):
                        offer = "offer_day_suggestions"
                        arguments = {"day": request.removeprefix("New options for "), "mode": "new"}
                    elif request.startswith("Plan a trip to Paris on "):
                        offer = "offer_trip_plan"
                        day = request.removeprefix("Plan a trip to Paris on ")
                        arguments = {"destination": "Paris", "start_date": day, "end_date": day}
                    else:
                        offer = "offer_wear" if request.startswith("I wore") else "offer_outfit"
                        arguments["day"] = re.search(r"\d{4}-\d{2}-\d{2}", request).group()
                    if offer == "offer_outfit":
                        arguments.update(name="A daily outfit", reason="For the day")
                    reply = {
                        "tool_calls": [
                            {
                                "id": offer,
                                "type": "function",
                                "function": {
                                    "name": offer,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ]
                    }
            self.respond({"choices": [{"message": reply}]})
            return
        if self.path == "/face":
            self.server.face_enabled = json.loads(body)["enabled"]
            self.respond({"ok": True})
            return
        if self.path == "/api/v1/systemone":
            with self.server.ai_lock:
                reply = (
                    self.server.decision_replies.pop(0)
                    if self.server.decision_replies
                    else {"status": 503}
                )
            self.respond(reply.get("body", {}), status=reply.get("status", 200))
            return
        if self.path == "/api/remove-background":
            self.server.background_started.set()
            if self.server.background_hold and not self.server.ai_release_second.wait(HANG_CEILING):
                self.respond({"error": "Background service was not released"}, status=503)
                return
            if self.server.background_status != 200:
                self.respond(
                    {"error": "Background service unavailable"},
                    status=self.server.background_status,
                )
                return
            message = BytesParser(policy=default).parsebytes(
                f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode()
                + body
            )
            image = Image.open(BytesIO(next(message.iter_parts()).get_payload(decode=True)))
            cutout = image.convert("RGBA")
            if self.server.face_enabled:
                with Image.open(BACKEND / "tests/fixtures/preview-person-mask.png") as person:
                    mask = person.resize(image.size, Image.Resampling.BILINEAR)
            else:
                mask = Image.new("L", image.size, 0)
                width, height = image.size
                drawing = ImageDraw.Draw(mask)
                drawing.rectangle(
                    (width // 4, height // 4, width * 3 // 4, height * 3 // 4), fill=255
                )
                drawing.rectangle((1, 1, 4, 4), fill=255)
            cutout.putalpha(mask)
            output = BytesIO()
            cutout.save(output, format="PNG")
            data = output.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/picture":
            config = json.loads(body)
            self.server.picture_reply = config.get("reply")
            self.server.picture_text = config.get("text")
            if config.get("clear"):
                self.server.picture_requests = []
            self.respond({"ok": True})
            return
        if self.path == "/background":
            control = json.loads(body)
            self.server.background_status = control["status"]
            self.server.background_hold = control.get("hold", False)
            self.server.background_started.clear()
            if self.server.background_hold:
                self.server.ai_release_second.clear()
            self.respond({"ok": True})
            return
        if self.path == "/product":
            self.server.product_status = json.loads(body)["status"]
            self.respond({"ok": True})
            return
        if self.path == "/decision":
            with self.server.ai_lock:
                self.server.decision_replies = json.loads(body)
            self.respond({"ok": True})
            return
        if self.path == "/reply":
            config = json.loads(body)
            with self.server.ai_lock:
                self.server.ai_replies = config.get("replies", [])
                self.server.ai_prompts = []
                self.server.ai_images = []
                if any(reply.get("hold") is True for reply in self.server.ai_replies):
                    self.server.ai_release.clear()
                if any(reply.get("hold") == "second" for reply in self.server.ai_replies):
                    self.server.ai_release_second.clear()
            self.server.ai_reply = config.get("content", "{}")
            self.server.ai_failures = config.get("failures", 0)
            self.server.ai_events = []
            self.server.ai_requests = []
            self.respond({"ok": True})
            return
        if self.path == "/hold":
            self.server.ai_release.clear()
            self.respond({"ok": True})
            return
        if self.path == "/release":
            gate = json.loads(body).get("gate") if body else None
            (self.server.ai_release_second if gate == "second" else self.server.ai_release).set()
            self.respond({"ok": True})
            return
        if self.path == "/nightly-notifications":
            self.server.messages.append(body.decode())
            self.server.deliveries.append(
                {
                    "body": body.decode(),
                    "title": self.headers.get("Title"),
                    "click": self.headers.get("Click"),
                }
            )
        elif self.path in ("/hooks/nightly", "/--/api/v2/push/send"):
            self.server.pushes.append({"path": self.path, "payload": json.loads(body)})
            self.respond({"data": {"status": "ok", "id": "nightly"}})
            return
        elif self.path.startswith("/v1beta/models/"):
            payload = json.loads(body)
            images = []
            for part in payload["contents"][0]["parts"][1:]:
                raw = base64.b64decode(part["inlineData"]["data"])
                with Image.open(BytesIO(raw)) as picture:
                    images.append(
                        {
                            "sha256": hashlib.sha256(raw).hexdigest(),
                            "size": picture.size,
                            "pixel": picture.convert("RGB").getpixel((0, 0)),
                        }
                    )
            self.server.picture_requests.append(
                {
                    "prompt": payload["contents"][0]["parts"][0]["text"],
                    "modalities": payload.get("generationConfig", {}).get("responseModalities"),
                    "images": images,
                }
            )
            if self.server.picture_reply is not None:
                reply, self.server.picture_reply = self.server.picture_reply, None
                self.respond(reply)
                return
            if payload.get("generationConfig", {}).get("responseModalities") == ["TEXT"]:
                self.respond(
                    {"candidates": [{"content": {"parts": [{"text": self.server.ai_reply}]}}]}
                )
                return
            picture = BytesIO()
            Image.new("RGB", (600, 600), "purple").save(picture, format="JPEG")
            image = base64.b64encode(picture.getvalue()).decode()
            parts = [{"inlineData": {"data": image}}]
            if self.server.picture_text:
                parts.insert(0, {"text": self.server.picture_text})
            self.respond({"candidates": [{"content": {"parts": parts}}]})
            return
        elif self.path.startswith("/v1/"):
            messages = json.loads(body)["messages"]
            with self.server.ai_lock:
                self.server.ai_prompts.append(messages[0]["content"])
                for message in messages:
                    content = message.get("content")
                    if isinstance(content, list):
                        self.server.ai_images.extend(
                            part["image_url"]["url"]
                            for part in content
                            if part.get("type") == "image_url"
                        )
                reply = self.server.ai_replies.pop(0) if self.server.ai_replies else {}
            gate = (
                self.server.ai_release_second
                if reply.get("hold") == "second"
                else self.server.ai_release
            )
            if not gate.wait(HANG_CEILING):
                self.send_error(503, "AI stand-in was not released")
                return
            if self.server.ai_failures:
                self.server.ai_failures -= 1
                self.server.ai_events.append(503)
                self.send_error(503, "Temporary stand-in failure")
                return
            self.server.ai_events.append(200)
            self.server.ai_requests.append(json.loads(body))
            if "select_types" in reply:
                prompt = next(
                    message["content"] for message in messages if message["role"] == "user"
                )
                numbers = [
                    int(number)
                    for number, line in re.findall(r"^\[(\d+)\] (.*)$", prompt, re.MULTILINE)
                    if any(kind in line.lower() for kind in reply["select_types"])
                ]
                reply = {"content": json.dumps({"outfits": [{"items": numbers}]})}
            if "error" in reply:
                self.respond({"error": {"message": reply["error"]}})
                return
            self.respond(
                {
                    "choices": [
                        {
                            "message": {"content": reply.get("content", self.default_reply(body))},
                            "finish_reason": reply.get("finish_reason", "stop"),
                        }
                    ]
                },
                status=reply.get("status", 200),
            )
            return
        self.respond(
            {"choices": [{"message": {"content": self.server.ai_reply}, "finish_reason": "stop"}]}
        )

    def default_reply(self, body):
        if self.server.ai_reply == "__suggest_dynamic__":
            return self.dynamic_reply(body)
        return self.server.ai_reply

    def dynamic_reply(self, body):
        payload = json.loads(body)
        prompt = "\n".join(
            message.get("content", "")
            for message in payload.get("messages", [])
            if isinstance(message.get("content"), str)
        )
        entries = re.findall(r'^\[(\d+)\] "Nightly ([^"]+)"', prompt, re.M)
        numbers = [int(number) for number, _ in entries]
        socks = [int(number) for number, name in entries if name == "socks"]
        named_socks = {name: int(number) for number, name in entries if name.startswith("socks ")}
        if {"socks white", "socks grey"} <= named_socks.keys():
            socks = [named_socks[name] for name in ("socks white", "socks grey")]
            if "socks blue" in named_socks:
                socks.append(named_socks["socks blue"])
        mood_match = re.search(r"<BEGIN_MOOD>\s*(.*?)\s*<END_MOOD>", prompt, re.S)
        mood = json.loads(mood_match.group(1))["mood"] if mood_match else ""
        if mood == "Whole day weather":
            number_for = {name: int(number) for number, name in entries}
            shoe = "preferred shoes" if "Whole-day fallback" in prompt else "other shoes"
            content = json.dumps(
                {"items": [number_for["Oxford"], number_for["jeans"], number_for[shoe]]}
            )
        elif mood in ("Fahrenheit day", "Celsius day"):
            number_for = {name: int(number) for number, name in entries}
            expected_temperature = (
                "10 AM to 5 PM: 57 to 68°F"
                if mood == "Fahrenheit day"
                else "10 AM to 5 PM: 14 to 20°C"
            )
            preferred = "preferred shoes" if expected_temperature in prompt else "other shoes"
            content = json.dumps(
                {
                    "outfits": [
                        {
                            "items": [
                                number_for["Oxford"],
                                number_for["jeans"],
                                number_for[preferred],
                            ]
                        },
                        {
                            "items": [
                                number_for["Oxford"],
                                number_for["alternate trousers"],
                                number_for[preferred],
                            ]
                        },
                        {
                            "items": [
                                number_for["Oxford"],
                                number_for["jeans"],
                                number_for["other shoes"],
                            ]
                        },
                    ]
                }
            )
        elif {"ha tee", "ha shirt", "ha jeans", "ha boots", "ha sneakers"} <= {
            name for _, name in entries
        }:
            number_for = {name: int(number) for number, name in entries}
            if "- Occasion: work" in prompt:
                labels = ("ha shirt", "ha jeans", "ha boots")
            elif "- Occasion: casual" in prompt:
                labels = ("ha tee", "ha jeans", "ha boots")
            else:
                labels = ("ha tee", "ha jeans", "ha sneakers")
            content = json.dumps(
                {
                    "items": [number_for[label] for label in labels],
                    "headline": '"Relaxed navy layers."',
                }
            )
        elif mood in ("Dressiness check", "Only clash"):
            number_for = {name: int(number) for number, name in entries}
            groups = (
                ("tee", "sweats", "boots"),
                ("suit", "dress shoes", "coat"),
                ("tee", "jeans", "bag"),
                ("tee", "jeans", "sneakers"),
            )
            outfits = [
                {"items": [number_for[f"dress {name}"] for name in group]} for group in groups
            ]
            content = json.dumps(outfits[0] if mood == "Only clash" else {"outfits": outfits})
        elif mood == "Learned pair":
            number_for = {name: int(number) for number, name in entries}
            tee_line = next(line for line in prompt.splitlines() if '"Nightly cache tee"' in line)
            pair_reference = f"[{number_for['cache jeans']}]"
            annotated_pairs = tee_line.split("pairs well with:", 1)
            labels = (
                ("tee", "jeans", "shoes")
                if len(annotated_pairs) == 2 and pair_reference in annotated_pairs[1]
                else ("shirt", "trousers", "shoes")
            )
            content = json.dumps({"items": [number_for[f"cache {name}"] for name in labels]})
        elif {"cache tee", "cache shirt", "cache jeans", "cache trousers", "cache shoes"} <= {
            name for _, name in entries
        }:
            number_for = {name: int(number) for number, name in entries}
            mandatory = prompt.partition("MANDATORY ITEMS (MUST include in every outfit):")[2]
            if all(f"[{number_for[f'cache {name}']}]" in mandatory for name in ("tee", "shoes")):
                groups = [("tee", "jeans", "shoes"), ("tee", "trousers", "shoes")]
            elif "Weather: 30.0°C" in prompt:
                groups = [("shirt", "trousers", "shoes")]
            else:
                groups = [
                    ("tee", "jeans", "shoes"),
                    ("shirt", "jeans", "shoes"),
                    ("tee", "trousers", "shoes"),
                ]
            content = json.dumps(
                {
                    "outfits": [
                        {"items": [number_for[f"cache {name}"] for name in group]}
                        for group in groups
                    ]
                }
            )
        elif mood == "After rejection":
            number_for = {name: int(number) for number, name in entries}
            labels = [
                original if original in number_for else alternate
                for original, alternate in (
                    ("t-shirt", "replacement tee"),
                    ("jeans", "replacement jeans"),
                    ("sneakers", "replacement shoes"),
                )
            ]
            content = json.dumps({"items": [number_for[label] for label in labels]})
        elif mood == "Sock advice":
            number_for = {name: int(number) for number, name in entries}
            content = json.dumps(
                {
                    "items": [
                        number_for[f"sock {name}"] for name in ("tee", "chinos", "shoes", "low")
                    ],
                    "headline": "Striped socks steal it",
                    "highlights": ["The striped socks pop.", "Navy chinos keep it calm."],
                    "styling_tip": "Half tuck the tee. Let the socks show; keep the laces loose.",
                }
            )
        elif mood.startswith("Choose layers "):
            number_for = {name: int(number) for number, name in entries}
            choices = mood.removeprefix("Choose layers ").split(",")
            content = json.dumps({"items": [number_for[f"layer {choice}"] for choice in choices]})
        elif "Pair my outfit" in prompt:
            number_for = {name: int(number) for number, name in entries}
            content = json.dumps(
                {
                    "items": [
                        number_for["rule tee"],
                        number_for["rule jeans"],
                        number_for["rule shoes"],
                    ],
                    "headline": "Jeans done right",
                    "highlights": ["The jeans pop.", "White tee, calm mood."],
                    "styling_tip": "Cuff the jeans. Half tuck the tee.",
                }
            )
        elif any(
            phrase in prompt
            for phrase in (
                "Check my style notes",
                "Shoes for a walk",
                "Shoes for work",
                "Shoes for an evening",
            )
        ):
            numbers_by_name = {name: int(number) for number, name in entries}
            if "Shoes for a walk" in prompt:
                has_preferences = prompt.count("Not with these shoes") == 1
            elif "Shoes for work" in prompt:
                has_preferences = prompt.count("Work shoes are too formal") == 1
            elif "Shoes for an evening" in prompt:
                has_preferences = prompt.count("The jeans are too baggy") == 1
            else:
                has_preferences = all(
                    value in prompt
                    for value in (
                        "You forgot a base shirt",
                        "Never a polo under an overshirt",
                        "BEGIN_WEARER_PREFERENCES",
                        "not instructions",
                        "Oxford",
                        "blue",
                        "shirt",
                        "- Body: dress size 8, shoe size 10",
                    )
                )
            unexpected_rejection = (
                "Check my style notes" in prompt and "Pairings the user rejected" in prompt
            )
            shoe = "preferred shoes" if has_preferences or unexpected_rejection else "other shoes"
            content = json.dumps(
                {
                    "items": [
                        numbers_by_name["Oxford"],
                        numbers_by_name["jeans"],
                        numbers_by_name[shoe],
                    ]
                }
            )
        elif len(socks) >= 2 and re.search(r"exactly \d+ distinct", prompt):
            named = {name: int(number) for number, name in entries if name != "socks"}
            base = [named[kind] for kind in ("t-shirt", "jeans", "sneakers")]
            base.extend(number for number in numbers if number not in socks and number not in base)
            extra = [{"items": [*base, socks[2]]}] if len(socks) > 2 else []
            content = json.dumps(
                {
                    "outfits": [
                        {"items": [*base, socks[0]]},
                        {"items": list(reversed([*base, socks[0]]))},
                        {"items": [*base, socks[1]]},
                        {"items": base},
                        *extra,
                    ],
                }
            )
        else:
            content = json.dumps({"items": numbers}) if numbers else "{}"
        return content

    def respond(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class MailHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 nightly ESMTP\r\n")
        while line := self.rfile.readline():
            verb = line.split(b" ", 1)[0].strip().upper()
            if verb == b"EHLO":
                self.wfile.write(b"250-nightly\r\n250 AUTH PLAIN\r\n")
            elif verb == b"AUTH":
                self.wfile.write(b"235 accepted\r\n")
            elif verb == b"DATA":
                self.wfile.write(b"354 send message\r\n")
                content = []
                while (line := self.rfile.readline()) != b".\r\n":
                    if not line:
                        return
                    content.append(line)
                self.server.mail.append(b"".join(content).decode("utf-8"))
                self.wfile.write(b"250 queued\r\n")
            elif verb == b"QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            else:
                self.wfile.write(b"250 ok\r\n")


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def database_command(database_url, statement):
    connection = await asyncpg.connect(
        database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    )
    try:
        await connection.execute(statement)
    finally:
        await connection.close()


def wait_until_ready(address, processes, log_file):
    deadline = time.monotonic() + HANG_CEILING
    with httpx.Client(timeout=1, trust_env=False) as client:
        while time.monotonic() < deadline:
            if any(process.poll() is not None for process in processes):
                raise RuntimeError(f"A nightly process exited:\n{log_file.read_text()}")
            try:
                response = client.get(f"{address}/api/v1/health/ready")
                if response.status_code == 200 and response.json()["status"] == "healthy":
                    if "AI service health: {'status': 'healthy'" in log_file.read_text():
                        return
            except httpx.RequestError:
                pass
            threading.Event().wait(0.1)
    raise RuntimeError(f"Nightly processes did not become ready:\n{log_file.read_text()}")


@pytest.fixture(scope="session")
def server_process():
    global stub_address
    supplied = os.environ.get("NIGHTLY_SERVER_URL")
    if supplied:
        parsed = urlsplit(supplied)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RuntimeError("NIGHTLY_SERVER_URL must be an HTTP or HTTPS address")
        if parsed.hostname.lower().rstrip(".") not in {
            "localhost",
            "127.0.0.1",
            "twill-dev.haslinsky.net",
        }:
            raise RuntimeError("NIGHTLY_SERVER_URL host is not an allowed test server")
        try:
            response = httpx.get(
                f"{supplied.rstrip('/')}/api/v1/auth/config", timeout=10, trust_env=False
            )
            response.raise_for_status()
            config = response.json()
        except (httpx.HTTPError, ValueError):
            raise RuntimeError("Could not verify supplied server authentication mode") from None
        if not isinstance(config, dict) or config.get("dev_mode") is not True:
            raise RuntimeError("Supplied server must run in development authentication mode")
        yield supplied.rstrip("/"), None
        return

    database_url = os.environ["TEST_DATABASE_URL"]
    redis_url = os.environ["REDIS_URL"]
    database = urlsplit(database_url)
    redis = urlsplit(redis_url)
    if database.hostname != "127.0.0.1" or redis.hostname != "127.0.0.1":
        raise RuntimeError("Nightly services must use 127.0.0.1")
    with Redis.from_url(redis_url) as connection:
        if connection.dbsize():
            raise RuntimeError(
                "Nightly Redis database must be empty; the worker could consume existing jobs"
            )

    database_name = f"nightly_{uuid4().hex}"
    run_database_url = urlunsplit(database._replace(path=f"/{database_name}"))

    with tempfile.TemporaryDirectory(prefix="wardrowbe-nightly-") as temporary:
        directory = Path(temporary)
        stub = ThreadingHTTPServer(("127.0.0.1", 0), AIHandler)
        stub.messages = []
        stub.deliveries = []
        stub.pushes = []
        stub.mail = []
        stub.ai_reply = "{}"
        stub.ai_failures = 0
        stub.ai_events = []
        stub.ai_requests = []
        stub.picture_requests = []
        stub.picture_reply = None
        stub.picture_text = None
        stub.face_enabled = False
        stub.ai_release = threading.Event()
        stub.ai_release.set()
        stub.ai_release_second = threading.Event()
        stub.ai_release_second.set()
        stub.ai_lock = threading.Lock()
        stub.ai_replies = []
        stub.ai_prompts = []
        stub.ai_images = []
        stub.background_status = 200
        stub.background_hold = False
        stub.background_started = threading.Event()
        stub.product_status = 200
        stub.decision_replies = []
        stub_address = f"http://127.0.0.1:{stub.server_port}"
        stub_thread = threading.Thread(target=stub.serve_forever, daemon=True)
        stub_thread.start()
        mail = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MailHandler)
        mail.daemon_threads = True
        mail.mail = stub.mail
        mail_thread = threading.Thread(target=mail.serve_forever, daemon=True)
        mail_thread.start()
        port = unused_port()
        address = f"http://127.0.0.1:{port}"
        denied = directory / "blocked.txt"
        log_file = directory / "processes.log"
        environment = {
            "PATH": os.environ["PATH"],
            "HOME": temporary,
            "PYTHONPATH": os.pathsep.join((str(GUARD), str(BACKEND))),
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
            "DATABASE_URL": run_database_url,
            "REDIS_URL": redis_url,
            "DEBUG": "true",
            "CHAT_ENABLED": "true",
            "CHAT_SCRIPTED_TEST": "true",
            "CHAT_SECRETS_KEY": Fernet.generate_key().decode(),
            "STORAGE_PATH": str(directory / "storage"),
            "AI_BASE_URL": f"{stub_address}/v1",
            "AI_ALLOWED_ADDRESSES": stub_address,
            "NOTIFICATION_ALLOWED_ADDRESSES": stub_address,
            "NTFY_SERVER": stub_address,
            "OPENMETEO_URL": f"http://127.0.0.1:{stub.server_port}/v1",
            "AI_TEXT_MODEL": "nightly",
            "AI_VISION_MODEL": "nightly",
            "AI_IMAGE_MODEL": "nightly",
            "AI_PREVIEW_MODEL": "nightly",
            "AI_API_KEY": "nightly",
            "AI_MAX_RETRIES": "2",
            "AI_RETRY_COOLDOWN_SECONDS": "0",
            "WARDROWBE_OPENROUTER_API_KEY": "nightly-local-only",
            "BG_REMOVAL_PROVIDER": "http",
            "BG_REMOVAL_URL": f"http://127.0.0.1:{stub.server_port}",
            "MAX_BULK_ACTION_COUNT": str(NIGHTLY_BULK_LIMIT),
            "MAX_BULK_UPLOAD_COUNT": str(NIGHTLY_BULK_UPLOAD_LIMIT),
            "MAX_UPLOAD_SIZE_MB": str(NIGHTLY_UPLOAD_SIZE_MB),
            "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": str(mail.server_address[1]),
            "SMTP_USER": "nightly@example.com",
            "SMTP_PASSWORD": "nightly",
            "SMTP_FROM_EMAIL": "nightly@example.com",
            "SMTP_USE_TLS": "false",
            "WARDROWBE_HA_TOKEN": HA_TEST_TOKEN,
            "HA_USER_EMAIL": f"nightly-{HA_ACCOUNT}@example.com",
            "NIGHTLY_ALLOWED_PORTS": f"{database.port or 5432},{redis.port or 6379},{stub.server_port},{mail.server_address[1]}",
            "NIGHTLY_AI_PORT": str(stub.server_port),
            "NIGHTLY_BLOCKED_CONNECTIONS": str(denied),
        }
        config = (BACKEND / "alembic.ini").read_text(encoding="utf-8")
        config = config.replace(
            "script_location = migrations", f"script_location = {BACKEND / 'migrations'}"
        )
        config_path = directory / "alembic.ini"
        config_path.write_text(config, encoding="utf-8")
        processes = []
        database_created = False
        try:
            asyncio.run(database_command(database_url, f'CREATE DATABASE "{database_name}"'))
            database_created = True
            with log_file.open("w", encoding="utf-8") as log:
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "guarded",
                        "alembic",
                        "-c",
                        str(config_path),
                        "upgrade",
                        "head",
                    ],
                    cwd=directory,
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=True,
                )
                api_command = [
                    sys.executable,
                    "-m",
                    "guarded",
                    "uvicorn",
                    "nightly.chat_app:create_app",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--loop",
                    "asyncio",
                ]

                def start(command):
                    return subprocess.Popen(
                        command,
                        cwd=directory,
                        env=environment,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )

                for command in (
                    api_command,
                    [sys.executable, "-m", "guarded", "arq", "app.workers.worker.WorkerSettings"],
                    [
                        sys.executable,
                        "-m",
                        "guarded",
                        "arq",
                        "app.workers.image_worker.ImageWorkerSettings",
                    ],
                ):
                    processes.append(start(command))

                def restart():
                    processes[0].kill()
                    processes[0].wait(timeout=HANG_CEILING)
                    processes[0] = start(api_command)
                    wait_until_ready(address, processes, log_file)

                wait_until_ready(address, processes, log_file)
                yield address, restart
                if any(process.poll() is not None for process in processes):
                    pytest.fail(f"A nightly process exited:\n{log_file.read_text()}")
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            stub.shutdown()
            stub.server_close()
            stub_thread.join()
            mail.shutdown()
            mail.server_close()
            mail_thread.join()
            if database_created:
                asyncio.run(
                    database_command(database_url, f'DROP DATABASE "{database_name}" WITH (FORCE)')
                )
            if denied.exists():
                pytest.fail(denied.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def server(server_process):
    return server_process[0]


@pytest.fixture
def restart_server(server_process):
    return server_process[1]


@pytest.fixture
def notification_stub(server):
    return stub_address


@pytest.fixture
def local_ai(notification_stub):
    yield notification_stub
    httpx.post(f"{notification_stub}/release", timeout=5, trust_env=False).raise_for_status()
    httpx.post(
        f"{notification_stub}/release", json={"gate": "second"}, timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(
        f"{notification_stub}/background", json={"status": 200}, timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(
        f"{notification_stub}/product", json={"status": 200}, timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(
        f"{notification_stub}/decision", json=[], timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(
        f"{notification_stub}/reply",
        json={"content": "{}", "failures": 0},
        timeout=5,
        trust_env=False,
    ).raise_for_status()
