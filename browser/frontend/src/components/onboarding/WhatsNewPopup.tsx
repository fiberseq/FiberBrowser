import { useEffect, useState } from 'react';
import { create } from 'zustand';
import { Sparkles, X } from '../ui/Icons';
import { isPublicServerPage } from '../../utils/publicServerFlag';
import { isSandboxPage } from '../../utils/sandbox';
import { runAppCommand } from '../../utils/appCommands';

export const WHATS_NEW_VERSION = '3.2';
const SEEN_STORAGE_KEY = 'fiberbrowser_whats_new_seen_version';

interface WhatsNewState {
  open: boolean;
  step: number;
}

export const useWhatsNewStore = create<WhatsNewState>(() => ({
  open: false,
  step: 0,
}));

export function openWhatsNewPopup(step = 0): void {
  useWhatsNewStore.setState({ open: true, step });
}

export function closeWhatsNewPopup(markSeen = true): void {
  if (markSeen) {
    try {
      window.localStorage?.setItem(SEEN_STORAGE_KEY, WHATS_NEW_VERSION);
    } catch {
      // Ignore storage errors
    }
  }
  useWhatsNewStore.setState({ open: false });
}

function hasSeenCurrentVersion(): boolean {
  try {
    return window.localStorage?.getItem(SEEN_STORAGE_KEY) === WHATS_NEW_VERSION;
  } catch {
    return false;
  }
}

function isAutomatedBrowser(): boolean {
  return typeof navigator !== 'undefined' && navigator.webdriver === true;
}

interface Slide {
  badge: string;
  title: string;
  body: string;
  bullets: string[];
  primaryLabel?: string;
  onPrimary?: () => void;
}

const SLIDES: Slide[] = [
  {
    badge: 'New in 3.2 · Recommended',
    title: 'Connect Antigravity (agy), Codex, or Claude directly (MCP)',
    body: 'FiberBrowser now ships a built-in MCP server that connects your existing AI assistant subscription straight to your live browser — no extra API key or credit billing.',
    bullets: [
      'Your AI can see a live render of your reads, quantify nucleosome & TF-footprint hotspots, and explain chromatin biology.',
      'Drive navigation, peak scanning, clustering, pop-outs, and checkpoints from chat.',
      '1-click setup pre-filled with your exact executable path (works with conda, venv, and source installs).',
    ],
    primaryLabel: 'Open MCP setup →',
    onPrimary: () => {
      closeWhatsNewPopup(true);
      runAppCommand('connect-mcp');
    },
  },
  {
    badge: 'New in 3.2 · Analysis & Speed',
    title: 'Cluster pop-outs, Checkpoints & Performance presets',
    body: 'Explore subpopulations and huge datasets without losing your place or waiting on reloads.',
    bullets: [
      'Pop out any cluster(s) into a standalone dataset (Freeze a snapshot or Follow live re-clustering).',
      'Save, compare, branch, and restore named Checkpoints right beside Undo/Redo.',
      'Pick a Performance preset (Auto, Low, Standard, High, or Custom) in the sidebar for 100k+ read loci.',
    ],
  },
  {
    badge: 'New in 3.2 · Shortcuts',
    title: 'Offline Copilot (⌘J) & Command Palette (⌘K)',
    body: 'Need quick on-device UI help without leaving the browser?',
    bullets: [
      'Press ⌘J / Ctrl+J anywhere to pop up the floating Ask Copilot bubble (Guide me spotlights or Run actions).',
      'Press ⌘K / Ctrl+K anytime to jump to any tool, including “Connect Antigravity / Codex (MCP)” or “What’s new in 3.2”.',
      'Local Copilot is 100% optional — MCP works out of the box with zero model downloads.',
    ],
    primaryLabel: 'Open MCP setup →',
    onPrimary: () => {
      closeWhatsNewPopup(true);
      runAppCommand('connect-mcp');
    },
  },
];

/**
 * Brief, non-blocking "What's new in 3.2" mini-tutorial popup shown once on
 * first launch of 3.2 (and reopenable anytime via ⌘K → "What's new in 3.2").
 */
