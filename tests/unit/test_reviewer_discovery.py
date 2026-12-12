"""Synthetic store accounts do not return test users to public discovery."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select
from sqlalchemy.dialects import sqlite

from tourism_backend.modules.identity.application import public_service
from tourism_backend.modules.identity.infrastructure.models import User


class Session:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute(
            "CREATE TABLE users (display_name TEXT, phone_e164 TEXT, "
            "rank_id TEXT, is_system_account BOOLEAN, travel_points INTEGER, "
            "is_internal_account BOOLEAN)"
        )
        self.db.executemany(
            "INSERT INTO users VALUES (?,?,NULL,?,?,?)",
            [
                ("aa owner", "+79001234567", False, 100, True),
                ("aa traveller", "+79001234568", False, 50, False),
                ("aa reviewer", "+70000000038", False, 900, True),
                ("aa synthetic", "+70000000039", False, 200, False),
                ("aa editorial", "+79000000000", True, 0, False),
            ],
        )
        self.results = []
        self.commit = AsyncMock()

    def apply_predicate(self, statement):
        query = str(
            select(User.display_name)
            .where(statement.whereclause)
            .compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
        )
        names = {r[0] for r in self.db.execute(query)}
        self.results.append(names)
        return names

    async def scalar(self, statement):
        return len(self.apply_predicate(statement))

    async def scalars(self, statement):
        self.apply_predicate(statement)
        return SimpleNamespace(all=lambda: [])


async def test_search_filters_reviewer_in_both_rows_and_total_but_keeps_owners(monkeypatch):
    monkeypatch.setattr(public_service.media_service, "resolve_urls", AsyncMock(return_value={}))
    session = Session()
    try:
        out = await public_service.search_public_users(session, query="aa", limit=20)
        assert out.total == 4
        assert session.results == [{"aa owner", "aa traveller", "aa editorial", "aa synthetic"}] * 2
    finally:
        session.db.close()


async def test_leaderboard_rows_and_total_exclude_only_reviewer_and_existing_systems(monkeypatch):
    monkeypatch.setattr(public_service, "grant_due_travel_points", AsyncMock())
    monkeypatch.setattr(public_service.media_service, "resolve_urls", AsyncMock(return_value={}))
    session = Session()
    try:
        out = await public_service.list_leaderboard(session, limit=20, offset=0)
        assert out.total == 3
        assert session.results == [{"aa owner", "aa traveller", "aa synthetic"}] * 2
    finally:
        session.db.close()


async def test_reviewer_points_do_not_shift_real_travellers_leaderboard_place():
    session = Session()
    try:
        assert await public_service._leaderboard_place(session, 10) == 4
        assert session.results == [{"aa owner", "aa traveller", "aa synthetic"}]
    finally:
        session.db.close()
