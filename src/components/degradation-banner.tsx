"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { operationsContent, settings } from "@/lib/content";
import { degradation, type Degradation, healthSchema } from "@/lib/health";
import { ApiError, coreApi } from "@/lib/operations";

const t = operationsContent.health.banner;

/**
 * Phase 8 (E10): a service degradation banner on every console tab. It reads the workspace's
 * health (counts and fixed texts only) on the console's polling interval while the page is
 * visible, and shows nothing when every indicator and alert is fine or the read fails (the Health
 * tab reports read failures).
 */
export function DegradationBanner({
  workspace,
  onOpenHealth,
  onSessionExpired,
}: {
  workspace: string;
  onOpenHealth: () => void;
  onSessionExpired: (problem: unknown) => void;
}) {
  const [state, setState] = useState<Degradation | null>(null);
  const mounted = useRef(true);
  const inFlight = useRef(false);
  const request = useRef(0);

  const load = useCallback(async () => {
    // One read at a time; a late answer to an older read never replaces a newer one.
    if (inFlight.current) return;
    inFlight.current = true;
    const ticket = ++request.current;
    try {
      const health = healthSchema.parse(
        await coreApi(`/workspaces/${workspace}/health`),
      );
      if (mounted.current && ticket === request.current)
        setState(degradation(health));
    } catch (problem) {
      if (!mounted.current || ticket !== request.current) return;
      // A failed read shows nothing (the Health tab reports read failures), never a stale banner.
      setState(null);
      if (problem instanceof ApiError && problem.status === 401)
        onSessionExpired(problem);
    } finally {
      inFlight.current = false;
    }
  }, [workspace, onSessionExpired]);

  useEffect(() => {
    mounted.current = true;
    const first = window.setTimeout(() => void load(), 0);
    const timer = window.setInterval(() => {
      if (!document.hidden) void load();
    }, settings.core.pollMilliseconds);
    return () => {
      mounted.current = false;
      window.clearTimeout(first);
      window.clearInterval(timer);
    };
  }, [load]);

  if (!state || state.level === "ok") return null;
  return (
    <div
      role="status"
      className={`real-banner real-banner-${state.level}`}
      aria-live="polite"
    >
      <strong>{t[state.level]}</strong>
      <span>
        {state.titles.length > 0
          ? state.titles.join(" · ")
          : t.indicatorsOutside}
      </span>
      <button
        type="button"
        className="button button-outline"
        onClick={onOpenHealth}
      >
        {t.open}
      </button>
    </div>
  );
}
