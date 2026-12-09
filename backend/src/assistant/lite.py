import re
from decimal import Decimal

from .schemas import AssistantTurnResult, ContextData, SearchIntent

_STOP = {
    "show", "find", "search", "me", "some", "please", "want", "need", "buy",
    "looking", "for", "the", "a", "an", "under", "below", "upto", "up", "to",
    "within", "max", "maximum", "min", "minimum", "above", "over", "more",
    "less", "than", "price", "priced", "rs", "inr", "rupees", "only", "with",
    "and", "or", "from", "store", "shop", "best", "rated", "top", "cheapest",
    "cheap", "cheaper", "lowest", "lower", "high", "low", "highest",
    "expensive", "premium", "popular", "recommended", "new", "latest",
    "newest", "arrivals", "available", "stock", "in", "ready", "ship",
    "between", "products", "product", "items", "item", "options", "option",
    "any", "budget", "clear", "remove", "filter", "filters", "sort", "by",
    "deals", "deal", "similar", "alternative", "alternatives", "higher",
    "useful", "addon", "addons", "add", "ons", "picks", "pick",
    "at", "of", "on", "is", "are", "was", "were", "be", "been", "being",
    "this", "these", "that", "those", "same", "like", "ones", "one", "my",
    "your", "yours", "you", "we", "us", "our", "they", "them", "their",
    "it", "its", "i", "im", "ive", "me",
    "what", "whats", "who", "whos", "where", "when", "why", "how", "which",
    "all", "can", "could", "would", "should", "will", "shall", "may", "might",
    "do", "does", "did", "done", "have", "has", "had", "having",
    "chatbot", "assistant", "bot", "ai", "tavilo", "tell", "explain",
    "describe", "know", "mean", "means", "about", "help", "give", "list",
    "something", "anything", "everything", "nothing", "really", "just",
    "actually", "very", "much", "many", "compare", "difference", "vs", "versus",
    "hi", "hii", "hiii", "hello", "helo", "hey", "heyy", "hola", "namaste",
    "thanks", "thank", "thx", "ty", "ok", "okay", "bye", "goodbye",
}

_CLEAR_BUDGET_RE = re.compile(
    r"\b(remove budget|clear budget|any budget|any price|no budget|clear price|remove filter)\b"
)
_CHEAPER_RE = re.compile(
    r"\b(cheapest|lowest price|low price|low to high|cheaper|lower price|lower priced|budget friendly|affordable)\b"
)
_SORT_EXPLICIT_RE = re.compile(
    r"\b(best rated|top rated|highest rated|popular|recommended|most expensive|highest price|high to low|premium|new|latest|newest|new arrivals?|cheapest|lowest price|low price|low to high|cheaper|lower price|lower priced)\b"
)
_SHOPPING_OVERRIDE_RE = re.compile(
    r"\b(like|similar|alternatives?|under|below|above|cheaper|cheapest|recommend|suggest|add-?ons?|matching|matches)\b"
)
_SIMILAR_CONTEXT_RE = re.compile(
    r"\b(similar|alternative|alternatives|cheaper|lower priced?|higher rated|options|like this)\b"
)
_CART_CONTEXT_RE = re.compile(
    r"\b(add-?ons?|complement|pair|cheaper|lower priced?|alternatives?)\b"
)
_NAV_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("orders", re.compile(r"\b(my orders?|track(?: my)? order|order status|where is my order|recent orders?)\b")),
    ("cart", re.compile(r"\b(my cart|open cart|view cart|go to cart|shopping bag|check cart)\b")),
    ("wishlist", re.compile(r"\b(my wishlist|open wishlist|view wishlist|saved items?)\b")),
    ("stores", re.compile(r"\b(all stores|browse stores|view stores|seller stores|explore stores)\b")),
)

