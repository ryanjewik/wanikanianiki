"""A full refresh goes to WaniKani and puts the server's copy right too.

The phone keeps its copy with diffs, and a diff never recovers a change it
missed; `fresh` is the full pull that does. Without it, a lesson done on the
website stayed a lesson in the app, and starting it was refused every time.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx2 as httpx

from app.api.deps import optional_db_session, wanikani_client
from app.db import repository as repo
from app.main import create_app

RAW = {
    "id": 876055250,
    "data": {
        "subject_id": 440,
        "subject_type": "kanji",
        "srs_stage": 1,
        "unlocked_at": "2026-09-20T00:00:00Z",
        "started_at": "2026-09-25T18:52:07Z",
        "passed_at": None,
        "available_at": "2026-09-25T20:00:00Z",
        "burned_at": None,
    },
}


RAW_SUBJECT = {
    "id": 440,
    "object": "kanji",
    "data_updated_at": "2026-09-01T00:00:00Z",
    "data": {
        "characters": "体",
        "level": 4,
        "slug": "体",
        "meanings": [{"meaning": "Body", "primary": True, "accepted_answer": True}],
        "readings": [],
        "component_subject_ids": [],
        "amalgamation_subject_ids": [],
        "visually_similar_subject_ids": [],
    },
}


class FakeClient:
    def __init__(self):
        self.calls = []
        self.subject_calls = []

    async def get_assignments(self, **kwargs):
        self.calls.append(kwargs)
        return [RAW]

    async def get_subjects(self, **kwargs):
        self.subject_calls.append(kwargs)
        return [RAW_SUBJECT]


def _wire(monkeypatch, client, *, known_subjects, writes):
    """The app with WaniKani and the database faked; `writes` records the order."""

    async def fake_user(_session):
        return SimpleNamespace(id=1)

    async def fake_known(_session):
        return set(known_subjects)

    async def fake_upsert_subjects(_session, subjects, updated_at=None):
        writes.append(("subjects", [s.id for s in subjects]))
        return len(subjects)

    async def fake_upsert(_session, user_id, assignments):
        writes.append(("assignments", [a.id for a in assignments]))
        return len(assignments)

    monkeypatch.setattr(repo, "get_default_user", fake_user)
    monkeypatch.setattr(repo, "get_known_subject_ids", fake_known)
    monkeypatch.setattr(repo, "upsert_subjects", fake_upsert_subjects)
    monkeypatch.setattr(repo, "upsert_assignments", fake_upsert)

    app = create_app()

    async def session_override():
        yield object()

    app.dependency_overrides[optional_db_session] = session_override
    app.dependency_overrides[wanikani_client] = lambda: client
    return app


async def test_fresh_pulls_everything_live_and_refreshes_the_server_copy(monkeypatch):
    client = FakeClient()
    writes = []
    app = _wire(monkeypatch, client, known_subjects={440}, writes=writes)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.get("/api/assignments?fresh=true")

    assert response.status_code == 200
    assert [a["id"] for a in response.json()] == [876055250]
    # Every assignment -- no cursor -- and the server's copy updated with them.
    assert client.calls == [
        {
            "updated_after": None,
            "immediately_available_for_lessons": None,
            "immediately_available_for_review": None,
        }
    ]
    assert writes == [("assignments", [876055250])]
    # Its subject was already cached, so nothing was fetched for it.
    assert client.subject_calls == []


async def test_fresh_caches_subjects_it_has_never_seen_before_saving(monkeypatch):
    """An assignment naming an uncached subject used to fail the whole save.

    `study_progress.subject_id` is a foreign key. After a move from the free
    plan, levels above 3 turn visible with old `data_updated_at`s, so only the
    full refresh ever sees them -- and it failed on the first new subject, every
    time, so the phone never got the lessons the upgrade unlocked.
    """
    client = FakeClient()
    writes = []
    app = _wire(monkeypatch, client, known_subjects=set(), writes=writes)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.get("/api/assignments?fresh=true")

    assert response.status_code == 200
    assert client.subject_calls == [{"ids": [440]}]
    # The subject lands first, so the foreign key holds when the assignment does.
    assert writes == [("subjects", [440]), ("assignments", [876055250])]
