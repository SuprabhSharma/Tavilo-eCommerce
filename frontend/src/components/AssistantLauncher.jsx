import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { MessageSquareText, X } from "lucide-react";
import { api } from "../lib/apiClient";
import { useAuthStore } from "../store/authStore";
import "../styles/assistant.css";

const AssistantPanel = lazy(() => import("./AssistantPanel"));

function resolvePageContext(pathname) {
  if (pathname.startsWith("/p/")) return "pdp";
  if (pathname.startsWith("/cart")) return "cart";
  if (
    pathname.startsWith("/products") ||
    pathname.startsWith("/c/") ||
    pathname.startsWith("/search")
  ) {
    return "listing";
  }
  return "home";
}

export default function AssistantLauncher({ hidden = false }) {
  const [enabled, setEnabled] = useState(false);
  const authReady = useAuthStore((state) => state.isReady);
  const accessToken = useAuthStore((state) => state.accessToken);
  const userUid = useAuthStore((state) => state.user?.uid);
  const userRole = useAuthStore((state) => state.user?.role);
  const [open, setOpen] = useState(false);
  const [hasOpened, setHasOpened] = useState(false);
  const launcherRef = useRef(null);
  const { pathname } = useLocation();
  const context = resolvePageContext(pathname);
  const ownerId = userUid || "guest";

  const openPanel = useCallback(() => {
    setHasOpened(true);
    setOpen(true);
  }, []);

  const closePanel = useCallback(() => {
    setOpen(false);
    requestAnimationFrame(() => launcherRef.current?.focus());
  }, []);

  useEffect(() => {
    if (hidden) setOpen(false);
  }, [hidden]);

  useEffect(() => {
    if (hidden || !authReady) return undefined;
    let active = true;
    api
      .get("/assistant/status")
      .then(({ data }) => {
        if (active) setEnabled(Boolean(data?.enabled));
      })
      .catch(() => {
        if (active) setEnabled(false);
      });
    return () => {
      active = false;
    };
  }, [hidden, authReady, accessToken, userUid, userRole]);

  useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (event) => {
      if (event.key === "Escape") closePanel();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, closePanel]);

  if (hidden || !enabled) return null;

  return (
    <>
      {open && (
        <div
          className="assistant-backdrop fixed inset-0 z-50 bg-slate-950/35 backdrop-blur-[1px]"
          aria-hidden="true"
          onClick={closePanel}
        />
      )}
      {hasOpened && (
        <Suspense
          fallback={
            open ? (
              <div
                className="fixed inset-x-0 bottom-0 z-[60] flex h-24 items-center justify-center rounded-t-2xl border border-slate-200 bg-white px-5 text-xs font-semibold text-ink shadow-2xl md:inset-auto md:bottom-20 md:right-5 md:h-auto md:w-80 md:rounded-2xl md:py-4"
                role="status"
              >
                Loading assistant…
              </div>
            ) : null
          }
        >
          <AssistantPanel
            open={open}
            onClose={closePanel}
            context={context}
            ownerId={ownerId}
          />
        </Suspense>
      )}
      <button
        ref={launcherRef}
        type="button"
        aria-label={open ? "Close shopping assistant" : "Open shopping assistant"}
        aria-expanded={open}
        onClick={() => (open ? closePanel() : openPanel())}
        className="assistant-launcher fixed bottom-[calc(4.85rem+env(safe-area-inset-bottom))] right-3.5 z-40 inline-flex h-12 w-12 items-center justify-center gap-2 rounded-full border border-slate-200/80 bg-[#10284b] text-white shadow-[0_8px_24px_rgba(16,40,75,0.28)] focus-visible:outline-none focus-visible:ring-4 focus-visible:ring-[#0bb5b0]/35 md:bottom-5 md:right-5 md:h-11 md:w-auto md:px-4"
      >
        {open ? (
          <X size={19} strokeWidth={2.2} />
        ) : (
          <MessageSquareText size={19} strokeWidth={2.1} className="text-[#4fe3de]" />
        )}
        <span className="hidden text-xs font-semibold tracking-tight md:inline">
          {open ? "Close" : "Ask Tavilo"}
        </span>
      </button>
    </>
  );
}
