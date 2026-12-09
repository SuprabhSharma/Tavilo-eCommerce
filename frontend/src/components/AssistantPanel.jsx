import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useNavigate } from "react-router-dom";
import {
  ArrowRight,
  ArrowUp,
  ArrowUpRight,
  Heart,
  Maximize2,
  Mic,
  Minimize2,
  RotateCcw,
  Search,
  ShoppingBag,
  ShoppingCart,
  Square,
  Star,
  X,
} from "lucide-react";
import { API_URL } from "../config/env";
import { useAuthStore } from "../store/authStore";
import { useGuestStore } from "../store/guestStore";
import {
  addCartItem,
  addWishlist,
  removeWishlist,
} from "../api/shop";
import { api, refreshAccessToken } from "../lib/apiClient";
import {
  discountPercent,
  formatCurrency,
  imageSrcSet,
  imageVariant,
  productImage,
} from "../lib/formatters";
import { getErrorMessage } from "../lib/errors";
import { useProductCardActionFlags } from "./ProductActionState";
import ProductImage from "./ProductImage";

const DEFAULT_SUGGESTIONS = {
  home: [
    "Running shoes under ₹2,000",
    "Best rated in stock",
    "Budget picks under ₹1,000",
  ],
  pdp: [
    "Similar items at a lower price",
    "Alternatives under ₹1,500",
    "Higher rated options",
  ],
  listing: [
    "Cheaper options in stock",
    "Best rated under ₹2,000",
    "Newest in stock",
  ],
  cart: [
    "Useful add-ons under ₹500",
    "Lower priced alternatives",
  ],
};

const CONTEXT_BADGE = {
  home: "Storefront",
  pdp: "Product view",
  listing: "Catalogue",
  cart: "Cart view",
};

const STORAGE_DRAFT_KEY = "tavilo:assistant:v1";
const STORAGE_SESSION_KEY = "tavilo:assistant:session:v1";
const STREAM_STALL_TIMEOUT_MS = 35_000;
const selectAccessToken = (state) => state.accessToken;

const INR_INT_FORMATTER = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  maximumFractionDigits: 0,
});

function makeId() {
  return (
    globalThis.crypto?.randomUUID?.() ||
    "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
      const r = (Math.random() * 16) | 0;
      return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
    })
  );
}

function readSseFrame(frame) {
  let event = "message";
  const data = [];
  for (const line of frame.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "event") event = value;
    if (field === "data") data.push(value);
  }
  if (!data.length) return null;
  try {
    return { event, data: JSON.parse(data.join("\n")) };
  } catch {
    return null;
  }
}

function formatPrice(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  return Number.isInteger(num)
    ? INR_INT_FORMATTER.format(num)
    : formatCurrency(num);
}

function renderInlineFormatting(text) {
  const parts = String(text || "").split(/(\*\*[^*\n]+\*\*|\*[^\s*][^*\n]*?\*)/g);
  return parts.map((part, idx) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return (
        <strong key={idx} className="font-semibold text-[#10284b]">
          {part.slice(2, -2)}
        </strong>
      );
    }
    if (part.startsWith("*") && part.endsWith("*") && part.length > 2) {
      return <em key={idx}>{part.slice(1, -1)}</em>;
    }
    return part;
  });
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function readStoredSession(ownerId) {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(STORAGE_SESSION_KEY) || "{}");
    if (saved.ownerId && saved.ownerId !== ownerId) {
      return { messages: [], lastIntent: null };
    }
    return {
      messages: Array.isArray(saved.messages) ? saved.messages : [],
      lastIntent: saved.lastIntent || null,
    };
  } catch {
    return { messages: [], lastIntent: null };
  }
}

