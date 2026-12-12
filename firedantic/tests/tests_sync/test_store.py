from uuid import uuid4

import pytest
from google.cloud.firestore_v1 import Transaction, transactional

from firedantic import (
    CONFIGURATIONS,
    CollectionNotDefined,
    ModelNotFoundError,
    Store,
    StoreMismatchError,
)
from firedantic.tests.tests_sync.conftest import (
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
        Store(client, prefix=f"tenants/{uuid4()}/"),
        Store(client, prefix=f"tenants/{uuid4()}/"),
    )


def test_stores_coexist_with_legacy_configuration(stores):
    before = CONFIGURATIONS.copy()
    west, east = stores
    legacy = City(id="same", population=10)
    legacy.save()
    west.save(City(id="same", population=20))
    east.save(City(id="same", population=30))

    assert (City.get_by_id("same")).population == 10
    assert (west.get(City, "same")).population == 20
    assert (east.get(City, "same")).population == 30
    assert CONFIGURATIONS == before
    snapshot = west.client.document(west.prefix + "cities/same").get()
    assert snapshot.to_dict() == {"population": 20}
    legacy.increment("population")
    legacy.reload()
    assert legacy.population == 11


def test_store_without_configure(stores, monkeypatch):
    west, east = stores
    monkeypatch.delitem(CONFIGURATIONS, "db")
    monkeypatch.delitem(CONFIGURATIONS, "prefix")
    east.save(City(id="one", population=9))
    for n, name in enumerate(("one", "two", "three"), start=1):
        west.save(City(id=name, population=n))
    assert west.count(City, {"population": {">": 1}}) == 2
    page = west.find(City, order_by=[("population", "DESCENDING")], limit=1, offset=1)
    assert [row.id for row in page] == ["two"]
    first = west.find_one(City, {"population": 1})
    assert type(first) is City
    assert first.id == "one"
    assert west.get_many(City, []) == []
    rows = west.get_many(City, iter(["one", "missing"]))
    assert rows == [first]
    for row in [*page, first, *rows]:
        with pytest.raises(StoreMismatchError):
            east.save(row)
    with pytest.raises(ModelNotFoundError):
        west.find_one(City, {"population": 9})
    with pytest.raises(ModelNotFoundError):
        west.get(City, "missing")
    with pytest.raises(ModelNotFoundError):
        west.get_many(City, ["one", "bad/id"])
    assert not CONFIGURATIONS


def test_bound_model_cannot_fall_back_or_switch_stores(stores):
    west, east = stores
    city = City(id="same", population=2)
    west.save(city)
    east.save(City(id="same", population=7))
    loaded = west.get(City, "same")
    with pytest.raises(StoreMismatchError):
        Store(west.client, prefix=west.prefix).save(loaded)
    for obj in (city, loaded, loaded.model_copy(deep=True)):
        with pytest.raises(StoreMismatchError):
            east.save(obj)
        with pytest.raises(StoreMismatchError):
            east.increment(obj, "population")
        with pytest.raises(StoreMismatchError):
            east.reload(obj)
        with pytest.raises(StoreMismatchError):
            east.delete(obj)
        with pytest.raises(StoreMismatchError):
            obj.save()
        with pytest.raises(StoreMismatchError):
            obj.reload()
        with pytest.raises(StoreMismatchError):
            obj.increment("population")
        with pytest.raises(StoreMismatchError):
            obj.delete()
    assert (east.get(City, "same")).population == 7
    west.increment(loaded, "population", 3)
    assert loaded.population == 5
    west.reload(city)
    assert city.population == 5
    west.delete(city)
    assert west.count(City) == 0


def test_store_batch_and_transaction(stores):
    west, east = stores
    city = City(population=10)
    batch = west.batch()
    west.save(city, batch=batch)
    assert city.id
    assert west.count(City) == 0
    batch.commit()

    @transactional
    def update(tx: Transaction) -> None:
        current = west.get(City, "other", transaction=tx)
        current.population += 1
        west.save(current, transaction=tx)
        west.increment(city, "population", 5, transaction=tx)

    west.save(City(id="other", population=1))
    update(west.transaction())
    assert (west.get(City, "other")).population == 2
    assert city.population == 10
    west.reload(city)
    assert city.population == 15
    batch = west.batch()
    west.delete(city, batch=batch)
    batch.commit()
    assert west.count(City) == 1
    assert east.count(City) == 0


def test_writer_ownership(stores):
    west, east = stores
    tx = west.transaction()
    batch = west.batch()
    city = City(id="one", population=1)
    with pytest.raises(StoreMismatchError):
        east.get(City, "one", transaction=tx)
    with pytest.raises(StoreMismatchError):
        east.save(city, transaction=tx)
    with pytest.raises(StoreMismatchError):
        east.save(city, batch=batch)
    with pytest.raises(StoreMismatchError):
        west.save(city, batch=west.client.batch())
    with pytest.raises(StoreMismatchError):
        city.save(transaction=tx)
    with pytest.raises(StoreMismatchError):
        City.find(transaction=tx)
    with pytest.raises(ValueError):
        west.save(city, transaction=tx, batch=batch)
    east.save(city)


def test_missing_id_does_not_create_a_document(stores):
    west, _ = stores
    city = City(population=1)
    with pytest.raises(ModelNotFoundError):
        west.increment(city, "population")
    with pytest.raises(ModelNotFoundError):
        west.delete(city)
    with pytest.raises(ModelNotFoundError):
        west.reload(city)
    assert west.count(City) == 0


def test_store_custom_id_and_save_options(stores):
    west, _ = stores
    custom = CustomIDModel(bar="value")
    west.save(custom)
    assert custom.foo
    assert (west.get(CustomIDModel, custom.foo)).bar == "value"
    west.save(Profile(id="one", photo_url=None), exclude_none=True, exclude_unset=True)
    snapshot = west.client.document(west.prefix + "profiles/one").get()
    assert snapshot.to_dict() == {}


def test_subcollection_uses_parent_store(stores):
    west, east = stores
    user = User(id="same", name="West")
    west.save(user)
    stats = UserStats.model_for(user)
    west.save(stats(id="year", purchases=42))
    assert (west.get(stats, "year")).purchases == 42
    with pytest.raises(StoreMismatchError):
        east.find(stats)
    with pytest.raises(StoreMismatchError):
        stats.get_by_id("year")
    with pytest.raises(CollectionNotDefined):
        west.find(UserStats)


@pytest.mark.parametrize(
    "prefix", ["tenants/west", "tenants/", "/west/", "tenants/../"]
)
def test_invalid_path_prefix(prefix):
    with pytest.raises(ValueError):
        Store(CONFIGURATIONS["db"], prefix=prefix)
