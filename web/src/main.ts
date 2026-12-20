import "./style.css";
import { api, ApiError, type Answer, type JournalEntry, type Queue, type ReviewItem } from "./api";

type View = "queue" | "journal";

interface State {
  view: View;
  reviewer: string;
  queue: Queue | null;
  journal: JournalEntry[];
  busy: boolean;
  notice: string;
  errors: Map<string, string>;
}

const REVIEWER_KEY = "reconciliation.reviewer";

const state: State = {
  view: location.hash === "#journal" ? "journal" : "queue",
  reviewer: localStorage.getItem(REVIEWER_KEY) ?? "",
  queue: null,
  journal: [],
  busy: false,
  notice: "",
  errors: new Map(),
};

const euros = new Intl.NumberFormat("en-IE", { style: "currency", currency: "EUR" });
const money = (amount: string): string => euros.format(Number(amount));
const percent = (value: number): string => `${String(Math.round(value * 100))} %`;

type Child = Node | string | null | false;

function h<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  props: Partial<Record<string, string>> = {},
  ...children: Child[]
): HTMLElementTagNameMap[K] {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (value !== undefined) element.setAttribute(name, value);
  }
  for (const child of children) {
    if (child !== null && child !== false) element.append(child);
  }
  return element;
}

function button(text: string, onClick: () => void, props: Partial<Record<string, string>> = {}) {
  const element = h("button", { type: "button", ...props }, text);
  element.disabled = state.busy;
  element.addEventListener("click", onClick);
  return element;
}

/** A non-negative decimal string as whole cents, compared without floats. */
function cents(amount: string): bigint {
  const [units = "0", fraction = ""] = amount.split(".");
  return BigInt(units) * 100n + BigInt(fraction.padEnd(2, "0").slice(0, 2));
}

async function load(): Promise<void> {
  try {
    [state.queue, state.journal] = await Promise.all([api.queue(), api.journal()]);
  } catch (error) {
    state.notice = error instanceof Error ? error.message : String(error);
  }
  render();
}

async function run(): Promise<void> {
  state.busy = true;
  state.notice = "Running the rules, then the model on what they leave…";
  render();
  try {
    const result = await api.reconcile();
    state.notice =
      `Rules settled ${String(result.matched)} lines; ${String(result.pending)} proposals ` +
      `wait for review; ${String(result.unmatched)} lines match no invoice.`;
    state.errors.clear();
  } catch (error) {
    state.notice = error instanceof Error ? error.message : String(error);
  }
  state.busy = false;
  await load();
}

async function decide(item: ReviewItem, answer: Omit<Answer, "reviewer">): Promise<void> {
  if (!state.reviewer.trim()) {
    state.errors.set(item.line_id, "Enter your name first: every decision is signed.");
    render();
    document.getElementById("reviewer")?.focus();
    return;
  }
  state.busy = true;
  render();
  try {
    await api.answer(item.line_id, { ...answer, reviewer: state.reviewer.trim() });
    state.errors.delete(item.line_id);
    state.notice = `${item.line_id}: ${answer.action === "reject" ? "rejected" : "written"}.`;
  } catch (error) {
    state.errors.set(item.line_id, error instanceof ApiError ? error.message : String(error));
  }
  state.busy = false;
  await load();
}

const VERDICTS: Record<ReviewItem["proposal"]["verdict"], string> = {
  match: "Proposed match",
  no_invoice: "Pays no invoice",
  unsure: "Model unsure",
};

