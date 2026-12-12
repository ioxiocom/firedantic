"""Explicit, independent Firestore stores. No global configuration is required."""

from dataclasses import dataclass, field
from typing import Any, Iterable, List, Optional, Type
from uuid import UUID, uuid4

from google.cloud.firestore_v1 import (
    Client,
    CollectionReference,
    DocumentReference,
    Transaction,
    WriteBatch,
)

from firedantic._sync.model import BareModel, Filter, Number, OrderBy, TBareModel
from firedantic.exceptions import (
    CollectionNotDefined,
    InvalidDocumentID,
    ModelNotFoundError,
    StoreMismatchError,
)


@dataclass(frozen=True, eq=False)
class Store:
    """Route model operations through a caller-owned client and collection prefix.

    Reuse the same store for a unit of work. A model, batch or transaction bound
    to this instance cannot be passed to another store, even on the same client.
    """

    client: Client
    prefix: str = ""
    _id: UUID = field(default_factory=uuid4, init=False, repr=False)

    def __post_init__(self) -> None:
        if "/" in self.prefix:
            parts = self.prefix.split("/")
            if parts[-1] or len(parts) % 2 != 1 or not all(parts[:-1]):
                raise ValueError(
                    "A path prefix must end at a document, e.g. tenants/west/"
                )
            try:
                for part in parts[:-1]:
                    BareModel._validate_document_id(part)
            except InvalidDocumentID as exc:
                raise ValueError("Invalid path prefix") from exc

    def _collection(
        self, model: Type[BareModel], transaction: Optional[Transaction]
    ) -> CollectionReference:
        self._check_writer(transaction)
        if model.__parent_store_id__ not in (None, self._id):
            raise StoreMismatchError("Subcollection belongs to another store")
        name = model.__collection__
        if not name or "{" in name:
            raise CollectionNotDefined(
                f"Missing or unresolved collection for {model.__name__}"
            )
        return self.client.collection(self.prefix + name)

    def _bind(self, model: TBareModel) -> TBareModel:
        origin = model._firedantic_store_id or model.__parent_store_id__
        if origin is not None and origin != self._id:
            raise StoreMismatchError("Model belongs to another store")
        model._firedantic_store_id = self._id
        return model

    def _document(
        self, model: BareModel, *, allow_new: bool = False
    ) -> DocumentReference:
        doc_id = model.get_document_id()
        if doc_id is None and not allow_new:
            raise ModelNotFoundError("Missing document ID")
        # Bind before the first await, including for auto-generated document IDs.
        self._bind(model)
        return self._collection(type(model), None).document(doc_id)

    def transaction(self, **kwargs: Any) -> Transaction:
        """Create a native transaction for use with Firestore's transaction decorator."""
        transaction = self.client.transaction(**kwargs)
        setattr(transaction, "_firedantic_store_id", self._id)
        return transaction

    def batch(self) -> WriteBatch:
        """Create a native write batch. The caller commits it."""
        batch = self.client.batch()
        setattr(batch, "_firedantic_store_id", self._id)
        return batch

    def _check_writer(self, writer: Optional[WriteBatch]) -> None:
        if (
            writer is not None
            and getattr(writer, "_firedantic_store_id", None) != self._id
        ):
            raise StoreMismatchError("Use a batch or transaction created by this store")

    def _writer(
        self, transaction: Optional[Transaction], batch: Optional[WriteBatch]
    ) -> Optional[WriteBatch]:
        if transaction is not None and batch is not None:
            raise ValueError("Specify either transaction or batch, not both")
        writer = transaction if transaction is not None else batch
        self._check_writer(writer)
        return writer

    def get(
        self,
        model: Type[TBareModel],
        doc_id: str,
        *,
        transaction: Optional[Transaction] = None,
    ) -> TBareModel:
        """Fetch a model or raise ModelNotFoundError."""
        collection = self._collection(model, transaction)
        model._validate_lookup_id(doc_id)
        return self._bind(model._get_from(collection, doc_id, transaction))

    def get_many(
        self,
        model: Type[TBareModel],
        doc_ids: Iterable[str],
        *,
        transaction: Optional[Transaction] = None,
    ) -> List[TBareModel]:
        """Batch-fetch models, omitting missing documents."""
        collection = self._collection(model, transaction)
        refs = model._lookup_refs(doc_ids, collection)
        if not refs:
            return []
        rows = model._get_many_from(self.client, refs, transaction)
        return [self._bind(row) for row in rows]

    def find(
        self,
        model: Type[TBareModel],
        filter_: Optional[Filter] = None,
        *,
        order_by: Optional[OrderBy] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        transaction: Optional[Transaction] = None,
    ) -> List[TBareModel]:
        """Query a collection using the same operators as Model.find."""
        collection = self._collection(model, transaction)
        rows = model._find_in(collection, filter_, order_by, limit, offset, transaction)
        return [self._bind(row) for row in rows]

    def find_one(
        self,
        model: Type[TBareModel],
        filter_: Optional[Filter] = None,
        *,
        order_by: Optional[OrderBy] = None,
        transaction: Optional[Transaction] = None,
    ) -> TBareModel:
        """Return the first match or raise ModelNotFoundError."""
        rows = self.find(
            model, filter_, order_by=order_by, limit=1, transaction=transaction
        )
        if not rows:
            raise ModelNotFoundError(f"No '{model.__name__}' found")
        return rows[0]

    def count(
        self,
        model: Type[BareModel],
        filter_: Optional[Filter] = None,
        *,
        transaction: Optional[Transaction] = None,
    ) -> int:
        """Count matches in this store's collection."""
        return model._count_in(
            self._collection(model, transaction), filter_, transaction
        )

    def save(
        self,
        model: BareModel,
        *,
        exclude_unset: bool = False,
        exclude_none: bool = False,
        transaction: Optional[Transaction] = None,
        batch: Optional[WriteBatch] = None,
    ) -> None:
        """Bind and save a model. New IDs are assigned even for queued writes."""
        writer = self._writer(transaction, batch)
        model._save_to(
            self._document(model, allow_new=True), writer, exclude_unset, exclude_none
        )

    def reload(
        self, model: BareModel, *, transaction: Optional[Transaction] = None
    ) -> None:
        """Refresh an existing model in place."""
        self._check_writer(transaction)
        doc_id = model.get_document_id()
        if doc_id is None:
            raise ModelNotFoundError("Can not reload unsaved model")
        self._bind(model)
        updated = self.get(type(model), doc_id, transaction=transaction)
        model.__dict__.update(updated.__dict__)

    def increment(
        self,
        model: BareModel,
        field: str,
        amount: Number = 1,
        *,
        transaction: Optional[Transaction] = None,
        batch: Optional[WriteBatch] = None,
    ) -> None:
        """Increment a field; queued writes need a reload after commit."""
        writer = self._writer(transaction, batch)
        model._increment_at(self._document(model), field, amount, writer)

    def delete(
        self,
        model: BareModel,
        *,
        transaction: Optional[Transaction] = None,
        batch: Optional[WriteBatch] = None,
    ) -> None:
        """Delete a document in this store."""
        writer = self._writer(transaction, batch)
        ref = self._document(model)
        if writer is not None:
            writer.delete(ref)
        else:
            ref.delete()
