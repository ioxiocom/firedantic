from abc import ABC
from logging import getLogger
from typing import Any, Dict, Iterable, List, Optional, Tuple, Type, TypeVar, Union
from uuid import UUID

import pydantic
from google.cloud.firestore_v1 import (
    AsyncClient,
    AsyncCollectionReference,
    AsyncDocumentReference,
    AsyncWriteBatch,
    DocumentSnapshot,
    FieldFilter,
    Increment,
)
from google.cloud.firestore_v1.async_query import AsyncQuery
from google.cloud.firestore_v1.async_transaction import AsyncTransaction

import firedantic.operators as op
from firedantic import async_truncate_collection
from firedantic.common import IndexDefinition, OrderDirection
from firedantic.configurations import CONFIGURATIONS
from firedantic.exceptions import (
    CollectionNotDefined,
    InvalidDocumentID,
    ModelNotFoundError,
    StoreMismatchError,
)

TAsyncBareModel = TypeVar("TAsyncBareModel", bound="AsyncBareModel")
TAsyncBareSubModel = TypeVar("TAsyncBareSubModel", bound="AsyncBareSubModel")
Number = Union[int, float]
Filter = Dict[str, Union[str, dict]]
OrderBy = List[Tuple[str, OrderDirection]]
logger = getLogger("firedantic")

# https://firebase.google.com/docs/firestore/query-data/queries#query_operators
FIND_TYPES = {
    op.LT,
    op.LTE,
    op.EQ,
    op.NE,
    op.GT,
    op.GTE,
    op.ARRAY_CONTAINS,
    op.ARRAY_CONTAINS_ANY,
    op.IN,
    op.NOT_IN,
}


def _check_legacy_writer(writer: object) -> None:
    if isinstance(getattr(writer, "_firedantic_store_id", None), UUID):
        raise StoreMismatchError("Use the originating store with this writer")


def get_collection_name(cls, name: Optional[str]) -> str:
    """
    Returns the collection name.

    :raise CollectionNotDefined: If the collection name is not defined.
    """
    if not name:
        raise CollectionNotDefined(f"Missing collection name for {cls.__name__}")

    return f"{CONFIGURATIONS['prefix']}{name}"


def _get_col_ref(cls, name: Optional[str]) -> AsyncCollectionReference:
    collection: AsyncCollectionReference = CONFIGURATIONS["db"].collection(
        get_collection_name(cls, name)
    )
    return collection


def _resolve_model_field(model: pydantic.BaseModel, key: str) -> Optional[str]:
    """
    Returns the name of the model field stored in Firestore under the given key.
    """
    model_fields = model.__class__.model_fields
    if key in model_fields:
        return key
    for field_name, field_info in model_fields.items():
        if key in (
            field_info.alias,
            field_info.serialization_alias,
            field_info.validation_alias,
        ):
            return field_name
    return None


def _get_child_value(value: Any, key: str) -> Any:
    if isinstance(value, pydantic.BaseModel):
        model_field = _resolve_model_field(value, key)
        return None if model_field is None else getattr(value, model_field, None)
    if isinstance(value, dict):
        return value.get(key)
    return None


def _incremented(current_value: Any, amount: Number) -> Number:
    """
    Mirrors Firestore's increment: non-numeric values are replaced by the amount.
    """
    if isinstance(current_value, (int, float)) and not isinstance(current_value, bool):
        return current_value + amount
    return amount


