const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

let state = null;
let currentCaseId = null;
let lookupTimer = null;
let companyInfoCaseId = null;
let pendingDeleteCaseId = null;

const ACTIVE_AGENT_TASK_STATUSES = new Set(["queued", "claimed", "running", "in_progress"]);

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
  if (status === "pending_client" || status === "needs_client_info") return "amber";
  if (status === "pending_human_review" || status === "needs_human_review") return "blue";
  if (status === "escalated" || status === "blocked" || status === "failed_or_blocked") return "red";
  return "neutral";
}

async function loadState() {
  state = await api("/api/state");
  if (currentCaseId && !state.cases[currentCaseId]) {
    currentCaseId = null;
  }
  render();
}

function sortedCases() {
  return Object.values(state?.cases || {}).sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

function latestAgentTask(c) {
  return c.agent_tasks?.[0] || null;
}

function isAgentWorking(c) {
  const latestTask = latestAgentTask(c);
  return ACTIVE_AGENT_TASK_STATUSES.has(latestTask?.status) || c.status === "agent_running" || c.status === "agent_task_queued";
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
    $("#page-title").textContent = "Barclays KYB Console";
    resetTaskbar();
  }
}

function renderCases() {
  const list = $("#case-list");
  const cases = sortedCases();
  const newCaseButton = `
    <button class="queue-new-case-button" type="button">+ New case</button>
  `;
  if (!cases.length) {
    list.innerHTML = `<p class="muted empty-line">No cases yet.</p>${newCaseButton}`;
    $(".queue-new-case-button").addEventListener("click", openNewCaseModal);
    return;
  }
  list.innerHTML =
    cases
      .map(
        (c) => `
      <div class="case-row-wrap ${c.id === currentCaseId ? "active" : ""} ${isAgentWorking(c) ? "agent-working" : ""}">
        <button class="case-row" data-id="${c.id}">
          <span class="case-row-title">${c.company_name}</span>
          <span class="case-row-meta">${c.service_requested}</span>
          <span class="status-chip ${riskClass(c.risk?.band)}">${riskText(c.risk)}</span>
          ${
            isAgentWorking(c)
              ? `<span class="case-row-loading"><span class="mini-spinner" aria-hidden="true"></span> Agent working<span class="loading-dots" aria-hidden="true"></span></span>`
              : ""
          }
        </button>
        <button class="case-delete-button" type="button" data-id="${c.id}" data-name="${escapeHtml(c.company_name)}" title="Delete case">DEL</button>
      </div>
    `
      )
      .join("") + newCaseButton;
  $$(".case-row").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentCaseId = btn.dataset.id;
      render();
    });
  });
  $$(".case-delete-button").forEach((btn) => {
    btn.addEventListener("click", (event) => {
      event.stopPropagation();
      openDeleteCaseModal(btn.dataset.id, btn.dataset.name);
    });
  });
  $(".queue-new-case-button").addEventListener("click", openNewCaseModal);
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

function riskLightClass(band) {
  if (band === "Low") return "good";
  if (band === "Medium") return "amber";
  if (band === "High") return "red";
  return "neutral";
}

function resetTaskbar() {
  $("#risk-score").textContent = "-";
  $("#risk-band").textContent = "Unassessed";
  $("#risk-light").className = "risk-light neutral";
  $("#readiness-warning").classList.add("hidden");
  $("#warning-text").textContent = "Info needed";
  $("#case-status").textContent = "No case";
  $("#case-updated").textContent = "-";
  $("#open-items").textContent = "-";
  $("#openai-state").textContent = "Idle";
  $("#openai-state").classList.remove("loading-text");
  $("#agent-api-cell").classList.remove("agent-working");
}

function renderCase(c) {
  $("#page-title").textContent = c.company_name;
  $("#case-kicker").textContent = c.id;
  $("#case-title").textContent = c.company_name;
  $("#case-subtitle").textContent = `${c.company_number} - ${c.service_requested} - ${c.use_case}`;
  $("#risk-score").textContent = c.risk?.score ?? "-";
  $("#risk-band").textContent = c.risk?.band === "Unassessed" ? "Not assessed yet" : `${c.risk?.band || "Not started"} risk`;
  $("#risk-light").className = `risk-light ${riskLightClass(c.risk?.band)}`;
  const warningCount = (c.risk?.pending_items || 0) + (c.risk?.review_items || 0) + (c.risk?.unknown_items || 0);
  $("#readiness-warning").classList.toggle("hidden", warningCount === 0);
  $("#warning-text").textContent = warningCount ? `${warningCount} unknown/info` : "Clear";
  $("#case-status").textContent = statusLabel(c.status);
  $("#case-updated").textContent = `Updated ${new Date(c.updated_at).toLocaleString()}`;
  $("#open-items").textContent = c.missing_items?.length || 0;
  const latestTask = latestAgentTask(c);
  const agentWorking = isAgentWorking(c);
  $("#openai-state").textContent = latestTask ? statusLabel(latestTask.status) : "Idle";
  $("#openai-state").classList.toggle("loading-text", agentWorking);
  $("#agent-api-cell").classList.toggle("agent-working", agentWorking);
  $("#recommendation").textContent = c.recommendation || "";
  $("#latest-memo").textContent = c.agent_runs?.[0]?.memo || "";
  renderCompanyInfo(c);
  renderChecklist(c);
  renderEvidence(c);
  renderTimeline(c);
}

