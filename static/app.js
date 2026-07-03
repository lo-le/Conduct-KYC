const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

let state = null;
let currentCaseId = null;

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(text || res.statusText);
  }
  return res.json();
}

function statusLabel(status) {
  return String(status || "not_started").replaceAll("_", " ");
}

function statusClass(status) {
  if (status === "satisfied") return "good";
  if (status === "pending_client") return "amber";
  if (status === "pending_human_review") return "blue";
  if (status === "escalated" || status === "blocked") return "red";
  return "neutral";
}

async function loadState() {
  state = await api("/api/state");
  if (!currentCaseId) {
    const first = Object.values(state.cases)[0];
    currentCaseId = first ? first.id : null;
  }
  render();
}

function sortedCases() {
  return Object.values(state?.cases || {}).sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

function render() {
  renderCases();
  if (currentCaseId && state.cases[currentCaseId]) {
    $("#home-view").classList.add("hidden");
    $("#case-view").classList.remove("hidden");
    renderCase(state.cases[currentCaseId]);
  } else {
    $("#home-view").classList.remove("hidden");
    $("#case-view").classList.add("hidden");
    $("#page-title").textContent = "Enterprise KYB Review";
  }
}

function renderCases() {
  const list = $("#case-list");
  const cases = sortedCases();
  if (!cases.length) {
    list.innerHTML = `<p class="muted empty-line">No cases yet.</p>`;
    return;
  }
  list.innerHTML = cases
    .map(
      (c) => `
      <button class="case-row ${c.id === currentCaseId ? "active" : ""}" data-id="${c.id}">
        <span class="case-row-title">${c.company_name}</span>
        <span class="case-row-meta">${c.service_requested}</span>
        <span class="status-chip ${riskClass(c.risk?.band)}">${riskText(c.risk)}</span>
      </button>
    `
    )
    .join("");
  $$(".case-row").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentCaseId = btn.dataset.id;
      render();
    });
  });
}

function riskClass(band) {
  if (band === "Low") return "good";
  if (band === "Medium") return "amber";
  if (band === "High") return "red";
  return "neutral";
}

function riskText(risk) {
  if (!risk || risk.score === null || risk.score === undefined) return risk?.band || "Unassessed";
  return `${risk.band} ${risk.score}`;
}

function renderCase(c) {
  $("#page-title").textContent = c.company_name;
  $("#case-kicker").textContent = c.id;
  $("#case-title").textContent = c.company_name;
  $("#case-subtitle").textContent = `${c.company_number} - ${c.service_requested} - ${c.use_case}`;
  $("#risk-score").textContent = c.risk?.score ?? "-";
  $("#risk-band").textContent = c.risk?.band === "Unassessed" ? "Not assessed yet" : `${c.risk?.band || "Not started"} risk`;
  $("#case-status").textContent = statusLabel(c.status);
  $("#case-updated").textContent = `Updated ${new Date(c.updated_at).toLocaleString()}`;
  $("#open-items").textContent = c.missing_items?.length || 0;
  const latestRun = c.agent_runs?.[0];
  $("#openai-state").textContent = latestRun?.openai_used ? "Enabled" : "Fallback";
  $("#recommendation").textContent = c.recommendation || "No recommendation yet.";
  $("#latest-memo").textContent = latestRun?.memo || "No agent memo yet. Submit the client portal or run the agent scan.";
  renderChecklist(c);
  renderEvidence(c);
  renderTimeline(c);
}

function renderChecklist(c) {
  $("#checklist").innerHTML = c.checklist
    .map(
      (item) => `
      <article class="check-item">
        <div class="check-main">
          <div>
            <h3>${escapeHtml(item.label)}</h3>
            <p>${escapeHtml(item.question)}</p>
          </div>
          <span class="status-chip ${statusClass(item.status)}">${statusLabel(item.status)}</span>
        </div>
        <p class="reason">${escapeHtml(item.reason)}</p>
        <div class="check-foot">
          <span>Confidence ${item.confidence}%</span>
          <span>${escapeHtml(item.regulation)}</span>
        </div>
        <div class="evidence-tags">
          ${(item.evidence_ids || []).map((id) => `<button data-ev="${id}" class="ev-tag">${id}</button>`).join("") || "<span class='muted'>No evidence cited</span>"}
        </div>
        <p class="next-action">${escapeHtml(item.next_action)}</p>
      </article>
    `
    )
    .join("");
}

