// Small helpers. The browser never decides anything: it sends the form to the API and shows what the server says.

async function api(url, { method = "GET", json, body } = {}) {
  const opts = { method, headers: {}, credentials: "same-origin" };
  if (json !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(json); }
  else if (body) opts.body = body;
  let res;
  try { res = await fetch(url, opts); }
  catch (e) { return { ok: false, status: 0, data: { detail: "Can't reach the server. Check your connection and try again." } }; }
  if (res.status === 401) { location.href = "/login"; return { ok: false, status: 401, data: { detail: "Please log in." } }; }
  let data = {};
  try { data = await res.json(); } catch (e) { data = { detail: "Unexpected response from the server." }; }
  return { ok: res.ok, status: res.status, data };
}

function flash(msg, kind = "info") {
  const el = document.getElementById("flash");
  el.textContent = msg; el.className = "flash " + kind; el.hidden = false;
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function highlight(fieldErrors) {
  document.querySelectorAll(".bad").forEach(e => e.classList.remove("bad"));
  document.querySelectorAll(".ferr.js").forEach(e => e.remove());
  Object.entries(fieldErrors || {}).forEach(([k, msg]) => {
    const input = document.querySelector(`[data-field="${k}"]`);
    if (!input) return;
    input.classList.add("bad");
    const s = document.createElement("small"); s.className = "ferr js"; s.textContent = msg;
    input.after(s);
  });
}

function collectPO() {
  const f = document.getElementById("po-form");
  const val = n => f.querySelector(`[name="${n}"]`)?.value ?? "";
  const lines = [...document.querySelectorAll("#lines tbody tr")].map(tr => {
    const g = n => tr.querySelector(`[name="${n}"]`)?.value ?? "";
    return { sku: g("sku"), description: g("description"), quantity: g("quantity"), unit_price: g("unit_price"), line_total: g("line_total") };
  });
  return { po_number: val("po_number"), po_date: val("po_date"), vendor_name: val("vendor_name"),
           document_total: val("document_total"), line_items: lines };
}

async function savePO(id, thenSubmit) {
  const r = await api(`/api/pos/${id}`, { method: "PUT", json: collectPO() });
  if (!r.ok) { flash(r.data.detail, "error"); highlight(r.data.field_errors); return; }
  if (!thenSubmit) { location.reload(); return; }
  const s = await api(`/api/pos/${id}/submit`, { method: "POST" });
  if (s.ok) location.reload();
  else {
    // Reload keeps the saved values and redraws the server's check results next to each field.
    sessionStorage.setItem("flash", s.data.detail);
    location.reload();
  }
}

function renumber() {
  document.querySelectorAll("#lines tbody tr").forEach((tr, i) => {
    tr.querySelector("td").textContent = i + 1;
    tr.querySelectorAll("[data-field]").forEach(inp => {
      inp.dataset.field = inp.dataset.field.replace(/^lines\.\d+\./, `lines.${i}.`);
    });
  });
}

function addLine() {
  const tb = document.querySelector("#lines tbody");
  const i = tb.children.length;
  const tr = document.createElement("tr");
  const cell = (n, cls = "") => `<td><input data-field="lines.${i}.${n}" name="${n}" class="${cls}"></td>`;
  tr.innerHTML = `<td class="muted">${i + 1}</td>` + cell("sku") + cell("description") + cell("quantity", "num") +
    cell("unit_price", "num") + cell("line_total", "num") +
    `<td><button type="button" class="x" title="Remove line" onclick="removeLine(this)">×</button></td>`;
  tb.appendChild(tr);
  tr.querySelector("input").focus();
}

function removeLine(btn) { btn.closest("tr").remove(); renumber(); }

// Convenience only: fill an empty line total from qty × price. The server still checks it.
document.addEventListener("change", e => {
  const tr = e.target.closest?.("#lines tbody tr");
  if (!tr || !["quantity", "unit_price"].includes(e.target.name)) return;
  const n = s => parseFloat(String(s).replace(/[₹,\s]|INR|Rs\.?/gi, ""));
  const q = n(tr.querySelector('[name="quantity"]').value), p = n(tr.querySelector('[name="unit_price"]').value);
  const t = tr.querySelector('[name="line_total"]');
  if (!t.value && isFinite(q) && isFinite(p)) t.value = (q * p).toFixed(2);
});

window.addEventListener("DOMContentLoaded", () => {
  const m = sessionStorage.getItem("flash");
  if (m) { sessionStorage.removeItem("flash"); flash(m, "error"); }
});
