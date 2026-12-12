import asyncio
from uuid import uuid4

import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore_v1 import AsyncClient

from firedantic import CONFIGURATIONS, AsyncModel, AsyncStore


class Entry(AsyncModel):
    __collection__ = "entries"
    value: int


@pytest.mark.asyncio
async def test_same_id_concurrently_across_clients_and_paths() -> None:
    before = CONFIGURATIONS.copy()
    client = AsyncClient(
        project="demo-firedantic-a", credentials=AnonymousCredentials()
    )
    other = AsyncClient(project="demo-firedantic-b", credentials=AnonymousCredentials())
    stores = [
        AsyncStore(client),
        AsyncStore(client, prefix="tenants/west/"),
        AsyncStore(client, prefix="tenants/east/"),
        AsyncStore(other, prefix="tenants/west/"),
    ]
    doc_id = uuid4().hex
    await asyncio.gather(
        *(store.save(Entry(id=doc_id, value=i)) for i, store in enumerate(stores))
    )
    rows = await asyncio.gather(*(store.get_many(Entry, [doc_id]) for store in stores))
    assert [[row.value for row in group] for group in rows] == [[0], [1], [2], [3]]
    assert CONFIGURATIONS == before
