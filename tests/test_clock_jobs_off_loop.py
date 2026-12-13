"""The scheduled jobs never hold the event loop, and a job that died with the server isn't run again right away
(live 2026-12-12/13: the price pages job grouped thousands of titles on the event loop, Render's 5 s health check
failed every 4 minutes until the instance was killed, and the restarted clock ran the same overdue job again)."""
import asyncio
import json
import threading
import time

import pytest

from app import agent, db, deals, llm, main, pages


@pytest.fixture(autouse=True)
def _own_database(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "STATE_FILE", tmp_path / "llm_state.json")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "prices.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield
    db.close()


A56 = {"brand": "Samsung", "line": "Galaxy A56", "size": "256 GB", "kind": "smartphone"}


async def _none(picks, *a, **kw):
    return [], [], 0


def _on_loop_thread() -> bool:
    return threading.current_thread() is threading.main_thread()


def test_price_pages_group_the_titles_off_the_event_loop(monkeypatch):
    db.save_catalog([{"url": "https://j.eg/a56", "store": "Jumia", "title": "Samsung Galaxy A56 256GB", "price": 23000,
                      "image": ""}], "EG", "phones")
    db.save_understood([("https://j.eg/a56", json.dumps(A56), "")])
    where = []
    real = pages.groups

    def groups(rows):
        where.append(_on_loop_thread())
        return real(rows)
    monkeypatch.setattr(pages, "groups", groups)
    monkeypatch.setattr(agent, "checked_only", _none)
    asyncio.run(pages.build())
    assert where == [False]


def test_deals_read_their_candidates_and_results_off_the_event_loop(monkeypatch):
    where = []
    for name in ("_ordered_candidates", "_confirmed"):
        real = getattr(deals, name)

        def spy(*a, _real=real, _name=name):
            where.append((_name, _on_loop_thread()))
            return _real(*a)
        monkeypatch.setattr(deals, name, spy)
    monkeypatch.setattr(agent, "checked_only", _none)
    asyncio.run(deals.build())
    assert where == [("_ordered_candidates", False), ("_confirmed", False)]


def test_a_job_that_died_with_the_server_waits_before_it_runs_again():
    now = time.time()
    beats = {"clock-pages": {"start": now - 600, "ok": now - 9000, "failed": None},   # started, never ended
             "clock-deals": {"start": now - 600, "ok": now - 500, "failed": None},    # ended
             "clock-prices": {"start": now - 4 * 3600, "ok": None, "failed": None}}  # long ago: due again
    assert main.died_with_server(beats, now) == {"pages": now - 600}


def test_the_clock_marks_each_job_start_and_end(monkeypatch):
    async def job():
        pass
    monkeypatch.setattr(main, "_JOB_STARTED", {})
    monkeypatch.setattr(main, "_CLOCK_JOBS", {**main._CLOCK_JOBS, "pages": job})
    monkeypatch.setattr(main, "clock_due", lambda runs, now=None: ["pages"])
    asyncio.run(main._clock_round())
    beat = db.job_beats()["clock-pages"]
    assert beat["start"] and beat["ok"] >= beat["start"]
    assert main.died_with_server(db.job_beats()) == {}