class AsyncBareModel(pydantic.BaseModel, ABC):
    """
    Base model class.

    Implements basic functionality for Pydantic models, such as save, delete, find etc.
    """

    __collection__: Optional[str] = None
    __document_id__: str
    __ttl_field__: Optional[str] = None
    __composite_indexes__: Optional[Iterable[IndexDefinition]] = None
    # An opaque ID survives model_copy(deep=True) without copying a live client.
    _firedantic_store_id: Optional[UUID] = pydantic.PrivateAttr(default=None)
    __parent_store_id__: Optional[UUID] = None

    def _check_legacy_instance(self, transaction: Optional[AsyncTransaction]) -> None:
        _check_legacy_writer(transaction)
        if (
            getattr(self, "_firedantic_store_id", None) is not None
            or self.__parent_store_id__ is not None
        ):
            raise StoreMismatchError("Use the originating store with this model")

    async def save(
        self,
        *,
        exclude_unset: bool = False,
        exclude_none: bool = False,
        transaction: Optional[AsyncTransaction] = None,
    ) -> None:
        """
        Saves this model in the database.

        :param exclude_unset: Whether to exclude fields that have not been explicitly set.
        :param exclude_none: Whether to exclude fields that have a value of `None`.
        :param transaction: Optional transaction to use.
        :raise DocumentIDError: If the document ID is not valid.
        """
        self._check_legacy_instance(transaction)
        await self._save_to(None, transaction, exclude_unset, exclude_none)

    async def _save_to(
        self,
        doc_ref: Optional[AsyncDocumentReference],
        writer: Optional[AsyncWriteBatch],
        exclude_unset: bool,
        exclude_none: bool,
    ) -> None:
        data = self.model_dump(
            by_alias=True, exclude_unset=exclude_unset, exclude_none=exclude_none
        )
        if self.__document_id__ in data:
            del data[self.__document_id__]

        if doc_ref is None:
            doc_ref = self._get_doc_ref()
        if writer is not None:
            writer.set(doc_ref, data)
        else:
            await doc_ref.set(data)
        setattr(self, self.__document_id__, doc_ref.id)

    async def increment(
        self,
        field: str,
        amount: Number = 1,
        transaction: Optional[AsyncTransaction] = None,
    ) -> None:
        """
        Atomically increments or decrements a numeric field in the database.

        The local model is updated as well, including nested fields addressed with a
        dotted path such as `"stats.visits"`. If the path can not be resolved on the
        local model (e.g. an intermediate value is `None`), only the database is
        updated; call `reload()` to refresh the model.

        When a transaction is given the local model is not updated, since the write
        only takes effect if the transaction commits. Call `reload()` after the
        transaction has completed.

        :param field: Firestore field path to update.
        :param amount: Amount to increment by. Use a negative value to decrement.
        :param transaction: Optional transaction to use.
        """
        self._check_legacy_instance(transaction)
        await self._increment_at(self._get_doc_ref(), field, amount, transaction)

    async def _increment_at(
        self,
        doc_ref: AsyncDocumentReference,
        field: str,
        amount: Number,
        writer: Optional[AsyncWriteBatch],
    ) -> None:
        data = {field: Increment(amount)}
        if writer is not None:
            writer.update(doc_ref, data)
        else:
            await doc_ref.update(data)
            self._increment_field_locally(field, amount)

    def _increment_field_locally(self, field: str, amount: Number) -> None:
        *parents, last = field.split(".")
        target: Any = self
        for part in parents:
            target = _get_child_value(target, part)

        if isinstance(target, pydantic.BaseModel):
            model_field = _resolve_model_field(target, last)
            if model_field is not None:
                current_value = getattr(target, model_field, None)
                setattr(target, model_field, _incremented(current_value, amount))
        elif isinstance(target, dict):
            target[last] = _incremented(target.get(last), amount)

    async def delete(self, transaction: Optional[AsyncTransaction] = None) -> None:
        """
        Deletes this model from the database.

        :raise DocumentIDError: If the ID is not valid.
        """
        self._check_legacy_instance(transaction)
        if transaction is not None:
            transaction.delete(self._get_doc_ref())
        else:
            await self._get_doc_ref().delete()

    async def reload(self, transaction: Optional[AsyncTransaction] = None) -> None:
        """
        Reloads this model from the database.

        :param transaction: Optional transaction to use.
        :raise ModelNotFoundError: If the document ID is missing in the model.
        """
        self._check_legacy_instance(transaction)
        doc_id = self.__dict__.get(self.__document_id__)
        if doc_id is None:
            raise ModelNotFoundError("Can not reload unsaved model")

        updated_model = await self.get_by_doc_id(doc_id, transaction=transaction)
        updated_model_doc_id = updated_model.__dict__[self.__document_id__]
        assert doc_id == updated_model_doc_id

        self.__dict__.update(updated_model.__dict__)

    def get_document_id(self):
        """
        Returns the document ID for this model instance.

        :raise DocumentIDError: If the ID is not valid.
        """
        doc_id = getattr(self, self.__document_id__, None)
        if doc_id is not None:
            self._validate_document_id(doc_id)
        return getattr(self, self.__document_id__, None)

    @classmethod
    async def find(  # pylint: disable=too-many-arguments
        cls: Type[TAsyncBareModel],
        filter_: Optional[Filter] = None,
        order_by: Optional[OrderBy] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        transaction: Optional[AsyncTransaction] = None,
    ) -> List[TAsyncBareModel]:
        """
        Returns a list of models from the database based on a filter.

        The list can be sorted with the order_by parameter, limits and offets can also be applied.

        Example: `Company.find({"company_id": "1234567-8"})`.
        Example: `Product.find({"stock": {">=": 1}})`.
        Example: `Product.find(order_by=[('unit_value', Query.ASCENDING), ('stock', Query.DESCENDING)], limit=2)`.
        Example: `Product.find({"stock": {">=": 3}}, order_by=[('unit_value', Query.ASCENDING)], limit=2, offset=3)`.

        :param filter_: The filter criteria.
        :param order_by: List of columns and direction to order results by.
        :param limit: Maximum results to return.
        :param offset: Skip the first n results.
        :param transaction: Optional transaction to use.
        :return: List of found models.
        """
        _check_legacy_writer(transaction)
        return await cls._find_in(
            cls._get_col_ref(), filter_, order_by, limit, offset, transaction
        )

    @classmethod
    async def _find_in(
        cls: Type[TAsyncBareModel],
        query: Union[AsyncQuery, AsyncCollectionReference],
        filter_: Optional[Filter],
        order_by: Optional[OrderBy],
        limit: Optional[int],
        offset: Optional[int],
        transaction: Optional[AsyncTransaction],
    ) -> List[TAsyncBareModel]:
        if filter_:
            for key, value in filter_.items():
                query = cls._add_filter(query, key, value)

        if order_by is not None:
            for order_by_item in order_by:
                field, direction = order_by_item
                query = query.order_by(field, direction=direction)  # type: ignore
        if limit is not None:
            query = query.limit(limit)  # type: ignore
        if offset is not None:
            query = query.offset(offset)  # type: ignore

        return [
            cls._create_from_doc_data(doc_id, doc_dict)
            async for doc_id, doc_dict in (
                (doc.id, doc.to_dict()) async for doc in query.stream(transaction=transaction)  # type: ignore
            )
            if doc_dict is not None
        ]

    @classmethod
    async def count(
        cls: Type[TAsyncBareModel],
        filter_: Optional[Filter] = None,
        transaction: Optional[AsyncTransaction] = None,
    ) -> int:
        """
        Returns the number of models matching the given filter.

        Example: `Company.count()`.
        Example: `Company.count({"owner.first_name": "John"})`.

        :param filter_: The filter criteria.
        :param transaction: Optional transaction to use.
        :return: Number of matching models.
        """
        _check_legacy_writer(transaction)
        return await cls._count_in(cls._get_col_ref(), filter_, transaction)

    @classmethod
    async def _count_in(
        cls,
        query: Union[AsyncQuery, AsyncCollectionReference],
        filter_: Optional[Filter],
        transaction: Optional[AsyncTransaction],
    ) -> int:
        if filter_:
            for key, value in filter_.items():
                query = cls._add_filter(query, key, value)

        # Firestore's sync aggregation annotation omits the inner result list.
        aggregation_results: Iterable[List[Any]] = await query.count().get(transaction=transaction)  # type: ignore
        for aggregation_result in aggregation_results:
            if len(aggregation_result) == 0:
                continue
            return int(aggregation_result[0].value)
        return 0

    @classmethod
    def _create_from_doc_data(
        cls: Type[TAsyncBareModel], doc_id: str, data: Dict[str, Any]
    ) -> TAsyncBareModel:
        if cls.__document_id__ in data:
            logger.warning(
                "%s document ID %s contains conflicting %s in data with value %s",
                cls.__name__,
                doc_id,
                cls.__document_id__,
                data[cls.__document_id__],
            )
        data[cls.__document_id__] = doc_id
        model = cls(**data)
        setattr(model, cls.__document_id__, doc_id)
        return model

    @classmethod
    def _add_filter(
        cls, query: Union[AsyncQuery, AsyncCollectionReference], field: str, value: Any
    ) -> Union[AsyncQuery, AsyncCollectionReference]:
        if isinstance(value, dict):
            for f_type in value:
                if f_type not in FIND_TYPES:
                    raise ValueError(
                        f"Unsupported filter type: {f_type}. Supported types are: {', '.join(FIND_TYPES)}"
                    )
                _filter = FieldFilter(field, f_type, value[f_type])
                query: AsyncQuery = query.where(filter=_filter)  # type: ignore
            return query
        else:
            _filter = FieldFilter(field, "==", value)
            query: AsyncQuery = query.where(filter=_filter)  # type: ignore
            return query

    @classmethod
    async def find_one(
        cls: Type[TAsyncBareModel],
        filter_: Optional[Filter] = None,
        order_by: Optional[OrderBy] = None,
        transaction: Optional[AsyncTransaction] = None,
    ) -> TAsyncBareModel:
        """
        Returns one model from the DB based on a filter.

        :param filter_: The filter criteria.
        :param order_by: List of columns and direction to order results by.
        :return: The model instance.
        :raise ModelNotFoundError: If the entry is not found.
        """
        model = await cls.find(
            filter_, limit=1, order_by=order_by, transaction=transaction
        )
        try:
            return model[0]
        except IndexError as e:
            raise ModelNotFoundError(f"No '{cls.__name__}' found") from e

    @classmethod
    async def get_by_doc_id(
        cls: Type[TAsyncBareModel],
        doc_id: str,
        transaction: Optional[AsyncTransaction] = None,
    ) -> TAsyncBareModel:
        """
        Returns a model based on the document ID.

        :param doc_id: The document ID of the entry.
        :param transaction: Optional transaction to use.
        :return: The model.
        :raise ModelNotFoundError: Raised if no matching document is found.
        """

        _check_legacy_writer(transaction)
        cls._validate_lookup_id(doc_id)
        return await cls._get_from(cls._get_col_ref(), doc_id, transaction)

    @classmethod
    def _validate_lookup_id(cls, doc_id: str) -> None:
        try:
            cls._validate_document_id(doc_id)
        except InvalidDocumentID as e:
            # Getting a document with doc_id set to an empty string would raise a
            # google.api_core.exceptions.InvalidArgument exception and a doc_id
            # containing an uneven number of slashes would raise a
            # ValueError("A document must have an even number of path elements") and
            # could even load data from a sub collection instead of the desired one.
            raise ModelNotFoundError(
                f"No '{cls.__name__}' found with {cls.__document_id__} '{doc_id}'"
            ) from e

    @classmethod
    async def _get_from(
        cls: Type[TAsyncBareModel],
        collection: AsyncCollectionReference,
        doc_id: str,
        transaction: Optional[AsyncTransaction],
    ) -> TAsyncBareModel:
        document: DocumentSnapshot = await collection.document(doc_id).get(
            transaction=transaction
        )
        data = document.to_dict()
        if data is None:
            raise ModelNotFoundError(
                f"No '{cls.__name__}' found with {cls.__document_id__} '{doc_id}'"
            )
        return cls._create_from_doc_data(doc_id, data)

    @classmethod
    async def get_by_doc_ids(
        cls: Type[TAsyncBareModel],
        doc_ids: Iterable[str],
        transaction: Optional[AsyncTransaction] = None,
    ) -> List[TAsyncBareModel]:
        """
        Returns models matching the given document IDs.

        Missing documents are omitted from the returned list.

        :param doc_ids: Document IDs to fetch.
        :param transaction: Optional transaction to use.
        :return: List of found models.
        :raise ModelNotFoundError: Raised if a document ID is invalid.
        """
        _check_legacy_writer(transaction)
        refs = cls._lookup_refs(doc_ids)
        if not refs:
            return []
        return await cls._get_many_from(CONFIGURATIONS["db"], refs, transaction)

    @classmethod
    def _lookup_refs(
        cls,
        doc_ids: Iterable[str],
        collection: Optional[AsyncCollectionReference] = None,
    ) -> List[AsyncDocumentReference]:
        refs = []
        for doc_id in doc_ids:
            cls._validate_lookup_id(doc_id)
            if collection is None:
                collection = cls._get_col_ref()
            refs.append(collection.document(doc_id))
        return refs

    @classmethod
    async def _get_many_from(
        cls: Type[TAsyncBareModel],
        client: AsyncClient,
        doc_refs: List[AsyncDocumentReference],
        transaction: Optional[AsyncTransaction],
    ) -> List[TAsyncBareModel]:
        return [
            cls._create_from_doc_data(doc_id, doc_dict)
            async for doc_id, doc_dict in (
                (doc.id, doc.to_dict())
                async for doc in client.get_all(
                    doc_refs,
                    transaction=transaction,
                )
            )
            if doc_dict is not None
        ]

    @classmethod
    async def truncate_collection(cls, batch_size: int = 128) -> int:
        """
        Removes all documents inside a collection.

        :param batch_size: Batch size for listing documents.
        :return: Number of removed documents.
        """
        return await async_truncate_collection(
            col_ref=cls._get_col_ref(),
            batch_size=batch_size,
        )

    @classmethod
    def _get_col_ref(cls) -> AsyncCollectionReference:
        """
        Returns the collection reference.
        """
        return _get_col_ref(cls, cls.__collection__)

    @classmethod
    def get_collection_name(cls) -> str:
        """
        Returns the collection name.
        """
        return get_collection_name(cls, cls.__collection__)

    def _get_doc_ref(self) -> AsyncDocumentReference:
        """
        Returns the document reference.

        :raise DocumentIDError: If the ID is not valid.
        """
        return self._get_col_ref().document(self.get_document_id())  # type: ignore

    @staticmethod
    def _validate_document_id(document_id: str):
        """
        Validates the Document ID is valid.

        Based on information from https://firebase.google.com/docs/firestore/quotas#limits

        :raise DocumentIDError: If the ID is not valid.
        """
        if len(document_id.encode("utf-8")) > 1500:
            raise InvalidDocumentID("Document ID must be no longer than 1,500 bytes")

        if "/" in document_id:
            raise InvalidDocumentID("Document ID cannot contain a forward slash (/)")

        if (
            document_id.startswith("__")
            and document_id.endswith("__")
            and len(document_id) >= 4
        ):
            raise InvalidDocumentID(
                "Document ID cannot match the regular expression __.*__"
            )

        if document_id in (".", ".."):
            raise InvalidDocumentID(
                "Document ID cannot solely consist of a single period (.) or double "
                "periods (..)"
            )

        if document_id == "":
            raise InvalidDocumentID("Document ID cannot be an empty string")


