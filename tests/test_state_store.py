"""Unit tests for StateStore and the child-credit helpers (Requirements 9.2, 9.3, 9.5).

No real AWS: an in-memory fake low-level DynamoDB client implements just the
calls and expressions StateStore uses.
"""
import copy
import re

import pytest
from botocore.exceptions import ClientError

import devops_agent_credit_split as m
from devops_agent_credit_split import (
    CreditRecord,
    RunInProgress,
    StateStore,
    child_credit_ids,
    find_child_credit_owner,
)

TABLE = "state-table"
MONTH = "2025-06"
NOW = 1_000_000


def _cond_failed(op):
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}}, op
    )


class FakeDynamo:
    """Minimal in-memory DynamoDB low-level client."""

    def __init__(self, page_size=None):
        self.items = {}
        self.page_size = page_size
        self.query_calls = 0

    @staticmethod
    def _key(item):
        return (item["pk"]["S"], item["sk"]["S"])

    def put_item(self, TableName, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        existing = self.items.get(self._key(Item))
        if ConditionExpression == "attribute_not_exists(pk) OR expires_at < :now":
            now = int(ExpressionAttributeValues[":now"]["N"])
            if existing is not None and not int(existing["expires_at"]["N"]) < now:
                raise _cond_failed("PutItem")
        elif ConditionExpression is not None:
            raise AssertionError("unexpected condition " + ConditionExpression)
        self.items[self._key(Item)] = copy.deepcopy(Item)

    def delete_item(self, TableName, Key, ConditionExpression=None, ExpressionAttributeValues=None):
        k = self._key(Key)
        existing = self.items.get(k)
        if ConditionExpression == "run_id = :rid":
            if existing is None or existing["run_id"] != ExpressionAttributeValues[":rid"]:
                raise _cond_failed("DeleteItem")
        elif ConditionExpression is not None:
            raise AssertionError("unexpected condition " + ConditionExpression)
        self.items.pop(k, None)

    def get_item(self, TableName, Key, ConsistentRead=False):
        item = self.items.get(self._key(Key))
        return {"Item": copy.deepcopy(item)} if item else {}

    def query(self, TableName, KeyConditionExpression, ExpressionAttributeValues,
              ConsistentRead=False, ExclusiveStartKey=None):
        self.query_calls += 1
        pk = ExpressionAttributeValues[":pk"]["S"]
        prefix = ExpressionAttributeValues[":prefix"]["S"]
        keys = sorted(k for k in self.items if k[0] == pk and k[1].startswith(prefix))
        if ExclusiveStartKey:
            last = self._key(ExclusiveStartKey)
            keys = [k for k in keys if k > last]
        response = {}
        if self.page_size and len(keys) > self.page_size:
            keys = keys[: self.page_size]
            response["LastEvaluatedKey"] = {"pk": {"S": keys[-1][0]}, "sk": {"S": keys[-1][1]}}
        response["Items"] = [copy.deepcopy(self.items[k]) for k in keys]
        return response

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues):
        item = self.items.get(self._key(Key))
        if item is None:
            raise _cond_failed("UpdateItem")
        index = int(re.search(r"#c\[(\d+)\]", ConditionExpression).group(1))
        assert ExpressionAttributeNames["#c"] == "children"
        assert ExpressionAttributeNames["#t"] == "transferred"
        assert f"#c[{index}].#t = :true" in UpdateExpression
        children = item["children"]["L"]
        if index >= len(children) or children[index]["M"]["creditId"] != ExpressionAttributeValues[":cid"]:
            raise _cond_failed("UpdateItem")
        children[index]["M"]["transferred"] = ExpressionAttributeValues[":true"]
        item["updated_at"] = ExpressionAttributeValues[":now"]