const ProductResult = memo(function ProductResult({
  product,
  layout = "row",
  onClose,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isLoggedIn = Boolean(useAuthStore(selectAccessToken));
  const productId = product.uid || product.product_id;
  const { inCart: authInCart, saved: authSaved } =
    useProductCardActionFlags(productId);
  const isGuestInCart = useGuestStore((state) =>
    state.cart.items.some((item) => item.productId === productId),
  );
  const isGuestSaved = useGuestStore((state) =>
    state.wishlist.items.some((item) => item.productId === productId),
  );

  const inCart = isLoggedIn ? authInCart : isGuestInCart;
  const saved = isLoggedIn ? authSaved : isGuestSaved;

  const [cartBusy, setCartBusy] = useState(false);
  const [wishBusy, setWishBusy] = useState(false);
  const [actionError, setActionError] = useState("");

  const productUrl = `/p/${encodeURIComponent(product.slug)}`;
  const vendorSlug = product.vendor?.slug;
  const storeName = product.vendor?.store_name || product.store_name;
  const rawSrc = productImage(product, 0);
  const imgSrc = imageVariant(rawSrc, 480) || rawSrc;
  const imgSrcSet = imageSrcSet(rawSrc);

  const discount = Math.round(discountPercent(product.price, product.mrp));
  const ratingValue = Number(product.rating_avg || 0);
  const ratingCount = Number(product.rating_count || 0);
  const availableStock =
    typeof product.available_stock === "number" ? product.available_stock : null;
  const lowStock =
    product.is_available && availableStock !== null && availableStock > 0 && availableStock <= 5;

  const handleCartClick = async () => {
    setActionError("");
    if (inCart) {
      onClose?.();
      navigate("/cart");
      return;
    }
    if (!product.is_available || cartBusy) return;
    setCartBusy(true);
    try {
      if (isLoggedIn) {
        await addCartItem(productId, 1);
        await queryClient.invalidateQueries({ queryKey: ["cart"] });
      } else {
        useGuestStore.getState().addToGuestCart(productId, 1);
      }
    } catch (err) {
      setActionError(getErrorMessage(err) || "Could not add to cart");
    } finally {
      setCartBusy(false);
    }
  };

  const handleWishlistClick = async () => {
    if (wishBusy) return;
    setActionError("");
    setWishBusy(true);
    try {
      if (isLoggedIn) {
        if (saved) await removeWishlist(productId);
        else await addWishlist(productId);
        await queryClient.invalidateQueries({ queryKey: ["wishlist"] });
      } else {
        const guest = useGuestStore.getState();
        if (saved) guest.removeFromGuestWishlist(productId);
        else guest.addToGuestWishlist(productId);
      }
    } catch (err) {
      setActionError(getErrorMessage(err) || "Could not update wishlist");
    } finally {
      setWishBusy(false);
    }
  };

  const isVertical = layout === "rail" || layout === "grid";

  return (
    <article
      className={
        "assistant-message assistant-card-surface flex flex-col overflow-hidden rounded-xl transition-all hover:border-[#b7e5e2] " +
        (layout === "rail" ? "w-[214px] shrink-0 snap-start" : "")
      }
    >
      <div className={isVertical ? "flex flex-1 flex-col p-2.5" : "flex gap-3 p-2.5"}>
        <div
          className={
            "relative shrink-0 overflow-hidden rounded-lg bg-slate-100 ring-1 ring-slate-900/5 " +
            (isVertical ? "aspect-[4/3] w-full" : "h-[92px] w-[92px]")
          }
        >
          <Link
            to={productUrl}
            onClick={onClose}
            className="block h-full w-full"
            aria-label={`View ${product.title}`}
          >
            <ProductImage
              src={imgSrc}
              srcSet={imgSrcSet}
              sizes={isVertical ? "220px" : "92px"}
              alt={product.title}
              fallbackSeed={product.slug || productId}
              className="h-full w-full"
            />
          </Link>
          {!product.is_available ? (
            <span className="absolute left-1.5 top-1.5 rounded bg-slate-900/85 px-1.5 py-0.5 text-[10px] font-semibold text-white">
              Sold out
            </span>
          ) : (
            discount >= 5 && (
              <span className="absolute left-1.5 top-1.5 rounded bg-emerald-600 px-1.5 py-0.5 text-[10px] font-semibold text-white shadow-sm">
                {discount}% off
              </span>
            )
          )}
          <button
            type="button"
            onClick={handleWishlistClick}
            disabled={wishBusy}
            aria-label={saved ? `Remove ${product.title} from wishlist` : `Save ${product.title} to wishlist`}
            aria-pressed={saved}
            className={
              "absolute right-1.5 top-1.5 grid h-7 w-7 place-items-center rounded-full border shadow-sm transition active:scale-90 " +
              (saved
                ? "border-red-200 bg-red-50 text-red-500"
                : "border-white/80 bg-white/95 text-slate-600 hover:text-red-500")
            }
          >
            <Heart size={14} fill={saved ? "currentColor" : "none"} />
          </button>
        </div>

        <div className={"flex min-w-0 flex-1 flex-col " + (isVertical ? "pt-2" : "")}>
          {storeName &&
            (vendorSlug ? (
              <Link
                to={`/store/${encodeURIComponent(vendorSlug)}`}
                onClick={onClose}
                className="truncate text-[11px] font-medium text-slate-500 hover:text-[#0b9e99] hover:underline"
              >
                {storeName}
              </Link>
            ) : (
              <span className="truncate text-[11px] font-medium text-slate-500">
                {storeName}
              </span>
            ))}

          <Link
            to={productUrl}
            onClick={onClose}
            className="mt-0.5 line-clamp-2 text-[13px] font-semibold leading-snug text-[#10284b] hover:text-[#0b9e99]"
          >
            {product.title}
          </Link>

          {(ratingValue > 0 || ratingCount > 0) && (
            <div className="mt-1 flex items-center gap-1.5">
              <span className="inline-flex items-center gap-0.5 rounded bg-emerald-600 px-1.5 py-0.5 text-[10px] font-semibold tabular-nums text-white">
                {ratingValue.toFixed(1)}
                <Star size={10} fill="currentColor" />
              </span>
              {ratingCount > 0 && (
                <span className="text-[11px] tabular-nums text-slate-500">
                  ({ratingCount})
                </span>
              )}
            </div>
          )}

          <div className="mt-auto pt-2">
            <div className="flex flex-wrap items-baseline gap-x-1.5 gap-y-0.5">
              <span className="text-sm font-bold tabular-nums tracking-tight text-[#10284b]">
                {formatPrice(product.price)}
              </span>
              {discount > 0 && (
                <span className="text-[11px] tabular-nums text-slate-500 line-through">
                  {formatPrice(product.mrp)}
                </span>
              )}
              {!isVertical && discount > 0 && (
                <span className="text-[11px] font-semibold text-emerald-700">
                  {discount}% off
                </span>
              )}
            </div>

            {lowStock && (
              <p className="mt-0.5 text-[11px] font-medium text-amber-700">
                Only {availableStock} left
              </p>
            )}

            <button
              type="button"
              onClick={handleCartClick}
              disabled={(!product.is_available && !inCart) || cartBusy}
              className={
                "mt-2 inline-flex min-h-9 w-full items-center justify-center gap-1.5 rounded-lg px-2.5 text-xs font-semibold transition active:scale-[0.98] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0bb5b0] disabled:cursor-not-allowed disabled:bg-slate-200 disabled:text-slate-500 " +
                (inCart
                  ? "bg-emerald-600 text-white hover:bg-emerald-700"
                  : "bg-[#10284b] text-white hover:bg-[#173b65]")
              }
            >
              {inCart ? <ShoppingCart size={13} /> : <ShoppingBag size={13} />}
              <span>{inCart ? "Go to cart" : cartBusy ? "Adding…" : "Add to cart"}</span>
            </button>
          </div>
        </div>
      </div>

      {actionError && (
        <p className="border-t border-rose-100 bg-rose-50 px-2.5 py-1.5 text-[11px] text-rose-700" role="alert">
          {actionError}
        </p>
      )}
    </article>
  );
});

export default function AssistantPanel({
  open = true,
  onClose,
  context = "home",
  ownerId = "guest",
}) {
  const [messages, setMessages] = useState(() => readStoredSession(ownerId).messages);
  const [lastIntent, setLastIntent] = useState(() => readStoredSession(ownerId).lastIntent);
  const [draft, setDraft] = useState(() => {
    try {
      const stored = JSON.parse(localStorage.getItem(STORAGE_DRAFT_KEY) || "{}");
      return typeof stored.draft === "string" ? stored.draft : "";
    } catch {
      return "";
    }
  });
  const [expanded, setExpanded] = useState(() => {
    try {
      const stored = JSON.parse(localStorage.getItem(STORAGE_DRAFT_KEY) || "{}");
      return Boolean(stored.expanded);
    } catch {
      return false;
    }
  });
  const [suggestions, setSuggestions] = useState(
    () => DEFAULT_SUGGESTIONS[context] || DEFAULT_SUGGESTIONS.home,
  );
  const [busy, setBusy] = useState(false);
  const [phase, setPhase] = useState("");
  const [voiceError, setVoiceError] = useState("");
  const [listening, setListening] = useState(false);
  const [announcement, setAnnouncement] = useState("");

  const queryClient = useQueryClient();
  const location = useLocation();
  const prevOwnerRef = useRef(ownerId);
  const scrollRef = useRef(null);
  const dialogRef = useRef(null);
  const inputRef = useRef(null);
  const controllerRef = useRef(null);
  const recognitionRef = useRef(null);
  const atBottomRef = useRef(true);
  const messagesRef = useRef(messages);
  const busyRef = useRef(false);

  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  const speechSupported = useMemo(
    () =>
      typeof window !== "undefined" &&
      Boolean(window.SpeechRecognition || window.webkitSpeechRecognition),
    [],
  );

  // Reset conversation state immediately when user identity changes.
  useEffect(() => {
    if (prevOwnerRef.current === ownerId) return;
    prevOwnerRef.current = ownerId;
    controllerRef.current?.abort();
    busyRef.current = false;
    const next = readStoredSession(ownerId);
    setMessages(next.messages);
    setLastIntent(next.lastIntent);
    setBusy(false);
    setPhase("");
    setVoiceError("");
  }, [ownerId]);

  useEffect(() => {
    let active = true;
    setSuggestions(DEFAULT_SUGGESTIONS[context] || DEFAULT_SUGGESTIONS.home);
    api
      .get("/assistant/suggestions", { params: { context } })
      .then(({ data }) => {
        if (active && Array.isArray(data?.items) && data.items.length > 0) {
          setSuggestions(data.items);
        }
      })
      .catch(() => {
        /* fallback suggestions already rendered */
      });
    return () => {
      active = false;
    };
  }, [context]);

  // Manage focus, scroll lock (with scrollbar compensation), and tab trapping only while open.
  useEffect(() => {
    if (!open) return undefined;
    requestAnimationFrame(() => inputRef.current?.focus());

    const previousOverflow = document.body.style.overflow;
    const previousPaddingRight = document.body.style.paddingRight;
    const scrollbarWidth = window.innerWidth - document.documentElement.clientWidth;
    document.body.style.overflow = "hidden";
    if (scrollbarWidth > 0) {
      document.body.style.paddingRight = `${scrollbarWidth}px`;
    }

    const trapTab = (event) => {
      if (event.key !== "Tab") return;
      const items = [
        ...(dialogRef.current?.querySelectorAll(
          'button:not([disabled]), textarea:not([disabled]), input:not([disabled]), a[href]',
        ) || []),
      ];
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", trapTab);
    return () => {
      document.body.style.overflow = previousOverflow;
      document.body.style.paddingRight = previousPaddingRight;
      document.removeEventListener("keydown", trapTab);
    };
  }, [open]);

  useEffect(() => {
    const textarea = inputRef.current;
    if (textarea) {
      textarea.style.height = "auto";
      textarea.style.height = Math.min(textarea.scrollHeight, 88) + "px";
    }
    try {
      const prev = JSON.parse(localStorage.getItem(STORAGE_DRAFT_KEY) || "{}");
      localStorage.setItem(STORAGE_DRAFT_KEY, JSON.stringify({ ...prev, draft, expanded }));
    } catch {
      /* storage unavailable */
    }
  }, [draft, expanded]);

  useEffect(() => {
    try {
      const persistable = messages
        .filter((m) => m.text || m.products?.length || m.actions?.length)
        .map((m) => ({ ...m, error: undefined, retryText: undefined }))
        .slice(-20);
      window.sessionStorage.setItem(
        STORAGE_SESSION_KEY,
        JSON.stringify({ ownerId, messages: persistable, lastIntent }),
      );
    } catch {
      /* sessionStorage unavailable */
    }
  }, [messages, lastIntent, ownerId]);

  useEffect(() => {
    if (!open || !atBottomRef.current || !scrollRef.current) return undefined;
    const frame = window.requestAnimationFrame(() => {
      if (scrollRef.current) {
        scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
      }
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open, messages, phase]);

  useEffect(
    () => () => {
      controllerRef.current?.abort();
      recognitionRef.current?.stop();
    },
    [],
  );

  const buildContextData = useCallback(() => {
    if (context === "pdp") {
      const match = location.pathname.match(/^\/p\/([^/]+)/);
      const slug = match ? decodeURIComponent(match[1]) : null;
      const product = slug ? queryClient.getQueryData(["product", slug]) : null;
      if (product) {
        return {
          product_title: product.title || undefined,
          product_slug: product.slug || slug || undefined,
          product_price: product.price != null ? Number(product.price) : undefined,
          category_slug: product.category?.slug || undefined,
          category_name: product.category?.name || undefined,
        };
      }
      if (slug) return { product_slug: slug };
    }
    if (context === "listing") {
      const searchParams = new URLSearchParams(location.search);
      const pathCat = location.pathname.match(/^\/c\/([^/]+)/)?.[1];
      const catSlug = searchParams.get("category") || (pathCat ? decodeURIComponent(pathCat) : null);
      if (catSlug) {
        const categories = queryClient.getQueryData(["categories"]);
        const catMatch = Array.isArray(categories)
          ? categories.find((c) => c.slug === catSlug)
          : null;
        return {
          category_slug: catSlug,
          category_name: catMatch?.name || undefined,
        };
      }
    }
    if (context === "cart") {
      const cartData = queryClient.getQueryData(["cart"]);
      let titles = (cartData?.items || [])
        .map((item) => item.product_title || item.product?.title)
        .filter(Boolean)
        .slice(0, 6);
      if (titles.length === 0) {
        const guestQueries = queryClient.getQueriesData({ queryKey: ["guest-cart-products"] });
        const latestGuest = guestQueries.at(-1)?.[1];
        const guestList = Array.isArray(latestGuest?.items) ? latestGuest.items : Array.isArray(latestGuest) ? latestGuest : [];
        titles = guestList.map((p) => p?.title).filter(Boolean).slice(0, 6);
      }
      if (titles.length > 0) {
        return { cart_titles: titles };
      }
    }
    return undefined;
  }, [context, location.pathname, location.search, queryClient]);

  const resetChat = useCallback(() => {
    controllerRef.current?.abort();
    busyRef.current = false;
    setMessages([]);
    setLastIntent(null);
    setVoiceError("");
    setPhase("");
    setBusy(false);
    setAnnouncement("");
    try {
      window.sessionStorage.removeItem(STORAGE_SESSION_KEY);
    } catch {
      /* ignore */
    }
    inputRef.current?.focus();
  }, []);

  const send = useCallback(
    async (rawText, retryTarget = null) => {
      const text = (rawText ?? draft).replace(/[\u200b\ufeff]/g, "").trim().replace(/\s+/g, " ");
      if (!text || busyRef.current) return;
      if (typeof window !== "undefined" && window.navigator?.onLine === false) {
        setVoiceError("You appear to be offline. Reconnect and retry.");
        return;
      }

      busyRef.current = true;
      if (!retryTarget) setDraft("");
      setVoiceError("");
      setBusy(true);
      setPhase("Thinking…");
      setAnnouncement("Thinking…");
      atBottomRef.current = true;

      const priorHistory = messagesRef.current
        .filter((msg) => msg.id !== retryTarget?.assistantId && (msg.role === "user" || msg.role === "assistant"))
        .map((msg) => {
          const cleanText =
            typeof msg.text === "string"
              ? msg.text.replace(/[\u200b\ufeff]/g, "").trim()
              : "";
          const shownProducts =
            msg.role === "assistant" && Array.isArray(msg.products) && msg.products.length > 0
              ? ` [Shown: ${msg.products
                  .slice(0, 4)
                  .map((p) => `${p.title} (${formatPrice(p.price)})`)
                  .join("; ")}]`
              : "";
          const combined = `${cleanText}${shownProducts}`.trim().slice(0, 500);
          return combined ? { role: msg.role, text: combined } : null;
        })
        .filter(Boolean)
        .slice(-6);

      const assistantId = retryTarget?.assistantId || makeId();
      if (retryTarget?.assistantId) {
        setMessages((current) =>
          current.map((msg) =>
            msg.id === assistantId
              ? {
                  ...msg,
                  text: "",
                  products: [],
                  actions: [],
                  quickReplies: [],
                  seeAllUrl: null,
                  error: "",
                  retryText: undefined,
                }
              : msg,
          ),
        );
      } else {
        const userMessage = { id: makeId(), role: "user", text, products: [] };
        const assistantMessage = {
          id: assistantId,
          role: "assistant",
          text: "",
          products: [],
          actions: [],
          quickReplies: [],
          error: "",
        };
        setMessages((current) => [...current, userMessage, assistantMessage]);
      }

      const controller = new AbortController();
      controllerRef.current = controller;
      let stallTimer = null;
      const resetStallTimer = () => {
        if (stallTimer) clearTimeout(stallTimer);
        stallTimer = setTimeout(() => {
          controller.abort(new DOMException("Timed out", "TimeoutError"));
        }, STREAM_STALL_TIMEOUT_MS);
      };
      resetStallTimer();

      const updateAssistant = (update) =>
        setMessages((current) =>
          current.map((message) =>
            message.id === assistantId ? { ...message, ...update } : message,
          ),
        );

      try {
        const headers = { "Content-Type": "application/json" };
        const liveToken = useAuthStore.getState().accessToken;
        if (liveToken) headers.Authorization = `Bearer ${liveToken}`;
        const contextData = buildContextData();
        const requestBody = JSON.stringify({
          client_msg_id: makeId(),
          message: text,
          context,
          context_data: contextData,
          previous_intent: lastIntent || undefined,
          history: priorHistory.length ? priorHistory : undefined,
        });
        const sendRequest = () =>
          window.fetch(`${API_URL}/assistant/chat`, {
            method: "POST",
            headers,
            credentials: "include",
            signal: controller.signal,
            body: requestBody,
          });

        let response = await sendRequest();
        if (response.status === 401 && liveToken) {
          try {
            const refreshedToken = await refreshAccessToken();
            headers.Authorization = `Bearer ${refreshedToken}`;
          } catch {
            delete headers.Authorization;
          }
          response = await sendRequest();
        }

        // If user hit Stop and retried immediately, wait briefly for lock release.
        for (const delayMs of [350, 600]) {
          if (response.status !== 409) break;
          await sleep(delayMs, controller.signal);
          response = await sendRequest();
        }

        if (!response.ok) {
          const body = await response.json().catch(() => ({}));
          const detail = body?.detail;
          if (response.status === 429) {
            const retryAfter = response.headers.get("Retry-After");
            throw new Error(
              retryAfter
                ? `Too many searches. Try again in ${retryAfter}s.`
                : "Too many searches. Wait a moment and retry.",
            );
          }
          throw new Error(
            typeof detail === "string"
              ? detail
              : detail?.message || "Assistant unavailable. Browse products instead.",
          );
        }
        if (!response.body) {
          throw new Error("Your browser does not support streamed responses.");
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let currentText = "";
        let receivedTerminal = false;
        let hasPayload = false;

        const processFrame = (frame) => {
          const parsed = readSseFrame(frame);
          if (!parsed) return;
          const { event, data } = parsed;
          if (event === "status") {
            const label = data.label || "Searching stores…";
            setPhase(label);
          }
          if (event === "products") {
            const items = Array.isArray(data.items) ? data.items : [];
            if (items.length > 0) hasPayload = true;
            updateAssistant({
              products: items,
              seeAllUrl: data.see_all_url || null,
            });
          }
          if (event === "delta") {
            currentText += String(data.text || "");
            if (currentText.trim()) hasPayload = true;
            updateAssistant({ text: currentText });
            setAnnouncement(currentText);
          }
          if (event === "actions") {
            const actionItems = Array.isArray(data.items) ? data.items : [];
            if (actionItems.length > 0) hasPayload = true;
            updateAssistant({
              actions: actionItems,
              quickReplies: Array.isArray(data.quick_replies) ? data.quick_replies : [],
            });
            if (data.intent) setLastIntent(data.intent);
          }
          if (event === "error") {
            receivedTerminal = true;
            const msg = data.message || "Search failed. Please retry.";
            updateAssistant({ error: msg, retryText: text });
            setAnnouncement(msg);
          }
          if (event === "done") {
            receivedTerminal = true;
            setPhase("");
          }
        };

        while (true) {
          const { value, done } = await reader.read();
          resetStallTimer();
          buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() || "";
          for (const frame of frames) {
            processFrame(frame);
          }
          if (done) break;
        }
        if (buffer.trim()) {
          processFrame(buffer);
        }
        if (!receivedTerminal && !hasPayload) {
          const msg = "Connection ended before a reply arrived. Please retry.";
          updateAssistant({ error: msg, retryText: text });
          setAnnouncement(msg);
        }
      } catch (err) {
        const msg =
          err.name === "TimeoutError" || controller.signal.reason?.name === "TimeoutError"
            ? "Request timed out. Check your connection and retry."
            : err.name === "AbortError"
              ? "Stopped. Retry or send a new search."
              : err.message || "Connection lost. Please retry.";
        updateAssistant({ error: msg, retryText: text });
        setAnnouncement(msg);
      } finally {
        if (stallTimer) clearTimeout(stallTimer);
        controllerRef.current = null;
        busyRef.current = false;
        setBusy(false);
        setPhase("");
      }
    },
    [buildContextData, context, draft, lastIntent],
  );

  const startVoice = () => {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition) return;
    const recognition = new Recognition();
    recognitionRef.current = recognition;
    recognition.lang = "en-IN";
    recognition.interimResults = false;
    recognition.maxAlternatives = 1;
    recognition.onresult = (event) => {
      const transcript = event.results?.[0]?.[0]?.transcript;
      if (transcript) {
        setDraft((current) => `${current}${current ? " " : ""}${transcript}`.slice(0, 500));
      }
    };
    recognition.onerror = (event) => {
      const code = event?.error;
      if (code === "not-allowed" || code === "service-not-allowed") {
        setVoiceError("Microphone permission denied. Enable it in browser settings or type below.");
      } else if (code === "no-speech") {
        setVoiceError("No speech detected. Try speaking again or type your search.");
      } else if (code === "audio-capture") {
        setVoiceError("No microphone found. Type your search instead.");
      } else {
        setVoiceError("Voice input unavailable. Type your search instead.");
      }
      setListening(false);
    };
    recognition.onend = () => {
      setListening(false);
      recognitionRef.current = null;
    };
    try {
      recognition.start();
      setListening(true);
      setVoiceError("");
    } catch {
      setVoiceError("Could not start microphone. Type your search instead.");
      setListening(false);
    }
  };

  const hasConversation = messages.length > 0;
  const panelSizeClass = expanded
    ? "md:bottom-5 md:right-5 md:h-[min(46rem,calc(100dvh-2.5rem))] md:w-[min(46rem,calc(100vw-2.5rem))] xl:h-[min(52rem,calc(100dvh-2.5rem))] xl:w-[min(56rem,calc(100vw-3.5rem))] 2xl:w-[min(62rem,calc(100vw-4.5rem))]"
    : "md:bottom-20 md:right-5 md:h-[min(36rem,calc(100dvh-6.25rem))] md:w-[408px] lg:w-[428px] xl:h-[min(41rem,calc(100dvh-6.25rem))] xl:w-[452px] 2xl:h-[min(45rem,calc(100dvh-6.25rem))] 2xl:w-[488px]";

  const lastAssistantId = [...messages].reverse().find((m) => m.role === "assistant")?.id;

  return (
    <section
      ref={dialogRef}
      role="dialog"
      aria-modal={open ? "true" : undefined}
      aria-hidden={!open}
      aria-labelledby="assistant-title"
      className={
        "assistant-dialog assistant-surface-bg fixed inset-x-0 bottom-0 z-[60] h-[84dvh] max-h-[84dvh] flex-col overflow-hidden rounded-t-2xl border border-[#dbe7ed] text-[#10284b] shadow-[0_20px_60px_rgba(16,40,75,0.22)] md:inset-auto md:max-h-none md:rounded-2xl " +
        panelSizeClass +
        (open ? " flex" : " hidden")
      }
    >
      {/* Screen-reader live region scoped strictly to status & reply summaries */}
      <div className="sr-only" aria-live="polite" aria-atomic="true">
        {announcement}
      </div>

      {/* Subtle Tavilo brand accent bar */}
      <div className="h-[2.5px] w-full shrink-0 bg-gradient-to-r from-[#10284b] via-[#0b9e99] to-[#14b8b2]" aria-hidden="true" />

      {/* Mobile sheet handle */}
      <div className="flex shrink-0 justify-center bg-white/95 pt-2 md:hidden" aria-hidden="true">
        <span className="h-1 w-9 rounded-full bg-slate-300" />
      </div>

      {/* Compact storefront-native header */}
      <header className="flex shrink-0 items-center justify-between gap-2 border-b border-[#dbe7ed] bg-white/95 px-4 py-2.5 backdrop-blur-md sm:px-5">
        <div className="flex min-w-0 items-center gap-2.5">
          <img
            src="/tavilo-bag.webp"
            alt=""
            width={28}
            height={28}
            className="h-7 w-7 shrink-0 rounded-lg object-contain"
          />
          <div className="flex min-w-0 items-center gap-2">
            <h2 id="assistant-title" className="truncate text-sm font-bold tracking-tight text-[#10284b]">
              Tavilo Assist
            </h2>
            <span className="hidden rounded-md bg-[#eefcfb] px-1.5 py-0.5 text-[10px] font-semibold text-[#067c78] ring-1 ring-[#b7e5e2] sm:inline-block">
              {CONTEXT_BADGE[context] || "Storefront"}
            </span>
          </div>
        </div>

        <div className="flex items-center gap-1">
          {hasConversation && (
            <button
              type="button"
              onClick={resetChat}
              aria-label="New chat"
              title="New chat"
              className="inline-flex h-9 items-center gap-1 rounded-lg px-2.5 text-xs font-semibold text-slate-600 transition-colors hover:bg-[#eefcfb] hover:text-[#067c78] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0bb5b0]"
            >
              <RotateCcw size={14} />
              <span className="hidden sm:inline">New</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => setExpanded((prev) => !prev)}
            aria-label={expanded ? "Compact size" : "Expand size"}
            title={expanded ? "Compact size" : "Expand size"}
            className="hidden h-9 w-9 place-items-center rounded-lg text-slate-600 transition-colors hover:bg-slate-100 hover:text-[#10284b] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0bb5b0] md:grid"
          >
            {expanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
          </button>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close assistant"
            className="grid h-9 w-9 place-items-center rounded-lg text-slate-600 transition-colors hover:bg-slate-100 hover:text-[#10284b] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0bb5b0]"
          >
            <X size={18} />
          </button>
        </div>
      </header>

      {/* Scrollable conversation / home surface */}
      <div
        ref={scrollRef}
        onScroll={(event) => {
          const el = event.currentTarget;
          atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
        }}
        className="flex-1 space-y-4 overflow-y-auto overscroll-contain px-3.5 py-4 sm:px-4"
      >
        {!hasConversation && (
          <div className="assistant-message flex min-h-full flex-col justify-center py-2">
            <div className="mx-auto w-full max-w-md space-y-4">
              <div className="text-center">
                <div className="mx-auto grid h-11 w-11 place-items-center rounded-2xl border border-[#b7e5e2] bg-gradient-to-br from-[#eefcfb] to-white shadow-[0_6px_18px_rgba(11,181,176,0.12)]">
                  <img
                    src="/tavilo-bag.webp"
                    alt=""
                    width={24}
                    height={24}
                    className="h-6 w-6 object-contain"
                  />
                </div>
                <p className="mt-3 text-sm font-semibold tracking-tight text-[#10284b]">
                  How can I help you shop?
                </p>
                <p className="mt-0.5 text-xs text-slate-500">
                  Ask by item, budget, or compare options
                </p>
              </div>

              <div className="space-y-2">
                {suggestions.map((item) => (
                  <button
                    key={item}
                    type="button"
                    disabled={busy}
                    onClick={() => send(item)}
                    className="assistant-card-surface group flex w-full items-center justify-between gap-2.5 rounded-xl px-3.5 py-2.5 text-left text-xs font-medium text-[#10284b] transition-all hover:border-[#0bb5b0] hover:bg-white disabled:opacity-50"
                  >
                    <span className="flex min-w-0 items-center gap-2.5">
                      <Search size={14} className="shrink-0 text-[#0b9e99]" />
                      <span className="truncate">{item}</span>
                    </span>
                    <ArrowUpRight
                      size={14}
                      className="shrink-0 text-slate-400 transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-[#0b9e99]"
                    />
                  </button>
                ))}
              </div>
            </div>
          </div>
        )}

        {messages
          .filter(
            (message) =>
              message.text ||
              message.error ||
              message.products?.length ||
              message.actions?.length ||
              message.role === "user",
          )
          .map((message) => {
            const isUser = message.role === "user";
            const productCount = message.products?.length || 0;
            const useMobileRail = productCount > 1;
            const isLatestAssistant = !isUser && message.id === lastAssistantId;

            return (
              <div
                key={message.id}
                className={"assistant-message flex flex-col " + (isUser ? "items-end" : "items-start")}
              >
                {message.text && (
                  <p
                    className={
                      isUser
                        ? "max-w-[85%] whitespace-pre-wrap break-words rounded-2xl rounded-br-sm bg-gradient-to-br from-[#10284b] to-[#173b65] px-3.5 py-2 text-[13px] font-medium leading-5 text-white shadow-[0_2px_8px_rgba(16,40,75,0.16)]"
                        : "max-w-[36rem] whitespace-pre-wrap break-words rounded-xl border border-[#dbe7ed] bg-white/95 px-3.5 py-2.5 text-[13px] font-normal leading-relaxed text-[#233b5d] shadow-[0_1px_2px_rgba(16,40,75,0.03)]"
                    }
                  >
                    {isUser ? message.text : renderInlineFormatting(message.text)}
                  </p>
                )}

                {message.error && (
                  <div
                    className="assistant-message w-full rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs leading-5 text-amber-950"
                    role="alert"
                  >
                    <p className="font-medium">{message.error}</p>
                    <div className="mt-2 flex items-center gap-4">
                      {message.retryText && (
                        <button
                          type="button"
                          disabled={busy}
                          className="font-semibold underline underline-offset-2 disabled:opacity-50"
                          onClick={() =>
                            send(message.retryText, { assistantId: message.id })
                          }
                        >
                          Retry
                        </button>
                      )}
                      <Link
                        to="/products"
                        onClick={onClose}
                        className="font-semibold underline underline-offset-2"
                      >
                        Browse catalogue
                      </Link>
                    </div>
                  </div>
                )}

                {productCount > 0 && (
                  <div className="mt-2.5 w-full">
                    <div
                      className={
                        useMobileRail
                          ? expanded
                            ? "assistant-rail flex gap-2.5 overflow-x-auto pb-1 snap-x snap-mandatory md:grid md:grid-cols-2 md:overflow-visible xl:grid-cols-3"
                            : "assistant-rail flex gap-2.5 overflow-x-auto pb-1 snap-x snap-mandatory md:grid md:grid-cols-1 md:overflow-visible"
                          : "grid grid-cols-1 gap-2.5"
                      }
                    >
                      {message.products.map((product) => (
                        <ProductResult
                          key={product.uid || product.product_id}
                          product={product}
                          layout={
                            useMobileRail
                              ? expanded
                                ? "grid"
                                : "rail"
                              : "row"
                          }
                          onClose={onClose}
                        />
                      ))}
                    </div>
                  </div>
                )}

                {(message.actions?.length > 0 || message.seeAllUrl) && (
                  <div className="mt-2.5 flex flex-wrap items-center gap-2">
                    {message.actions?.map((act) => (
                      <Link
                        key={act.to + act.label}
                        to={act.to}
                        onClick={onClose}
                        className="inline-flex min-h-9 items-center gap-1.5 rounded-lg bg-[#10284b] px-3 py-1.5 text-xs font-semibold text-white shadow-sm transition-colors hover:bg-[#173b65]"
                      >
                        <span>{act.label}</span>
                        <ArrowRight size={13} />
                      </Link>
                    ))}
                    {message.seeAllUrl && (
                      <Link
                        to={message.seeAllUrl}
                        onClick={onClose}
                        className="inline-flex min-h-9 items-center gap-1 rounded-lg border border-[#b7e5e2] bg-[#eefcfb] px-3 py-1.5 text-xs font-semibold text-[#067c78] transition-colors hover:border-[#0bb5b0] hover:bg-[#d0f7f5]"
                      >
                        <span>View all</span>
                        <ArrowRight size={13} />
                      </Link>
                    )}
                  </div>
                )}

                {isLatestAssistant && message.quickReplies?.length > 0 && (
                  <div className="mt-2.5 flex flex-wrap gap-1.5">
                    {message.quickReplies.map((reply) => (
                      <button
                        key={reply}
                        type="button"
                        disabled={busy}
                        onClick={() => send(reply)}
                        className="min-h-8 rounded-full border border-[#dbe7ed] bg-white/95 px-3 py-1 text-xs font-medium text-[#233b5d] shadow-[0_1px_2px_rgba(16,40,75,0.03)] transition-colors hover:border-[#0bb5b0] hover:bg-[#eefcfb] hover:text-[#067c78] disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        {reply}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            );
          })}

        {busy && (
          <div className="assistant-message flex items-center gap-2.5" role="status">
            <div className="assistant-card-surface inline-flex min-h-9 items-center gap-2.5 rounded-xl px-3 py-2">
              <span className="flex items-center gap-1" aria-hidden="true">
                <span className="assistant-thinking-dot h-1.5 w-1.5 rounded-full bg-[#0b9e99]" />
                <span
                  className="assistant-thinking-dot h-1.5 w-1.5 rounded-full bg-[#0b9e99]"
                  style={{ animationDelay: "120ms" }}
                />
                <span
                  className="assistant-thinking-dot h-1.5 w-1.5 rounded-full bg-[#0b9e99]"
                  style={{ animationDelay: "240ms" }}
                />
              </span>
              <span className="text-xs font-medium text-slate-600">
                {phase || "Searching…"}
              </span>
            </div>
          </div>
        )}

        {voiceError && (
          <div
            className="assistant-message rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs leading-5 text-amber-950"
            role="alert"
          >
            <p className="font-medium">{voiceError}</p>
          </div>
        )}
      </div>

      {/* Compact composer */}
      <div className="shrink-0 border-t border-[#dbe7ed] bg-white/95 px-3.5 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-2.5 backdrop-blur-md sm:px-4">
        <form
          onSubmit={(event) => {
            event.preventDefault();
            send();
          }}
          className="flex items-end gap-1.5 rounded-xl border border-[#dbe7ed] bg-[#f4f8fb] p-1 shadow-[inset_0_1px_2px_rgba(16,40,75,0.04)] transition-colors focus-within:border-[#0bb5b0] focus-within:bg-white focus-within:ring-2 focus-within:ring-[#0bb5b0]/15"
        >
          {speechSupported && (
            <button
              type="button"
              onClick={() => (listening ? recognitionRef.current?.stop() : startVoice())}
              disabled={busy}
              aria-pressed={listening}
              aria-label={listening ? "Stop voice input" : "Voice search"}
              className={
                "grid h-10 w-10 shrink-0 place-items-center rounded-lg transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0bb5b0] disabled:opacity-50 " +
                (listening
                  ? "bg-rose-50 text-rose-600"
                  : "text-slate-500 hover:bg-white hover:text-[#10284b]")
              }
            >
              <Mic size={17} />
            </button>
          )}

          <label className="sr-only" htmlFor="assistant-message">
            Ask for products, prices, or comparisons
          </label>
          <textarea
            id="assistant-message"
            ref={inputRef}
            rows={1}
            maxLength={500}
            value={draft}
            onChange={(event) => {
              const textarea = event.currentTarget;
              textarea.style.height = "auto";
              textarea.style.height = Math.min(textarea.scrollHeight, 88) + "px";
              setDraft(textarea.value);
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                send();
              }
            }}
            placeholder="Ask anything or search products, prices, or deals…"
            className="max-h-[88px] min-h-10 flex-1 resize-none bg-transparent px-2 py-2.5 text-[13px] leading-5 text-[#10284b] outline-none placeholder:text-slate-500"
          />

          {busy ? (
            <button
              type="button"
              onClick={() => controllerRef.current?.abort()}
              aria-label="Stop response"
              className="grid h-10 w-10 shrink-0 place-items-center rounded-lg bg-slate-200 text-slate-700 transition-colors hover:bg-slate-300 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0bb5b0]"
            >
              <Square size={14} fill="currentColor" />
            </button>
          ) : (
            <button
              type="submit"
              disabled={!draft.trim()}
              aria-label="Send message"
              className="btn-3d-primary grid h-10 w-10 shrink-0 place-items-center rounded-lg text-white transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0bb5b0] disabled:cursor-not-allowed disabled:bg-slate-200 disabled:bg-none disabled:text-slate-400 disabled:shadow-none"
            >
              <ArrowUp size={18} strokeWidth={2.4} />
            </button>
          )}
        </form>

        {(listening || draft.length > 420) && (
          <div className="mt-1.5 flex items-center justify-between px-1 text-[11px] text-slate-500">
            <span className={listening ? "font-medium text-rose-600" : ""} aria-live="polite">
              {listening ? "Listening…" : ""}
            </span>
            {draft.length > 420 && (
              <span className="tabular-nums">{500 - draft.length} left</span>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
