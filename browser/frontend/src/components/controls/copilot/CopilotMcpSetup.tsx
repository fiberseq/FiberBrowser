import { useMemo, useState } from 'react';
import { Check, Copy, Sparkles } from '../../ui/Icons';
import type { CopilotMcpCommand } from '../../../api/naturalLanguage';

type McpClientId = 'antigravity' | 'codex' | 'claude-code' | 'claude-desktop' | 'cursor';

interface ResolvedExec {
  command: string;
  args: string[];
  resolution?: CopilotMcpCommand['resolution'];
}

interface McpClientSpec {
  id: McpClientId;
  label: string;
  badge: string;
  where: string;
  kind: 'command' | 'json';
  code: (exec: ResolvedExec, origin: string | null) => string;
  secondaryLabel?: string;
  secondaryCode?: (exec: ResolvedExec, origin: string | null) => string;
  afterNote: string;
}

function shellQuote(arg: string): string {
  if (/^[A-Za-z0-9_./:@=-]+$/.test(arg)) return arg;
  return `'${arg.replace(/'/g, "'\\''")}'`;
}

function fullArgs(exec: ResolvedExec, origin: string | null): string[] {
  return origin ? [...exec.args, '--url', origin] : [...exec.args];
}

function cliCommand(exec: ResolvedExec, origin: string | null): string {
  return [exec.command, ...fullArgs(exec, origin)].map(shellQuote).join(' ');
}

function mcpJsonConfig(exec: ResolvedExec, origin: string | null): string {
  return JSON.stringify(
    {
      mcpServers: {
        fiberbrowser: {
          command: exec.command,
          args: fullArgs(exec, origin),
        },
      },
    },
    null,
    2,
  );
}

function codexTomlConfig(exec: ResolvedExec, origin: string | null): string {
  const args = fullArgs(exec, origin).map(a => JSON.stringify(a)).join(', ');
  return `[mcp_servers.fiberbrowser]\ncommand = ${JSON.stringify(exec.command)}\nargs = [${args}]`;
}

const CLIENTS: McpClientSpec[] = [
  {
    id: 'antigravity',
    label: 'Antigravity (agy)',
    badge: '1 command',
    where: 'Run once in your terminal (works in both agy CLI and the Antigravity app — uses your existing Google/Gemini plan):',
    kind: 'command',
    code: (exec, origin) => `agy mcp add fiberbrowser -- ${cliCommand(exec, origin)}`,
    secondaryLabel: 'Or add directly to ~/.gemini/config/mcp_config.json:',
    secondaryCode: (exec, origin) => mcpJsonConfig(exec, origin),
    afterNote: 'Start a new agy / Antigravity conversation and ask it to inspect or cluster your live FiberBrowser view.',
  },
  {
    id: 'codex',
    label: 'Codex CLI',
    badge: '1 command',
    where: 'Run once in your terminal (uses your existing ChatGPT/Codex plan):',
    kind: 'command',
    code: (exec, origin) => `codex mcp add fiberbrowser -- ${cliCommand(exec, origin)}`,
    secondaryLabel: 'Or paste directly into ~/.codex/config.toml:',
    secondaryCode: (exec, origin) => codexTomlConfig(exec, origin),
    afterNote: 'Then run `codex` (or restart the Codex app) and ask it to inspect or cluster your current locus.',
  },
  {
    id: 'claude-code',
    label: 'Claude Code',
    badge: '1 command',
    where: 'Run once in your terminal (uses your existing Claude subscription — no API credits):',
    kind: 'command',
    code: (exec, origin) => `claude mcp add fiberbrowser -- ${cliCommand(exec, origin)}`,
    afterNote: 'Then start `claude` and ask it to inspect your current FiberBrowser view.',
  },
  {
    id: 'claude-desktop',
    label: 'Claude Desktop',
    badge: 'JSON config',
    where: 'Add to ~/Library/Application Support/Claude/claude_desktop_config.json (macOS) or %APPDATA%\\Claude\\claude_desktop_config.json (Windows):',
    kind: 'json',
    code: (exec, origin) => mcpJsonConfig(exec, origin),
    afterNote: 'Restart Claude Desktop — "fiberbrowser" will appear under your MCP tools.',
  },
  {
    id: 'cursor',
    label: 'Cursor',
    badge: 'JSON config',
    where: 'Add to .cursor/mcp.json in your project (or ~/.cursor/mcp.json globally):',
    kind: 'json',
    code: (exec, origin) => mcpJsonConfig(exec, origin),
    afterNote: 'Reload Cursor MCP tools and ask Agent chat to inspect your live FiberBrowser.',
  },
];

