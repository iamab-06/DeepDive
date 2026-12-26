export interface HealthResponse {
  status: "ok";
  service: string;
  version: string;
  gemini_configured: boolean;
  gemini_model: string;
}

export interface EchoResponse {
  received: string;
  length: number;
}

export interface TaskAnalysisPayload {
  summary: string;
  category: "research" | "email_draft" | "form_fill" | "comparison" | "other";
  requires_approval_later: boolean;
  suggested_steps: string[];
  risk_notes: string;
}

export interface TokenUsage {
  prompt_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
}

export interface TaskAnalysisResponse {
  model: string;
  latency_ms: number;
  usage: TokenUsage;
  analysis: TaskAnalysisPayload;
}

export interface ExtensionStatusResponse {
  connected: boolean;
  browser_name: string;
  browser_version: string;
  extension_version: string;
  connected_at: number | null;
  last_seen_at: number | null;
  pending_requests: number;
}

export interface BrowserTabInfo {
  tab_id: string;
  index: number;
  url: string;
  title: string;
  owner: "user" | "agent";
  active: boolean;
  state: string;
  assigned_task_id: string | null;
  last_task_id: string | null;
}

export interface BrowserTabsResponse {
  connected: boolean;
  attached_via_cdp: boolean;
  attached_via_extension?: boolean;
  tabs: BrowserTabInfo[];
}

export interface ExtractedPieceInfo {
  color: string;
  piece_type: string;
  square: string;
}

export interface BoardDimensionsInfo {
  x: number;
  y: number;
  width: number;
  height: number;
  device_pixel_ratio: number;
}

export interface ChessExtractResponse {
  success: boolean;
  tab_id: string;
  url: string;
  orientation: "white" | "black";
  fen: string;
  piece_count: number;
  side_to_move: "white" | "black";
  game_status: string;
  is_game_over: boolean;
  result_text: string;
  pieces: ExtractedPieceInfo[];
  board_bounds: BoardDimensionsInfo;
  message: string;
}

const API_BASE_URL = import.meta.env.VITE_API_URL ?? "http://127.0.0.1:8000";

async function parseErrorMessage(response: Response): Promise<string> {
  try {
    const data = (await response.json()) as { detail?: string; error?: string };
    return data.detail ?? data.error ?? `Request failed (${response.status})`;
  } catch {
    return `Request failed (${response.status})`;
  }
}

export async function checkHealth(): Promise<HealthResponse> {
  const res = await fetch(`${API_BASE_URL}/health`);
  if (!res.ok) throw new Error(await parseErrorMessage(res));
  return (await res.json()) as HealthResponse;
}

export async function sendEcho(message: string): Promise<EchoResponse> {
  const res = await fetch(`${API_BASE_URL}/api/echo`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res));
  return (await res.json()) as EchoResponse;
}

export async function analyzeObjective(objective: string): Promise<TaskAnalysisResponse> {
  const res = await fetch(`${API_BASE_URL}/api/ai/analyze`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ objective }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res));
  return (await res.json()) as TaskAnalysisResponse;
}

export async function getExtensionStatus(): Promise<ExtensionStatusResponse> {
  const res = await fetch(`${API_BASE_URL}/api/extension/status`);
  if (!res.ok) throw new Error(await parseErrorMessage(res));
  return (await res.json()) as ExtensionStatusResponse;
}

export async function getBrowserTabs(): Promise<BrowserTabsResponse> {
  const res = await fetch(`${API_BASE_URL}/api/browser/tabs`);
  if (!res.ok) throw new Error(await parseErrorMessage(res));
  return (await res.json()) as BrowserTabsResponse;
}

export async function extractChessBoard(tabId: string | number): Promise<ChessExtractResponse> {
  const res = await fetch(`${API_BASE_URL}/api/chess/extract`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tab_id: tabId }),
  });
  if (!res.ok) throw new Error(await parseErrorMessage(res));
  return (await res.json()) as ChessExtractResponse;
}
