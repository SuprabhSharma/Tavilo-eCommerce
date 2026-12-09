from decimal import Decimal
import pytest

from src.assistant.lite import parse_lite, parse_lite_turn
from src.assistant.schemas import AssistantTurnResult, ChatRequest, SearchIntent
from src.assistant.service import (
    _remove_pii,
    build_actions,
    build_quick_replies,
    build_reply,
    build_see_all_url,
)


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("message", "keywords", "min_price", "max_price", "sort", "in_stock"),
    [
        ("red running shoes under ₹2,000", ["red", "running", "shoes"], None, Decimal("2000.0"), "rating", False),
        ("blue shirt below 1.5k only in stock", ["blue", "shirt"], None, Decimal("1500.0"), "rating", True),
        ("cheapest headphones between 1000 and 3000", ["headphones"], Decimal("1000.0"), Decimal("3000.0"), "price_asc", False),
        ("watches above ₹500", ["watches"], Decimal("500.0"), None, "rating", False),
        ("watches above ₹500 and under ₹2,000", ["watches"], Decimal("500.0"), Decimal("2000.0"), "rating", False),
        ("show best rated products", [], None, None, "rating", False),
    ],
)
def test_lite_parser_extracts_common_shopping_filters(
    message, keywords, min_price, max_price, sort, in_stock
):
    intent = parse_lite(message)
    assert intent.keywords == keywords
    assert intent.min_price == min_price
    assert intent.max_price == max_price
    assert intent.sort == sort
    assert intent.in_stock is in_stock


@pytest.mark.no_db
def test_lite_parser_preserves_keywords_on_followup_refinements():
    prev = SearchIntent(keywords=["running", "shoes"], max_price=Decimal("2000"), sort="rating", in_stock=False)

    refined_stock = parse_lite("In stock only", prev)
    assert refined_stock.keywords == ["running", "shoes"]
    assert refined_stock.in_stock is True
    assert refined_stock.max_price == Decimal("2000.0")

    refined_price = parse_lite("Lowest price", prev)
    assert refined_price.keywords == ["running", "shoes"]
    assert refined_price.sort == "price_asc"

    cleared = parse_lite("Remove budget", prev)
    assert cleared.keywords == ["running", "shoes"]
    assert cleared.max_price is None
    assert cleared.min_price is None


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("message", "nav_action", "expected_to"),
    [
        ("track my order", "orders", "/orders"),
        ("open cart", "cart", "/cart"),
        ("view wishlist", "wishlist", "/wishlist"),
        ("browse stores", "stores", "/stores"),
    ],
)
def test_lite_parser_detects_navigation_shortcuts(message, nav_action, expected_to):
    intent = parse_lite(message)
    assert intent.nav_action == nav_action
    actions = build_actions(intent)
    assert actions and actions[0]["to"] == expected_to


@pytest.mark.no_db
def test_chat_request_collapses_whitespace_and_rejects_blank_text():
    request = ChatRequest(
        client_msg_id="7d5113c7-2cab-4f69-9843-0d5fc145b65d",
        message="  red   shoes  ",
        context="pdp",
    )
    assert request.message == "red shoes"
    assert request.context == "pdp"
    with pytest.raises(ValueError):
        ChatRequest(client_msg_id="7d5113c7-2cab-4f69-9843-0d5fc145b65d", message="  \u200b  ")


@pytest.mark.no_db
def test_search_intent_normalizes_inverted_price_bounds():
    intent = SearchIntent(keywords=["bag"], min_price=Decimal("3000"), max_price=Decimal("1000"))
    assert intent.min_price == Decimal("1000")
    assert intent.max_price == Decimal("3000")


@pytest.mark.no_db
def test_gemini_prompt_removes_common_contact_card_and_street_address_patterns():
    cleaned = _remove_pii(
        "blue shoes call me at +91 98765 43210, email test@example.com, card 4111 2222 3333 4444, 22 Main Street"
    )
    assert "98765" not in cleaned
    assert "test@example.com" not in cleaned
    assert "4111" not in cleaned
    assert "Main Street" not in cleaned
    assert "blue shoes" in cleaned


@pytest.mark.no_db
def test_see_all_url_reply_and_quick_replies_stay_concise():
    intent = SearchIntent(
        keywords=["shoes"],
        max_price=Decimal("2000"),
        sort="rating",
        in_stock=True,
    )
    url = build_see_all_url(intent, "shoes under 2000")
    assert url is not None
    assert "/search?" in url
    assert "q=shoes" in url
    assert "max_price=2000" in url
    assert "in_stock=true" in url

    reply = build_reply(intent, [{"price": "1499"}])
    assert "1 match" in reply
    assert "₹2,000" in reply

    chips = build_quick_replies(intent, [{"price": "1499"}])
    assert "Lowest price" in chips
    assert "In stock only" not in chips


@pytest.mark.no_db
@pytest.mark.parametrize(
    "greeting",
    [
        "hi",
        "Hello!",
        "hey there",
        "thanks",
        "who are you?",
        "What all you chatbot can do",
        "what can you do?",
        "why is cotton breathable?",
    ],
)
def test_lite_turn_handles_greetings_as_chat_without_searching(greeting):
    prev = SearchIntent(keywords=["running", "shoes"], max_price=Decimal("2000"))
    turn = parse_lite_turn(greeting, prev, context="home")
    assert turn.intent_type == "chat"
    assert turn.reply
    assert turn.search.keywords == []


@pytest.mark.no_db
def test_lite_parser_strips_greeting_prefix_when_shopping():
    intent = parse_lite("hi show me running shoes under 2000")
    assert intent.keywords == ["running", "shoes"]
    assert intent.max_price == Decimal("2000.0")


@pytest.mark.no_db
def test_assistant_turn_result_coerces_null_search_from_llm():
    turn = AssistantTurnResult.model_validate(
        {
            "intent_type": "chat",
            "reply": "Hello! Ask me anything.",
            "search": None,
            "quick_replies": ["Running shoes", " ", "Open cart", "Extra", "Ignored"],
        }
    )
    assert turn.intent_type == "chat"
    assert turn.search.keywords == []
    assert turn.quick_replies == ["Running shoes", "Open cart", "Extra"]
