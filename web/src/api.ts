// Typed client for the review API. Amounts travel as decimal strings: never parse them into
// floats for arithmetic, only for display.

export interface Allocation {
  invoice_id: string;
  amount: string;
}

export interface Candidate {
  id: string;
  number: string;
  partner: string;
  issue_date: string;
  due_date: string;
  total: string;
  open_balance: string;
}

export interface Proposal {
  verdict: "match" | "no_invoice" | "unsure";
  allocations: Allocation[];
  confidence: number;
  explanation: string;
  model: string;
  cost_usd: string;
}

export interface ReviewItem {
  line_id: string;
  booking_date: string;
  amount: string;
  label: string;
  counterparty: string | null;
  remittance: string | null;
  rule: string;
  reason: string;
  proposal: Proposal;
  candidates: Candidate[];
}

export interface Queue {
  run_id: string | null;
  provider: string | null;
  model: string | null;
  items: ReviewItem[];
}

export interface Run {
  run_id: string;
  matched: number;
  ambiguous: number;
  unmatched: number;
  pending: number;
}

export type Action = "approve" | "correct" | "reject";

export interface Answer {
  action: Action;
  reviewer: string;
  allocations?: Allocation[];
  note?: string;
}

export interface JournalEntry {
  id: number;
  at: string;
  run_id: string;
  line_id: string;
  action: "rule_match" | "approved" | "corrected" | "rejected";
  actor: string;
  allocations: Allocation[];
  note: string;
}

export class ApiError extends Error {}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", Accept: "application/json" },
  });
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as { detail?: unknown } | null;
    const detail = typeof body?.detail === "string" ? body.detail : response.statusText;
    throw new ApiError(detail);
  }
  return (await response.json()) as T;
}

export const api = {
  queue: () => call<Queue>("/review"),
  journal: () => call<JournalEntry[]>("/journal"),
  reconcile: () => call<Run>("/reconcile", { method: "POST" }),
  answer: (lineId: string, answer: Answer) =>
    call<{ pending: number }>(`/review/${encodeURIComponent(lineId)}`, {
      method: "POST",
      body: JSON.stringify(answer),
    }),
};