_GREETING_RE = re.compile(
    r"^(?:hi+|hlo|hello+|helo+|hey+|hola|namaste|yo|sup|good\s+(?:morning|afternoon|evening|night))"
    r"(?:\s+(?:there|tavilo|assistant|ai|bot|friend))?[!.,?\s]*$"
)
_HOW_ARE_YOU_RE = re.compile(
    r"^(?:(?:hi+|hello+|hey+)\s+)?how\s+(?:are|r)\s+(?:you|u)(?:\s+doing)?[!.,?\s]*$"
)
_THANKS_RE = re.compile(
    r"^(?:thanks?(?:\s+you)?|thank\s+(?:you|u)|thx|ty|ok(?:ay)?|cool|nice|great|awesome|got\s+it)[!.,?\s]*$"
)
_BYE_RE = re.compile(
    r"^(?:bye+|good\s*bye|see\s+(?:you|ya)|cya|take\s+care)[!.,?\s]*$"
)
_HELP_RE = re.compile(
    r"^(?:who\s+are\s+you|what\s+are\s+you|what(?:\s+all)?\s+(?:can\s+you|you(?:\s+(?:chatbot|assistant|bot))?\s+can)\s+do"
    r"|what\s+can\s+(?:this\s+)?(?:chatbot|assistant|bot)\s+do|how\s+can\s+you\s+help(?:\s+me)?"
    r"|what\s+are\s+your\s+(?:features|capabilities)|help(?:\s+me)?|how\s+does\s+this\s+work)[!.,?\s]*$"
)
_SHOPPING_BROWSE_CUE_RE = re.compile(
    r"\b(products?|items?|deals?|picks?|catalog(?:ue)?|store|shop|buy|show|find|search|browse|recommend|suggest|cheaper|cheapest|best\s+rated|top\s+rated|highest\s+rated|newest|latest|new\s+arrivals?|popular|in\s+stock|available|ready\s+to\s+ship|under|below|above|over|between|similar|alternatives?|add-?ons?)\b"
)
_CONVERSATIONAL_Q_RE = re.compile(
    r"^(?:what|who|why|how|when|where|which|can\s+you|could\s+you|would\s+you|do\s+you|are\s+you|is\s+it|tell\s+me|explain|define|write|make|create)\b"
)

_UNIT_LOOKAHEAD = r"(?!\s*(?:kg|g|gm|mg|ml|l|ltr|cm|mm|m|inch|inches|in|ft|star|stars|year|years|yr|yrs|month|months|pcs|pack|gb|tb|mb|w|mah|hz|v|a)\b)"

_RANGE_RE = re.compile(
    rf"(?P<cue>between\s+|\u20b9\s*|rs\.?\s*)?(?P<n1>\d+(?:\.\d+)?)\s*(?P<k1>k)?{_UNIT_LOOKAHEAD}\s*(?:to|-|and)\s*(?P<cue2>\u20b9\s*|rs\.?\s*)?(?P<n2>\d+(?:\.\d+)?)\s*(?P<k2>k)?{_UNIT_LOOKAHEAD}"
)
_MIN_RE = re.compile(
    r"(?:above|over|min(?:imum)?|more than|starting from|>)\s*(?:\u20b9\s*|rs\.?\s*)?(\d+(?:\.\d+)?)\s*(k)?"
)
_MAX_RE = re.compile(
    r"(?:under|below|upto|up to|within|max(?:imum)?|less than|<|\u20b9\s*|rs\.?\s*)\s*(\d+(?:\.\d+)?)\s*(k)?"
)


def _to_amount(num_str: str, k_suffix: str | None) -> float:
    return float(num_str) * (1000 if k_suffix else 1)


def _strip_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    ordered = sorted(spans)
    out: list[str] = []
    cursor = 0
    for start, end in ordered:
        if start > cursor:
            out.append(text[cursor:start])
        cursor = max(cursor, end)
    if cursor < len(text):
        out.append(text[cursor:])
    return " ".join("".join(out).split())


def _extract_title_keywords(title: str, limit: int = 3) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", title.lower())
    return list(
        dict.fromkeys(
            token for token in tokens if token not in _STOP and len(token) > 1
        )
    )[:limit]


