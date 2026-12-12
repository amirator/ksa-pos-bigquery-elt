"""BigQuery sandbox expiry: regression tests for the scheduled-run failure of 23 Nov - 7 Dec 2026.

Real failure (GitHub Actions, scheduled runs):
  403 PATCH .../tables/sama_pos_a: Billing has not been enabled for this project ...
  Table expiration time must be less than 60 days while in sandbox mode.
Cause: keep_alive() pushed every unchanged table's expiry to now + 59 days. The sandbox counts the
60 days from the table's creation, so that worked on the first day and was refused afterwards.

These tests use a small fake of the BigQuery client that enforces the same rule, so no
credentials and no cloud calls are needed.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import Forbidden, NotFound

from pos_elt import load as load_mod
from pos_elt.warehouse import RECYCLE_WITHIN_DAYS, SANDBOX_KEEP_DAYS, BigQueryWarehouse

NOW = datetime.now(timezone.utc)


class FakeSandboxClient:
    """Tables with created/expires; update_table refuses expires beyond created + 60 days."""

    def __init__(self, tables):
        self.tables = tables  # ref -> SimpleNamespace(created, expires, rows)
        self.calls = []

    def get_table(self, ref):
        if ref not in self.tables:
            raise NotFound(ref)
        return self.tables[ref]

    def update_table(self, t, fields):
        self.calls.append(("update", fields))
        if t.expires - t.created >= timedelta(days=60):
            raise Forbidden("Table expiration time must be less than 60 days while in sandbox mode.")

    def delete_table(self, ref, not_found_ok=False):
        self.calls.append(("delete", ref))
        if ref not in self.tables and not not_found_ok:
            raise NotFound(ref)
        self.tables.pop(ref, None)

    def copy_table(self, src, dst):
        self.calls.append(("copy", src, dst))
        old = self.tables[src]
        self.tables[dst] = SimpleNamespace(created=NOW, expires=NOW + timedelta(days=60), rows=list(old.rows))
        return SimpleNamespace(result=lambda: None)


def make_wh(tables):
    wh = BigQueryWarehouse.__new__(BigQueryWarehouse)
    wh.client = FakeSandboxClient(tables)
    wh.project, wh.raw, wh._datasets = "p", "pos_raw", set()
    return wh


def table(age_days, left_days, rows=()):
    created = NOW - timedelta(days=age_days)
    return SimpleNamespace(created=created, expires=NOW + timedelta(days=left_days), rows=list(rows))


def test_keep_alive_never_requests_beyond_creation_plus_cap():
    # the 21 Nov table, touched by the 23 Nov scheduled run: 2 days old, expires at creation + 59 days
    t = table(age_days=2, left_days=57)
    wh = make_wh({"p.pos_raw.sama_pos_a": t})
    assert wh.keep_alive("sama_pos_a") is None  # already at the cap: no PATCH, so no 403
    assert wh.client.calls == []


def test_keep_alive_extends_a_young_table_within_the_cap():
    t = table(age_days=0, left_days=30)
    wh = make_wh({"p.pos_raw.x": t})
    assert wh.keep_alive("x") is not None
    assert t.expires - t.created <= timedelta(days=SANDBOX_KEEP_DAYS, minutes=1)
    assert wh.client.calls == [("update", ["expires"])]


def test_keep_alive_is_a_noop_when_nothing_expires():
    t = SimpleNamespace(created=NOW, expires=None, rows=[])
    assert make_wh({"p.pos_raw.x": t}).keep_alive("x") is None


def test_the_old_behaviour_really_was_refused():
    t = table(age_days=2, left_days=57)
    t.expires = NOW + timedelta(days=59)  # what the old keep_alive asked for
    with pytest.raises(Forbidden):
        FakeSandboxClient({}).update_table(t, ["expires"])


def test_recycle_drops_a_raw_table_close_to_expiry_only():
    wh = make_wh({"p.pos_raw.a": table(40, RECYCLE_WITHIN_DAYS - 1), "p.pos_raw.b": table(10, 50)})
    assert wh.recycle_if_expiring("a") is True
    assert wh.recycle_if_expiring("b") is False
    assert wh.recycle_if_expiring("missing") is False
    assert set(wh.client.tables) == {"p.pos_raw.b"}


def test_recycle_keeps_load_log_history():
    wh = make_wh({"p.pos_raw.load_log": table(45, 10, rows=["r1", "r2", "r3"])})
    assert wh.recycle_if_expiring("load_log", preserve_rows=True) is True
    t = wh.client.tables["p.pos_raw.load_log"]
    assert t.rows == ["r1", "r2", "r3"]
    assert t.expires - NOW > timedelta(days=50)  # fresh lifetime
    assert "p.pos_raw.load_log__recycle" not in wh.client.tables


def test_recycle_restores_load_log_after_an_interrupted_run():
    wh = make_wh({"p.pos_raw.load_log__recycle": table(0, 60, rows=["r1", "r2"])})
    assert wh.recycle_if_expiring("load_log", preserve_rows=True) is True
    assert wh.client.tables["p.pos_raw.load_log"].rows == ["r1", "r2"]
    assert "p.pos_raw.load_log__recycle" not in wh.client.tables


def test_load_all_reloads_a_recycled_table_even_if_the_file_is_unchanged(monkeypatch):
    calls = []

    class Wh:
        kind, raw = "bigquery", "pos_raw"

        def __init__(self):
            self.dropped = {"sama_pos_a"}

        def ensure_dataset(self, n): pass
        def recycle_if_expiring(self, t, preserve_rows=False): return t in self.dropped and not preserve_rows
        def last_successful_sha(self, k): return load_mod.file_sha256(load_mod.RAW / f"{load_mod.DATASETS[k]['dataset_id']}.csv")
        def table_exists(self, t): return t not in self.dropped
        def keep_alive(self, t): calls.append(("keep_alive", t)); return None
        def load_dataframe(self, t, df, schema, mode="truncate"): calls.append((mode, t)); return len(df)

    log, ok = load_mod.load_all(Wh())
    status = {r["raw_table"]: r["status"] for r in log}
    assert ok and status["sama_pos_a"] == "loaded" and status["sama_pos_b"] == "skipped_unchanged"
    assert ("truncate", "sama_pos_a") in calls
