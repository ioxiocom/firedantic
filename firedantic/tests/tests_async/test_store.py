from uuid import uuid4

import pytest
from google.cloud.firestore_v1 import AsyncTransaction, async_transactional

from firedantic import (
    CONFIGURATIONS,
    AsyncStore,
    CollectionNotDefined,
    ModelNotFoundError,
    StoreMismatchError,
)
from firedantic.tests.tests_async.conftest import (
    City,
    CustomIDModel,
    Profile,
    User,
    UserStats,
)


@pytest.fixture
def stores():
    client = CONFIGURATIONS["db"]
    return (
        AsyncStore(client, prefix=f"tenants/{uuid4()}/"),
        AsyncStore(client, prefix=f"tenants/{uuid4()}/"),
    )


@pytest.mark.asyncio
async def test_stores_coexist_with_legacy_configuration(stores):
    before = CONFIGURATIONS.copy()
    west, east = stores
    legacy = City(id="same", population=10)
    await legacy.save()
    await west.save(City(id="same", population=20))
    await east.save(City(id="same", population=30))

    assert (await City.get_by_id("same")).population == 10
    assert (await west.get(City, "same")).population == 20
    assert (await east.get(City, "same")).population == 30
    assert CONFIGURATIONS == before
    snapshot = await west.client.document(west.prefix + "cities/same").get()
    assert snapshot.to_dict() == {"population": 20}
    await legacy.increment("population")
    await legacy.reload()
    assert legacy.population == 11


@pytest.mark.asyncio
async def test_store_without_configure(stores, monkeypatch):
    west, east = stores
    monkeypatch.delitem(CONFIGURATIONS, "db")
    monkeypatch.delitem(CONFIGURATIONS, "prefix")
    await east.save(City(id="one", population=9))
    for n, name in enumerate(("one", "two", "three"), start=1):
        await west.save(City(id=name, population=n))
    assert await west.count(City, {"population": {">": 1}}) == 2
    page = await west.find(
        City, order_by=[("population", "DESCENDING")], limit=1, offset=1
    )
    assert [row.id for row in page] == ["two"]
    first = await west.find_one(City, {"population": 1})
    assert type(first) is City
    assert first.id == "one"
    assert await west.get_many(City, []) == []
    rows = await west.get_many(City, iter(["one", "missing"]))
    assert rows == [first]
    for row in [*page, first, *rows]:
        with pytest.raises(StoreMismatchError):
            await east.save(row)
    with pytest.raises(ModelNotFoundError):
        await west.find_one(City, {"population": 9})
    with pytest.raises(ModelNotFoundError):
        await west.get(City, "missing")
    with pytest.raises(ModelNotFoundError):
        await west.get_many(City, ["one", "bad/id"])
    assert not CONFIGURATIONS


@pytest.mark.asyncio
async def test_bound_model_cannot_fall_back_or_switch_stores(stores):
    west, east = stores
    city = City(id="same", population=2)
    await west.save(city)
    await east.save(City(id="same", population=7))
    loaded = await west.get(City, "same")
    with pytest.raises(StoreMismatchError):
        await AsyncStore(west.client, prefix=west.prefix).save(loaded)
    for obj in (city, loaded, loaded.model_copy(deep=True)):
        with pytest.raises(StoreMismatchError):
            await east.save(obj)
        with pytest.raises(StoreMismatchError):
            await east.increment(obj, "population")
        with pytest.raises(StoreMismatchError):
            await east.reload(obj)
        with pytest.raises(StoreMismatchError):
            await east.delete(obj)
        with pytest.raises(StoreMismatchError):
            await obj.save()
        with pytest.raises(StoreMismatchError):
            await obj.reload()
        with pytest.raises(StoreMismatchError):
            await obj.increment("population")
        with pytest.raises(StoreMismatchError):
            await obj.delete()
    assert (await east.get(City, "same")).population == 7
    await west.increment(loaded, "population", 3)
    assert loaded.population == 5
    await west.reload(city)
    assert city.population == 5
    await west.delete(city)
    assert await west.count(City) == 0


@pytest.mark.asyncio
async def test_store_batch_and_transaction(stores):
    west, east = stores
    city = City(population=10)
    batch = west.batch()
    await west.save(city, batch=batch)
    assert city.id
    assert await west.count(City) == 0
    await batch.commit()

    @async_transactional
    async def update(tx: AsyncTransaction) -> None:
        current = await west.get(City, "other", transaction=tx)
        current.population += 1
        await west.save(current, transaction=tx)
        await west.increment(city, "population", 5, transaction=tx)

    await west.save(City(id="other", population=1))
    await update(west.transaction())
    assert (await west.get(City, "other")).population == 2
    assert city.population == 10
    await west.reload(city)
    assert city.population == 15
    batch = west.batch()
    await west.delete(city, batch=batch)
    await batch.commit()
    assert await west.count(City) == 1
    assert await east.count(City) == 0


@pytest.mark.asyncio
async def test_writer_ownership(stores):
    west, east = stores
    tx = west.transaction()
    batch = west.batch()
    city = City(id="one", population=1)
    with pytest.raises(StoreMismatchError):
        await east.get(City, "one", transaction=tx)
    with pytest.raises(StoreMismatchError):
        await east.save(city, transaction=tx)
    with pytest.raises(StoreMismatchError):
        await east.save(city, batch=batch)
    with pytest.raises(StoreMismatchError):
        await west.save(city, batch=west.client.batch())
    with pytest.raises(StoreMismatchError):
        await city.save(transaction=tx)
    with pytest.raises(StoreMismatchError):
        await City.find(transaction=tx)
    with pytest.raises(ValueError):
        await west.save(city, transaction=tx, batch=batch)
    await east.save(city)


@pytest.mark.asyncio
async def test_missing_id_does_not_create_a_document(stores):
    west, _ = stores
    city = City(population=1)
    with pytest.raises(ModelNotFoundError):
        await west.increment(city, "population")
    with pytest.raises(ModelNotFoundError):
        await west.delete(city)
    with pytest.raises(ModelNotFoundError):
        await west.reload(city)
    assert await west.count(City) == 0


@pytest.mark.asyncio
async def test_store_custom_id_and_save_options(stores):
    west, _ = stores
    custom = CustomIDModel(bar="value")
    await west.save(custom)
    assert custom.foo
    assert (await west.get(CustomIDModel, custom.foo)).bar == "value"
    await west.save(
        Profile(id="one", photo_url=None), exclude_none=True, exclude_unset=True
    )
    snapshot = await west.client.document(west.prefix + "profiles/one").get()
    assert snapshot.to_dict() == {}


@pytest.mark.asyncio
async def test_subcollection_uses_parent_store(stores):
    west, east = stores
    user = User(id="same", name="West")
    await west.save(user)
    stats = UserStats.model_for(user)
    await west.save(stats(id="year", purchases=42))
    assert (await west.get(stats, "year")).purchases == 42
    with pytest.raises(StoreMismatchError):
        await east.find(stats)
    with pytest.raises(StoreMismatchError):
        await stats.get_by_id("year")
    with pytest.raises(CollectionNotDefined):
        await west.find(UserStats)


@pytest.mark.parametrize(
    "prefix", ["tenants/west", "tenants/", "/west/", "tenants/../"]
)
def test_invalid_path_prefix(prefix):
    with pytest.raises(ValueError):
        AsyncStore(CONFIGURATIONS["db"], prefix=prefix)
