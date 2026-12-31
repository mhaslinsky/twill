from asyncio import Event

SILENT_MESSAGE = "Wait silently"


def create_app():
    from app import main
    from app.models.chat import EventKind
    from app.services.chat_connection import ScriptedConnection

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
    return main.app
