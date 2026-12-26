import { useEffect, useState } from "react";
import {
  Activity,
  AlertCircle,
  CheckCircle2,
  Grid3X3,
  Loader2,
  RefreshCw,
} from "lucide-react";
import {
  extractChessBoard,
  getBrowserTabs,
  getExtensionStatus,
  type BrowserTabInfo,
  type ChessExtractResponse,
  type ExtensionStatusResponse,
} from "../lib/api";

function isLichessUrl(url: string): boolean {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return host === "lichess.org" || host.endsWith(".lichess.org");
  } catch {
    return false;
  }
}

export default function ChessBoardInspector() {
  const [extStatus, setExtStatus] = useState<ExtensionStatusResponse | null>(null);
  const [tabs, setTabs] = useState<BrowserTabInfo[]>([]);
  const [selectedTabId, setSelectedTabId] = useState<string>("");
  const [refreshing, setRefreshing] = useState(false);

  const [extracting, setExtracting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ChessExtractResponse | null>(null);
  const [lastExtractedAt, setLastExtractedAt] = useState<string | null>(null);

  const lichessTabs = tabs.filter((t) => isLichessUrl(t.url));

  async function refreshBrowserState() {
    setRefreshing(true);
    try {
      const [statusData, tabsData] = await Promise.all([
        getExtensionStatus(),
        getBrowserTabs(),
      ]);
      setExtStatus(statusData);
      setTabs(tabsData.tabs || []);
      const validLichess = (tabsData.tabs || []).filter((t) => isLichessUrl(t.url));
      setSelectedTabId((prev) => {
        if (prev && validLichess.some((t) => t.tab_id === prev)) return prev;
        return validLichess[0]?.tab_id ?? "";
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to refresh browser state.");
    } finally {
      setRefreshing(false);
    }
  }

  useEffect(() => {
    void refreshBrowserState();
  }, []);

  function handleTabChange(nextTabId: string) {
    setSelectedTabId(nextTabId);
    // Clear stale results when selecting a different tab.
    setResult(null);
    setError(null);
    setLastExtractedAt(null);
  }

  async function handleExtract() {
    if (extracting || !selectedTabId) return;
    setExtracting(true);
    setError(null);
    setResult(null);
    try {
      const res = await extractChessBoard(selectedTabId);
      setResult(res);
      setLastExtractedAt(new Date().toLocaleTimeString());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Chessboard extraction failed.");
    } finally {
      setExtracting(false);
    }
  }

  return (
    <section className="space-y-4 rounded-xl border border-zinc-800/80 bg-[#10101a] p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-violet-600/20 text-violet-400 ring-1 ring-violet-500/40">
            <Grid3X3 className="h-4 w-4" />
          </div>
          <div>
            <h2 className="text-base font-semibold text-zinc-100">Chess Board Inspector</h2>
            <p className="text-xs text-zinc-400">
              Read-only diagnostic: extracts a live Lichess board from your connected Brave tab.
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => void refreshBrowserState()}
          disabled={refreshing}
          className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-800/60 px-3 py-1.5 text-xs text-zinc-200 hover:bg-zinc-700/60 disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} />
          Refresh Tabs
        </button>
      </div>

      {/* Extension & Tab Status */}
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="rounded-lg border border-zinc-800/80 bg-[#0d0d16] p-3 text-xs">
          <p className="text-zinc-500">Extension Bridge</p>
          <div className="mt-1 flex items-center gap-2">
            {extStatus?.connected ? (
              <>
                <CheckCircle2 className="h-4 w-4 text-emerald-400" />
                <span className="text-emerald-300">
                  Connected ({extStatus.browser_name || "chromium"})
                </span>
              </>
            ) : (
              <>
                <AlertCircle className="h-4 w-4 text-rose-400" />
                <span className="text-rose-300">Disconnected</span>
              </>
            )}
          </div>
        </div>

        <div className="rounded-lg border border-zinc-800/80 bg-[#0d0d16] p-3 text-xs">
          <p className="text-zinc-500">Available Lichess Tabs</p>
          <div className="mt-1 flex items-center gap-2">
            <Activity className="h-4 w-4 text-violet-400" />
            <span className="text-zinc-200">
              {lichessTabs.length} supported ({tabs.length} total open)
            </span>
          </div>
        </div>
      </div>

      {/* Tab Selector + Extract Button */}
      <div className="space-y-2">
        <label htmlFor="chess-tab-select" className="block text-xs font-medium text-zinc-400">
          Select Lichess Tab
        </label>
        <div className="flex flex-wrap gap-2">
          <select
            id="chess-tab-select"
            value={selectedTabId}
            onChange={(e) => handleTabChange(e.target.value)}
            disabled={lichessTabs.length === 0 || extracting}
            className="min-w-[240px] flex-1 rounded-lg border border-zinc-800 bg-[#09090f] px-3 py-2 text-sm text-zinc-100 focus:border-violet-500 focus:outline-none disabled:opacity-50"
          >
            {lichessTabs.length === 0 ? (
              <option value="">No Lichess tab found</option>
            ) : (
              lichessTabs.map((t) => (
                <option key={t.tab_id} value={t.tab_id}>
                  {t.title || t.url} ({t.tab_id})
                </option>
              ))
            )}
          </select>

          <button
            type="button"
            onClick={() => void handleExtract()}
            disabled={extracting || !selectedTabId || !extStatus?.connected}
            className="inline-flex items-center gap-2 rounded-lg bg-violet-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-violet-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {extracting ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" />
                Extracting...
              </>
            ) : (
              "Extract Chess Board"
            )}
          </button>
        </div>
        {lastExtractedAt && (
          <p className="text-[11px] text-zinc-500">Last extracted at {lastExtractedAt}</p>
        )}
      </div>

      {/* Error State */}
      {error && (
        <div className="flex items-start gap-2.5 rounded-lg border border-rose-500/30 bg-rose-950/20 p-3 text-xs text-rose-200">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
          <div>
            <p className="font-medium">Extraction failed</p>
            <p className="mt-0.5 text-rose-300/90">{error}</p>
          </div>
        </div>
      )}

      {/* Extraction Results */}
      {result && (
        <div className="space-y-4">
          <div className="grid gap-2 rounded-lg border border-emerald-500/30 bg-emerald-950/15 p-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <span className="text-zinc-400">Status</span>
              <p className="font-medium text-emerald-300">Successful ({result.game_status})</p>
            </div>
            <div>
              <span className="text-zinc-400">Orientation</span>
              <p className="font-medium capitalize text-zinc-100">{result.orientation}</p>
            </div>
            <div>
              <span className="text-zinc-400">Pieces Detected</span>
              <p className="font-medium text-zinc-100">{result.piece_count}</p>
            </div>
            <div>
              <span className="text-zinc-400">Side to Move</span>
              <p className="font-medium capitalize text-zinc-100">{result.side_to_move}</p>
            </div>
            <div className="sm:col-span-2 lg:col-span-3">
              <span className="text-zinc-400">FEN</span>
              <p className="mt-0.5 break-all font-mono text-[11px] text-violet-300">
                {result.fen}
              </p>
            </div>
            <div>
              <span className="text-zinc-400">Board Dimensions</span>
              <p className="font-medium text-zinc-100">
                {Math.round(result.board_bounds.width)} × {Math.round(result.board_bounds.height)}
              </p>
            </div>
          </div>

          {/* Piece Inspector Table */}
          <div className="overflow-hidden rounded-lg border border-zinc-800/80">
            <div className="bg-[#0d0d16] px-3 py-2 text-xs font-medium text-zinc-300">
              Piece Inspector ({result.pieces.length} pieces)
            </div>
            <div className="max-h-60 overflow-y-auto">
              <table className="w-full text-left text-xs">
                <thead className="sticky top-0 bg-[#12121e] text-zinc-400">
                  <tr>
                    <th className="px-3 py-1.5 font-medium">Color</th>
                    <th className="px-3 py-1.5 font-medium">Piece</th>
                    <th className="px-3 py-1.5 font-medium">Square</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-zinc-800/60 bg-[#09090f]">
                  {result.pieces.map((p) => (
                    <tr key={`${p.color}-${p.piece_type}-${p.square}`}>
                      <td className="px-3 py-1.5 capitalize text-zinc-300">{p.color}</td>
                      <td className="px-3 py-1.5 capitalize text-zinc-100">{p.piece_type}</td>
                      <td className="px-3 py-1.5 font-mono text-violet-300">{p.square}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