function renderEvidence(c) {
  const evidence = c.evidence || [];
  if (!evidence.length) {
    $("#evidence-graph").innerHTML = `<p class="muted empty-line">Evidence appears after the agent runs.</p>`;
    return;
  }
  $("#evidence-graph").innerHTML = evidence
    .slice()
    .reverse()
    .map(
      (ev) => `
      <article class="evidence-node" id="ev-${ev.id}">
        <div>
          <span class="status-chip neutral">${escapeHtml(ev.source_type)}</span>
          <h3>${escapeHtml(ev.title)}</h3>
          <p>${escapeHtml(ev.summary)}</p>
          <small>Hash ${ev.content_hash.slice(0, 16)} - ${ev.created_at}</small>
        </div>
        ${ev.url ? `<a href="${ev.url}" target="_blank" rel="noreferrer">Source</a>` : ""}
      </article>
    `
    )
    .join("");
}

function renderTimeline(c) {
  const entries = (c.timeline || []).slice().reverse();
  if (!entries.length) {
    $("#timeline").innerHTML = `<p class="muted empty-line">No events yet.</p>`;
    return;
  }
  $("#timeline").innerHTML = entries
    .map(
      (entry) => `
      <article class="timeline-entry">
        <span>${new Date(entry.at).toLocaleString()}</span>
        <strong>${escapeHtml(entry.event)}</strong>
        <p>${escapeHtml(entry.detail)}</p>
      </article>
    `
    )
    .join("");
}

function formData(form) {
  return Object.fromEntries(new FormData(form).entries());
}

async function createCase(values = {}) {
  const body = {
    company_name: "Barclays Bank UK PLC",
    company_number: "09740322",
    service_requested: "GoCardless Direct Debit collection",
    use_case: "Scheduled SME loan repayment collection",
    send_invite: true,
    ...values,
  };
  const c = await api("/api/cases", { method: "POST", body: JSON.stringify(body) });
  currentCaseId = c.id;
  await loadState();
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

$("#new-case-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  await createCase(formData(event.currentTarget));
});

$("#hero-create").addEventListener("click", () => createCase());
$("#refresh-btn").addEventListener("click", loadState);

$("#send-invite").addEventListener("click", async () => {
  if (!currentCaseId) return;
  await api(`/api/cases/${currentCaseId}/invite`, { method: "POST" });
  await loadState();
});

$("#run-agent").addEventListener("click", async () => {
  if (!currentCaseId) return;
  $("#run-agent").textContent = "Running...";
  try {
    await api(`/api/cases/${currentCaseId}/run`, { method: "POST" });
    await loadState();
  } finally {
    $("#run-agent").textContent = "Run agent scan";
  }
});

$("#verify-audit").addEventListener("click", async () => {
  const result = await api("/api/audit/verify");
  $("#audit-result").textContent = result.ok ? `verified ${result.entries}` : `broken ${result.index}`;
  $("#audit-result").className = `status-chip ${result.ok ? "good" : "red"}`;
});

$("#chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!currentCaseId) return;
  const input = event.currentTarget.elements.question;
  const question = input.value.trim();
  if (!question) return;
  input.value = "";
  const log = $("#chat-log");
  log.innerHTML += `<div class="chat-q">${escapeHtml(question)}</div>`;
  const answer = await api(`/api/cases/${currentCaseId}/chat`, {
    method: "POST",
    body: JSON.stringify({ question }),
  });
  log.innerHTML += `<div class="chat-a">${escapeHtml(answer.answer)}</div>`;
  log.scrollTop = log.scrollHeight;
});

setInterval(loadState, 7000);
loadState();
