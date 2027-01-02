from asyncio import Event
from os import environ

SILENT_MESSAGE = "Wait silently"
WISHLIST_PHOTO_MESSAGE = "Add this to my wishlist for 89 dollars in size M"


def create_app():
    import httpx

    from app import main
    from app.models.chat import EventKind
    from app.services import own_key_connection
    from app.services.chat_connection import ScriptedConnection
    from app.services.pinned_ai import PinnedClient

    stand_in = httpx.URL(f"http://127.0.0.1:{environ['NIGHTLY_AI_PORT']}/own-key")

    class NightlyAIClient(PinnedClient):
        @classmethod
        async def connect(cls, url, *, private, timeout):
            if url == httpx.URL("https://models.example/own-key") and not private:
                return await super().connect(stand_in, private=True, timeout=timeout)
            return await PinnedClient.connect(url, private=private, timeout=timeout)

        async def post(self, url, **options):
            return await super().post(stand_in.copy_with(raw_path=url.raw_path), **options)

    class NightlyScriptedConnection(ScriptedConnection):
        async def run(self, context, tools):
            await context.emit({"kind": EventKind.STATUS, "text": "Started"}, None)
            if context.history[-1][1] == SILENT_MESSAGE:
                await context.wait_for_person(Event().wait())
                return
            await context.emit(
                {
                    "kind": EventKind.TOOL_CALL,
                    "name": "look_up",
                    "call_id": "lookup",
                    "arguments": {"private": "arguments"},
                },
                None,
            )
            await context.emit(
                {
                    "kind": EventKind.TOOL_RESULT,
                    "call_id": "lookup",
                    "result": {"private": "result"},
                },
                None,
            )
            await super().run(context, tools)

    main.ScriptedConnection = NightlyScriptedConnection
    own_key_connection.PinnedClient = NightlyAIClient
    return main.app
