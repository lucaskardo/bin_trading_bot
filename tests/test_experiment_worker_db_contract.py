from __future__ import annotations

import sys
import types

import scripts.experiment_worker as ew


class DummyConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_worker_one_shot_closes_official_conn(monkeypatch):
    exp_conn = object()
    off_conn = DummyConn()

    monkeypatch.setattr(ew, "init_experiment_db", lambda path: exp_conn)
    monkeypatch.setattr(ew, "_open_official_conn", lambda: off_conn)
    monkeypatch.setattr(ew, "do_worker_pass", lambda experiment_conn, official_conn: {"ok": True})
    monkeypatch.setattr(sys, "argv", ["experiment_worker.py"])

    ew.main()
    assert off_conn.closed is True


def test_worker_loop_closes_official_conn_each_pass(monkeypatch):
    exp_conn = object()
    off_conn = DummyConn()
    calls = {"n": 0}

    monkeypatch.setattr(ew, "init_experiment_db", lambda path: exp_conn)
    monkeypatch.setattr(ew, "_open_official_conn", lambda: off_conn)

    def fake_do_worker_pass(experiment_conn, official_conn):
        calls["n"] += 1
        return {"ok": True, "n": calls["n"]}

    def fake_sleep(_seconds):
        raise SystemExit(0)

    monkeypatch.setattr(ew, "do_worker_pass", fake_do_worker_pass)
    monkeypatch.setattr(ew.time, "sleep", fake_sleep)
    monkeypatch.setattr(sys, "argv", ["experiment_worker.py", "--loop"])

    try:
        ew.main()
    except SystemExit:
        pass

    assert calls["n"] == 1
    assert off_conn.closed is True