def make_record(credit_id="c1", month=MONTH, children=(), state="split", run_id="r1"):
    return CreditRecord(
        month=month, credit_id=credit_id, state=state, run_id=run_id,
        plan={"kind": "split"}, real_call_started=True,
        children=[
            {"creditId": cid, "accountId": "222222222222", "amount": "1.00", "transferred": False}
            for cid in children
        ],
        updated_at=5,
    )


@pytest.fixture
def db():
    return FakeDynamo()


@pytest.fixture
def store(db):
    return StateStore(db, TABLE)


# --- lock -------------------------------------------------------------------

def test_acquire_lock_on_empty_table_writes_lock_with_expiry(store, db):
    store.acquire_lock(MONTH, "run-a", NOW)
    item = db.items[(f"MONTH#{MONTH}", "LOCK")]
    assert item["run_id"]["S"] == "run-a"
    assert int(item["expires_at"]["N"]) == NOW + m.LOCK_TTL_SECONDS


def test_acquire_lock_custom_ttl(store, db):
    store.acquire_lock(MONTH, "run-a", NOW, ttl_seconds=60)
    assert db.items[(f"MONTH#{MONTH}", "LOCK")]["expires_at"]["N"] == str(NOW + 60)


def test_acquire_lock_held_raises_run_in_progress_and_keeps_owner(store, db):
    store.acquire_lock(MONTH, "run-a", NOW)
    with pytest.raises(RunInProgress):
        store.acquire_lock(MONTH, "run-b", NOW + 10)
    assert db.items[(f"MONTH#{MONTH}", "LOCK")]["run_id"]["S"] == "run-a"


def test_acquire_lock_different_month_is_independent(store):
    store.acquire_lock(MONTH, "run-a", NOW)
    store.acquire_lock("2025-07", "run-b", NOW)


def test_expired_lock_is_taken_over(store, db):
    store.acquire_lock(MONTH, "run-a", NOW)
    store.acquire_lock(MONTH, "run-b", NOW + m.LOCK_TTL_SECONDS + 1)
    item = db.items[(f"MONTH#{MONTH}", "LOCK")]
    assert item["run_id"]["S"] == "run-b"
    assert int(item["expires_at"]["N"]) == NOW + m.LOCK_TTL_SECONDS + 1 + m.LOCK_TTL_SECONDS


def test_lock_not_expired_at_exact_expiry_time(store):
    store.acquire_lock(MONTH, "run-a", NOW)
    with pytest.raises(RunInProgress):
        store.acquire_lock(MONTH, "run-b", NOW + m.LOCK_TTL_SECONDS)


def test_acquire_lock_other_client_error_propagates():
    class Broken(FakeDynamo):
        def put_item(self, **kwargs):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")

    with pytest.raises(ClientError):
        StateStore(Broken(), TABLE).acquire_lock(MONTH, "run-a", NOW)


def test_release_lock_by_owner_deletes_it(store, db):
    store.acquire_lock(MONTH, "run-a", NOW)
    store.release_lock(MONTH, "run-a")
    assert (f"MONTH#{MONTH}", "LOCK") not in db.items
    store.acquire_lock(MONTH, "run-b", NOW)  # free again


def test_release_lock_by_non_owner_leaves_lock(store, db):
    store.acquire_lock(MONTH, "run-a", NOW)
    store.release_lock(MONTH, "run-b")  # no exception
    assert db.items[(f"MONTH#{MONTH}", "LOCK")]["run_id"]["S"] == "run-a"


def test_release_lock_when_absent_is_noop(store):
    store.release_lock(MONTH, "run-a")


def test_release_after_takeover_does_not_remove_new_owner_lock(store, db):
    store.acquire_lock(MONTH, "run-a", NOW)
    store.acquire_lock(MONTH, "run-b", NOW + m.LOCK_TTL_SECONDS + 1)
    store.release_lock(MONTH, "run-a")
    assert db.items[(f"MONTH#{MONTH}", "LOCK")]["run_id"]["S"] == "run-b"


