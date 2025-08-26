const form = document.getElementById("auditForm");
const statusEl = document.getElementById("status");
const resultsEl = document.getElementById("results");

// Summary fields
const totalRowsEl = document.getElementById("totalRows");
const dupEl = document.getElementById("duplicateCount");
const outEl = document.getElementById("outlierCount");
const simEl = document.getElementById("similarVendorCount");
const fraudEl = document.getElementById("fraudScore");

// Detected cols
const colVendorEl = document.getElementById("colVendor");
const colAmountEl = document.getElementById("colAmount");
const colInvoiceEl = document.getElementById("colInvoice");

// Recon
const unmatchedInvEl = document.getElementById("unmatchedInvoices");
const unmatchedPayEl = document.getElementById("unmatchedPayments");

// Tables
const tables = {
  duplicates: { el: document.getElementById("duplicatesTable") },
  outliers: { el: document.getElementById("outliersTable") },
  similarVendors: { el: document.getElementById("similarVendorsTable") },
  unmatchedInvoices: { el: document.getElementById("unmatchedInvoicesTable") },
  unmatchedPayments: { el: document.getElementById("unmatchedPaymentsTable") },
};

let pieChart, comboChart;

// Helpers
function setGauge(value) {
  const gauge = document.querySelector(".gauge");
  const deg = Math.round((Math.max(0, Math.min(100, value)) / 100) * 360);
  gauge.style.background = `conic-gradient(#ffc107 ${deg}deg, #eee ${deg}deg)`;
  fraudEl.textContent = `${value}%`;
}

function buildTable(table, rows) {
  const thead = table.querySelector("thead");
  const tbody = table.querySelector("tbody");
  if (!thead || !tbody) {
    // create structure if missing
    table.innerHTML = "<thead></thead><tbody></tbody>";
  }
  const head = table.querySelector("thead");
  const body = table.querySelector("tbody");
  body.innerHTML = "";
  head.innerHTML = "";

  if (!rows || rows.length === 0) {
    body.innerHTML = `<tr><td>No data</td></tr>`;
    return;
  }

  const cols = Object.keys(rows[0]);
  head.innerHTML = `<tr>${cols.map(c => `<th>${c}</th>`).join("")}</tr>`;
  rows.forEach(r => {
    const tr = document.createElement("tr");
    cols.forEach(c => {
      const td = document.createElement("td");
      td.textContent = r[c];
      tr.appendChild(td);
    });
    body.appendChild(tr);
  });
}

function renderCharts(summary) {
  const pieCtx = document.getElementById("pieChart").getContext("2d");
  const comboCtx = document.getElementById("comboChart").getContext("2d");

  if (pieChart) pieChart.destroy();
  if (comboChart) comboChart.destroy();

  pieChart = new Chart(pieCtx, {
    type: "pie",
    data: {
      labels: ["Duplicates", "Outliers", "Similar Vendors"],
      datasets: [{
        data: [summary.duplicate_count, summary.outlier_count, summary.similar_vendor_count],
        backgroundColor: ["#0b5bd3", "#ff6b6b", "#ffc107"]
      }]
    },
    options: { responsive: true }
  });

  comboChart = new Chart(comboCtx, {
    data: {
      labels: ["Total Rows", "Duplicates", "Outliers", "Similar Vendors"],
      datasets: [
        {
          type: "bar",
          label: "Counts",
          data: [summary.total_rows, summary.duplicate_count, summary.outlier_count, summary.similar_vendor_count],
          backgroundColor: "#2979ff"
        },
        {
          type: "line",
          label: "Fraud Risk (%)",
          data: [summary.fraud_risk_score, summary.fraud_risk_score, summary.fraud_risk_score, summary.fraud_risk_score],
          borderColor: "#ff6b6b",
          fill: false,
          tension: 0.25
        }
      ]
    },
    options: {
      responsive: true,
      scales: { y: { beginAtZero: true } }
    }
  });
}

async function postForm(url, sameForm) {
  const fd = new FormData(sameForm);
  const res = await fetch(url, { method: "POST", body: fd });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.error || `Request failed: ${res.status}`);
  }
  if (url.includes("/export/")) return res; // file download
  return res.json();
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  statusEl.textContent = "Analyzing…";
  try {
    const data = await postForm("/analyze", form);
    statusEl.textContent = "Done.";
    resultsEl.classList.remove("hidden");

    const s = data.summary;
    totalRowsEl.textContent = s.total_rows;
    dupEl.textContent = s.duplicate_count;
    outEl.textContent = s.outlier_count;
    simEl.textContent = s.similar_vendor_count;
    setGauge(s.fraud_risk_score);

    colVendorEl.textContent = s.detected_columns.vendor || "-";
    colAmountEl.textContent = s.detected_columns.amount || "-";
    colInvoiceEl.textContent = s.detected_columns.invoice || "-";

    unmatchedInvEl.textContent = s.reconciliation.unmatched_invoices || 0;
    unmatchedPayEl.textContent = s.reconciliation.unmatched_payments || 0;

    buildTable(tables.duplicates.el, data.tables.duplicates);
    buildTable(tables.outliers.el, data.tables.outliers);
    // similar vendors already uniform keys
    buildTable(tables.similarVendors.el, data.tables.similar_vendors);
    buildTable(tables.unmatchedInvoices.el, data.tables.unmatched_invoices);
    buildTable(tables.unmatchedPayments.el, data.tables.unmatched_payments);

    renderCharts(s);
  } catch (err) {
    statusEl.textContent = err.message;
  }
});

// Exports
document.getElementById("exportExcel").addEventListener("click", async () => {
  try {
    const res = await postForm("/export/excel", form);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = "audit_report.xlsx"; a.click();
    URL.revokeObjectURL(url);
  } catch (e) {
    statusEl.textContent = e.message;
  }
});

document.getElementById("exportPDF").addEventListener("click", async () => {
  try {
    const res = await postForm("/export/pdf", form);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = "audit_report.pdf"; a.click();
    URL.revokeObjectURL(url);
  } catch (e) {
    statusEl.textContent = e.message;
  }
});