export function WhatsNewHost() {
  const open = useWhatsNewStore(s => s.open);
  const step = useWhatsNewStore(s => s.step);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
    if (isPublicServerPage() || isSandboxPage() || isAutomatedBrowser()) return;
    if (hasSeenCurrentVersion()) return;
    // Slight delay so the initial view settles before showing the card.
    const timer = window.setTimeout(() => {
      if (!hasSeenCurrentVersion()) {
        useWhatsNewStore.setState({ open: true, step: 0 });
      }
    }, 900);
    return () => window.clearTimeout(timer);
  }, []);

  if (!mounted || !open) return null;

  const slide = SLIDES[Math.max(0, Math.min(step, SLIDES.length - 1))];
  const isFirst = step <= 0;
  const isLast = step >= SLIDES.length - 1;

  return (
    <aside
      role="region"
      aria-label="What's new in FiberBrowser 3.2"
      data-testid="whats-new-popup"
      className="fixed bottom-4 right-4 z-[95] w-[min(410px,calc(100vw-2rem))] rounded-2xl border border-slate-200 bg-white shadow-2xl dark:border-white/15 dark:bg-slate-900 overflow-hidden"
    >
      {/* Header */}
      <div className="flex items-center justify-between gap-2 border-b border-slate-100 bg-brand-50/70 px-4 py-2.5 dark:border-white/10 dark:bg-brand-500/[0.10]">
        <div className="flex items-center gap-1.5 text-[11px] font-semibold text-brand-700 dark:text-brand-300">
          <Sparkles size={13} aria-hidden="true" />
          <span>{slide.badge}</span>
        </div>
        <button
          type="button"
          data-testid="whats-new-close"
          onClick={() => closeWhatsNewPopup(true)}
          aria-label="Dismiss What's new popup"
          className="fb-icon-btn h-6 w-6"
        >
          <X size={13} />
        </button>
      </div>

      {/* Body */}
      <div className="space-y-2.5 px-4 py-3 text-xs">
        <h3 className="text-[13.5px] font-semibold leading-snug text-slate-900 dark:text-white">
          {slide.title}
        </h3>
        <p className="text-[11.5px] leading-relaxed text-slate-600 dark:text-slate-300">
          {slide.body}
        </p>
        <ul className="space-y-1.5 pl-4 text-[11.5px] leading-snug text-slate-700 dark:text-slate-200 list-disc">
          {slide.bullets.map(b => (
            <li key={b}>{b}</li>
          ))}
        </ul>
      </div>

      {/* Footer controls */}
      <div className="flex items-center justify-between gap-2 border-t border-slate-100 bg-slate-50/80 px-4 py-2.5 dark:border-white/10 dark:bg-white/[0.02]">
        <div className="flex items-center gap-1.5" aria-label={`Step ${step + 1} of ${SLIDES.length}`}>
          {SLIDES.map((_, idx) => (
            <button
              key={idx}
              type="button"
              onClick={() => useWhatsNewStore.setState({ step: idx })}
              aria-label={`Go to slide ${idx + 1}`}
              className={`h-1.5 rounded-full transition-all ${
                idx === step
                  ? 'w-4 bg-brand-600 dark:bg-brand-400'
                  : 'w-1.5 bg-slate-300 hover:bg-slate-400 dark:bg-white/20'
              }`}
            />
          ))}
          <span className="ml-1 text-[10.5px] tabular-nums text-slate-400 dark:text-slate-500">
            {step + 1}/{SLIDES.length}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          {slide.primaryLabel && slide.onPrimary && (
            <button
              type="button"
              data-testid="whats-new-primary"
              onClick={slide.onPrimary}
              className="rounded-md bg-brand-600 px-2.5 py-1 text-[11px] font-medium text-white shadow-sm hover:bg-brand-700"
            >
              {slide.primaryLabel}
            </button>
          )}
          {!isFirst && (
            <button
              type="button"
              data-testid="whats-new-back"
              onClick={() => useWhatsNewStore.setState({ step: step - 1 })}
              className="rounded-md px-2 py-1 text-[11px] font-medium text-slate-600 hover:bg-slate-200/70 dark:text-slate-300 dark:hover:bg-white/10"
            >
              Back
            </button>
          )}
          {!isLast ? (
            <button
              type="button"
              data-testid="whats-new-next"
              onClick={() => useWhatsNewStore.setState({ step: step + 1 })}
              className="rounded-md border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-white/15 dark:bg-white/10 dark:text-slate-100 dark:hover:bg-white/15"
            >
              Next
            </button>
          ) : (
            <button
              type="button"
              data-testid="whats-new-done"
              onClick={() => closeWhatsNewPopup(true)}
              className="rounded-md border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 dark:border-white/15 dark:bg-white/10 dark:text-slate-100 dark:hover:bg-white/15"
            >
              Got it
            </button>
          )}
        </div>
      </div>
    </aside>
  );
}