async function renderCompanyInfo(c) {
  const table = $("#company-info-table");
  const source = $("#company-info-source");
  if (companyInfoCaseId === c.id && table.dataset.loaded === "true") {
    return;
  }
  companyInfoCaseId = c.id;
  table.dataset.loaded = "false";
  table.innerHTML = `<p class="muted empty-line">Loading Companies House data...</p>`;
  source.textContent = "";
  source.removeAttribute("href");
  try {
    const info = await api(`/api/cases/${encodeURIComponent(c.id)}/company-info`);
    if (companyInfoCaseId !== c.id) return;
    source.textContent = info.source_name || "Company House page";
    if (info.source_url) source.href = info.source_url;
    table.dataset.loaded = "true";
    table.innerHTML = `
      <table>
        <thead>
          <tr>
            ${(info.rows || []).map((row) => `<th>${escapeHtml(row.label)}</th>`).join("")}
          </tr>
        </thead>
        <tbody>
          <tr>
            ${(info.rows || []).map((row) => `<td>${escapeHtml(row.value)}</td>`).join("")}
          </tr>
        </tbody>
      </table>
    `;
  } catch (error) {
    if (companyInfoCaseId !== c.id) return;
    table.innerHTML = `<p class="form-result error">${escapeHtml(error.message)}</p>`;
  }
}

function renderChecklist(c) {
  $("#checklist").innerHTML = `
    <div class="checklist-header" aria-hidden="true">
      <span></span>
      <span>Criterion</span>
      <span>Answer</span>
      <span>Value</span>
      <span>Risk</span>
      <span>Status</span>
    </div>
  ${c.checklist
    .map(
      (item) => `
      <details class="check-item">
        <summary class="check-summary">
          <span class="check-name">${escapeHtml(item.label)}</span>
          <span class="check-cell check-answer">${item.answer_code ?? "-"}</span>
          <span class="check-cell check-value" title="${escapeHtml(item.answer_value || "not_started")}">${escapeHtml(item.answer_value || "not_started")}</span>
          <span class="check-cell check-risk">${item.risk_points ?? "-"}</span>
          <span class="status-chip ${statusClass(item.status)}">${statusLabel(item.status)}</span>
        </summary>
        <div class="check-detail">
          <p class="check-question">${escapeHtml(item.question)}</p>
          ${item.reason ? `<p class="reason">${escapeHtml(item.reason)}</p>` : ""}
          <div class="check-foot">
            <span>Confidence ${item.confidence}%</span>
            <span>${escapeHtml(item.regulation)}</span>
          </div>
          <div class="evidence-tags">
            ${(item.evidence_ids || []).map((id) => `<button data-ev="${id}" class="ev-tag">${id}</button>`).join("")}
          </div>
        </div>
      </details>
    `
    )
    .join("")}`;
}

