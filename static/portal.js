const form = document.querySelector("#portal-form");
const result = document.querySelector("#portal-result");

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

function data(formEl) {
  const entries = Object.fromEntries(new FormData(formEl).entries());
  entries.consent = formEl.elements.consent.checked;
  return entries;
}

async function init() {
  const portal = await api(`/api/portal/${window.PORTAL_TOKEN}`);
  document.querySelector("#portal-title").textContent = `${portal.company_name} intake`;
  document.querySelector("#portal-subtitle").textContent = `${portal.service_requested}: ${portal.use_case}`;
  form.elements.company_name.value = portal.company_name;
  form.elements.company_number.value = portal.company_number;
  if (portal.already_submitted) {
    result.textContent = "This portal has already submitted data. You can submit again to update the case.";
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  result.textContent = "Submitting and triggering agent...";
  try {
    await api(`/api/portal/${window.PORTAL_TOKEN}/submit`, {
      method: "POST",
      body: JSON.stringify(data(form)),
    });
    result.textContent = "Submitted. The KYB agent has been triggered and the compliance dashboard has updated.";
  } catch (error) {
    result.textContent = error.message;
  }
});

init().catch((error) => {
  result.textContent = error.message;
});