class AsyncModel(AsyncBareModel):
    __document_id__: str = "id"
    id: Optional[str] = None

    @classmethod
    async def get_by_id(
        cls: Type[TAsyncBareModel],
        id_: str,
        transaction: Optional[AsyncTransaction] = None,
    ) -> TAsyncBareModel:
        """
        Get single model by document ID.

        :param id_: Document ID.
        :param transaction: Optional transaction to use.
        :raises ModelNotFoundError: If no model was found by given id.
        """
        return await cls.get_by_doc_id(id_, transaction=transaction)

    @classmethod
    async def get_by_ids(
        cls: Type[TAsyncBareModel],
        ids: Iterable[str],
        transaction: Optional[AsyncTransaction] = None,
    ) -> List[TAsyncBareModel]:
        """
        Get models by document IDs.

        :param ids: Document IDs.
        :param transaction: Optional transaction to use.
        """
        return await cls.get_by_doc_ids(ids, transaction=transaction)


class AsyncBareSubCollection(ABC):
    __collection_tpl__: Optional[str] = None
    __document_id__: str

    @classmethod
    def model_for(cls, parent, model_class):
        """
        Returns the model for this subcollection.
        """
        parent_props = parent.model_dump(by_alias=True)

        name = model_class.__name__
        ic = type(name, (model_class,), {})
        ic.__collection_cls__ = cls
        ic.__collection__ = cls.__collection_tpl__.format(**parent_props)
        ic.__document_id__ = cls.__document_id__
        if isinstance(parent, AsyncBareModel):
            ic.__parent_store_id__ = (
                parent._firedantic_store_id or parent.__parent_store_id__
            )

        return ic


