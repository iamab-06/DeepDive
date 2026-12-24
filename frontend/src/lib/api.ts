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
