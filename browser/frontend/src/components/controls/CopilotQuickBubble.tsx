import { useCallback, useEffect, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import {
  getCopilotCapabilities,
  getCopilotDownloadStatus,
  getCopilotRuntimeInstallStatus,
  startCopilotDownload,
  startCopilotRuntimeInstall,
  streamNaturalLanguageCommand,
  type CopilotDownloadStatus,
  type CopilotEvent,
  type CopilotRuntimeInstallStatus,
  type NaturalLanguageAction,
} from '../../api/naturalLanguage';
import { executeBrowserAction } from '../../actions/browserActions';
import { useBrowserStore } from '../../stores/browserStore';
import { COPILOT_ANCHORS, endPopoverSequence } from '../../utils/copilotAnchors';
import {
  closeCopilotBubble,
  toggleCopilotBubble,
  useCopilotBubbleStore,
} from '../../utils/copilotBubbleStore';
import { readCopilotMode, writeCopilotMode, type CopilotMode } from '../../utils/copilotSettings';
import { COPILOT_TEACH_ACTIONS } from '../../utils/copilotTeach';
import { openOverlayState } from '../../hooks/useKeyboardShortcuts';
import { runAppCommand } from '../../utils/appCommands';
import { X } from '../ui/Icons';

const isMac = typeof navigator !== 'undefined' && /Mac/.test(navigator.platform);
export const COPILOT_BUBBLE_SHORTCUT = isMac ? '⌘J' : 'Ctrl+J';

/** ⌘J / Ctrl+J anywhere (also inside a text field), unless a modal dialog is open. */
export function isCopilotBubbleHotkey(e: KeyboardEvent): boolean {
  return (e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'j';
}

const TEACH_QUICK_CHIPS = [
  'How do I cluster reads?',
  'Why aren’t my reads showing?',
  'How do I pop out a cluster?',
];

const ACT_QUICK_CHIPS = [
  'Go to eve and scan peaks',
  'Cluster selected peaks with k-means k=4',
  'Hide nucleosomes and show full-length reads',
];

function quickActionLabel(action: NaturalLanguageAction): string {
  const rec = action as Record<string, unknown>;
  const type = String(rec.type ?? '');
  if (type === 'navigate_region' && typeof rec.label === 'string' && rec.label) return `Go to ${rec.label}`;
  if (type === 'navigate_gene' && typeof rec.gene === 'string') return `Go to ${rec.gene}`;
  if (type === 'scan_peaks') return 'Scan peaks';
  if (type === 'select_peak_at') {
    if (Array.isArray(rec.peak_indices)) return `Select peaks ${(rec.peak_indices as unknown[]).map(i => `#${i}`).join(', ')}`;
    if (rec.peak_index !== undefined) return Number(rec.peak_index) === -1 ? 'Select last peak' : `Select peak #${String(rec.peak_index)}`;
    if (typeof rec.which === 'string' && rec.which) return `Select ${rec.which} ${rec.which === 'all' ? 'peaks' : 'peak'}`;
    return `Select ${typeof rec.label === 'string' && rec.label ? rec.label : 'nearest peak'}`;
  }
  if (type === 'cluster_peak_at_gene_tss') return `Cluster peak at ${String(rec.gene_name ?? 'gene')} TSS`;
  if (type === 'cluster_selected_peaks') return 'Cluster selected peaks';
  if (type === 'set_cluster_method') return `Method: ${String(rec.method ?? '')}`;
  if (type === 'set_cluster_k') return `K = ${String(rec.k ?? '')}`;
  if (type === 'set_min_footprints') return `Min footprints = ${String(rec.min_footprints ?? rec.value ?? '')}`;
  if (type === 'set_spanning_only') return `${rec.enabled ? 'Enable' : 'Disable'} full-length reads`;
  if (type === 'toggle_layer') return `${rec.visible === false || rec.enabled === false ? 'Hide' : 'Show'} ${String(rec.layer ?? '')} layer`;
  if (type === 'open_panel') return `Open ${String(rec.panel_type ?? '')}`;
  if (type === 'explain' || type === 'try_it') {
    const t = String(rec.text ?? '').trim();
    return t.length > 72 ? `${t.slice(0, 69)}…` : t || type;
  }
  return type;
}

interface PendingBubblePlan {
  mode: CopilotMode;
  summary: string;
  planner: string;
  actions: NaturalLanguageAction[];
  warnings: string[];
  thinking: string;
}

/**
 * Global host mounted once in Browser.tsx: listens for ⌘J / Ctrl+J and renders
 * the floating quick-ask Copilot dialog bubble when open.
 */
export function CopilotQuickBubbleHost() {
  const open = useCopilotBubbleStore(s => s.open);
  const openCount = useCopilotBubbleStore(s => s.openCount);
  const initialPrompt = useCopilotBubbleStore(s => s.initialPrompt);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (!isCopilotBubbleHotkey(e)) return;
      if (!useCopilotBubbleStore.getState().open && openOverlayState().modal) {
        // Still allow ⌘J / Ctrl+J over the initial welcome card so first-time users can ask Copilot right away.
        const modals = [...document.querySelectorAll('[aria-modal="true"], [data-export-modal]')];
        const nonWelcome = modals.some(el => el.getAttribute('data-testid') !== 'welcome-card');
        if (nonWelcome) return;
      }
      e.preventDefault();
      e.stopPropagation();
      toggleCopilotBubble();
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, []);

  if (!open) return null;
  return <CopilotQuickBubble key={openCount} initialPrompt={initialPrompt} />;
}

function CopilotQuickBubble({ initialPrompt }: { initialPrompt: string }) {
  const {
    chrom, start, end, currentGenome,
    selectedGenes, relativeGene, relativeTSS,
    clusterMethod, clusterK, analysisSampleSeed, analysisSampleCount,
    subnucleosomalThreshold, accessibilityThreshold, spanningOnly, peaksLocked,
  } = useBrowserStore(useShallow(s => ({
    chrom: s.chrom,
    start: s.start,
    end: s.end,
    currentGenome: s.currentGenome,
    selectedGenes: s.selectedGenes,
    relativeGene: s.relativeGene,
    relativeTSS: s.relativeTSS,
    clusterMethod: s.clusterMethod,
    clusterK: s.clusterK,
    analysisSampleSeed: s.analysisSampleSeed,
    analysisSampleCount: s.analysisSampleCount,
    subnucleosomalThreshold: s.subnucleosomalThreshold,
    accessibilityThreshold: s.accessibilityThreshold,
    spanningOnly: s.spanningOnly,
    peaksLocked: s.peaksLocked,
  })));

  const inputRef = useRef<HTMLInputElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const pollRef = useRef<number | null>(null);

  const [prompt, setPrompt] = useState(initialPrompt);
  const [mode, setMode] = useState<CopilotMode>(() => readCopilotMode());
  const [streaming, setStreaming] = useState(false);
  const [statusNote, setStatusNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pendingPlan, setPendingPlan] = useState<PendingBubblePlan | null>(null);
  const [runningActions, setRunningActions] = useState(false);

  // Capabilities / 1-click quick-start state
  const [capLoaded, setCapLoaded] = useState(false);
  const [ready, setReady] = useState(true);
  const [backend, setBackend] = useState<'mlx' | 'ollama'>('mlx');
  const [mlxInstalled, setMlxInstalled] = useState(true);
  const [recommendedId, setRecommendedId] = useState<string | null>(null);
  const [cachedIds, setCachedIds] = useState<string[]>([]);
  const [dlStatus, setDlStatus] = useState<CopilotDownloadStatus | null>(null);
  const [rtStatus, setRtStatus] = useState<CopilotRuntimeInstallStatus | null>(null);

  const refreshCaps = useCallback(async () => {
    try {
      const caps = await getCopilotCapabilities();
      const b = caps.backend === 'mlx' ? 'mlx' : 'ollama';
      setBackend(b);
      setReady(Boolean(caps.copilot_ready ?? (caps.available_models && caps.available_models.length > 0)));
      setMlxInstalled(caps.mlx_installed !== false);
      setRecommendedId(caps.model_registry?.recommended_id ?? null);
      setCachedIds(caps.cached_models ?? []);
    } catch {
      // Leave optimistic defaults if server check fails momentarily
    } finally {
      setCapLoaded(true);
    }
  }, []);

  useEffect(() => {
    inputRef.current?.focus();
    void refreshCaps();
    return () => {
      abortRef.current?.abort();
      if (pollRef.current !== null) window.clearInterval(pollRef.current);
    };
  }, [refreshCaps]);

  // Escape closes the bubble cleanly
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        abortRef.current?.abort();
        closeCopilotBubble();
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, []);

  const switchMode = (next: CopilotMode) => {
    setMode(next);
    writeCopilotMode(next);
    setPendingPlan(null);
    setError(null);
  };

  const runPlan = useCallback(async (plan: PendingBubblePlan, promptText: string) => {
    const isTeach = plan.mode === 'teach';
    // In Guide me mode, close the quick bubble immediately so the spotlight
    // popover has an unobstructed view of the UI controls!
    if (isTeach) {
      closeCopilotBubble();
    } else {
      setRunningActions(true);
    }

    const thinkingExcerpt = plan.thinking.split('\n').filter(Boolean).slice(0, 3).join(' ');
    const steps = isTeach
      ? plan.actions.filter(a => COPILOT_TEACH_ACTIONS.has(String(a.type ?? '')))
      : plan.actions;
    const gated = steps.some(a => 'skip_if' in a || 'requires' in a);
    let stepNumber = 0;
    let endedByUser = false;

    try {
      for (const action of steps) {
        if (endedByUser) break;
        stepNumber += 1;
        const anchorDef = COPILOT_ANCHORS[String(action.type ?? '')];
        const labelRaw = (action as unknown as { label?: unknown }).label;
        const modelLabel = typeof labelRaw === 'string' ? labelRaw.trim() : '';
        const stepDescription = modelLabel
          || (anchorDef ? anchorDef.describe(action as Record<string, unknown>) : String(action.type ?? ''));
        const actionMessage = await executeBrowserAction(action, {
          tutorial: isTeach,
          description: stepDescription,
          thinking: isTeach ? thinkingExcerpt : undefined,
          durationMs: isTeach ? 1500 : 700,
          waitForClick: isTeach,
          ...(isTeach ? {
            sequence: true,
            title: plan.summary || undefined,
            progress: gated ? `Step ${stepNumber}` : `${stepNumber} of ${steps.length}`,
            onEnd: () => { endedByUser = true; },
          } : {}),
        });
        if (actionMessage.startsWith('⏭ Already done')) stepNumber -= 1;
      }
      if (!isTeach) {
        useBrowserStore.getState().pushSnapshot(
          `Copilot: ${plan.summary || promptText.slice(0, 40)}`,
          { kind: 'analysis' },
        );
        closeCopilotBubble();
      }
    } catch (err) {
      if (!isTeach) {
        setError(err instanceof Error ? err.message : 'Action failed.');
      }
    } finally {
      endPopoverSequence();
      setRunningActions(false);
    }
  }, []);

  const handleSubmit = async (overrideText?: string) => {
    const q = (overrideText ?? prompt).trim();
    if (!q || streaming) return;
    if (overrideText !== undefined) setPrompt(overrideText);

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    setStreaming(true);
    setError(null);
    setPendingPlan(null);
    setStatusNote(mode === 'teach' ? 'Planning walkthrough…' : 'Planning actions…');

    let thinkingBuf = '';
    let resolvedPlan: PendingBubblePlan | null = null;
    let streamError: string | null = null;

    try {
      await streamNaturalLanguageCommand(
        q,
        {
          chrom,
          start,
          end,
          currentGenome,
          selectedGenes,
          relativeGene,
          relativeTSS,
          clusterMethod,
          clusterK,
          analysisSampleSeed,
          analysisSampleCount,
          subnucleosomalThreshold,
          accessibilityThreshold,
          spanningOnly,
          peaksLocked,
        },
        (event: CopilotEvent) => {
          if (event.event === 'thinking') {
            thinkingBuf += event.delta;
            setStatusNote('Thinking…');
          } else if (event.event === 'token') {
            setStatusNote(mode === 'teach' ? 'Building guide steps…' : 'Formatting actions…');
          } else if (event.event === 'error') {
            streamError = event.message;
            setError(event.message);
            if (event.setup_needed) {
              setReady(false);
              void refreshCaps();
            }
          } else if (event.event === 'plan') {
            if (event.success && event.actions.length > 0) {
              resolvedPlan = {
                mode: event.mode ?? mode,
                summary: event.summary || '',
                planner: event.planner || '',
                actions: event.actions,
                warnings: event.warnings || [],
                thinking: thinkingBuf,
              };
            } else {
              streamError = event.warnings?.[0] || 'Copilot could not build a plan for that request.';
              setError(streamError);
            }
          }
        },
        { mode, signal: controller.signal },
      );
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : 'Request failed.');
      }
    } finally {
      setStreaming(false);
      setStatusNote(null);
      if (abortRef.current === controller) abortRef.current = null;
    }

    if (resolvedPlan && !streamError && !controller.signal.aborted) {
      const plan = resolvedPlan as PendingBubblePlan;
      if (plan.mode === 'teach') {
        // Immediately guide the user on-screen with spotlight popovers!
        void runPlan(plan, q);
      } else {
        // In Run actions mode, show compact preview for 1-click Run confirmation.
        setPendingPlan(plan);
      }
    }
  };

  const handleQuickStartMlx = async () => {
    setError(null);
    if (!mlxInstalled) {
      try {
        const st = await startCopilotRuntimeInstall();
        setRtStatus(st);
        if (pollRef.current !== null) window.clearInterval(pollRef.current);
        pollRef.current = window.setInterval(async () => {
          try {
            const cur = await getCopilotRuntimeInstallStatus();
            setRtStatus(cur);
            if (cur.state === 'ready' || cur.state === 'error') {
              if (pollRef.current !== null) { window.clearInterval(pollRef.current); pollRef.current = null; }
              if (cur.state === 'ready') {
                setMlxInstalled(true);
                void refreshCaps();
              } else if (cur.message) {
                setError(cur.message);
              }
            }
          } catch { /* retry next tick */ }
        }, 1200);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Could not install MLX runtime.');
      }
      return;
    }

    try {
      const st = await startCopilotDownload(recommendedId ?? undefined);
      setDlStatus(st);
      if (pollRef.current !== null) window.clearInterval(pollRef.current);
      pollRef.current = window.setInterval(async () => {
        try {
          const cur = await getCopilotDownloadStatus();
          setDlStatus(cur);
          if (cur.state === 'ready' || cur.state === 'error' || cur.state === 'idle') {
            if (pollRef.current !== null) { window.clearInterval(pollRef.current); pollRef.current = null; }
            if (cur.state === 'ready') {
              setReady(true);
              void refreshCaps();
            } else if (cur.error) {
              setError(cur.error);
            }
          }
        } catch { /* retry next tick */ }
      }, 1000);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start Copilot.');
    }
  };

  const handleOpenFullPanel = () => {
    closeCopilotBubble();
    runAppCommand('toggle-tutorial');
  };

  const isCached = Boolean(recommendedId && cachedIds.includes(recommendedId));
  const chips = mode === 'teach' ? TEACH_QUICK_CHIPS : ACT_QUICK_CHIPS;
  const startingBusy = (dlStatus && (dlStatus.state === 'downloading' || dlStatus.state === 'spawning'))
    || (rtStatus && rtStatus.state === 'installing');

  return (
    <div
      role="dialog"
      aria-label="Ask Copilot"
      data-testid="copilot-quick-bubble"
      className="fixed top-16 left-1/2 -translate-x-1/2 z-[110] w-[min(540px,calc(100vw-2rem))] rounded-2xl border border-gray-200 dark:border-white/15 bg-white dark:bg-gray-900 shadow-2xl overflow-hidden"
    >
      {/* Header row */}
      <div className="flex items-center justify-between gap-2 px-3.5 py-2 border-b border-gray-100 dark:border-white/10 bg-gray-50/80 dark:bg-white/[0.03]">
        <div className="flex items-center gap-2">
          <span className="inline-flex h-5 w-5 items-center justify-center rounded-full bg-brand-600/15 text-brand-700 dark:bg-brand-400/20 dark:text-brand-300 text-[11px] font-semibold">
            ✦
          </span>
          <span className="text-xs font-semibold text-gray-800 dark:text-gray-100">Ask Copilot</span>
          <div
            className="inline-flex rounded-md bg-gray-200/70 dark:bg-white/10 p-0.5 text-[11px]"
            role="group"
            aria-label="Copilot mode"
          >
            <button
              type="button"
              onClick={() => switchMode('teach')}
              data-testid="copilot-bubble-mode-teach"
              className={`px-2 py-0.5 rounded font-medium transition-colors ${
                mode === 'teach'
                  ? 'bg-white dark:bg-gray-800 text-brand-700 dark:text-brand-300 shadow-sm'
                  : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200'
              }`}
            >
              Guide me
            </button>
            <button
              type="button"
              onClick={() => switchMode('act')}
              data-testid="copilot-bubble-mode-act"
              className={`px-2 py-0.5 rounded font-medium transition-colors ${
                mode === 'act'
                  ? 'bg-white dark:bg-gray-800 text-brand-700 dark:text-brand-300 shadow-sm'
                  : 'text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200'
              }`}
            >
              Run actions
            </button>
          </div>
        </div>
        <div className="flex items-center gap-1.5">
          <kbd className="px-1.5 py-0.5 text-[10px] font-mono rounded bg-gray-100 dark:bg-white/10 border border-gray-200 dark:border-white/15 text-gray-500 dark:text-gray-400">
            {COPILOT_BUBBLE_SHORTCUT}
          </kbd>
          <button
            type="button"
            onClick={handleOpenFullPanel}
            className="text-[11px] text-gray-500 hover:text-brand-700 dark:text-gray-400 dark:hover:text-brand-300 px-1.5 py-0.5 rounded"
            title="Open the full Copilot panel"
          >
            Full panel
          </button>
          <button
            type="button"
            onClick={() => { abortRef.current?.abort(); closeCopilotBubble(); }}
            className="fb-icon-btn h-6 w-6"
            aria-label="Close Copilot bubble"
          >
            <X size={13} />
          </button>
        </div>
      </div>

      {/* Inline quick-start bar if Copilot isn't running */}
      {capLoaded && !ready && (
        <div
          data-testid="copilot-bubble-quickstart"
          className="flex items-center justify-between gap-2 px-3.5 py-2 bg-amber-50/90 dark:bg-amber-950/40 border-b border-amber-200/80 dark:border-amber-700/40 text-xs"
        >
          <span className="text-amber-900 dark:text-amber-200 truncate">
            {startingBusy
              ? (rtStatus?.message || dlStatus?.message || 'Starting Copilot…')
              : backend === 'mlx'
                ? (!mlxInstalled ? 'MLX runtime not installed yet.' : isCached ? 'Copilot model cached — ready to start.' : 'Copilot model not started yet.')
                : 'No local Ollama model detected.'}
          </span>
          {backend === 'mlx' ? (
            <button
              type="button"
              disabled={Boolean(startingBusy)}
              onClick={() => { void handleQuickStartMlx(); }}
              className="flex-shrink-0 px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium text-[11px] hover:bg-brand-700 disabled:opacity-50"
            >
              {startingBusy ? 'Starting…' : !mlxInstalled ? 'Install MLX' : isCached ? 'Start Copilot' : 'Download & start'}
            </button>
          ) : (
            <button
              type="button"
              onClick={handleOpenFullPanel}
              className="flex-shrink-0 px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium text-[11px] hover:bg-brand-700"
            >
              Setup Ollama
            </button>
          )}
        </div>
      )}

      {/* Prompt input form */}
      <form
        onSubmit={e => { e.preventDefault(); void handleSubmit(); }}
        className="flex items-center gap-2 px-3.5 py-2.5"
      >
        <input
          ref={inputRef}
          type="text"
          value={prompt}
          onChange={e => setPrompt(e.target.value)}
          disabled={streaming || runningActions}
          data-testid="copilot-bubble-input"
          placeholder={
            mode === 'teach'
              ? 'Ask how to do something… (e.g. "How do I cluster reads?")'
              : 'Tell Copilot what to do… (e.g. "Go to eve and scan peaks")'
          }
          className="flex-1 bg-transparent text-sm text-gray-900 dark:text-gray-100 placeholder:text-gray-400 dark:placeholder:text-gray-500 focus:outline-none"
        />
        {streaming ? (
          <button
            type="button"
            onClick={() => abortRef.current?.abort()}
            className="px-2.5 py-1 rounded-lg text-xs font-medium bg-gray-100 dark:bg-white/10 text-gray-700 dark:text-gray-200 hover:bg-gray-200 dark:hover:bg-white/20"
          >
            Stop
          </button>
        ) : (
          <button
            type="submit"
            disabled={!prompt.trim() || runningActions}
            data-testid="copilot-bubble-submit"
            className="px-3 py-1 rounded-lg text-xs font-medium bg-brand-600 text-white hover:bg-brand-700 disabled:opacity-40"
          >
            {mode === 'teach' ? 'Show me' : 'Plan'}
          </button>
        )}
      </form>

      {/* Streaming progress */}
      {streaming && statusNote && (
        <div className="flex items-center gap-2 px-3.5 pb-2.5 text-xs text-brand-700 dark:text-brand-300">
          <span className="inline-block h-2 w-2 rounded-full bg-brand-500 animate-pulse" />
          <span>{statusNote}</span>
        </div>
      )}

      {/* Error banner */}
      {error && (
        <div className="mx-3.5 mb-2.5 px-2.5 py-1.5 rounded-lg bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800/60 text-xs text-red-700 dark:text-red-300">
          {error}
        </div>
      )}

      {/* Pending action-mode plan confirmation */}
      {pendingPlan && (
        <div
          data-testid="copilot-bubble-plan"
          className="mx-3.5 mb-3 rounded-xl border border-gray-200 dark:border-white/15 bg-gray-50 dark:bg-white/[0.04] p-2.5 space-y-2"
        >
          {pendingPlan.summary && (
            <div className="text-xs font-medium text-gray-800 dark:text-gray-100">
              {pendingPlan.summary}
            </div>
          )}
          <ol className="space-y-1 text-[11px] text-gray-600 dark:text-gray-300 list-decimal list-inside">
            {pendingPlan.actions.map((a, idx) => (
              <li key={idx}>{quickActionLabel(a)}</li>
            ))}
          </ol>
          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setPendingPlan(null)}
              className="px-2.5 py-1 rounded-md text-xs text-gray-600 dark:text-gray-300 hover:bg-gray-200/70 dark:hover:bg-white/10"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={runningActions}
              data-testid="copilot-bubble-run"
              onClick={() => { void runPlan(pendingPlan, prompt); }}
              className="px-3 py-1 rounded-md text-xs font-medium bg-brand-600 text-white hover:bg-brand-700 disabled:opacity-50"
            >
              {runningActions ? 'Running…' : `Run ${pendingPlan.actions.length} ${pendingPlan.actions.length === 1 ? 'action' : 'actions'}`}
            </button>
          </div>
        </div>
      )}

      {/* Quick starter chips when idle */}
      {!streaming && !pendingPlan && (
        <div className="flex flex-wrap items-center gap-1.5 px-3.5 pb-2.5 pt-0.5">
          {chips.map(chip => (
            <button
              key={chip}
              type="button"
              onClick={() => { void handleSubmit(chip); }}
              className="px-2 py-0.5 rounded-full text-[11px] border border-gray-200 dark:border-white/15 text-gray-600 dark:text-gray-300 hover:border-brand-400 hover:text-brand-700 dark:hover:text-brand-300 transition-colors"
            >
              {chip}
            </button>
          ))}
        </div>
      )}

      {/* Frontier AI / MCP footer hint */}
      <div className="flex items-center justify-between gap-2 border-t border-gray-100 dark:border-white/10 bg-gray-50/60 dark:bg-white/[0.02] px-3.5 py-1.5 text-[11px] text-gray-500 dark:text-gray-400">
        <span>Want biological read interpretation or next-step ideas?</span>
        <button
          type="button"
          data-testid="copilot-bubble-mcp-link"
          onClick={() => {
            abortRef.current?.abort();
            closeCopilotBubble();
            runAppCommand('connect-mcp');
          }}
          className="flex-shrink-0 font-medium text-brand-700 hover:underline dark:text-brand-300"
        >
          Connect Antigravity (agy) / Codex (MCP) →
        </button>
      </div>
    </div>
  );
}
