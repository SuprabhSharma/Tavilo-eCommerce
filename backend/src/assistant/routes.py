import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from itsdangerous import BadSignature, TimestampSigner
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel.ext.asyncio.session import AsyncSession

from src.auth.client_ip import get_client_ip
from src.auth.dependencies import AccessTokenBearer, get_current_user
from src.auth.rate_limit import _bucket_digest, get_redis
from src.config import Config
from src.db.main import async_session, get_session
from src.db.models import User
from src.errors import (
    AccessTokenRequired,
    InvalidToken,
    RefreshTokenRequired,
    RevokedToken,
)
from .lite import parse_lite_turn
from .schemas import AssistantTurnResult, ChatRequest, SearchIntent
from .service import (
    AIProviderError,
    GeminiProviderError,
    build_actions,
    build_quick_replies,
    build_reply,
    build_see_all_url,
    parse_with_gemini,
    parse_with_grok,
    resolve_grok_config,
    sanitize_keywords,
    search_products,
)

router = APIRouter()
logger = logging.getLogger("tavilo.assistant")
COOKIE_NAME = "tavilo_assistant_sid"
COOKIE_TTL = 7 * 24 * 60 * 60
_CIRCUIT_OPEN_KEY = "tavilo:assistant:provider:gemini:cb_open:v1"
_CIRCUIT_FAIL_KEY = "tavilo:assistant:provider:gemini:cb_fail:v1"

_BUCKET_SCRIPT = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - tonumber(ARGV[1]))
local n = redis.call('ZCARD', KEYS[1])
if n >= tonumber(ARGV[2]) then
  local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  return {0, math.max(1, math.ceil(tonumber(first[2]) + tonumber(ARGV[1]) - now)), n}
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
return {1, 0, n + 1}
"""

_DUAL_AI_BUDGET_SCRIPT = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local cutoff = now - 86400
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', cutoff)
local global_n = redis.call('ZCARD', KEYS[1])
local user_n = redis.call('ZCARD', KEYS[2])
local global_cap = tonumber(ARGV[1])
local user_cap = tonumber(ARGV[2])
if global_n >= global_cap then
  return {0, math.max(0, user_cap - user_n), 'global'}
end
if user_cap > 0 and user_n >= user_cap then
  return {0, 0, 'identity'}
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('EXPIRE', KEYS[1], 86460)
if user_cap > 0 then
  redis.call('ZADD', KEYS[2], now, ARGV[3])
  redis.call('EXPIRE', KEYS[2], 86460)
  return {1, math.max(0, user_cap - user_n - 1), 'ok'}
end
return {1, -1, 'ok'}
"""

_RELEASE_SCRIPT = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end"


def _signer() -> TimestampSigner:
    return TimestampSigner(Config.JWT_SECRET, salt="tavilo-assistant-session-v1")


def _guest_id(request: Request) -> str | None:
    value = request.cookies.get(COOKIE_NAME)
    if not value:
        return None
    try:
        raw = _signer().unsign(value, max_age=COOKIE_TTL).decode("ascii")
        uuid.UUID(raw)
        return raw
    except (BadSignature, UnicodeDecodeError, ValueError):
        return None


def _ensure_guest_id(request: Request) -> tuple[str, bool]:
    existing = _guest_id(request)
    if existing is not None:
        request.state.assistant_guest_id = existing
        return existing, False
    guest_id = getattr(request.state, "assistant_guest_id", None) or str(uuid.uuid4())
    request.state.assistant_guest_id = guest_id
    return guest_id, True


def _attach_guest_cookie(response: Response, guest_id: str) -> None:
    value = _signer().sign(guest_id).decode("ascii")
    response.set_cookie(
        COOKIE_NAME,
        value,
        max_age=COOKIE_TTL,
        httponly=True,
        secure=Config.APP_ENV.lower() in {"prod", "production"},
        samesite="lax",
        path="/api/v1/assistant",
    )