def parse_lite(
    message: str,
    previous_intent: SearchIntent | None = None,
    *,
    context: str | None = None,
    context_data: ContextData | None = None,
) -> SearchIntent:
    text = message.lower().replace(",", "").replace("\u20b9", " \u20b9 ")
    text = " ".join(text.split())

    if not _SHOPPING_OVERRIDE_RE.search(text):
        for nav_action, nav_re in _NAV_PATTERNS:
            if nav_re.search(text):
                return SearchIntent(nav_action=nav_action)

    max_price: float | None = None
    min_price: float | None = None
    price_spans: list[tuple[int, int]] = []

    range_match = _RANGE_RE.search(text)
    if range_match:
        has_price_cue = bool(
            range_match.group("cue")
            or range_match.group("cue2")
            or range_match.group("k1")
            or range_match.group("k2")
            or (float(range_match.group("n1")) >= 50 and float(range_match.group("n2")) >= 50)
        )
        if has_price_cue:
            k1 = range_match.group("k1")
            k2 = range_match.group("k2")
            v1 = _to_amount(
                range_match.group("n1"),
                k1 or (k2 if float(range_match.group("n1")) < 100 else None),
            )
            v2 = _to_amount(range_match.group("n2"), k2)
            min_price, max_price = sorted((v1, v2))
            price_spans.append(range_match.span())

    if not price_spans:
        min_match = _MIN_RE.search(text)
        if min_match:
            min_price = _to_amount(min_match.group(1), min_match.group(2))
            price_spans.append(min_match.span())
            remaining_text = f"{text[:min_match.start()]} {' ' * (min_match.end() - min_match.start())}{text[min_match.end():]}"
        else:
            remaining_text = text

        max_match = _MAX_RE.search(remaining_text)
        if max_match:
            max_price = _to_amount(max_match.group(1), max_match.group(2))
            price_spans.append(max_match.span())

    if _CHEAPER_RE.search(text):
        sort = "price_asc"
    elif re.search(r"\b(most expensive|highest price|high to low|premium)\b", text):
        sort = "price_desc"
    elif re.search(r"\b(best rated|top rated|highest rated|popular|recommended)\b", text):
        sort = "rating"
    elif re.search(r"\b(new|latest|newest|new arrivals?)\b", text):
        sort = "newest"
    else:
        sort = "rating"

    in_stock = bool(re.search(r"\b(in stock|available|ready to ship)\b", text))
    clear_budget = bool(_CLEAR_BUDGET_RE.search(text))

    keyword_text = _strip_spans(text, price_spans)
    tokens = re.findall(r"[a-z0-9]+", keyword_text)
    keywords = list(
        dict.fromkeys(
            token
            for token in tokens
            if token not in _STOP
            and (len(token) > 1 or token.isdigit())
        )
    )[:6]

    category: str | None = None
    exclude_slug: str | None = None

    if not keywords and context == "pdp" and context_data and _SIMILAR_CONTEXT_RE.search(text):
        if context_data.product_title:
            keywords = _extract_title_keywords(context_data.product_title, limit=3)
        category = context_data.category_slug or context_data.category_name
        exclude_slug = context_data.product_slug
        if (
            max_price is None
            and not clear_budget
            and _CHEAPER_RE.search(text)
            and context_data.product_price is not None
            and context_data.product_price > 1
        ):
            max_price = float(context_data.product_price)
    elif not keywords and context == "cart" and context_data and _CART_CONTEXT_RE.search(text):
        cart_kw: list[str] = []
        for title in context_data.cart_titles[:2]:
            cart_kw.extend(_extract_title_keywords(title, limit=2))
        keywords = list(dict.fromkeys(cart_kw))[:4]
        if context_data.cart_categories:
            category = context_data.cart_categories[0]
    elif previous_intent and not keywords:
        keywords = list(previous_intent.keywords)
        category = previous_intent.category
        exclude_slug = previous_intent.exclude_slug
        if not clear_budget:
            if max_price is None and previous_intent.max_price is not None:
                max_price = float(previous_intent.max_price)
            if min_price is None and previous_intent.min_price is not None:
                min_price = float(previous_intent.min_price)
        if not in_stock and previous_intent.in_stock:
            in_stock = True
        # Preserve previous sort when user only toggled stock or budget.
        if (
            sort == "rating"
            and previous_intent.sort != "newest"
            and not _SORT_EXPLICIT_RE.search(text)
        ):
            sort = previous_intent.sort
    elif not keywords and context == "listing" and context_data:
        category = context_data.category_slug or context_data.category_name

    return SearchIntent(
        keywords=keywords,
        min_price=Decimal(str(min_price)) if min_price is not None else None,
        max_price=Decimal(str(max_price)) if max_price is not None else None,
        sort=sort,
        in_stock=in_stock,
        category=category,
        exclude_slug=exclude_slug,
        clear_budget=clear_budget,
    )