function card(item: ReviewItem): HTMLElement {
  const { proposal } = item;
  const credit = !item.amount.startsWith("-");
  const numbers = new Map(item.candidates.map((c) => [c.id, c.number]));
  const choice = `choice-${item.line_id}`;
  const firstProposed = proposal.allocations[0]?.invoice_id;

  const rows = item.candidates.map((c) => {
    const radio = h("input", { type: "radio", name: choice, value: c.id, id: `${choice}-${c.id}` });
    radio.checked = c.id === (firstProposed ?? item.candidates[0]?.id);
    return h(
      "tr",
      {},
      h("td", {}, radio),
      h("td", {}, h("label", { for: `${choice}-${c.id}` }, c.number)),
      h("td", {}, c.partner),
      h("td", {}, c.issue_date),
      h("td", { class: "num" }, money(c.total)),
      h("td", { class: "num" }, money(c.open_balance)),
    );
  });

  const correct = (): void => {
    const picked = document.querySelector<HTMLInputElement>(`input[name="${choice}"]:checked`);
    if (!picked) return;
    // The whole line, or the open balance when the customer rounded up past it.
    const line = item.amount.replace(/^-/, "");
    const open = item.candidates.find((c) => c.id === picked.value)?.open_balance ?? line;
    const amount = cents(open) < cents(line) ? open : line;
    void decide(item, { action: "correct", allocations: [{ invoice_id: picked.value, amount }] });
  };

  const error = state.errors.get(item.line_id);
  return h(
    "article",
    { class: "card", "aria-labelledby": `line-${item.line_id}` },
    h(
      "header",
      {},
      h("h2", { id: `line-${item.line_id}` }, item.counterparty ?? "No counterparty"),
      h("span", { class: credit ? "amount credit" : "amount debit" }, money(item.amount)),
    ),
    h(
      "p",
      { class: "meta" },
      `${item.booking_date} · ${item.line_id} · ${item.remittance ?? item.label}`,
    ),
    h("p", { class: "rules" }, h("strong", {}, "Rules stopped: "), item.reason),
    h(
      "section",
      { class: `proposal ${proposal.verdict}`, "aria-label": "Model proposal" },
      h(
        "p",
        { class: "verdict" },
        h("span", { class: "badge" }, VERDICTS[proposal.verdict]),
        proposal.verdict !== "unsure" &&
          h("span", { class: "confidence" }, `confidence ${percent(proposal.confidence)}`),
      ),
      proposal.allocations.length > 0 &&
        h(
          "ul",
          { class: "allocations" },
          ...proposal.allocations.map((a) =>
            h("li", {}, `${numbers.get(a.invoice_id) ?? a.invoice_id} · ${money(a.amount)}`),
          ),
        ),
      h("p", { class: "explanation" }, proposal.explanation),
      h(
        "p",
        { class: "model" },
        Number(proposal.cost_usd) > 0
          ? `${proposal.model} · $${Number(proposal.cost_usd).toFixed(4)}`
          : `${proposal.model} · no API cost`,
      ),
    ),
    h(
      "details",
      {},
      h("summary", {}, `Candidates (${String(item.candidates.length)})`),
      h(
        "div",
        { class: "scroll" },
        h(
          "table",
          {},
          h(
            "thead",
            {},
            h(
              "tr",
              {},
              h("th", { scope: "col" }, h("span", { class: "sr-only" }, "Pick")),
              h("th", { scope: "col" }, "Invoice"),
              h("th", { scope: "col" }, "Partner"),
              h("th", { scope: "col" }, "Issued"),
              h("th", { scope: "col", class: "num" }, "Total"),
              h("th", { scope: "col", class: "num" }, "Open"),
            ),
          ),
          h("tbody", {}, ...rows),
        ),
      ),
    ),
    h(
      "div",
      { class: "actions" },
      proposal.verdict !== "unsure" &&
        button("Approve", () => void decide(item, { action: "approve" }), { class: "primary" }),
      item.candidates.length > 0 && button("Book on picked invoice", correct),
      button("Reject", () => void decide(item, { action: "reject" }), { class: "danger" }),
    ),
    error ? h("p", { class: "error", role: "alert" }, error) : null,
  );
}

const ACTIONS: Record<JournalEntry["action"], string> = {
  rule_match: "Rule match",
  approved: "Approved",
  corrected: "Corrected",
  rejected: "Rejected",
};

function journal(): HTMLElement {
  if (state.journal.length === 0) return h("p", { class: "empty" }, "Nothing written yet.");
  return h(
    "div",
    { class: "scroll" },
    h(
      "table",
      { class: "journal" },
      h(
        "thead",
        {},
        h(
          "tr",
          {},
          ...["When", "Line", "Action", "By", "Invoices", "Why"].map((t) =>
            h("th", { scope: "col" }, t),
          ),
        ),
      ),
      h(
        "tbody",
        {},
        ...state.journal.map((e) =>
          h(
            "tr",
            { class: e.action },
            h("td", { "data-label": "When" }, new Date(e.at).toLocaleString("en-GB")),
            h("td", { "data-label": "Line" }, e.line_id),
            h("td", { "data-label": "Action" }, ACTIONS[e.action]),
            h("td", { "data-label": "By" }, e.actor),
            h(
              "td",
              { "data-label": "Invoices" },
              e.allocations.map((a) => `${a.invoice_id} ${money(a.amount)}`).join(", ") || "—",
            ),
            h("td", { "data-label": "Why", class: "why" }, e.note),
          ),
        ),
      ),
    ),
  );
}

function render(): void {
  const root = document.getElementById("app");
  if (!root) return;
  const items = state.queue?.items ?? [];
  const reviewer = h("input", {
    id: "reviewer",
    type: "text",
    autocomplete: "name",
    placeholder: "Your name",
    value: state.reviewer,
  });
  reviewer.addEventListener("change", () => {
    state.reviewer = reviewer.value;
    localStorage.setItem(REVIEWER_KEY, state.reviewer);
  });
  const tab = (view: View, text: string) =>
    button(
      text,
      () => {
        state.view = view;
        location.hash = view === "journal" ? "journal" : "";
        render();
      },
      { role: "tab", "aria-selected": String(state.view === view), class: "tab" },
    );

  root.replaceChildren(
    h(
      "header",
      { class: "top" },
      h(
        "div",
        {},
        h("h1", {}, "Bank reconciliation review"),
        h(
          "p",
          { class: "sub" },
          state.queue?.model
            ? `Run ${state.queue.run_id?.slice(0, 8) ?? ""} · model ${state.queue.model} · ` +
                `${String(items.length)} waiting`
            : "No run yet",
        ),
      ),
      h(
        "div",
        { class: "controls" },
        h("label", { for: "reviewer" }, "Reviewer"),
        reviewer,
        button("Run reconciliation", () => void run(), { class: "primary" }),
      ),
    ),
    h("nav", { role: "tablist" }, tab("queue", `Queue (${String(items.length)})`), tab("journal", "Journal")),
    h("p", { class: "notice", role: "status", ...(state.notice ? {} : { hidden: "" }) }, state.notice),
    h(
      "main",
      {},
      state.view === "journal"
        ? journal()
        : items.length === 0
          ? h("p", { class: "empty" }, "No proposal waits for review.")
          : h("div", { class: "cards" }, ...items.map(card)),
    ),
  );
}

render();
void load();
