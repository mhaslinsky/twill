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
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import httpx
import pytest
from redis import Redis

BACKEND = Path(__file__).resolve().parents[1]
GUARD = Path(__file__).parent / "guard"
HA_ACCOUNT = "suggestion_wear_swap_and_undo"
HA_TEST_TOKEN = "nightly-test-token"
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
        if path in ("/forecast", "/forecast-result"):
            today = datetime.now(UTC).date()
            query = parse_qs(urlsplit(self.path).query)
            if path == "/forecast" and query.get("latitude") == ["48.123"]:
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
                hourly["temperature_2m"] = [14, 20] * (len(times) // 2)
                hourly["apparent_temperature"] = [13, 19] * (len(times) // 2)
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
        self.respond({"data": [{"id": "nightly"}]})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        prompt = "\n".join(
            message.get("content", "")
            for message in payload.get("messages", [])
            if isinstance(message.get("content"), str)
        )
        entries = re.findall(r'^\[(\d+)\] "Nightly ([^"]+)"', prompt, re.M)
        numbers = [int(number) for number, _ in entries]
        socks = [int(number) for number, name in entries if name == "socks"]
        mood_match = re.search(r"<BEGIN_MOOD>\s*(.*?)\s*<END_MOOD>", prompt, re.S)
        mood = json.loads(mood_match.group(1))["mood"] if mood_match else ""
        if mood == "Whole day weather":
            number_for = {name: int(number) for number, name in entries}
            shoe = "preferred shoes" if "Whole-day fallback" in prompt else "other shoes"
            content = json.dumps(
                {"items": [number_for["Oxford"], number_for["jeans"], number_for[shoe]]}
            )
        elif mood == "Fahrenheit day":
            number_for = {name: int(number) for number, name in entries}
            preferred = (
                "preferred shoes" if "10 AM to 5 PM: 57 to 68°F" in prompt else "other shoes"
            )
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
            content = json.dumps({"items": [number_for[label] for label in labels]})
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
                    ]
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
                    )
                )
            shoe = "preferred shoes" if has_preferences else "other shoes"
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
