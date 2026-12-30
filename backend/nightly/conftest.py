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
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import httpx
import pytest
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
                            "message": {"content": reply.get("content", self.server.ai_reply)},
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
def server():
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
        yield supplied.rstrip("/")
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
            "STORAGE_PATH": str(directory / "storage"),
            "AI_BASE_URL": f"http://127.0.0.1:{stub.server_port}/v1",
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
                for command in (
                    [
                        sys.executable,
                        "-m",
                        "guarded",
                        "uvicorn",
                        "app.main:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                        "--loop",
                        "asyncio",
                    ],
                    [sys.executable, "-m", "guarded", "arq", "app.workers.worker.WorkerSettings"],
                    [
                        sys.executable,
                        "-m",
                        "guarded",
                        "arq",
                        "app.workers.image_worker.ImageWorkerSettings",
                    ],
                ):
                    processes.append(
                        subprocess.Popen(
                            command,
                            cwd=directory,
                            env=environment,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                        )
                    )
                wait_until_ready(address, processes, log_file)
                yield address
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