async def _optional_user(
    request: Request, session: AsyncSession = Depends(get_session)
) -> User | None:
    if not request.headers.get("authorization"):
        return None
    try:
        token_details = await AccessTokenBearer()(request, session)
        user = await get_current_user(token_details=token_details, session=session)
        # End the read transaction so no DB connection is held through a provider wait.
        await session.commit()
        return user
    except (
        InvalidToken,
        RevokedToken,
        AccessTokenRequired,
        RefreshTokenRequired,
        HTTPException,
    ) as exc:
        await session.rollback()
        raise HTTPException(status_code=401, detail="Invalid or expired access token") from exc
    except (SQLAlchemyError, RedisError) as exc:
        await session.rollback()
        logger.error("assistant_auth_infra_error")
        raise HTTPException(
            status_code=503,
            detail={"code": "assistant_unavailable", "search_fallback_url": "/products"},
        ) from exc


def _allowed(user: User | None, rollout_key: str) -> bool:
    if user is not None and user.role == "admin":
        return True
    rollout = max(0, min(100, Config.ASSISTANT_ROLLOUT_PERCENT))
    if rollout == 0:
        return False
    digest = hashlib.sha256(rollout_key.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 100 < rollout


def _provider_model(provider: str) -> str:
    if provider == "gemini":
        return Config.GEMINI_MODEL_PRIMARY.strip()
    if provider == "grok":
        _, _, model = resolve_grok_config()
        return model
    return ""


def _provider_enabled(provider: str) -> bool:
    if provider == "gemini":
        return bool(
            Config.GEMINI_API_KEY
            and Config.GEMINI_MODEL_PRIMARY
            and Config.ASSISTANT_GEMINI_MAX_CALLS_PER_24H > 0
        )
    if provider == "grok":
        key, _, model = resolve_grok_config()
        return bool(key and model and Config.ASSISTANT_GROK_MAX_CALLS_PER_24H > 0)
    return False


def _configured_providers() -> list[str]:
    raw_order = [
        item.strip().lower()
        for item in (Config.ASSISTANT_AI_PROVIDER_ORDER or "gemini,grok").split(",")
        if item.strip()
    ]
    ordered = list(dict.fromkeys([*(raw_order or ["gemini", "grok"]), "gemini", "grok"]))
    return [p for p in ordered if p in {"gemini", "grok"} and _provider_enabled(p)]


def _mode() -> str:
    if not Config.ASSISTANT_ENABLED:
        return "off"
    if _configured_providers():
        return "ai"
    return "lite" if Config.ASSISTANT_LITE_MODE_ENABLED else "off"


def _identity(request: Request, user: User | None, *, had_cookie: bool = True) -> tuple[str, str, bool]:
    """Return (rate_identity, rollout_key, is_user)."""
    ip = get_client_ip(request)
    if user is not None:
        ident = f"user:{user.uid}"
        return ident, ident, True
    guest_id = getattr(request.state, "assistant_guest_id", None) or _guest_id(request)
    # Without a persistent cookie, fall back to IP identity so cookie-stripping
    # cannot reset burst limits or game rollout percentages.
    rate_ident = f"guest:{guest_id}:ip:{ip}" if (guest_id and had_cookie) else f"guest_ip:{ip}"
    rollout_key = f"guest_ip:{ip}"
    return rate_ident, rollout_key, False


async def _take_single_bucket(redis, scope: str, key_subject: str, limit: int) -> tuple[bool, int, int]:
    bucket_id = _bucket_digest(scope, key_subject)
    result = await redis.eval(
        _BUCKET_SCRIPT,
        1,
        f"tavilo:assistant:{scope}:v1:{bucket_id}",
        60,
        limit,
        f"{time.time_ns()}:{secrets.token_urlsafe(8)}",
    )
    return bool(int(result[0])), int(result[1]), max(0, limit - int(result[2]))


async def _take_burst(request: Request, identity: str, *, is_user: bool) -> tuple[bool, int, int, int]:
    redis = get_redis()
    if redis is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "assistant_unavailable", "search_fallback_url": "/products"},
        )
    limit = Config.ASSISTANT_USER_PER_MIN if is_user else Config.ASSISTANT_GUEST_PER_MIN
    try:
        if not is_user:
            ip_allowed, ip_retry, _ = await _take_single_bucket(
                redis,
                "ip_burst",
                get_client_ip(request),
                Config.ASSISTANT_IP_PER_MIN,
            )
            if not ip_allowed:
                return False, ip_retry, 0, Config.ASSISTANT_IP_PER_MIN

        allowed, retry_after, remaining = await _take_single_bucket(
            redis,
            "burst",
            identity,
            limit,
        )
    except RedisError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "assistant_unavailable", "search_fallback_url": "/products"},
        ) from exc
    return allowed, retry_after, remaining, limit


