import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import httpx
import pytest
from PIL import Image
from redis import Redis

BACKEND = Path(__file__).resolve().parents[1]
GUARD = Path(__file__).parent / "guard"
HA_ACCOUNT = "suggestion_wear_swap_and_undo"
HA_TEST_TOKEN = "nightly-test-token"
HANG_CEILING_SECONDS = 90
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
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.respond({"data": [{"id": "nightly"}]})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path.startswith("/v1beta/models/"):
            if b"Block this look" in body:
                self.respond({"promptFeedback": {"blockReason": "SAFETY"}})
                return
            payload = json.loads(body)
            if payload.get("generationConfig", {}).get("responseModalities") == ["TEXT"]:
                self.respond(
                    {
                        "candidates": [
                            {"content": {"parts": [{"text": '```json\n["Shorten the hem"]\n```'}]}}
                        ]
                    }
                )
                return
            prompt = payload["contents"][0]["parts"][0]["text"]
            dressed_start = (
                '"size": "58x88"' in prompt and getattr(self.server, "dressed_runs", 0) < 2
            )
            dressed_finish = getattr(self.server, "dressed_pending", False)
            if dressed_start or dressed_finish:
                if dressed_start:
                    required = (
                        "Draw the glasses on the face exactly as in their photo",
                        "If long bottoms or shorts are present",
                        "briefs, trunks, and boxer briefs reaching mid-thigh",
                        "Follow them here for how the clothes are worn and for build",
                        "No wish makes any part of the person wider than in the photo",
                        "or shorter, unless a standing wish or <change_request> asks for a leaner look.",
                    )
                    garments = json.loads(
                        prompt.split("<garment_data>\n", 1)[1].split("\n</garment_data>", 1)[0]
                    )
                    has_jacket = any(piece["type"] == "jacket" for piece in garments)
                    valid = (
                        "Change only what they wear and the background" in prompt
                        and all(text in prompt for text in required)
                        and ("outer layer open" in prompt) is has_jacket
                        and "left wrist" not in prompt
                    )
                    underwear = (
                        "If long bottoms or shorts are present, underwear is worn underneath them, "
                        "drawn only where nothing covers it, never over long bottoms or shorts. "
                        "Otherwise, draw underwear as the visible bottom garment on the person in the "
                        "base photo. Preserve the selected underwear's cut and full length from its "
                        "garment image: briefs, trunks, and boxer briefs reaching mid-thigh. Keep the "
                        "waistband height (rise) and leg-opening cut exactly as shown in the garment "
                        "photo; briefs and trunks sit low on the hips with the leg openings shown; "
                        "never raise the rise or add coverage. Do not replace it with the underwear "
                        "in the base photo or invent trousers or shorts."
                    )
                    valid = valid and underwear in prompt
                else:
                    self.server.dressed_pending = False
                    self.server.dressed_runs = getattr(self.server, "dressed_runs", 0) + 1
                    valid = (
                        "Follow them here for expression, gaze and framing" in prompt
                        and "The stance above wins over any wish about pose." in prompt
                        and "A pose asked for in <change_request> replaces the pose" not in prompt
                    )
                try:
                    wishes = json.loads(
                        prompt.split("<preview_preferences>\n", 1)[1].split(
                            "\n</preview_preferences>", 1
                        )[0]
                    )
                except (IndexError, ValueError):
                    wishes = None
                if not valid or wishes != [
                    "Look thinner",
                    "Look away from the camera",
                    "Jackets zipped",
                ]:
                    self.send_error(
                        422, "The selected clothing and wishes did not reach the picture"
                    )
                    return
                if dressed_start:
                    self.server.dressed_pending = True
            if '<change_request>\n"Stand tall"\n</change_request>' in prompt:
                try:
                    garments = json.loads(
                        prompt.split("<garment_data>\n", 1)[1].split("\n</garment_data>", 1)[0]
                    )
                    valid = (
                        {piece["type"] for piece in garments} == {"t-shirt", "jeans"}
                        if isinstance(garments, list)
                        else garments["type"] == "robe"
                    )
                except (IndexError, KeyError, TypeError, ValueError):
                    valid = False
                if not valid:
                    self.send_error(422, "The selected garments did not reach the picture")
                    return
            picture = BytesIO()
            Image.new("RGB", (80, 120), "blue").save(picture, format="PNG")
            encoded = base64.b64encode(picture.getvalue()).decode()
            self.respond(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "REFUSED: I cannot make that change"},
                                    {"inlineData": {"data": encoded}},
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ]
                }
            )
            return
        content = "{}"
        payload = json.loads(body)
        for message in payload.get("messages", []):
            if message.get("role") == "user":
                try:
                    note = json.loads(message["content"])
                except (ValueError, TypeError):
                    continue
                if isinstance(note, dict) and "note_kind" in note:
                    shirt_setting = note["note"] == "Keep every shirt untucked"
                    plan = json.dumps(
                        {
                            "add": [] if shirt_setting else [note["note"]],
                            "change": [],
                            "drop": [],
                            "restore": [],
                            "shirts": "untucked" if shirt_setting else None,
                        }
                    )
                    content = f"```json\n{plan}\n```"
        self.respond({"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    def respond(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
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
    deadline = time.monotonic() + HANG_CEILING_SECONDS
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
            "AI_TEXT_MODEL": "nightly",
            "AI_VISION_MODEL": "nightly",
            "AI_IMAGE_MODEL": "nightly",
            "AI_API_KEY": "nightly-test-key",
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
