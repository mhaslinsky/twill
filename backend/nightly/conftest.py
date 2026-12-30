import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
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
NIGHTLY_BULK_ACTION_LIMIT = 2
NIGHTLY_BULK_UPLOAD_LIMIT = 3
NIGHTLY_UPLOAD_SIZE_MB = 1
executed_journeys = 0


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
    replies = []
    prompts = []
    images = []
    replies_lock = threading.Lock()
    release = threading.Event()
    release_second = threading.Event()
    background_status = 200
    background_hold = False
    background_started = threading.Event()
    product_status = 200
    decision_replies = []
    port = None

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == "/control/background":
            self.respond({"started": self.background_started.is_set()})
            return
        if self.path == "/control":
            with self.replies_lock:
                self.respond({"prompts": self.prompts, "images": self.images})
            return
        if self.path.startswith("/forecast?"):
            self.respond({"current": {"temperature_2m": 20, "apparent_temperature": 20}})
            return
        if self.path == "/product":
            if self.product_status != 200:
                self.respond({"error": "Shop unavailable"}, status=self.product_status)
                return
            html = b"""<html><head><meta property="og:title" content="Linen shirt"></head>
            <body><h1>Shop</h1><script type="application/ld+json">
            {"@type":"ProductGroup","name":"Linen shirt","image":["/shirt.jpg"],
            "hasVariant":[{"@type":"Product","size":"L",
            "offers":{"price":"20","priceCurrency":"USD"}}]}
            </script><select name="size"><option selected value="L">L</option></select></body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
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
        self.respond({"data": [{"id": "nightly"}]})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/api/v1/systemone":
            with self.replies_lock:
                reply = self.decision_replies.pop(0) if self.decision_replies else {"status": 503}
            self.respond(reply.get("body", {}), status=reply.get("status", 200))
            return
        if self.path == "/api/remove-background":
            self.background_started.set()
            if self.background_hold and not self.release_second.wait(timeout=90):
                self.respond({"error": "Background service was not released"}, status=503)
                return
            if self.background_status != 200:
                self.respond(
                    {"error": "Background service unavailable"}, status=self.background_status
                )
                return
            message = BytesParser(policy=default).parsebytes(
                f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode()
                + body
            )
            image = Image.open(BytesIO(next(message.iter_parts()).get_payload(decode=True)))
            cutout = image.convert("RGBA")
            mask = Image.new("L", image.size, 0)
            width, height = image.size
            drawing = ImageDraw.Draw(mask)
            drawing.rectangle((width // 4, height // 4, width * 3 // 4, height * 3 // 4), fill=255)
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
        if self.path == "/control/background":
            control = json.loads(body)
            AIHandler.background_status = control["status"]
            AIHandler.background_hold = control.get("hold", False)
            self.background_started.clear()
            if self.background_hold:
                self.release_second.clear()
            self.respond({"ok": True})
            return
        if self.path == "/control/product":
            AIHandler.product_status = json.loads(body)["status"]
            self.respond({"ok": True})
            return
        if self.path == "/control/decision":
            with self.replies_lock:
                AIHandler.decision_replies = json.loads(body)
            self.respond({"ok": True})
            return
        if self.path == "/control":
            with self.replies_lock:
                AIHandler.replies = json.loads(body)
                AIHandler.prompts = []
                AIHandler.images = []
                if any(reply.get("hold") for reply in AIHandler.replies):
                    self.release.clear()
                if any(reply.get("hold") == "second" for reply in AIHandler.replies):
                    self.release_second.clear()
            self.respond({"ok": True})
            return
        if self.path == "/control/release":
            if body and json.loads(body).get("gate") == "second":
                self.release_second.set()
            else:
                self.release.set()
            self.respond({"ok": True})
            return
        with self.replies_lock:
            messages = json.loads(body)["messages"]
            AIHandler.prompts.append(messages[0]["content"])
            for message in messages:
                content = message.get("content")
                if isinstance(content, list):
                    AIHandler.images.extend(
                        part["image_url"]["url"]
                        for part in content
                        if part.get("type") == "image_url"
                    )
            reply = self.replies.pop(0) if self.replies else {"content": "{}"}
        gate = self.release_second if reply.get("hold") == "second" else self.release
        if reply.get("hold") and not gate.wait(timeout=90):
            self.respond({"error": "AI stand-in was not released"}, status=503)
            return
        if "select_types" in reply:
            prompt = next(message["content"] for message in messages if message["role"] == "user")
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
                        "message": {"content": reply.get("content", "{}")},
                        "finish_reason": reply.get("finish_reason", "stop"),
                    }
                ]
            },
            status=reply.get("status", 200),
        )

    def respond(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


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
    deadline = time.monotonic() + 90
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
        AIHandler.port = stub.server_port
        stub_thread = threading.Thread(target=stub.serve_forever, daemon=True)
        stub_thread.start()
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
            "OPENMETEO_URL": f"http://127.0.0.1:{stub.server_port}",
            "AI_TEXT_MODEL": "nightly",
            "AI_VISION_MODEL": "nightly",
            "AI_MAX_RETRIES": "1",
            "WARDROWBE_OPENROUTER_API_KEY": "nightly-local-only",
            "AI_RETRY_COOLDOWN_SECONDS": "0",
            "BG_REMOVAL_PROVIDER": "http",
            "BG_REMOVAL_URL": f"http://127.0.0.1:{stub.server_port}",
            "MAX_BULK_ACTION_COUNT": str(NIGHTLY_BULK_ACTION_LIMIT),
            "MAX_BULK_UPLOAD_COUNT": str(NIGHTLY_BULK_UPLOAD_LIMIT),
            "MAX_UPLOAD_SIZE_MB": str(NIGHTLY_UPLOAD_SIZE_MB),
            "WARDROWBE_HA_TOKEN": HA_TEST_TOKEN,
            "HA_USER_EMAIL": f"nightly-{HA_ACCOUNT}@example.com",
            "NIGHTLY_ALLOWED_PORTS": f"{database.port or 5432},{redis.port or 6379},{stub.server_port}",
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
            if database_created:
                asyncio.run(
                    database_command(database_url, f'DROP DATABASE "{database_name}" WITH (FORCE)')
                )
            if denied.exists():
                pytest.fail(denied.read_text(encoding="utf-8"))


@pytest.fixture
def local_ai(server):
    if os.environ.get("NIGHTLY_SERVER_URL"):
        pytest.skip("Needs the local AI stand-in")
    address = f"http://127.0.0.1:{AIHandler.port}/control"
    yield address
    httpx.post(f"{address}/release", timeout=5, trust_env=False).raise_for_status()
    httpx.post(
        f"{address}/release", json={"gate": "second"}, timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(
        f"{address}/background", json={"status": 200}, timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(
        f"{address}/product", json={"status": 200}, timeout=5, trust_env=False
    ).raise_for_status()
    httpx.post(f"{address}/decision", json=[], timeout=5, trust_env=False).raise_for_status()
    httpx.post(address, json=[], timeout=5, trust_env=False).raise_for_status()