async def _reserve_provider_call(
    identity: str, *, is_user: bool, provider: str = "gemini"
) -> tuple[bool, int | None, str]:
    """Apply global and per-identity sliding 24h caps before contacting an AI provider."""
    redis = get_redis()
    global_cap = (
        Config.ASSISTANT_GEMINI_MAX_CALLS_PER_24H
        if provider == "gemini"
        else Config.ASSISTANT_GROK_MAX_CALLS_PER_24H
    )
    model_name = _provider_model(provider)
    if redis is None or global_cap <= 0 or not model_name:
        return False, None, "budget_disabled"
    user_cap = Config.ASSISTANT_USER_AI_PER_24H if is_user else Config.ASSISTANT_GUEST_AI_PER_24H
    if user_cap <= 0:
        return False, 0, "identity_ai_disabled"

    model_digest = hashlib.sha256(model_name.encode("utf-8")).hexdigest()[:16]
    global_key = f"tavilo:assistant:provider:{provider}:{model_digest}:calls:v1"
    ident_key = f"tavilo:assistant:provider:{provider}:{model_digest}:ident:{_bucket_digest('ai_24h', identity)}:v1"
    try:
        allowed, remaining, reason = await redis.eval(
            _DUAL_AI_BUDGET_SCRIPT,
            2,
            global_key,
            ident_key,
            global_cap,
            user_cap,
            f"{time.time_ns()}:{secrets.token_urlsafe(10)}",
        )
        rem_int = int(remaining)
        return bool(int(allowed)), (None if rem_int < 0 else rem_int), str(reason)
    except RedisError:
        return False, None, "redis_error"