class AsyncBareSubModel(AsyncBareModel, ABC):
    __collection_cls__: "AsyncBareSubCollection"
    __collection__: Optional[str] = None
    __document_id__: str

    class Collection(AsyncBareSubCollection, ABC):
        pass

    @classmethod
    def _create(cls: Type[TAsyncBareSubModel], **kwargs) -> TAsyncBareSubModel:
        return cls(  # type: ignore
            **kwargs,
        )

    @classmethod
    def _get_col_ref(cls) -> AsyncCollectionReference:
        """
        Returns the collection reference.
        """
        if cls.__parent_store_id__ is not None:
            raise StoreMismatchError("Use the originating store for this subcollection")
        if cls.__collection__ is None or "{" in cls.__collection__:
            raise CollectionNotDefined(
                f"{cls.__name__} is not properly prepared. "
                f"You should use {cls.__name__}.model_for(parent)"
            )
        return _get_col_ref(cls.__collection_cls__, cls.__collection__)

    @classmethod
    def model_for(cls, parent):
        """
        Returns the model for this submodel.
        """
        return cls.Collection.model_for(parent, cls)


class AsyncSubModel(AsyncBareSubModel):
    id: Optional[str] = None

    @classmethod
    async def get_by_id(
        cls: Type[TAsyncBareSubModel],
        id_: str,
        transaction: Optional[AsyncTransaction] = None,
    ) -> TAsyncBareSubModel:
        """
        Get single item by document ID

        :param id_: Document ID.
        :param transaction: Optional transaction to use.
        :raises ModelNotFoundError:
        """
        return await cls.get_by_doc_id(id_, transaction=transaction)

    @classmethod
    async def get_by_ids(
        cls: Type[TAsyncBareSubModel],
        ids: Iterable[str],
        transaction: Optional[AsyncTransaction] = None,
    ) -> List[TAsyncBareSubModel]:
        """
        Get items by document IDs.

        :param ids: Document IDs.
        :param transaction: Optional transaction to use.
        """
        return await cls.get_by_doc_ids(ids, transaction=transaction)


class AsyncSubCollection(AsyncBareSubCollection, ABC):
    __document_id__ = "id"
    __model_cls__: Type[AsyncSubModel]
