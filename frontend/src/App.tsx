import { useEffect, useState } from "react";
import {
  Activity,
  AlertCircle,
  CheckCircle2,
  Clock,
  Grid3X3,
  History,
  Home,
  Loader2,
  Send,
  Settings,
  ShieldAlert,
  Sparkles,
  Zap,
} from "lucide-react";
import ChessBoardInspector from "./components/ChessBoardInspector";
import {
  analyzeObjective,
  checkHealth,
  sendEcho,
  type HealthResponse,
  type TaskAnalysisResponse,
} from "./lib/api";

type NavSection = "home" | "new" | "active" | "chess" | "history" | "settings";

const NAV_ITEMS: { id: NavSection; label: string; icon: typeof Home }[] = [
  { id: "home", label: "Home", icon: Home },
  { id: "new", label: "New Task", icon: Sparkles },
  { id: "active", label: "Active Tasks", icon: Activity },
  { id: "chess", label: "Chess Inspector", icon: Grid3X3 },
  { id: "history", label: "History", icon: History },
  { id: "settings", label: "Settings", icon: Settings },
];

export default function App() {
  const [activeNav, setActiveNav] = useState<NavSection>("new");

  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [healthLoading, setHealthLoading] = useState(true);
  const [healthError, setHealthError] = useState<string | null>(null);

  const [objective, setObjective] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [analysisError, setAnalysisError] = useState<string | null>(null);
  const [analysisResult, setAnalysisResult] = useState<TaskAnalysisResponse | null>(null);

  const [echoMsg, setEchoMsg] = useState("Hello DEEPDIVE");
  const [echoResult, setEchoResult] = useState<string | null>(null);
  const [echoLoading, setEchoLoading] = useState(false);

  async function refreshHealth() {
    setHealthLoading(true);
    setHealthError(null);
    try {
      const data = await checkHealth();
      setHealth(data);
    } catch (err) {
      setHealth(null);
      setHealthError(err instanceof Error ? err.message : "Backend unreachable");
    } finally {
      setHealthLoading(false);
    }
  }

  useEffect(() => {
    void refreshHealth();
  }, []);

  async function handleAnalyze(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = objective.trim();
    if (trimmed.length < 3) {
      setAnalysisError("Please enter at least 3 characters.");
      return;
    }
    setAnalyzing(true);
    setAnalysisError(null);
    setAnalysisResult(null);
    try {
      const res = await analyzeObjective(trimmed);
      setAnalysisResult(res);
    } catch (err) {
      setAnalysisError(err instanceof Error ? err.message : "Analysis failed");
    } finally {
      setAnalyzing(false);
    }
  }

  async function handleEcho() {
    setEchoLoading(true);
    setEchoResult(null);
    try {
      const res = await sendEcho(echoMsg);
      setEchoResult(`Echoed "${res.received}" (${res.length} chars)`);
    } catch (err) {
      setEchoResult(err instanceof Error ? err.message : "Echo failed");
    } finally {
      setEchoLoading(false);
    }
  }

  return (
    <div className="flex min-h-screen bg-[#09090f] text-zinc-100">
      {/* Sidebar */}
      <aside className="flex w-60 shrink-0 flex-col border-r border-zinc-800/80 bg-[#0d0d16] p-4">
        <div className="mb-8 flex items-center gap-2.5 px-2">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-violet-600/20 text-violet-400 ring-1 ring-violet-500/40">
            <Zap className="h-4 w-4" />
          </div>
          <div>
            <p className="text-sm font-semibold tracking-wide text-zinc-100">DEEPDIVE</p>
            <p className="text-[11px] text-zinc-500">Browser Agent · Phase 1</p>
          </div>
        </div>

        <nav className="flex flex-1 flex-col gap-1">
          {NAV_ITEMS.map(({ id, label, icon: Icon }) => {
            const active = activeNav === id;
            return (
              <button
                key={id}
                onClick={() => setActiveNav(id)}
                className={`flex items-center gap-2.5 rounded-lg px-3 py-2 text-sm transition ${
                  active
                    ? "bg-violet-600/15 text-violet-300 ring-1 ring-violet-500/30"
                    : "text-zinc-400 hover:bg-zinc-800/60 hover:text-zinc-200"
                }`}
              >
                <Icon className="h-4 w-4" />
                {label}
              </button>
            );
          })}
        </nav>

        {/* Backend status indicator */}
        <div className="rounded-lg border border-zinc-800/80 bg-[#12121e] p-3 text-xs">
          <div className="flex items-center justify-between">
            <span className="text-zinc-400">Backend</span>
            <button
              onClick={() => void refreshHealth()}
              className="text-violet-400 hover:text-violet-300"
            >
              Refresh
            </button>
          </div>
          <div className="mt-2 flex items-center gap-2">
            {healthLoading ? (
              <>
                <Loader2 className="h-3.5 w-3.5 animate-spin text-zinc-400" />
                <span className="text-zinc-400">Checking...</span>
              </>
            ) : health ? (
              <>
                <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
                <span className="text-emerald-300">Online · v{health.version}</span>
              </>
            ) : (
              <>
                <AlertCircle className="h-3.5 w-3.5 text-rose-400" />
                <span className="text-rose-300">Offline</span>
              </>
            )}
          </div>
          {health && (
            <p className="mt-1.5 text-[11px] text-zinc-500">
              Gemini: {health.gemini_configured ? `Ready (${health.gemini_model})` : "Key not set"}
            </p>
          )}
          {healthError && <p className="mt-1.5 text-[11px] text-rose-400">{healthError}</p>}
        </div>
      </aside>

      {/* Main Content */}
      <main className="flex flex-1 flex-col p-8">
        <div className="mx-auto w-full max-w-3xl space-y-6">
          <header className="space-y-1">
            <h1 className="text-2xl font-semibold tracking-tight text-zinc-100">
              Task Analyzer
            </h1>
            <p className="text-sm text-zinc-400">
              Phase 1 foundation: sends an objective to FastAPI → Gemini structured output.
              Browser execution arrives in Phase 2–3.
            </p>
          </header>

          {/* Chess Board Inspector (diagnostic) */}
          {activeNav === "chess" ? (
            <ChessBoardInspector />
          ) : (
            <>
          {/* Objective Form */}
          <form
            onSubmit={handleAnalyze}
            className="rounded-xl border border-zinc-800/80 bg-[#10101a] p-4 shadow-sm"
          >
            <label htmlFor="objective" className="mb-2 block text-xs font-medium text-zinc-400">
              What would you like DEEPDIVE to plan?
            </label>
            <textarea
              id="objective"
              rows={3}
              value={objective}
              onChange={(e) => setObjective(e.target.value)}
              placeholder="e.g., Find the cheapest flight from Bangalore to Dubai next Friday"
              className="w-full resize-none rounded-lg border border-zinc-800 bg-[#09090f] px-3 py-2.5 text-sm text-zinc-100 placeholder-zinc-600 focus:border-violet-500 focus:outline-none"
            />
            <div className="mt-3 flex items-center justify-between gap-3">
              <div className="flex flex-wrap gap-2 text-[11px] text-zinc-500">
                <button
                  type="button"
                  onClick={() =>
                    setObjective("Find the cheapest flight from Bangalore to Dubai next Friday")
                  }
                  className="rounded-md border border-zinc-800 px-2 py-1 hover:border-violet-500/40 hover:text-zinc-300"
                >
                  Flight research
                </button>
                <button
                  type="button"
                  onClick={() =>
                    setObjective("Draft an email to 100 recipients inviting them to our demo day")
                  }
                  className="rounded-md border border-zinc-800 px-2 py-1 hover:border-violet-500/40 hover:text-zinc-300"
                >
                  Email draft
                </button>
              </div>
              <button
                type="submit"
                disabled={analyzing || !objective.trim()}
                className="inline-flex items-center gap-2 rounded-lg bg-violet-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-violet-500 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {analyzing ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" />
                    Analyzing...
                  </>
                ) : (
                  <>
                    <Send className="h-4 w-4" />
                    Analyze Task
                  </>
                )}
              </button>
            </div>
          </form>

          {/* Error state */}
          {analysisError && (
            <div className="flex items-start gap-3 rounded-xl border border-rose-500/30 bg-rose-950/20 p-4 text-sm text-rose-200">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
              <div>
                <p className="font-medium">Could not analyze task</p>
                <p className="mt-0.5 text-rose-300/90">{analysisError}</p>
              </div>
            </div>
          )}

          {/* Structured Analysis Result */}
          {analysisResult && (
            <section className="space-y-4 rounded-xl border border-violet-500/25 bg-[#10101a] p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="rounded-md bg-violet-500/15 px-2.5 py-1 text-xs font-medium text-violet-300 ring-1 ring-violet-500/30">
                    {analysisResult.analysis.category}
                  </span>
                  {analysisResult.analysis.requires_approval_later && (
                    <span className="inline-flex items-center gap-1 rounded-md bg-amber-500/15 px-2.5 py-1 text-xs font-medium text-amber-300 ring-1 ring-amber-500/30">
                      <ShieldAlert className="h-3.5 w-3.5" />
                      Approval required before final action
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-3 text-xs text-zinc-400">
                  <span className="inline-flex items-center gap-1">
                    <Clock className="h-3.5 w-3.5" />
                    {analysisResult.latency_ms} ms
                  </span>
                  <span>
                    Tokens: {analysisResult.usage.total_tokens ?? "n/a"}
                  </span>
                </div>
              </div>

              <div>
                <h2 className="text-base font-medium text-zinc-100">
                  {analysisResult.analysis.summary}
                </h2>
                <p className="mt-1 text-xs text-zinc-400">
                  {analysisResult.analysis.risk_notes}
                </p>
              </div>

              <div className="space-y-2">
                <p className="text-xs font-medium uppercase tracking-wider text-zinc-500">
                  Suggested Steps
                </p>
                <ol className="space-y-2">
                  {analysisResult.analysis.suggested_steps.map((step, index) => (
                    <li
                      key={index}
                      className="flex items-start gap-3 rounded-lg border border-zinc-800/70 bg-[#0d0d16] px-3 py-2 text-sm text-zinc-200"
                    >
                      <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-violet-600/20 text-[11px] font-medium text-violet-300">
                        {index + 1}
                      </span>
                      <span>{step}</span>
                    </li>
                  ))}
                </ol>
              </div>
            </section>
          )}

          {/* Connectivity Check (Echo) */}
          <section className="rounded-xl border border-zinc-800/80 bg-[#10101a] p-4">
            <p className="mb-2 text-xs font-medium text-zinc-400">
              API Connectivity Check (<code className="text-violet-300">POST /api/echo</code>)
            </p>
            <div className="flex gap-2">
              <input
                type="text"
                value={echoMsg}
                onChange={(e) => setEchoMsg(e.target.value)}
                className="flex-1 rounded-lg border border-zinc-800 bg-[#09090f] px-3 py-1.5 text-sm text-zinc-100 focus:border-violet-500 focus:outline-none"
              />
              <button
                type="button"
                onClick={() => void handleEcho()}
                disabled={echoLoading}
                className="rounded-lg border border-zinc-700 bg-zinc-800/60 px-3 py-1.5 text-sm text-zinc-200 hover:bg-zinc-700/60 disabled:opacity-50"
              >
                {echoLoading ? "Sending..." : "Test Echo"}
              </button>
            </div>
            {echoResult && <p className="mt-2 text-xs text-zinc-400">{echoResult}</p>}
          </section>
            </>
          )}
        </div>
      </main>
    </div>
  );
}
