import asyncio
import json
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis as fredis
import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from src import app
from src.assistant.lite import parse_lite
from src.assistant.schemas import ContextData, SearchIntent
from src.assistant.service import _remove_pii, build_see_all_url
from src.auth.rate_limit import initialize_rate_limiter, shutdown_rate_limiter
from src.config import Config
from src.db.main import get_session

pytestmark = pytest.mark.no_db


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for frame in text.strip().split("\n\n"):
        if not frame.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in frame.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


@pytest.mark.asyncio
async def test_assistant_guest_rate_limit_cannot_be_bypassed_by_stripping_cookies(monkeypatch):
    fake_redis = fredis.FakeRedis(decode_responses=True)
    await initialize_rate_limiter(fake_redis)

    monkeypatch.setattr(Config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(Config, "ASSISTANT_ROLLOUT_PERCENT", 100)
    monkeypatch.setattr(Config, "ASSISTANT_LITE_MODE_ENABLED", True)
    monkeypatch.setattr(Config, "GEMINI_API_KEY", None)
    monkeypatch.setattr(Config, "GROK_API_KEY", None)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_PER_MIN", 2)
    monkeypatch.setattr(Config, "ASSISTANT_IP_PER_MIN", 10)

    async def fake_search(_db, _intent):
        return [{"uid": str(uuid.uuid4()), "title": "Running Shoe", "slug": "running-shoe", "price": "999", "status": "active", "rating_avg": "4.5", "rating_count": 3, "is_available": True, "available_stock": 5, "discount_percent": "0.00", "images": []}], None

    class _DummySession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("src.assistant.routes.search_products", fake_search)
    monkeypatch.setattr("src.assistant.routes.async_session", lambda: _DummySession())

    async def override_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            for _ in range(2):
                resp = await client.post(
                    "/api/v1/assistant/chat",
                    json={"client_msg_id": str(uuid.uuid4()), "message": "running shoes"},
                )
                assert resp.status_code == 200
                client.cookies.clear()

            # 3rd request without cookies from the same IP must still hit 429.
            blocked = await client.post(
                "/api/v1/assistant/chat",
                json={"client_msg_id": str(uuid.uuid4()), "message": "running shoes"},
            )
            assert blocked.status_code == 429
            assert "Retry-After" in blocked.headers
    finally:
        app.dependency_overrides.clear()
        await shutdown_rate_limiter()


@pytest.mark.asyncio
async def test_assistant_optional_user_db_error_returns_503_not_401(monkeypatch):
    fake_redis = fredis.FakeRedis(decode_responses=True)
    await initialize_rate_limiter(fake_redis)

    class _BrokenAccessBearer:
        def __init__(self, *args, **kwargs):
            pass
        async def __call__(self, request, session):
            raise OperationalError("SELECT 1", {}, Exception("db down"))

    class _DummySession:
        async def rollback(self):
            pass
        async def commit(self):
            pass

    monkeypatch.setattr("src.assistant.routes.AccessTokenBearer", _BrokenAccessBearer)

    async def override_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            resp = await client.get(
                "/api/v1/assistant/status",
                headers={"Authorization": "Bearer some.jwt.token"},
            )
            assert resp.status_code == 503
    finally:
        app.dependency_overrides.clear()
        await shutdown_rate_limiter()


@pytest.mark.asyncio
async def test_assistant_ai_intent_cache_and_circuit_breaker(monkeypatch):
    fake_redis = fredis.FakeRedis(decode_responses=True)
    await initialize_rate_limiter(fake_redis)

    monkeypatch.setattr(Config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(Config, "ASSISTANT_ROLLOUT_PERCENT", 100)
    monkeypatch.setattr(Config, "ASSISTANT_LITE_MODE_ENABLED", True)
    monkeypatch.setattr(Config, "GEMINI_API_KEY", SimpleNamespace(get_secret_value=lambda: "fake-key"))
    monkeypatch.setattr(Config, "GEMINI_MODEL_PRIMARY", "gemini-2.5-flash")
    monkeypatch.setattr(Config, "GROK_API_KEY", None)
    monkeypatch.setattr(Config, "ASSISTANT_AI_PROVIDER_ORDER", "gemini")
    monkeypatch.setattr(Config, "ASSISTANT_GEMINI_MAX_CALLS_PER_24H", 50)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_AI_PER_24H", 10)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_PER_MIN", 20)
    monkeypatch.setattr(Config, "ASSISTANT_IP_PER_MIN", 30)
    monkeypatch.setattr(Config, "ASSISTANT_INTENT_CACHE_TTL_S", 300)

    class _DummySession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("src.assistant.routes.async_session", lambda: _DummySession())
    monkeypatch.setattr(
        "src.assistant.routes.search_products",
        AsyncMock(return_value=([], None)),
    )

    ai_calls = 0

    async def fake_gemini(client, message, prev=None, **kwargs):
        nonlocal ai_calls
        ai_calls += 1
        return SearchIntent(keywords=["sneakers"], max_price=Decimal("2000"), sort="rating"), {"in": 10, "out": 5}

    monkeypatch.setattr("src.assistant.routes.parse_with_gemini", fake_gemini)
    app.state.assistant_http = httpx.AsyncClient()

    async def override_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1st call hits Gemini and caches intent
            r1 = await client.post(
                "/api/v1/assistant/chat",
                json={"client_msg_id": str(uuid.uuid4()), "message": "sneakers under 2000"},
            )
            assert r1.status_code == 200
            ev1 = dict(_parse_sse(r1.text))
            assert ev1["done"]["provider"] == "gemini"
            assert ev1["limits"]["remaining_today"] == 9
            assert ai_calls == 1

            # 2nd identical call hits Redis intent cache without calling Gemini again
            r2 = await client.post(
                "/api/v1/assistant/chat",
                json={"client_msg_id": str(uuid.uuid4()), "message": "sneakers under 2000"},
            )
            assert r2.status_code == 200
            assert ai_calls == 1

            # Now simulate 3 upstream timeouts -> trips circuit breaker -> 4th falls back instantly
            from src.assistant.service import GeminiProviderError

            async def failing_gemini(*args, **kwargs):
                nonlocal ai_calls
                ai_calls += 1
                raise GeminiProviderError("timeout", trip_circuit=True)

            monkeypatch.setattr("src.assistant.routes.parse_with_gemini", failing_gemini)
            for idx in range(3):
                rf = await client.post(
                    "/api/v1/assistant/chat",
                    json={"client_msg_id": str(uuid.uuid4()), "message": f"unique query {idx}"},
                )
                assert rf.status_code == 200
                assert dict(_parse_sse(rf.text))["done"]["provider"] == "lite"

            calls_before_open = ai_calls
            r_open = await client.post(
                "/api/v1/assistant/chat",
                json={"client_msg_id": str(uuid.uuid4()), "message": "another unique query"},
            )
            assert r_open.status_code == 200
            assert dict(_parse_sse(r_open.text))["done"]["provider"] == "lite"
            # Circuit was open, so failing_gemini must NOT have been invoked.
            assert ai_calls == calls_before_open
    finally:
        await app.state.assistant_http.aclose()
        app.dependency_overrides.clear()
        await shutdown_rate_limiter()


def test_lite_parser_handles_model_numbers_unit_ranges_and_pdp_cart_context():
    # Model number preserved while price stripped
    model_intent = parse_lite("iphone 15 under 80000")
    assert model_intent.keywords == ["iphone", "15"]
    assert model_intent.max_price == Decimal("80000.0")

    # Unit range not mistaken for ₹10-₹20 price filter
    unit_intent = parse_lite("10 to 20 kg dumbbell")
    assert unit_intent.min_price is None
    assert unit_intent.max_price is None
    assert "dumbbell" in unit_intent.keywords

    # Shopping intent referencing cart must not hijack to nav_action
    cart_ref = parse_lite("shoes like the ones in my cart")
    assert cart_ref.nav_action is None
    assert "shoes" in cart_ref.keywords

    # PDP context enriches "Similar items at a lower price"
    pdp_ctx = ContextData(
        product_title="Nike Air Zoom Pegasus",
        product_slug="nike-air-zoom-pegasus",
        product_price=Decimal("3500"),
        category_slug="running-shoes",
        category_name="Running Shoes",
    )
    pdp_intent = parse_lite("Similar items at a lower price", context="pdp", context_data=pdp_ctx)
    assert pdp_intent.keywords == ["nike", "air", "zoom"]
    assert pdp_intent.category == "running-shoes"
    assert pdp_intent.exclude_slug == "nike-air-zoom-pegasus"
    assert pdp_intent.max_price == Decimal("3500.0")
    assert pdp_intent.sort == "price_asc"

    # Cart context enriches "Useful add-ons under ₹500"
    cart_ctx = ContextData(cart_titles=["Wireless Mechanical Keyboard"])
    cart_intent = parse_lite("Useful add-ons under ₹500", context="cart", context_data=cart_ctx)
    assert cart_intent.keywords == ["wireless", "mechanical"]
    assert cart_intent.max_price == Decimal("500.0")


def test_pii_strips_upi_ids_and_see_all_url_includes_category():
    cleaned = _remove_pii("shoes pay via rahul@okicici pin 110001")
    assert "rahul@okicici" not in cleaned
    assert "110001" not in cleaned
    assert "shoes" in cleaned

    url = build_see_all_url(
        SearchIntent(keywords=["running", "shoes"], max_price=Decimal("2000")),
        "running shoes",
        category_slug="footwear",
        has_items=True,
    )
    assert url is not None
    assert "category=footwear" in url
    assert "q=running+shoes" in url


@pytest.mark.asyncio
async def test_assistant_ai_multiturn_filter_preservation_and_clear_budget(monkeypatch):
    fake_redis = fredis.FakeRedis(decode_responses=True)
    await initialize_rate_limiter(fake_redis)

    monkeypatch.setattr(Config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(Config, "ASSISTANT_ROLLOUT_PERCENT", 100)
    monkeypatch.setattr(Config, "ASSISTANT_LITE_MODE_ENABLED", True)
    monkeypatch.setattr(Config, "GEMINI_API_KEY", SimpleNamespace(get_secret_value=lambda: "fake-key"))
    monkeypatch.setattr(Config, "GEMINI_MODEL_PRIMARY", "gemini-2.5-flash")
    monkeypatch.setattr(Config, "GROK_API_KEY", None)
    monkeypatch.setattr(Config, "ASSISTANT_AI_PROVIDER_ORDER", "gemini")
    monkeypatch.setattr(Config, "ASSISTANT_GEMINI_MAX_CALLS_PER_24H", 50)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_AI_PER_24H", 10)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_PER_MIN", 20)
    monkeypatch.setattr(Config, "ASSISTANT_IP_PER_MIN", 30)

    class _DummySession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("src.assistant.routes.async_session", lambda: _DummySession())
    monkeypatch.setattr("src.assistant.routes.search_products", AsyncMock(return_value=([], None)))

    async def fake_gemini(client, message, prev=None, **kwargs):
        if "remove" in message.lower():
            return SearchIntent(keywords=[], clear_budget=True, in_stock=True), {"in": 5, "out": 3}
        return SearchIntent(keywords=[], in_stock=True), {"in": 5, "out": 3}

    monkeypatch.setattr("src.assistant.routes.parse_with_gemini", fake_gemini)
    app.state.assistant_http = httpx.AsyncClient()

    async def override_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = override_session
    prev_intent = {
        "keywords": ["running", "shoes"],
        "max_price": "1500",
        "sort": "price_asc",
        "in_stock": False,
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            r1 = await client.post(
                "/api/v1/assistant/chat",
                json={
                    "client_msg_id": str(uuid.uuid4()),
                    "message": "In stock only",
                    "previous_intent": prev_intent,
                },
            )
            assert r1.status_code == 200
            actions_1 = dict(_parse_sse(r1.text))["actions"]
            assert actions_1["intent"]["keywords"] == ["running", "shoes"]
            assert Decimal(str(actions_1["intent"]["max_price"])) == Decimal("1500")
            assert actions_1["intent"]["sort"] == "price_asc"
            assert actions_1["intent"]["in_stock"] is True

            r2 = await client.post(
                "/api/v1/assistant/chat",
                json={
                    "client_msg_id": str(uuid.uuid4()),
                    "message": "Remove budget",
                    "previous_intent": actions_1["intent"],
                },
            )
            assert r2.status_code == 200
            actions_2 = dict(_parse_sse(r2.text))["actions"]
            assert actions_2["intent"]["keywords"] == ["running", "shoes"]
            assert actions_2["intent"]["max_price"] is None
            assert actions_2["intent"]["min_price"] is None
    finally:
        await app.state.assistant_http.aclose()
        app.dependency_overrides.clear()
        await shutdown_rate_limiter()


@pytest.mark.asyncio
async def test_assistant_returns_409_when_stream_lock_held(monkeypatch):
    fake_redis = fredis.FakeRedis(decode_responses=True)
    await initialize_rate_limiter(fake_redis)

    monkeypatch.setattr(Config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(Config, "ASSISTANT_ROLLOUT_PERCENT", 100)
    monkeypatch.setattr(Config, "ASSISTANT_LITE_MODE_ENABLED", True)
    monkeypatch.setattr(Config, "GEMINI_API_KEY", None)
    monkeypatch.setattr(Config, "GROK_API_KEY", None)

    from src.auth.rate_limit import _bucket_digest
    lock_key = f"tavilo:assistant:stream:v1:{_bucket_digest('assistant_stream', 'guest_ip:127.0.0.1')}"
    await fake_redis.set(lock_key, "other-worker", ex=25)

    class _DummySession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    async def override_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/assistant/chat",
                json={"client_msg_id": str(uuid.uuid4()), "message": "shoes"},
            )
            assert resp.status_code == 409
            assert resp.headers.get("Retry-After") == "2"
    finally:
        app.dependency_overrides.clear()
        await shutdown_rate_limiter()


def test_serialize_products_skips_deferred_description_and_attributes():
    from src.assistant.service import _serialize_products

    class _DeferredProduct:
        uid = uuid.uuid4()
        title = "Running Shoe"
        slug = "running-shoe"
        price = Decimal("1499.00")
        mrp = Decimal("1999.00")
        status = "active"
        rating_avg = Decimal("4.50")
        rating_count = 12
        stock = 8
        max_order_qty = 3
        vendor = SimpleNamespace(uid=uuid.uuid4(), store_name="Footwear Hub", slug="footwear-hub")
        category = SimpleNamespace(uid=uuid.uuid4(), name="Shoes", slug="shoes")
        images = []
        created_at = None

        @property
        def description(self):
            raise AssertionError("deferred description must not be accessed")

        @property
        def attributes(self):
            raise AssertionError("deferred attributes must not be accessed")

    serialized = _serialize_products([_DeferredProduct()])
    assert len(serialized) == 1
    assert serialized[0]["title"] == "Running Shoe"
    assert serialized[0]["store_name"] == "Footwear Hub"
    assert "description" not in serialized[0]
    assert "attributes" not in serialized[0]


def test_merge_ai_intent_preserves_new_budget_when_no_previous_intent():
    from src.assistant.routes import _merge_ai_intent
    from src.assistant.schemas import ChatRequest

    payload = ChatRequest(
        client_msg_id=uuid.uuid4(),
        message="running shoes under 2000",
        previous_intent=None,
    )
    ai_intent = SearchIntent(
        keywords=["running", "shoes"],
        max_price=Decimal("2000"),
        sort="rating",
        clear_budget=True,
    )
    merged = _merge_ai_intent(ai_intent, parse_lite(payload.message), payload)
    assert merged.max_price == Decimal("2000")
    assert merged.clear_budget is False


@pytest.mark.asyncio
async def test_assistant_conversational_chat_skips_product_search_and_preserves_intent(monkeypatch):
    fake_redis = fredis.FakeRedis(decode_responses=True)
    await initialize_rate_limiter(fake_redis)

    monkeypatch.setattr(Config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(Config, "ASSISTANT_ROLLOUT_PERCENT", 100)
    monkeypatch.setattr(Config, "ASSISTANT_LITE_MODE_ENABLED", True)
    monkeypatch.setattr(Config, "GEMINI_API_KEY", SimpleNamespace(get_secret_value=lambda: "fake-key"))
    monkeypatch.setattr(Config, "GEMINI_MODEL_PRIMARY", "gemini-2.5-flash")
    monkeypatch.setattr(Config, "GROK_API_KEY", None)
    monkeypatch.setattr(Config, "ASSISTANT_GEMINI_MAX_CALLS_PER_24H", 50)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_AI_PER_24H", 10)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_PER_MIN", 20)
    monkeypatch.setattr(Config, "ASSISTANT_IP_PER_MIN", 30)

    from src.assistant.schemas import AssistantTurnResult

    search_spy = AsyncMock(return_value=([], None))
    monkeypatch.setattr("src.assistant.routes.search_products", search_spy)

    async def fake_gemini(client, message, prev=None, **kwargs):
        if "hello" in message.lower() or "difference" in message.lower():
            return (
                AssistantTurnResult(
                    intent_type="chat",
                    reply="Hello! Running shoes have thicker heel cushioning for forward motion, while walking shoes are flatter and more flexible.",
                    quick_replies=["Running shoes under ₹2,000"],
                ),
                {"in": 12, "out": 24},
            )
        return (
            AssistantTurnResult(
                intent_type="search",
                reply="Here are top-rated running shoes under ₹2,000.",
                search=SearchIntent(keywords=["running", "shoes"], max_price=Decimal("2000"), sort="rating"),
            ),
            {"in": 10, "out": 15},
        )

    monkeypatch.setattr("src.assistant.routes.parse_with_gemini", fake_gemini)
    app.state.assistant_http = httpx.AsyncClient()

    class _DummySession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("src.assistant.routes.async_session", lambda: _DummySession())

    async def override_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            r_chat = await client.post(
                "/api/v1/assistant/chat",
                json={
                    "client_msg_id": str(uuid.uuid4()),
                    "message": "hello! what is the difference between running and walking shoes?",
                    "previous_intent": {"keywords": ["watches"], "sort": "rating", "in_stock": False},
                },
            )
            assert r_chat.status_code == 200
            events_chat = dict(_parse_sse(r_chat.text))
            assert "Running shoes have thicker heel cushioning" in events_chat["delta"]["text"]
            assert events_chat["products"]["items"] == []
            assert events_chat["products"]["see_all_url"] is None
            assert events_chat["actions"]["intent"] is None
            assert events_chat["actions"]["quick_replies"] == ["Running shoes under ₹2,000"]
            assert events_chat["done"]["intent_type"] == "chat"
            assert search_spy.await_count == 0

            # Shopping query still searches products AND preserves the LLM conversational reply
            search_spy.return_value = (
                [
                    {
                        "uid": str(uuid.uuid4()),
                        "title": "Tavilo Runner",
                        "slug": "tavilo-runner",
                        "price": "1499",
                        "status": "active",
                        "rating_avg": "4.6",
                        "rating_count": 10,
                        "is_available": True,
                        "available_stock": 5,
                        "discount_percent": "0.00",
                        "images": [],
                    }
                ],
                None,
            )
            r_shop = await client.post(
                "/api/v1/assistant/chat",
                json={"client_msg_id": str(uuid.uuid4()), "message": "show me running shoes under 2000"},
            )
            assert r_shop.status_code == 200
            events_shop = dict(_parse_sse(r_shop.text))
            assert events_shop["delta"]["text"] == "Here are top-rated running shoes under ₹2,000."
            assert len(events_shop["products"]["items"]) == 1
            assert events_shop["products"]["see_all_url"] is not None
            assert events_shop["done"]["intent_type"] == "search"
            assert search_spy.await_count == 1
    finally:
        await app.state.assistant_http.aclose()
        app.dependency_overrides.clear()
        await shutdown_rate_limiter()


@pytest.mark.asyncio
async def test_assistant_dual_provider_failover_from_gemini_to_grok(monkeypatch):
    fake_redis = fredis.FakeRedis(decode_responses=True)
    await initialize_rate_limiter(fake_redis)

    monkeypatch.setattr(Config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(Config, "ASSISTANT_ROLLOUT_PERCENT", 100)
    monkeypatch.setattr(Config, "ASSISTANT_LITE_MODE_ENABLED", True)
    monkeypatch.setattr(Config, "GEMINI_API_KEY", SimpleNamespace(get_secret_value=lambda: "gemini-key"))
    monkeypatch.setattr(Config, "GEMINI_MODEL_PRIMARY", "gemini-2.5-flash")
    monkeypatch.setattr(Config, "GROK_API_KEY", SimpleNamespace(get_secret_value=lambda: "xai-test-key"))
    monkeypatch.setattr(Config, "GROK_MODEL_PRIMARY", "grok-3-mini")
    monkeypatch.setattr(Config, "ASSISTANT_GEMINI_MAX_CALLS_PER_24H", 50)
    monkeypatch.setattr(Config, "ASSISTANT_GROK_MAX_CALLS_PER_24H", 50)
    monkeypatch.setattr(Config, "ASSISTANT_AI_PROVIDER_ORDER", "gemini,grok")
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_AI_PER_24H", 10)
    monkeypatch.setattr(Config, "ASSISTANT_GUEST_PER_MIN", 20)
    monkeypatch.setattr(Config, "ASSISTANT_IP_PER_MIN", 30)

    from src.assistant.schemas import AssistantTurnResult
    from src.assistant.service import GeminiProviderError

    async def failing_gemini(*args, **kwargs):
        raise GeminiProviderError("rate_limited", trip_circuit=True)

    async def working_grok(client, message, prev=None, **kwargs):
        return (
            AssistantTurnResult(
                intent_type="chat",
                reply="Hey there! Grok is answering because Gemini hit a rate limit.",
                quick_replies=["Best rated in stock"],
            ),
            {"in": 15, "out": 18},
        )

    monkeypatch.setattr("src.assistant.routes.parse_with_gemini", failing_gemini)
    monkeypatch.setattr("src.assistant.routes.parse_with_grok", working_grok)
    app.state.assistant_http = httpx.AsyncClient()

    class _DummySession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    async def override_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = override_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/assistant/chat",
                json={"client_msg_id": str(uuid.uuid4()), "message": "hi"},
            )
            assert resp.status_code == 200
            events = dict(_parse_sse(resp.text))
            assert events["done"]["provider"] == "grok"
            assert "Grok is answering" in events["delta"]["text"]
            assert events["products"]["items"] == []
    finally:
        await app.state.assistant_http.aclose()
        app.dependency_overrides.clear()
        await shutdown_rate_limiter()


def test_resolve_grok_config_supports_xai_and_groq_keys(monkeypatch):
    from src.assistant.service import resolve_grok_config

    monkeypatch.setattr(Config, "GROK_BASE_URL", "https://api.x.ai/v1")
    monkeypatch.setattr(Config, "GROK_MODEL_PRIMARY", "")

    monkeypatch.setattr(Config, "GROK_API_KEY", SimpleNamespace(get_secret_value=lambda: "xai-abc123"))
    key, url, model = resolve_grok_config()
    assert key == "xai-abc123"
    assert url == "https://api.x.ai/v1"
    assert model == "grok-3-mini"

    monkeypatch.setattr(Config, "GROK_API_KEY", SimpleNamespace(get_secret_value=lambda: "gsk_abc123"))
    key, url, model = resolve_grok_config()
    assert key == "gsk_abc123"
    assert url == "https://api.groq.com/openai/v1"
    assert model == "openai/gpt-oss-20b"

    # Even if an xAI model name was left in env alongside a Groq key, override safely.
    monkeypatch.setattr(Config, "GROK_MODEL_PRIMARY", "grok-3-mini")
    key, url, model = resolve_grok_config()
    assert url == "https://api.groq.com/openai/v1"
    assert model == "openai/gpt-oss-20b"


def test_sanitize_keywords_and_empty_search_guard():
    from src.assistant.routes import _merge_ai_intent, _merge_ai_turn
    from src.assistant.schemas import AssistantTurnResult, ChatRequest
    from src.assistant.service import sanitize_keywords

    cleaned = sanitize_keywords(
        ["running shoes", "under 2000", "best", "iphone 15"],
        max_price=Decimal("2000"),
    )
    assert cleaned == ["running shoes", "iphone 15"]

    short_url = build_see_all_url(SearchIntent(keywords=["x"]), "x")
    assert short_url == "/products?sort=rating"

    payload = ChatRequest(
        client_msg_id=uuid.uuid4(),
        message="What all you chatbot can do",
        previous_intent=SearchIntent(keywords=["shoes"]),
    )
    stray_search = AssistantTurnResult(
        intent_type="search",
        reply="I can help you search Tavilo products and answer questions.",
        search=SearchIntent(keywords=[], sort="rating"),
    )
    merged = _merge_ai_turn(stray_search, SearchIntent(), payload)
    assert merged.intent_type == "chat"

    reset_payload = ChatRequest(
        client_msg_id=uuid.uuid4(),
        message="show all products",
        previous_intent=SearchIntent(keywords=["shoes"], max_price=Decimal("2000")),
    )
    reset_intent = _merge_ai_intent(SearchIntent(keywords=[]), SearchIntent(keywords=["shoes"]), reset_payload)
    assert reset_intent.keywords == []


def test_http_404_trips_circuit_for_failover():
    from src.assistant.service import GeminiProviderError, _raise_provider_http_error

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(404, request=req)
    exc = httpx.HTTPStatusError("not found", request=req, response=resp)
    with pytest.raises(GeminiProviderError) as err:
        _raise_provider_http_error(exc)
    assert err.value.reason == "http_404"
    assert err.value.trip_circuit is True
    assert err.value.circuit_ttl_s >= 300
