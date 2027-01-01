import logging

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import main
from app.config import Settings
from app.logging_config import configure_logging
from app.workers import image_worker, worker


@pytest.fixture
def app_logger():
    logger = logging.getLogger("app")
    logger.handlers = []
    return logger


def test_configure_logging_validates_level_and_keeps_one_handler(app_logger):
    with pytest.raises(ValidationError):
        Settings(log_level="loud")
    configure_logging(Settings(log_level="INFO"))
    assert logging.getLogger("app.workers.worker").isEnabledFor(logging.INFO)
    assert len(app_logger.handlers) == 1
    debug_settings = Settings(log_level="debug")
    assert debug_settings.log_level == "DEBUG"
    configure_logging(debug_settings)

    assert len(app_logger.handlers) == 1
    assert app_logger.level == logging.DEBUG


async def _noop(ctx):
    return None


async def _start_tagging_worker(monkeypatch, settings):
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "init_db", _noop)
    monkeypatch.setattr(worker, "recover_stale_processing_items", _noop)
    await worker.startup({})


async def _start_image_worker(monkeypatch, settings):
    monkeypatch.setattr(image_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(image_worker, "init_db", _noop)
    await image_worker.startup({})


async def _start_api(monkeypatch, settings):
    monkeypatch.setattr(main, "settings", settings)
    async with main.lifespan(main.app):
        pass


async def _start_api_before_migrations(monkeypatch, settings):
    current = main.database.async_session_maker
    empty = current.kw["bind"].execution_options(schema_translate_map={None: "before_migrations"})
    monkeypatch.setattr(main.database, "async_session_maker", async_sessionmaker(empty))
    await _start_api(monkeypatch, settings)


@pytest.mark.parametrize(
    "start",
    [_start_tagging_worker, _start_image_worker, _start_api, _start_api_before_migrations],
    ids=["tagging-worker", "image-worker", "api", "api-before-migrations"],
)
@pytest.mark.asyncio
async def test_every_entrypoint_configures_app_logging(
    app_logger, monkeypatch, start, session_maker
):
    await start(monkeypatch, Settings(log_level="WARNING", ai_internal_enabled=False))

    assert app_logger.level == logging.WARNING
    assert len(app_logger.handlers) == 1
    child = logging.getLogger("app.workers.notifications")
    assert not child.isEnabledFor(logging.INFO)
    assert child.isEnabledFor(logging.WARNING)