const EXAMPLE_PROMPTS = [
  {
    title: 'Interpret the reads & chromatin state',
    text: 'Look at my current FiberBrowser view (use capture_view_image and get_locus_summary) and interpret the nucleosome phasing, accessible peaks, and TF footprints around this locus.',
  },
  {
    title: 'Cluster a peak & explain states',
    text: 'Scan peaks in the current view, cluster the reads on the 2nd peak with k-means k=4, then inspect the clusters and tell me what biological states they represent.',
  },
  {
    title: 'Suggest next analyses',
    text: 'Quantify chromatin accessibility across loaded datasets in this window and suggest what follow-up locus, sub-clustering, or motif analysis I should run next.',
  },
];

const TOOL_GROUPS: Array<{ title: string; tools: string[] }> = [
  {
    title: 'Inspect & visualize',
    tools: ['capture_view_image', 'get_locus_summary', 'quantify_region', 'browser_status'],
  },
  {
    title: 'Navigate & search',
    tools: ['search_genes', 'navigate_to_gene', 'navigate_to_region'],
  },
  {
    title: 'Analyze & control',
    tools: [
      'scan_peaks',
      'cluster_reads',
      'get_clusters',
      'pop_out_clusters',
      'set_read_display',
      'checkpoints',
      'performance_mode',
      'run_browser_actions',
    ],
  },
];