def test_release_lock_other_client_error_propagates():
    class Broken(FakeDynamo):
        def delete_item(self, **kwargs):
            raise ClientError({"Error": {"Code": "InternalServerError"}}, "DeleteItem")

    with pytest.raises(ClientError):
        StateStore(Broken(), TABLE).release_lock(MONTH, "run-a")


# --- load_month / put_state -------------------------------------------------

def test_load_month_empty(store):
    assert store.load_month(MONTH) == []


def test_put_state_then_load_month_round_trips(store):
    rec = make_record("c1", children=["k1", "k2"])
    rec.failed_step = "transfer"
    rec.last_error = "boom"
    store.put_state(rec)
    assert store.load_month(MONTH) == [rec]


def test_load_month_excludes_lock_and_other_months(store):
    store.acquire_lock(MONTH, "run-a", NOW)
    store.put_state(make_record("c1"))
    store.put_state(make_record("c2", month="2025-05"))
    loaded = store.load_month(MONTH)
    assert [r.credit_id for r in loaded] == ["c1"]


def test_load_month_follows_pages():
    db = FakeDynamo(page_size=2)
    store = StateStore(db, TABLE)
    for i in range(5):
        store.put_state(make_record(f"c{i}"))
    loaded = store.load_month(MONTH)
    assert sorted(r.credit_id for r in loaded) == [f"c{i}" for i in range(5)]
    assert db.query_calls == 3


# --- child credit lookup ----------------------------------------------------

def test_find_child_credit_owner_returns_owning_record():
    a = make_record("a", children=["a1", "a2"])
    b = make_record("b", children=["b1"])
    assert find_child_credit_owner([a, b], "b1") is b
    assert find_child_credit_owner([a, b], "a2") is a


def test_find_child_credit_owner_unknown_or_original_id_is_none():
    a = make_record("a", children=["a1"])
    assert find_child_credit_owner([a], "zzz") is None
    assert find_child_credit_owner([a], "a") is None  # an original is not a child
    assert find_child_credit_owner([], "a1") is None


def test_child_credit_ids_collects_all_children():
    records = [make_record("a", children=["a1", "a2"]), make_record("b", children=["b1"]),
               make_record("c")]
    assert child_credit_ids(records) == {"a1", "a2", "b1"}
    assert child_credit_ids([]) == set()


def test_lookup_works_on_loaded_records(store):
    store.put_state(make_record("a", children=["a1"]))
    records = store.load_month(MONTH)
    assert find_child_credit_owner(records, "a1").credit_id == "a"
    assert child_credit_ids(records) == {"a1"}


# --- mark_child_transferred -------------------------------------------------

def test_mark_child_transferred_sets_only_that_child(store):
    store.put_state(make_record("a", children=["a1", "a2", "a3"]))
    store.mark_child_transferred(MONTH, "a", "a2", 777)
    rec = store.load_month(MONTH)[0]
    assert [c["transferred"] for c in rec.children] == [False, True, False]
    assert rec.updated_at == 777
    assert [c["creditId"] for c in rec.children] == ["a1", "a2", "a3"]


def test_mark_child_transferred_is_idempotent(store):
    store.put_state(make_record("a", children=["a1"]))
    store.mark_child_transferred(MONTH, "a", "a1", 1)
    store.mark_child_transferred(MONTH, "a", "a1", 2)
    assert store.load_month(MONTH)[0].children[0]["transferred"] is True


def test_mark_child_transferred_missing_record_raises_key_error(store):
    with pytest.raises(KeyError):
        store.mark_child_transferred(MONTH, "nope", "x", 1)


def test_mark_child_transferred_unknown_child_raises_key_error(store):
    store.put_state(make_record("a", children=["a1"]))
    with pytest.raises(KeyError):
        store.mark_child_transferred(MONTH, "a", "other", 1)
    assert store.load_month(MONTH)[0].children[0]["transferred"] is False
