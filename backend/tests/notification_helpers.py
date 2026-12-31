from contextlib import contextmanager
from unittest.mock import patch

import httpx

from app.services.pinned_ai import PinnedClient


@contextmanager
def mock_notification_posts(post):
    async def pinned_post(_client, url, *, read_error_body, **kwargs):
        return await post(url, **kwargs)

    with (
        patch("app.services.pinned_ai.resolve_checked_addresses", return_value=["93.184.215.14"]),
        patch.object(PinnedClient, "post", pinned_post),
        patch.object(httpx.AsyncClient, "post", post),
    ):
        yield