async function copyText(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to execCommand fallback
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export function CopilotMcpSetup({ mcpCommand }: { mcpCommand?: CopilotMcpCommand | null }) {
  const [clientId, setClientId] = useState<McpClientId>('antigravity');
  const [pinPort, setPinPort] = useState(false);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const liveOrigin = useMemo(() => {
    if (typeof window === 'undefined' || !window.location?.origin) return 'http://127.0.0.1:8000';
    const o = window.location.origin;
    return o.startsWith('http') ? o : 'http://127.0.0.1:8000';
  }, []);

  const exec: ResolvedExec = useMemo(() => {
    if (mcpCommand?.command) {
      return {
        command: mcpCommand.command,
        args: Array.isArray(mcpCommand.args) ? mcpCommand.args : [],
        resolution: mcpCommand.resolution,
      };
    }
    return { command: 'fiberbrowser', args: ['mcp'], resolution: 'fallback' };
  }, [mcpCommand]);

  const spec = CLIENTS.find(c => c.id === clientId) ?? CLIENTS[0];
  const pinnedOrigin = pinPort ? liveOrigin : null;
  const snippet = spec.code(exec, pinnedOrigin);
  const secondarySnippet = spec.secondaryCode ? spec.secondaryCode(exec, pinnedOrigin) : null;

  const triggerCopy = async (key: string, value: string) => {
    await copyText(value);
    setCopiedKey(key);
    window.setTimeout(() => {
      setCopiedKey(cur => (cur === key ? null : cur));
    }, 1800);
  };

  return (
    <div className="space-y-3 text-xs" data-testid="copilot-mcp-setup">
      {/* Why MCP hero card */}
      <div className="rounded-lg border border-brand-200/80 bg-brand-50/60 p-2.5 dark:border-brand-500/30 dark:bg-brand-500/[0.08]">
        <div className="flex items-start gap-2">
          <Sparkles size={14} className="mt-0.5 flex-shrink-0 text-brand-600 dark:text-brand-400" aria-hidden="true" />
          <div className="min-w-0 space-y-1">
            <div className="font-semibold text-slate-900 dark:text-white">
              Use Antigravity (agy), Codex, or Claude with this browser (MCP)
            </div>
            <p className="text-[11px] leading-snug text-slate-600 dark:text-slate-300">
              Connects to your <strong>existing AI subscription</strong> — no API key or extra token billing.
              Your AI can see a live screenshot of your reads, quantify footprints &amp; clusters, interpret chromatin
              biology, suggest next steps, and drive the browser.
            </p>
            <div className="flex flex-wrap items-center gap-1.5 pt-0.5 text-[10.5px]">
              <span className="inline-flex items-center gap-1 rounded-full bg-emerald-100 px-2 py-0.5 font-medium text-emerald-800 dark:bg-emerald-500/20 dark:text-emerald-200">
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                Live: <code className="font-mono">{liveOrigin}</code>
              </span>
              <span className="rounded-full bg-white/80 px-2 py-0.5 text-slate-600 ring-1 ring-slate-200 dark:bg-white/10 dark:text-slate-300 dark:ring-white/10">
                Auto-discovered locally
              </span>
            </div>
          </div>
        </div>
      </div>

      {/* Step 1: Client selector + copyable snippet */}
      <div className="rounded-lg border border-slate-200 bg-white p-2.5 dark:border-white/10 dark:bg-white/[0.03]">
        <div className="mb-2 flex items-center justify-between gap-2">
          <div className="font-semibold text-slate-800 dark:text-slate-100">1. Connect your AI client (one-time)</div>
          <label
            className="flex cursor-pointer items-center gap-1 text-[10.5px] text-slate-500 dark:text-slate-400"
            title="By default fiberbrowser mcp auto-connects to your newest running FiberBrowser. Enable this if you run multiple browsers on different ports."
          >
            <input
              type="checkbox"
              checked={pinPort}
              onChange={e => setPinPort(e.target.checked)}
              data-testid="mcp-pin-port"
              className="h-3 w-3 rounded"
            />
            Pin this port
          </label>
        </div>

        <div className="mb-2 flex flex-wrap gap-1" role="tablist" aria-label="MCP client">
          {CLIENTS.map(c => {
            const active = c.id === spec.id;
            return (
              <button
                key={c.id}
                type="button"
                role="tab"
                aria-selected={active}
                data-testid={`mcp-client-${c.id}`}
                onClick={() => setClientId(c.id)}
                className={`rounded-md px-2 py-1 text-[11px] font-medium transition ${
                  active
                    ? 'bg-brand-600 text-white shadow-sm'
                    : 'bg-slate-100 text-slate-600 hover:bg-slate-200/80 dark:bg-white/10 dark:text-slate-300 dark:hover:bg-white/15'
                }`}
              >
                {c.label}
              </button>
            );
          })}
        </div>

        <div className="text-[11px] leading-snug text-slate-600 dark:text-slate-300">{spec.where}</div>

        <div className="relative mt-1.5">
          <pre
            data-testid="mcp-config-snippet"
            className="max-h-44 overflow-auto rounded-md border border-slate-200 bg-slate-900 px-2.5 py-2 pr-16 font-mono text-[11px] leading-relaxed text-slate-100 dark:border-white/10 dark:bg-black/60"
          >
            {snippet}
          </pre>
          <button
            type="button"
            data-testid="mcp-copy-snippet"
            onClick={() => { void triggerCopy('snippet', snippet); }}
            className="absolute right-1.5 top-1.5 inline-flex items-center gap-1 rounded bg-white/15 px-2 py-1 text-[10.5px] font-medium text-white backdrop-blur hover:bg-white/25"
          >
            {copiedKey === 'snippet' ? <Check size={11} /> : <Copy size={11} />}
            <span>{copiedKey === 'snippet' ? 'Copied' : 'Copy'}</span>
          </button>
        </div>

        {secondarySnippet && spec.secondaryLabel && (
          <div className="mt-2">
            <div className="text-[11px] leading-snug text-slate-600 dark:text-slate-300">{spec.secondaryLabel}</div>
            <div className="relative mt-1">
              <pre
                data-testid="mcp-config-secondary"
                className="max-h-36 overflow-auto rounded-md border border-slate-200 bg-slate-900 px-2.5 py-2 pr-16 font-mono text-[11px] leading-relaxed text-slate-100 dark:border-white/10 dark:bg-black/60"
              >
                {secondarySnippet}
              </pre>
              <button
                type="button"
                data-testid="mcp-copy-secondary"
                onClick={() => { void triggerCopy('secondary', secondarySnippet); }}
                className="absolute right-1.5 top-1.5 inline-flex items-center gap-1 rounded bg-white/15 px-2 py-1 text-[10.5px] font-medium text-white backdrop-blur hover:bg-white/25"
              >
                {copiedKey === 'secondary' ? <Check size={11} /> : <Copy size={11} />}
                <span>{copiedKey === 'secondary' ? 'Copied' : 'Copy'}</span>
              </button>
            </div>
          </div>
        )}

        <div className="mt-1.5 text-[11px] text-slate-500 dark:text-slate-400">
          {spec.afterNote}
        </div>
        {exec.resolution && exec.resolution !== 'fallback' && (
          <div className="mt-1 text-[10.5px] text-emerald-700 dark:text-emerald-300">
            Uses the exact absolute path from this running FiberBrowser so GUI/CLI apps find it even if conda/venv isn’t on your system PATH.
          </div>
        )}
        <div className="mt-1 text-[10.5px] text-slate-400 dark:text-slate-500">
          Tip: you can also run <code className="font-mono text-slate-600 dark:text-slate-300">{cliCommand(exec, null)} --print-config</code> in any terminal.
        </div>
      </div>

      {/* Step 2: Copyable biological prompts */}
      <div className="rounded-lg border border-slate-200 bg-white p-2.5 dark:border-white/10 dark:bg-white/[0.03]">
        <div className="mb-1.5 font-semibold text-slate-800 dark:text-slate-100">
          2. Try asking your AI (click to copy)
        </div>
        <div className="space-y-1.5">
          {EXAMPLE_PROMPTS.map((item, idx) => {
            const key = `prompt-${idx}`;
            return (
              <button
                key={key}
                type="button"
                onClick={() => { void triggerCopy(key, item.text); }}
                className="group flex w-full items-start justify-between gap-2 rounded-md border border-slate-200/80 bg-slate-50/70 px-2 py-1.5 text-left transition hover:border-brand-300 hover:bg-brand-50/40 dark:border-white/10 dark:bg-white/[0.02] dark:hover:border-brand-500/40"
              >
                <div className="min-w-0">
                  <div className="text-[11px] font-medium text-slate-800 dark:text-slate-100">{item.title}</div>
                  <div className="mt-0.5 text-[10.5px] leading-snug text-slate-500 dark:text-slate-400">
                    “{item.text}”
                  </div>
                </div>
                <span className="mt-0.5 flex-shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium text-slate-500 group-hover:text-brand-700 dark:text-slate-400 dark:group-hover:text-brand-300">
                  {copiedKey === key ? 'Copied!' : 'Copy'}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Tool inventory & privacy note */}
      <details className="rounded-lg border border-slate-200 bg-white px-2.5 py-2 dark:border-white/10 dark:bg-white/[0.03]">
        <summary className="cursor-pointer select-none text-[11px] font-medium text-slate-700 dark:text-slate-200">
          What tools are shared? (15 local MCP tools · privacy info)
        </summary>
        <div className="mt-2 space-y-1.5 text-[11px] text-slate-600 dark:text-slate-300">
          {TOOL_GROUPS.map(g => (
            <div key={g.title}>
              <div className="font-medium text-slate-700 dark:text-slate-200">{g.title}</div>
              <div className="mt-0.5 flex flex-wrap gap-1">
                {g.tools.map(t => (
                  <code
                    key={t}
                    className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-700 dark:bg-white/10 dark:text-slate-200"
                  >
                    {t}
                  </code>
                ))}
              </div>
            </div>
          ))}
          <p className="pt-1 text-[10.5px] leading-snug text-slate-500 dark:text-slate-400">
            <strong>Local only:</strong> <code className="font-mono">fiberbrowser mcp</code> runs over local stdio on your
            computer and talks to <code className="font-mono">127.0.0.1</code> using your local runtime token in{' '}
            <code className="font-mono">~/.fiberhmm/browser_runtime.json</code>. Nothing is sent anywhere unless you prompt
            your connected AI client.
          </p>
        </div>
      </details>
    </div>
  );
}