def _intent_cache_key(payload: ChatRequest) -> str:
    canonical = json.dumps(
        {
            "m": payload.message.lower(),
            "c": payload.context,
            "cd": payload.context_data.model_dump(mode="json") if payload.context_data else None,
            "p": payload.previous_intent.model_dump(mode="json") if payload.previous_intent else None,
            "h": [turn.model_dump(mode="json") for turn in payload.history[-6:]],
            "providers": _configured_providers(),
            "gemini_model": _provider_model("gemini"),
            "grok_model": _provider_model("grok"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"tavilo:assistant:intent_cache:v2:{digest}"


async def _get_cached_turn(key: str) -> AssistantTurnResult | None:
    redis = get_redis()
    if redis is None or Config.ASSISTANT_INTENT_CACHE_TTL_S <= 0:
        return None
    try:
        raw = await redis.get(key)
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict) and "intent_type" in data:
                return AssistantTurnResult.model_validate(data)
            intent = SearchIntent.model_validate(data)
            return AssistantTurnResult(
                intent_type="navigate" if intent.nav_action else "search",
                search=intent,
                nav_action=intent.nav_action,
            )
    except Exception:
        return None
    return None


async def _set_cached_turn(key: str, turn: AssistantTurnResult) -> None:
    redis = get_redis()
    if redis is None or Config.ASSISTANT_INTENT_CACHE_TTL_S <= 0:
        return
    try:
        await redis.set(key, turn.model_dump_json(), ex=Config.ASSISTANT_INTENT_CACHE_TTL_S)
    except RedisError:
        pass


def _circuit_keys(provider: str) -> tuple[str, str]:
    if provider == "gemini":
        return _CIRCUIT_OPEN_KEY, _CIRCUIT_FAIL_KEY
    return (
        f"tavilo:assistant:provider:{provider}:cb_open:v1",
        f"tavilo:assistant:provider:{provider}:cb_fail:v1",
    )


async def _is_circuit_open(provider: str = "gemini") -> bool:
    redis = get_redis()
    if redis is None:
        return True
    open_key, _ = _circuit_keys(provider)
    try:
        return bool(await redis.exists(open_key))
    except RedisError:
        return True


async def _record_circuit_failure(provider: str = "gemini", *, open_ttl_s: int = 60) -> None:
    redis = get_redis()
    if redis is None:
        return
    open_key, fail_key = _circuit_keys(provider)
    try:
        fails = await redis.incr(fail_key)
        await redis.expire(fail_key, 60)
        if int(fails) >= 3:
            await redis.set(open_key, "1", ex=max(30, open_ttl_s))
            await redis.delete(fail_key)
    except RedisError:
        pass


async def _clear_circuit_failures(provider: str = "gemini") -> None:
    redis = get_redis()
    if redis is None:
        return
    _, fail_key = _circuit_keys(provider)
    try:
        await redis.delete(fail_key)
    except RedisError:
        pass


def _normalize_provider_result(raw_result: AssistantTurnResult | SearchIntent) -> AssistantTurnResult:
    if isinstance(raw_result, AssistantTurnResult):
        return raw_result
    return AssistantTurnResult(
        intent_type="navigate" if raw_result.nav_action else "search",
        search=raw_result,
        nav_action=raw_result.nav_action,
    )


_DIRECT_BROWSE_CUE_RE = re.compile(
    r"\b(products?|items?|deals?|picks?|catalog(?:ue)?|best\s+rated|top\s+rated|highest\s+rated|newest|latest|new\s+arrivals?|cheapest|popular|show|find|browse|recommend|suggest|in\s+stock|available)\b"
)
_RESET_KEYWORD_SCOPE_RE = re.compile(
    r"\b(all products|all items|any product|everything|show all|browse all)\b"
)
_NAV_QUESTION_RE = re.compile(
    r"\b(how|why|can\s+i|could\s+i|cancel|return|refund|policy|explain|help)\b"
)


def _merge_ai_turn(
    turn: AssistantTurnResult,
    lite_intent: SearchIntent,
    payload: ChatRequest,
) -> AssistantTurnResult:
    if turn.intent_type == "chat":
        return AssistantTurnResult(
            intent_type="chat",
            reply=turn.reply,
            quick_replies=turn.quick_replies,
        )
    if turn.intent_type == "navigate":
        nav = turn.nav_action or turn.search.nav_action
        nav_intent = SearchIntent(nav_action=nav)
        return AssistantTurnResult(
            intent_type="navigate",
            reply=turn.reply,
            nav_action=nav,
            search=nav_intent,
            quick_replies=turn.quick_replies,
        )
    merged_search = _merge_ai_intent(turn.search, lite_intent, payload)
    has_search_scope = any(
        [
            bool(merged_search.keywords),
            bool(merged_search.category),
            merged_search.min_price is not None,
            merged_search.max_price is not None,
            merged_search.in_stock,
        ]
    )
    if (
        not has_search_scope
        and turn.reply.strip()
        and not _DIRECT_BROWSE_CUE_RE.search(payload.message.lower())
    ):
        return AssistantTurnResult(
            intent_type="chat",
            reply=turn.reply,
            quick_replies=turn.quick_replies,
        )
    return AssistantTurnResult(
        intent_type="search",
        reply=turn.reply,
        search=merged_search,
        quick_replies=turn.quick_replies,
    )


def _merge_ai_intent(
    ai_intent: SearchIntent,
    lite_intent: SearchIntent,
    payload: ChatRequest,
) -> SearchIntent:
    """Apply clear_budget and multi-turn filter preservation consistently."""
    ai_intent.keywords = sanitize_keywords(
        ai_intent.keywords,
        min_price=ai_intent.min_price,
        max_price=ai_intent.max_price,
    )
    prev = payload.previous_intent
    if ai_intent.clear_budget and prev is not None:
        if ai_intent.min_price == prev.min_price:
            ai_intent.min_price = None
        if ai_intent.max_price == prev.max_price:
            ai_intent.max_price = None

    if (
        not ai_intent.keywords
        and prev
        and prev.keywords
        and lite_intent.keywords == prev.keywords
        and not _RESET_KEYWORD_SCOPE_RE.search(payload.message.lower())
    ):
        ai_intent.keywords = list(prev.keywords)
        ai_intent.category = ai_intent.category or prev.category
        ai_intent.exclude_slug = ai_intent.exclude_slug or prev.exclude_slug
        if not ai_intent.clear_budget:
            if ai_intent.min_price is None and prev.min_price is not None:
                ai_intent.min_price = prev.min_price
            if ai_intent.max_price is None and prev.max_price is not None:
                ai_intent.max_price = prev.max_price
        if not ai_intent.in_stock and prev.in_stock:
            ai_intent.in_stock = True
        if ai_intent.sort == "newest" and prev.sort != "newest" and lite_intent.sort == prev.sort:
            ai_intent.sort = prev.sort

    if (
        not ai_intent.exclude_slug
        and payload.context == "pdp"
        and payload.context_data
        and payload.context_data.product_slug
        and lite_intent.exclude_slug
    ):
        ai_intent.exclude_slug = lite_intent.exclude_slug

    ai_intent.clear_budget = False
    return ai_intent


@router.get("/status")
async def status(request: Request, response: Response, user: User | None = Depends(_optional_user)):
    if user is None:
        guest_id, should_set = _ensure_guest_id(request)
        if should_set:
            _attach_guest_cookie(response, guest_id)
    _, rollout_key, _ = _identity(request, user)
    mode = _mode() if _allowed(user, rollout_key) else "off"
    if mode != "off" and get_redis() is None:
        mode = "off"
    providers = _configured_providers() if mode == "ai" else []
    return {
        "enabled": mode != "off",
        "mode": mode,
        "providers": providers,
        "limits": {"per_minute": Config.ASSISTANT_USER_PER_MIN if user else Config.ASSISTANT_GUEST_PER_MIN},
    }


@router.get("/suggestions")
async def suggestions(context: str = "home"):
    choices = {
        "home": [
            "Running shoes under ₹2,000",
            "Best rated in stock",
            "Budget picks under ₹1,000",
        ],
        "pdp": [
            "Similar items at a lower price",
            "Alternatives under ₹1,500",
            "Higher rated options",
        ],
        "listing": [
            "Cheaper options in stock",
            "Best rated under ₹2,000",
            "Newest in stock",
        ],
        "cart": [
            "Useful add-ons under ₹500",
            "Lower priced alternatives",
        ],
    }
    return {"items": choices.get(context, choices["home"])}


@router.post("/chat")
async def chat(
    payload: ChatRequest,
    request: Request,
    user: User | None = Depends(_optional_user),
):
    guest_id: str | None = None
    should_set_cookie = False
    if user is None:
        guest_id, should_set_cookie = _ensure_guest_id(request)

    identity, rollout_key, is_user = _identity(request, user, had_cookie=not should_set_cookie)
    mode = _mode() if _allowed(user, rollout_key) else "off"
    if mode == "off":
        raise HTTPException(
            status_code=503,
            detail={
                "code": "assistant_off",
                "message": "The shopping assistant is not available right now.",
                "search_fallback_url": "/products",
            },
        )
    if len(payload.message) > Config.ASSISTANT_MAX_INPUT_CHARS:
        raise HTTPException(status_code=400, detail="Message is too long")

    allowed, retry_after, remaining, active_limit = await _take_burst(request, identity, is_user=is_user)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "Please wait a moment before sending another message."},
            headers={
                "Retry-After": str(retry_after),
                "RateLimit-Limit": str(active_limit),
                "RateLimit-Remaining": "0",
                "RateLimit-Reset": str(retry_after),
            },
        )
    redis = get_redis()
    if redis is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "assistant_unavailable", "search_fallback_url": "/products"},
        )
    lock_key = f"tavilo:assistant:stream:v1:{_bucket_digest('assistant_stream', identity)}"
    lock_token = secrets.token_urlsafe(18)
    try:
        locked = await redis.set(lock_key, lock_token, ex=25, nx=True)
    except RedisError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "assistant_unavailable", "search_fallback_url": "/products"},
        ) from exc
    if not locked:
        raise HTTPException(
            status_code=409,
            detail={"code": "assistant_busy", "message": "Finishing your previous search."},
            headers={"Retry-After": "2"},
        )

    conversation_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    started_at = time.perf_counter()

    async def emit(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"

    async def _release_lock() -> None:
        try:
            await redis.eval(_RELEASE_SCRIPT, 1, lock_key, lock_token)
        except RedisError:
            logger.warning("assistant_stream_lock_release_failed")

    async def stream():
        active_provider = "lite"
        usage = {"in": 0, "out": 0}
        cache_hit = False
        fallback_reasons: list[str] = []
        remaining_today: int | None = None
        result_count = 0

        try:
            yield await emit("meta", {"conversation_id": conversation_id, "message_id": message_id, "mode": mode})

            lite_turn = parse_lite_turn(
                payload.message,
                payload.previous_intent,
                context=payload.context,
                context_data=payload.context_data,
            )
            lite_intent = lite_turn.search
            turn_result: AssistantTurnResult | None = None

            is_direct_nav = (
                lite_turn.intent_type == "navigate"
                and (
                    mode != "ai"
                    or (
                        len(payload.message.split()) <= 5
                        and not _NAV_QUESTION_RE.search(payload.message.lower())
                    )
                )
            )
            if is_direct_nav:
                turn_result = lite_turn
                active_provider = "lite"
            elif mode == "ai":
                yield await emit("status", {"phase": "thinking", "label": "Thinking…"})
                cache_key = _intent_cache_key(payload)
                cached_turn = await _get_cached_turn(cache_key)
                if cached_turn is not None:
                    turn_result = _merge_ai_turn(cached_turn, lite_intent, payload)
                    cache_hit = True
                    providers = _configured_providers()
                    active_provider = providers[0] if providers else "gemini"
                else:
                    ai_deadline = started_at + max(2.0, float(Config.ASSISTANT_REQUEST_DEADLINE_S) - 2.0)
                    for provider in _configured_providers():
                        remaining_budget = ai_deadline - time.perf_counter()
                        if remaining_budget < 1.0:
                            fallback_reasons.append(f"{provider}:request_deadline")
                            break
                        if await _is_circuit_open(provider):
                            fallback_reasons.append(f"{provider}:circuit_open")
                            continue

                        quota_ok, remaining_today, quota_reason = await _reserve_provider_call(
                            identity, is_user=is_user, provider=provider
                        )
                        if not quota_ok:
                            fallback_reasons.append(f"{provider}:quota_{quota_reason}")
                            continue

                        raw_timeout = (
                            Config.ASSISTANT_GEMINI_TIMEOUT_S
                            if provider == "gemini"
                            else Config.ASSISTANT_GROK_TIMEOUT_S
                        )
                        timeout_s = min(float(raw_timeout), remaining_budget)
                        caller = parse_with_gemini if provider == "gemini" else parse_with_grok
                        try:
                            raw_parsed, usage = await asyncio.wait_for(
                                caller(
                                    request.app.state.assistant_http,
                                    payload.message,
                                    payload.previous_intent,
                                    context=payload.context,
                                    context_data=payload.context_data,
                                    history=payload.history,
                                ),
                                timeout=timeout_s,
                            )
                            normalized = _normalize_provider_result(raw_parsed)
                            await _clear_circuit_failures(provider)
                            await _set_cached_turn(cache_key, normalized)
                            turn_result = _merge_ai_turn(normalized, lite_intent, payload)
                            active_provider = provider
                            break
                        except asyncio.TimeoutError:
                            fallback_reasons.append(f"{provider}:deadline_timeout")
                            await _record_circuit_failure(provider, open_ttl_s=60)
                            logger.warning(
                                "assistant_provider_fallback provider=%s reason=deadline_timeout",
                                provider,
                            )
                        except (AIProviderError, GeminiProviderError) as exc:
                            fallback_reasons.append(f"{provider}:{exc.reason}")
                            if exc.trip_circuit:
                                await _record_circuit_failure(
                                    provider, open_ttl_s=getattr(exc, "circuit_ttl_s", 60)
                                )
                            log_fn = (
                                logger.error
                                if exc.reason in {"http_401", "http_403", "http_404"}
                                else logger.warning
                            )
                            log_fn(
                                "assistant_provider_fallback provider=%s reason=%s",
                                provider,
                                exc.reason,
                            )
                        except Exception:
                            fallback_reasons.append(f"{provider}:unexpected_error")
                            logger.warning(
                                "assistant_provider_fallback provider=%s reason=unexpected_error",
                                provider,
                            )

            if turn_result is None:
                turn_result = lite_turn
                turn_result.search.clear_budget = False
                active_provider = "lite"

            intent = turn_result.search
            items: list[dict] = []
            resolved_category_slug: str | None = None
            see_all_url: str | None = None

            if turn_result.intent_type == "search":
                yield await emit(
                    "status",
                    {
                        "phase": "searching",
                        "label": "Searching stores…" if active_provider != "lite" else "Searching catalogue…",
                        "mode": "lite" if active_provider == "lite" else "ai",
                    },
                )
                async with async_session() as db:
                    items, resolved_category_slug = await search_products(db, intent)
                result_count = len(items)
                see_all_url = build_see_all_url(
                    intent,
                    payload.message,
                    category_slug=resolved_category_slug,
                    has_items=bool(items),
                )
                actions = build_actions(intent)
                quick_replies = build_quick_replies(intent, items)
                reply_text = (
                    turn_result.reply.strip() if (items and turn_result.reply.strip()) else build_reply(intent, items)
                )
                emitted_intent = intent.model_dump(mode="json", exclude={"clear_budget"})
            elif turn_result.intent_type == "navigate":
                actions = build_actions(intent)
                quick_replies = turn_result.quick_replies or build_quick_replies(intent, [])
                reply_text = turn_result.reply.strip() or build_reply(intent, [])
                emitted_intent = intent.model_dump(mode="json", exclude={"clear_budget"})
            else:
                actions = []
                quick_replies = turn_result.quick_replies[:3]
                reply_text = turn_result.reply.strip() or "Hi! How can I help you today?"
                emitted_intent = None

            yield await emit("products", {"items": items, "see_all_url": see_all_url})
            yield await emit("delta", {"text": reply_text})
            yield await emit(
                "actions",
                {
                    "items": actions,
                    "quick_replies": quick_replies,
                    "intent": emitted_intent,
                },
            )
            yield await emit(
                "limits",
                {"remaining_today": remaining_today, "remaining_minute": remaining},
            )
            yield await emit(
                "done",
                {
                    "finish_reason": "stop",
                    "usage": usage,
                    "provider": active_provider,
                    "intent_type": turn_result.intent_type,
                },
            )
            logger.info(
                "assistant_chat_completed conversation_id=%s client_msg_id=%s mode=%s provider=%s intent_type=%s cache_hit=%s results=%d duration_ms=%.1f tokens_in=%d tokens_out=%d fallback=%s",
                conversation_id,
                payload.client_msg_id,
                mode,
                active_provider,
                turn_result.intent_type,
                cache_hit,
                result_count,
                (time.perf_counter() - started_at) * 1000,
                usage["in"],
                usage["out"],
                ",".join(fallback_reasons) if fallback_reasons else "none",
            )
        except asyncio.CancelledError:
            logger.info(
                "assistant_chat_cancelled conversation_id=%s client_msg_id=%s duration_ms=%.1f",
                conversation_id,
                payload.client_msg_id,
                (time.perf_counter() - started_at) * 1000,
            )
            raise
        except Exception:
            logger.exception("assistant_stream_failed conversation_id=%s", conversation_id)
            yield await emit(
                "error",
                {
                    "code": "search_failed",
                    "message": "Couldn’t complete that search. Please retry.",
                    "lite_available": Config.ASSISTANT_LITE_MODE_ENABLED,
                },
            )
        finally:
            try:
                await asyncio.shield(_release_lock())
            except Exception:
                pass

    result = StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )
    if user is None and should_set_cookie and guest_id is not None:
        _attach_guest_cookie(result, guest_id)
    return result
