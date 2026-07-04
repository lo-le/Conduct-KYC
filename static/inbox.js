const inbox = document.querySelector("#inbox-list");
const refresh = document.querySelector("#refresh-inbox");

async function api(path) {
  const res = await fetch(path);
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

async function renderInbox() {
  const state = await api("/api/state");
  const messages = state.inbox || [];
  if (!messages.length) {
    inbox.innerHTML = `<p class="muted empty-line">No client emails yet. Create a case in the compliance console and send the invite.</p>`;
    return;
  }
  inbox.innerHTML = messages
    .map(
      (m) => `
      <article class="message mail-message">
        <div class="message-top">
          <strong>${escapeHtml(m.subject)}</strong>
          <span>${new Date(m.created_at).toLocaleString()}</span>
        </div>
        <p class="muted">To: ${escapeHtml(m.recipient_email)}</p>
        <pre>${escapeHtml(m.body)}</pre>
        ${m.portal_link ? `<a class="portal-link" href="${m.portal_link}" target="_blank" rel="noreferrer">Open secure KYB portal</a>` : ""}
      </article>
    `
    )
    .join("");
}

refresh.addEventListener("click", renderInbox);
setInterval(renderInbox, 5000);
renderInbox().catch((error) => {
  inbox.innerHTML = `<p class="muted empty-line">${escapeHtml(error.message)}</p>`;
});