_STARTER_QUICK_REPLIES = {
    "home": ["Running shoes under ₹2,000", "Best rated in stock", "Track my order"],
    "pdp": ["Similar items at a lower price", "Higher rated options", "Open cart"],
    "listing": ["Cheaper options in stock", "Best rated under ₹2,000", "Newest in stock"],
    "cart": ["Useful add-ons under ₹500", "Lower priced alternatives", "Open cart"],
}


def detect_lite_chat(message: str, *, context: str | None = None) -> tuple[str, list[str]] | None:
    """Return a friendly conversational reply for pure greetings or small talk."""
    text = " ".join(message.lower().split()).strip()
    chips = _STARTER_QUICK_REPLIES.get(context or "home", _STARTER_QUICK_REPLIES["home"])

    if _GREETING_RE.fullmatch(text):
        return (
            "Hi! I'm Tavilo Assist. Ask me any shopping question, search by item or budget (like \"running shoes under ₹2,000\"), or ask to open your cart or orders.",
            chips,
        )
    if _HOW_ARE_YOU_RE.fullmatch(text):
        return (
            "Doing great, thanks for asking! What are you looking to shop for or learn about today?",
            chips,
        )
    if _THANKS_RE.fullmatch(text):
        return (
            "You're welcome! Let me know whenever you want to search for something else or check your cart.",
            chips[:2],
        )
    if _BYE_RE.fullmatch(text):
        return ("See you soon! Happy shopping on Tavilo.", [])
    if _HELP_RE.fullmatch(text):
        return (
            "I can help you find products across Tavilo stores, filter by budget or stock, compare options, or jump straight to your orders, cart, or wishlist.",
            chips,
        )
    return None


def parse_lite_turn(
    message: str,
    previous_intent: SearchIntent | None = None,
    *,
    context: str | None = None,
    context_data: ContextData | None = None,
) -> AssistantTurnResult:
    """Parse a message in Lite mode into chat, navigation, or product search."""
    chat_match = detect_lite_chat(message, context=context)
    if chat_match is not None:
        reply, chips = chat_match
        return AssistantTurnResult(
            intent_type="chat",
            reply=reply,
            quick_replies=chips,
        )

    intent = parse_lite(
        message,
        previous_intent,
        context=context,
        context_data=context_data,
    )
    if intent.nav_action:
        return AssistantTurnResult(
            intent_type="navigate",
            nav_action=intent.nav_action,
            search=intent,
        )

    clean_text = " ".join(message.lower().split()).strip()
    has_filters = any(
        [
            bool(intent.keywords),
            bool(intent.category),
            intent.min_price is not None,
            intent.max_price is not None,
            intent.in_stock,
        ]
    )
    is_pure_question = (
        not _SHOPPING_BROWSE_CUE_RE.search(clean_text)
        and intent.min_price is None
        and intent.max_price is None
        and not intent.in_stock
        and not intent.category
        and (_CONVERSATIONAL_Q_RE.search(clean_text) or (not has_filters and clean_text.endswith("?")))
    )
    if (not has_filters and not _SHOPPING_BROWSE_CUE_RE.search(clean_text) and (_CONVERSATIONAL_Q_RE.search(clean_text) or clean_text.endswith("?"))) or is_pure_question:
        chips = _STARTER_QUICK_REPLIES.get(context or "home", _STARTER_QUICK_REPLIES["home"])
        return AssistantTurnResult(
            intent_type="chat",
            reply=(
                "I can help you search Tavilo products by item, budget, rating, or stock, "
                "suggest alternatives, or jump to your cart, wishlist, and orders. "
                "Try asking something like \"running shoes under ₹2,000\"!"
            ),
            quick_replies=chips,
        )

    return AssistantTurnResult(
        intent_type="search",
        search=intent,
    )
