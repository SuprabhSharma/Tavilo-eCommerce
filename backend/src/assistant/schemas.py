from decimal import Decimal
import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class ContextData(BaseModel):
    product_title: str | None = Field(default=None, max_length=160)
    product_slug: str | None = Field(default=None, max_length=180)
    product_price: Decimal | None = Field(default=None, ge=0, le=10_000_000)
    category_slug: str | None = Field(default=None, max_length=100)
    category_name: str | None = Field(default=None, max_length=100)
    cart_titles: list[str] = Field(default_factory=list, max_length=6)
    cart_categories: list[str] = Field(default_factory=list, max_length=6)

    @field_validator("product_title", "product_slug", "category_slug", "category_name", mode="before")
    @classmethod
    def clean_opt_str(cls, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        cleaned = " ".join(value.split()).strip()
        return cleaned or None

    @field_validator("cart_titles", "cart_categories", mode="before")
    @classmethod
    def clean_str_list(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        cleaned: list[str] = []
        for item in value:
            if isinstance(item, str):
                text = " ".join(item.split()).strip()[:80]
                if text:
                    cleaned.append(text)
            if len(cleaned) >= 6:
                break
        return cleaned


class SearchIntent(BaseModel):
    keywords: list[str] = Field(default_factory=list, max_length=6)
    max_price: Decimal | None = Field(default=None, ge=1, le=10_000_000)
    min_price: Decimal | None = Field(default=None, ge=0, le=10_000_000)
    sort: Literal["newest", "rating", "price_asc", "price_desc"] = "newest"
    in_stock: bool = False
    category: str | None = Field(default=None, max_length=100)
    nav_action: Literal["orders", "cart", "wishlist", "stores"] | None = None
    exclude_slug: str | None = Field(default=None, max_length=180)
    clear_budget: bool = False

    @field_validator("keywords", mode="before")
    @classmethod
    def clean_keywords(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        cleaned: list[str] = []
        for item in value:
            if isinstance(item, str):
                text = " ".join(item.split()).strip()
                if text and len(text) <= 40:
                    cleaned.append(text)
            if len(cleaned) >= 6:
                break
        return cleaned

    @model_validator(mode="after")
    def normalize_price_bounds(self) -> "SearchIntent":
        if (
            self.min_price is not None
            and self.max_price is not None
            and self.min_price > self.max_price
        ):
            self.min_price, self.max_price = self.max_price, self.min_price
        return self


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=500)

    @field_validator("text")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        cleaned = " ".join(value.replace("\u200b", "").replace("\ufeff", "").split())
        if not cleaned:
            raise ValueError("Turn text is empty")
        return cleaned


class AssistantTurnResult(BaseModel):
    intent_type: Literal["chat", "search", "navigate"] = "search"
    reply: str = Field(default="", max_length=2000)
    search: SearchIntent = Field(default_factory=SearchIntent)
    nav_action: Literal["orders", "cart", "wishlist", "stores"] | None = None
    quick_replies: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("search", mode="before")
    @classmethod
    def normalize_search(cls, value: object) -> object:
        if value is None:
            return {}
        if isinstance(value, dict):
            cleaned = dict(value)
            if cleaned.get("keywords") is None:
                cleaned["keywords"] = []
            if cleaned.get("sort") is None:
                cleaned["sort"] = "rating"
            if cleaned.get("in_stock") is None:
                cleaned["in_stock"] = False
            if cleaned.get("clear_budget") is None:
                cleaned["clear_budget"] = False
            return cleaned
        return value

    @field_validator("reply", mode="before")
    @classmethod
    def clean_reply(cls, value: object) -> str:
        if not isinstance(value, str):
            return ""
        # Preserve intentional paragraph breaks while collapsing excess spaces per line.
        lines = [" ".join(line.split()) for line in value.replace("\r\n", "\n").split("\n")]
        cleaned = "\n".join(lines).strip()
        return cleaned[:2000]

    @field_validator("quick_replies", mode="before")
    @classmethod
    def clean_quick_replies(cls, value: object) -> list[str]:
        if not isinstance(value, list):
            return []
        cleaned: list[str] = []
        for item in value:
            if isinstance(item, str):
                text = " ".join(item.split()).strip()[:60]
                if text and text not in cleaned:
                    cleaned.append(text)
            if len(cleaned) >= 3:
                break
        return cleaned

    @model_validator(mode="after")
    def sync_intent_type_and_nav(self) -> "AssistantTurnResult":
        nav = self.nav_action or self.search.nav_action
        if self.intent_type == "navigate" and nav is not None:
            self.nav_action = nav
            self.search.nav_action = nav
        elif nav is not None and self.intent_type != "chat":
            self.intent_type = "navigate"
            self.nav_action = nav
            self.search.nav_action = nav
        elif self.intent_type == "chat":
            self.nav_action = None
            self.search.nav_action = None
        return self


class ChatRequest(BaseModel):
    client_msg_id: uuid.UUID
    message: str = Field(min_length=1, max_length=500)
    context: Literal["home", "pdp", "listing", "cart"] | None = None
    context_data: ContextData | None = None
    previous_intent: SearchIntent | None = None
    history: list[ChatTurn] = Field(default_factory=list, max_length=8)

    @field_validator("message")
    @classmethod
    def normalize_message(cls, value: str) -> str:
        cleaned = " ".join(value.replace("\u200b", "").replace("\ufeff", "").split())
        if not cleaned:
            raise ValueError("Message is empty")
        return cleaned
