import hashlib
import json
from functools import cache
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.chat_connection import PERSON_WAIT_TIMEOUT
from app.services.chat_tools import bind_tools
from app.services.chat_wishlist_photo import TOOL as WISHLIST_PHOTO_TOOL
from app.services.harborwall_connection import (
    APP_ID,
    MAX_CONTEXT_NOTE_BYTES,
    REQUEST_TIMEOUT,
    HarborwallConnection,
)
from app.services.own_key_connection import MAX_LOOKUPS
from app.utils.prompts import load_prompt

DEFINITION_PATH = Path(__file__).parents[1] / "twill-harborwall.json"
DEFINITION_VERSION = 22
MODEL = "claude-sonnet-5-6"
NOTES_PROMPT = (
    "Use the twill-notes section to look up the person's clothing notes when relevant.\n"
    "Use Twill's tools for current closet information. Do not look up or disclose body measurements."
)


def build_definition() -> dict:
    tools = bind_tools(async_sessionmaker(), UUID(int=0))
    prompt = "\n".join(
        line
        for line in load_prompt("chat").splitlines()
        if not any(
            name in line
            for name in ("offer_piece_from_photo", "offer_photo_for_piece", WISHLIST_PHOTO_TOOL)
        )
    )
    content = {
        "appId": APP_ID,
        "name": "Twill",
        "kind": "claude",
        "model": MODEL,
        "effort": "medium",
        "systemPrompt": f"{prompt}\n\n{NOTES_PROMPT}",
        "tools": [
            {
                "name": name,
                "description": tool.description,
                "inputSchema": tool.arguments.model_json_schema(),
            }
            for name, tool in tools.items()
        ],
        "corpusGrants": [{"sectionId": "twill-notes", "access": "read"}],
        "limits": {
            "maxToolCalls": MAX_LOOKUPS,
            "turnTimeoutMs": int((HarborwallConnection.time_limit - 2 * REQUEST_TIMEOUT) * 1000),
            "questionTimeoutMs": int(PERSON_WAIT_TIMEOUT * 1000),
            "idleStopMs": 300_000,
            "maxConcurrentTurns": 1,
            "maxBodyBytes": 256 * 1024,
            "maxContextNoteBytes": MAX_CONTEXT_NOTE_BYTES,
        },
    }
    source = json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return {
        **content,
        "definitionVersion": DEFINITION_VERSION,
        "sourceHash": hashlib.sha256(source).hexdigest(),
    }


@cache
def shipped_definition() -> dict:
    return json.loads(DEFINITION_PATH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    definition = build_definition()
    if DEFINITION_PATH.exists():
        previous = shipped_definition()
        if (
            previous["sourceHash"] != definition["sourceHash"]
            and previous["definitionVersion"] >= DEFINITION_VERSION
        ):
            raise SystemExit(
                "Bump DEFINITION_VERSION before regenerating Twill's Harborwall setup."
            )
    DEFINITION_PATH.write_text(
        json.dumps(definition, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
