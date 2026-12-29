"""POST /cabinet/balance/by-subscription: баланс по идентификатору подписки, без входа."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.dependencies import get_cabinet_db
from app.cabinet.routes import balance
from app.database.models import Subscription, User
from app.utils.cache import RateLimitCache
from tests.fixtures.sqlite_memory import memory_session


URL = '/cabinet/balance/by-subscription'
TABLES = (User.__table__, Subscription.__table__)
SHORT_UUID = 'Ab3_dE-9xYz01234'


@pytest.fixture
def limiter(monkeypatch) -> dict:
    state = {'limited': False, 'calls': []}

    async def check(_ip, action, limit, window, *, fail_closed=False):
        state['calls'].append((action, limit, window, fail_closed))
        return state['limited']

    monkeypatch.setattr(RateLimitCache, 'is_ip_rate_limited', check)
    return state


async def _own(db: AsyncSession, user_id: int, *short_uuids: str, kopeks: int = 0, status: str = 'active') -> None:
    db.add(User(id=user_id, telegram_id=user_id, status=status, balance_kopeks=kopeks, referral_code=f'r{user_id}'))
    for number, short_uuid in enumerate(short_uuids):
        db.add(
            Subscription(
                id=user_id * 10 + number,
                user_id=user_id,
                status='active',
                end_date=datetime.now(UTC) + timedelta(days=30),
                remnawave_short_uuid=short_uuid,
                remnawave_short_id=f's{user_id}{number}',
            )
        )
    await db.commit()


async def _ask(db: AsyncSession, short_uuid: str = SHORT_UUID) -> Response:
    app = FastAPI()
    app.include_router(balance.router, prefix='/cabinet')

    async def _db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_cabinet_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://cabinet') as client:
        return await client.post(URL, json={'short_uuid': short_uuid})


@pytest.mark.parametrize('kopeks', [35050, 0, -100])
async def test_answers_with_the_amount_and_nothing_else(monkeypatch, limiter, kopeks) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _own(db, 1, SHORT_UUID, kopeks=kopeks)
        await _own(db, 2, 'someone-else', kopeks=999)

        response = await _ask(db)

    assert response.status_code == 200, response.text
    assert response.json() == {'balance_kopeks': kopeks}
    assert limiter['calls'] == [('balance_by_subscription', 30, 60, True)]


async def test_two_rows_of_one_owner_are_not_ambiguous(monkeypatch, limiter) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _own(db, 1, SHORT_UUID, SHORT_UUID, kopeks=500)

        assert (await _ask(db)).json() == {'balance_kopeks': 500}


async def test_unknown_blocked_and_ambiguous_look_the_same(monkeypatch, limiter) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        await _own(db, 1, 'blocked-one', kopeks=500, status='blocked')
        await _own(db, 2, 'shared-one', kopeks=500)
        await _own(db, 3, 'shared-one', kopeks=700)

        answers = [await _ask(db, short_uuid) for short_uuid in ('unknown-one', 'blocked-one', 'shared-one')]

    assert [answer.status_code for answer in answers] == [404, 404, 404]
    assert len({answer.text for answer in answers}) == 1


@pytest.mark.parametrize('short_uuid', ['', 'short', 'a/../bcdef', 'x' * 65])
async def test_malformed_identifier_is_refused(monkeypatch, limiter, short_uuid) -> None:
    async with memory_session(monkeypatch, TABLES) as db:
        assert (await _ask(db, short_uuid)).status_code == 422


async def test_too_many_requests(monkeypatch, limiter) -> None:
    limiter['limited'] = True
    async with memory_session(monkeypatch, TABLES) as db:
        await _own(db, 1, SHORT_UUID, kopeks=500)
        response = await _ask(db)

    assert response.status_code == 429
    assert response.headers['retry-after'] == '60'