function renderEvidence(c) {
  const evidence = c.evidence || [];
  if (!evidence.length) {
    $("#evidence-graph").innerHTML = "";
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
  const latestTask = latestAgentTask(c);
  const agentWorking = isAgentWorking(c);
  if (!entries.length && !agentWorking) {
    $("#timeline").innerHTML = "";
    return;
  }
  const workingEntry = agentWorking
    ? `
      <article class="timeline-entry timeline-loading">
        <span>Now</span>
        <strong><span class="mini-spinner" aria-hidden="true"></span> Agent working<span class="loading-dots" aria-hidden="true"></span></strong>
        <p>${latestTask ? `Task ${escapeHtml(latestTask.id)} is ${escapeHtml(statusLabel(latestTask.status))}.` : "Case is waiting for an agent task update."}</p>
      </article>
    `
    : "";
  $("#timeline").innerHTML =
    workingEntry +
    entries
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
  const values = Object.fromEntries(new FormData(form).entries());
  if (values.service_requested === "Other") {
    values.service_requested = values.other_service || "";
  }
  delete values.other_service;
  return values;
}

async function createCase(values = {}) {
  const result = $("#new-case-result");
  result.className = "form-result";
  result.textContent = "Creating case and sending invite...";
  const body = {
    company_name: "Wise Payments Limited",
    company_number: "07209813",
    service_requested: "Barclays safeguarding cash deposit account",
    use_case: "Safeguarding UK customer funds held as cash deposits with Barclays Bank PLC",
    send_invite: true,
    ...values,
  };
  const c = await api("/api/cases", { method: "POST", body: JSON.stringify(body) });
  currentCaseId = null;
  await loadState();
  result.classList.add("success");
  result.textContent = c.duplicate
    ? `Existing case found for ${c.company_name}.`
    : `Case created for ${c.company_name}. Invite sent to the client inbox.`;
}

async function lookupCompanyNumber() {
  const input = $("#company-number");
  const status = $("#company-lookup-status");
  const nameInput = $("#company-name");
  const companyNumber = input.value.trim();
  if (!companyNumber) {
    nameInput.value = "";
    status.textContent = "";
    return;
  }
  status.textContent = "Looking up Companies House...";
  try {
    const company = await api(`/api/companies-house/${encodeURIComponent(companyNumber)}`);
    nameInput.value = company.company_name || "";
    input.value = company.company_number || companyNumber;
    status.textContent = company.company_status ? `Companies House: ${company.company_status}` : "Companies House match found";
  } catch (error) {
    nameInput.value = "";
    status.textContent = error.message;
  }
}

function scheduleCompanyLookup() {
  clearTimeout(lookupTimer);
  lookupTimer = setTimeout(lookupCompanyNumber, 450);
}

function syncServiceOther() {
  const isOther = $("#service-select").value === "Other";
  $("#other-service-wrap").classList.toggle("hidden", !isOther);
  $("#other-service").required = isOther;
}

function openNewCaseModal() {
  $("#new-case-modal").classList.remove("hidden");
  $("#new-case-result").textContent = "";
  $("#company-number").focus();
  lookupCompanyNumber();
}

function closeNewCaseModal() {
  $("#new-case-modal").classList.add("hidden");
}

function openDeleteCaseModal(caseId, companyName) {
  pendingDeleteCaseId = caseId;
  $("#delete-case-result").textContent = "";
  $("#delete-case-result").className = "form-result";
  $("#delete-case-message").textContent = `Delete ${companyName || caseId}? This removes the case, inbox messages, submissions, evidence, checklist answers, agent tasks, and timeline entries.`;
  $("#delete-case-modal").classList.remove("hidden");
  $("#confirm-delete-case").focus();
}

function closeDeleteCaseModal() {
  pendingDeleteCaseId = null;
  $("#delete-case-modal").classList.add("hidden");
}

async function deletePendingCase() {
  if (!pendingDeleteCaseId) return;
  const caseId = pendingDeleteCaseId;
  const result = $("#delete-case-result");
  result.className = "form-result";
  result.textContent = "Deleting case...";
  try {
    await api(`/api/cases/${encodeURIComponent(caseId)}`, { method: "DELETE" });
    if (currentCaseId === caseId) {
      currentCaseId = null;
      companyInfoCaseId = null;
    }
    closeDeleteCaseModal();
    await loadState();
  } catch (error) {
    result.className = "form-result error";
    result.textContent = error.message;
  }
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
  const result = $("#new-case-result");
  try {
    await createCase(formData(event.currentTarget));
  } catch (error) {
    result.className = "form-result error";
    result.textContent = error.message;
  }
});

$("#refresh-btn").addEventListener("click", loadState);
$("#company-number").addEventListener("input", scheduleCompanyLookup);
$("#company-number").addEventListener("blur", lookupCompanyNumber);
$("#service-select").addEventListener("change", syncServiceOther);
$("#home-btn").addEventListener("click", () => {
  currentCaseId = null;
  render();
});
$("#inbox-btn").addEventListener("click", () => {
  window.open("/inbox", "_blank", "noreferrer");
});
$("#new-case-btn").addEventListener("click", openNewCaseModal);
$("#close-new-case").addEventListener("click", closeNewCaseModal);
$("#new-case-modal").addEventListener("click", (event) => {
  if (event.target.id === "new-case-modal") {
    closeNewCaseModal();
  }
});
$("#close-delete-case").addEventListener("click", closeDeleteCaseModal);
$("#cancel-delete-case").addEventListener("click", closeDeleteCaseModal);
$("#confirm-delete-case").addEventListener("click", deletePendingCase);
$("#delete-case-modal").addEventListener("click", (event) => {
  if (event.target.id === "delete-case-modal") {
    closeDeleteCaseModal();
  }
});
window.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    closeNewCaseModal();
    closeDeleteCaseModal();
  }
});

setInterval(loadState, 7000);
resetTaskbar();
syncServiceOther();
lookupCompanyNumber();
loadState();
