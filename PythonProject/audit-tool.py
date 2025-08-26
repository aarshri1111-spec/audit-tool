from flask import Flask, request, jsonify, render_template, send_file, redirect, url_for
from flask_cors import CORS
import pandas as pd
import numpy as np
from fuzzywuzzy import fuzz
import json
import os
import io
from fpdf import FPDF
from datetime import datetime

app = Flask(__name__, static_url_path="/static", static_folder="static", template_folder="templates")
CORS(app)

CLIENTS_FILE = "clients.json"
MASTER_PASSWORD = "admin123"  # change for production

# ---------- Client storage helpers ----------
def ensure_clients_file():
    if not os.path.exists(CLIENTS_FILE):
        with open(CLIENTS_FILE, "w", encoding="utf-8") as f:
            json.dump({"clients": {"demo-client": "test1234"}}, f, indent=2)

def load_clients_dict():
    ensure_clients_file()
    with open(CLIENTS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("clients", {})

def save_clients_dict(clients):
    with open(CLIENTS_FILE, "w", encoding="utf-8") as f:
        json.dump({"clients": clients}, f, indent=2)

def validate_api_key(k):
    clients = load_clients_dict()
    return k in clients.values()

# ---------- Column detection ----------
def detect_col(df, candidates):
    cols = [c for c in df.columns]
    lower_map = {c.lower(): c for c in cols}
    for cand in candidates:
        for c in cols:
            if cand == c:
                return c
        # fallback case-insensitive contains
        for low, orig in lower_map.items():
            if cand in low:
                return orig
    return None

def coerce_amount(series):
    # handle commas, currency symbols; coerce to numeric
    return pd.to_numeric(series.astype(str).str.replace(r"[^\d\.\-]", "", regex=True), errors="coerce")

# ---------- Core analysis ----------
def analyze_dataset(primary_df, secondary_df=None):
    df = primary_df.copy()

    # detect columns with broad synonyms
    vendor_col  = detect_col(df, ["vendor", "supplier", "payee", "vendor name", "supplier name"])
    amount_col  = detect_col(df, ["amount", "amt", "value", "net", "total", "debit", "credit"])
    invoice_col = detect_col(df, ["invoice", "invoice no", "invoice number", "inv", "bill", "bill no"])

    if vendor_col is None or amount_col is None:
        raise ValueError("Could not detect required columns. Please include columns for Vendor and Amount.")

    # normalize amounts
    df[amount_col] = coerce_amount(df[amount_col])
    df = df.dropna(subset=[amount_col])

    # Duplicates (exact duplicates on invoice+amount+vendor if available)
    dedup_subset = [c for c in [invoice_col, amount_col, vendor_col] if c is not None]
    if len(dedup_subset) == 0:
        # fallback to entire row duplicates
        duplicates_df = df[df.duplicated(keep=False)]
    else:
        duplicates_df = df[df.duplicated(subset=dedup_subset, keep=False)]

    # Outliers via IQR (robust)
    q1 = df[amount_col].quantile(0.25)
    q3 = df[amount_col].quantile(0.75)
    iqr = q3 - q1
    if pd.isna(iqr) or iqr == 0:
        outliers_df = pd.DataFrame(columns=df.columns)
    else:
        lower = q1 - 1.5 * iqr
        upper = q3 + 1.5 * iqr
        outliers_df = df[(df[amount_col] < lower) | (df[amount_col] > upper)]

    # Similar vendor names (fuzzy)
    similar_pairs = []
    if vendor_col is not None:
        vendors = pd.Series(df[vendor_col].dropna().astype(str).unique())
        vendors = vendors[vendors.str.len() > 0]
        vlist = vendors.tolist()
        for i in range(len(vlist)):
            for j in range(i + 1, len(vlist)):
                s = fuzz.ratio(vlist[i], vlist[j])
                if s >= 87:  # fairly strict to reduce false positives
                    similar_pairs.append({"vendor1": vlist[i], "vendor2": vlist[j], "similarity": int(s)})

    # Cross-dataset reconciliation (if secondary provided)
    unmatched_invoices = pd.DataFrame()
    unmatched_payments = pd.DataFrame()
    recon_summary = {"unmatched_invoices": 0, "unmatched_payments": 0}
    if secondary_df is not None:
        df2 = secondary_df.copy()
        inv2 = detect_col(df2, ["invoice", "invoice no", "invoice number", "inv", "bill", "bill no"])
        amt2 = detect_col(df2, ["amount", "amt", "value", "net", "total", "debit", "credit"])
        vend2 = detect_col(df2, ["vendor", "supplier", "payee", "vendor name", "supplier name"])
        if inv2 is None or amt2 is None:
            # if cannot reconcile, we just skip
            pass
        else:
            df2[amt2] = coerce_amount(df2[amt2])
            # match by invoice number primarily; if missing, fallback to amount+vendor heuristic
            if invoice_col is not None and inv2 is not None:
                left = df[[invoice_col, amount_col, vendor_col]].copy()
                right = df2[[inv2, amt2, vend2]].copy()
                left.columns = ["invoice", "amount", "vendor"]
                right.columns = ["invoice", "amount", "vendor"]

                # exact match by invoice
                merged = left.merge(right, on="invoice", how="left", suffixes=("_left", "_right"))
                unmatched_invoices = merged[merged["amount_right"].isna()]
                recon_summary["unmatched_invoices"] = len(unmatched_invoices)

                # payments with no corresponding invoice
                r_merged = right.merge(left, on="invoice", how="left", suffixes=("_right", "_left"))
                unmatched_payments = r_merged[r_merged["amount_left"].isna()]
                recon_summary["unmatched_payments"] = len(unmatched_payments)
            else:
                # heuristic fallback: compare by amount & vendor
                left = df[[amount_col, vendor_col]].copy()
                right = df2[[amt2, vend2]].copy()
                left.columns = ["amount", "vendor"]
                right.columns = ["amount", "vendor"]

                merged = left.merge(right, on=["amount", "vendor"], how="left", suffixes=("_left", "_right"))
                unmatched_invoices = merged[merged["vendor_right"].isna()]
                recon_summary["unmatched_invoices"] = len(unmatched_invoices)

                r_merged = right.merge(left, on=["amount", "vendor"], how="left", suffixes=("_right", "_left"))
                unmatched_payments = r_merged[r_merged["vendor_left"].isna()]
                recon_summary["unmatched_payments"] = len(unmatched_payments)

    # Fraud Risk Score (weighted)
    dup_w = 0.45
    out_w = 0.35
    sim_w = 0.20
    n = max(len(df), 1)
    norm_dup = min(len(duplicates_df) / n, 1.0)
    norm_out = min(len(outliers_df) / n, 1.0)
    norm_sim = min(len(similar_pairs) / max(len(pd.Series(df[vendor_col]).dropna().unique()), 1), 1.0) if vendor_col else 0
    fraud_risk_score = int(round((norm_dup * dup_w + norm_out * out_w + norm_sim * sim_w) * 100))

    detected_cols = {
        "vendor": vendor_col,
        "amount": amount_col,
        "invoice": invoice_col
    }

    summary = {
        "total_rows": int(len(df)),
        "duplicate_count": int(len(duplicates_df)),
        "outlier_count": int(len(outliers_df)),
        "similar_vendor_count": int(len(similar_pairs)),
        "fraud_risk_score": int(fraud_risk_score),
        "detected_columns": detected_cols,
        "reconciliation": recon_summary
    }

    tables = {
        "duplicates": duplicates_df.head(200).to_dict(orient="records"),
        "outliers": outliers_df.head(200).to_dict(orient="records"),
        "similar_vendors": similar_pairs[:200],
        "unmatched_invoices": unmatched_invoices.head(200).to_dict(orient="records"),
        "unmatched_payments": unmatched_payments.head(200).to_dict(orient="records"),
    }

    return {"summary": summary, "tables": tables}

# ---------- File loading ----------
def load_dataframe_from_file(f):
    fname = (f.filename or "").lower()
    if fname.endswith(".csv"):
        return pd.read_csv(f)
    elif fname.endswith(".xlsx") or fname.endswith(".xls"):
        return pd.read_excel(f)
    else:
        raise ValueError("Unsupported file format. Please upload CSV or Excel.")

# ---------- Exports ----------
def build_excel_bytes(result):
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="xlsxwriter") as writer:
        # Summary sheet
        s = result["summary"]
        summary_df = pd.DataFrame([{
            "Total Rows": s["total_rows"],
            "Duplicate Rows": s["duplicate_count"],
            "Outlier Rows": s["outlier_count"],
            "Similar Vendors": s["similar_vendor_count"],
            "Fraud Risk Score (%)": s["fraud_risk_score"],
            "Unmatched Invoices": s["reconciliation"]["unmatched_invoices"],
            "Unmatched Payments": s["reconciliation"]["unmatched_payments"],
            "Vendor Column": s["detected_columns"]["vendor"],
            "Amount Column": s["detected_columns"]["amount"],
            "Invoice Column": s["detected_columns"]["invoice"],
        }])
        summary_df.to_excel(writer, sheet_name="Summary", index=False)

        # Tables
        pd.DataFrame(result["tables"]["duplicates"]).to_excel(writer, sheet_name="Duplicates", index=False)
        pd.DataFrame(result["tables"]["outliers"]).to_excel(writer, sheet_name="Outliers", index=False)
        pd.DataFrame(result["tables"]["similar_vendors"]).to_excel(writer, sheet_name="SimilarVendors", index=False)
        pd.DataFrame(result["tables"]["unmatched_invoices"]).to_excel(writer, sheet_name="UnmatchedInvoices", index=False)
        pd.DataFrame(result["tables"]["unmatched_payments"]).to_excel(writer, sheet_name="UnmatchedPayments", index=False)
    output.seek(0)
    return output

def build_pdf_bytes(result, client_name="Client"):
    s = result["summary"]
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Arial", "B", 16)
    pdf.cell(0, 10, "AuditPro - Audit & Fraud Risk Report", ln=True)
    pdf.set_font("Arial", "", 12)
    pdf.cell(0, 8, f"Client: {client_name}", ln=True)
    pdf.cell(0, 8, f"Generated: {now}", ln=True)
    pdf.ln(5)

    pdf.set_font("Arial", "B", 14)
    pdf.cell(0, 10, "Summary", ln=True)
    pdf.set_font("Arial", "", 12)
    lines = [
        f"Total Rows: {s['total_rows']}",
        f"Duplicate Rows: {s['duplicate_count']}",
        f"Outlier Rows: {s['outlier_count']}",
        f"Similar Vendors: {s['similar_vendor_count']}",
        f"Fraud Risk Score: {s['fraud_risk_score']}%",
        f"Unmatched Invoices: {s['reconciliation']['unmatched_invoices']}",
        f"Unmatched Payments: {s['reconciliation']['unmatched_payments']}",
        f"Detected Columns - Vendor: {s['detected_columns']['vendor']}, Amount: {s['detected_columns']['amount']}, Invoice: {s['detected_columns']['invoice']}",
    ]
    for ln in lines:
        pdf.cell(0, 8, ln, ln=True)

    # Add top 10 duplicates
    def add_table(title, rows, want_cols=None, max_rows=10):
        pdf.ln(5)
        pdf.set_font("Arial", "B", 13)
        pdf.cell(0, 8, title, ln=True)
        pdf.set_font("Arial", "", 11)
        rows = rows[:max_rows]
        if not rows:
            pdf.cell(0, 8, "None", ln=True)
            return
        # simple key: value lines
        for i, r in enumerate(rows, 1):
            if want_cols:
                pr = {k: r.get(k) for k in want_cols if k in r}
            else:
                pr = r
            pdf.multi_cell(0, 6, f"{i}. {json.dumps(pr, ensure_ascii=False)}")

    add_table("Top Duplicates", result["tables"]["duplicates"])
    add_table("Top Outliers", result["tables"]["outliers"])
    add_table("Similar Vendor Pairs", result["tables"]["similar_vendors"])
    add_table("Unmatched Invoices", result["tables"]["unmatched_invoices"])
    add_table("Unmatched Payments", result["tables"]["unmatched_payments"])

    out = io.BytesIO()
    pdf.output(out)
    out.seek(0)
    return out

# ---------- Routes ----------
@app.route("/")
def home():
    return render_template("index.html")

@app.route("/admin", methods=["GET", "POST"])
def admin():
    password = request.args.get("password", "")
    if password != MASTER_PASSWORD:
        return "<h2>Unauthorized (invalid admin password)</h2>", 401

    clients = load_clients_dict()
    message = ""
    if request.method == "POST":
        name = request.form.get("client_name", "").strip()
        key = request.form.get("api_key", "").strip()
        if name and key:
            clients[name] = key
            save_clients_dict(clients)
            message = f"Added/Updated client '{name}'."
        elif name and not key:
            # auto generate simple key
            gen = f"{name.replace(' ', '').lower()}-{str(len(clients)+1).zfill(4)}"
            clients[name] = gen
            save_clients_dict(clients)
            message = f"Generated key for '{name}': {gen}"

    return render_template("admin.html", clients=clients, message=message)

@app.route("/analyze", methods=["POST"])
def analyze():
    api_key = request.form.get("api_key", "")
    if not validate_api_key(api_key):
        return jsonify({"error": "Invalid API Key"}), 403

    if "file" not in request.files:
        return jsonify({"error": "No primary file uploaded"}), 400
    file1 = request.files["file"]

    file2 = request.files.get("file2")  # optional for reconciliation

    try:
        df1 = load_dataframe_from_file(file1)
        df2 = load_dataframe_from_file(file2) if (file2 and file2.filename) else None
        result = analyze_dataset(df1, df2)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/export/excel", methods=["POST"])
def export_excel():
    api_key = request.form.get("api_key", "")
    if not validate_api_key(api_key):
        return jsonify({"error": "Invalid API Key"}), 403
    if "file" not in request.files:
        return jsonify({"error": "No primary file uploaded"}), 400
    file1 = request.files["file"]
    file2 = request.files.get("file2")

    try:
        df1 = load_dataframe_from_file(file1)
        df2 = load_dataframe_from_file(file2) if (file2 and file2.filename) else None
        result = analyze_dataset(df1, df2)
        output = build_excel_bytes(result)
        return send_file(output, as_attachment=True, download_name="audit_report.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/export/pdf", methods=["POST"])
def export_pdf():
    api_key = request.form.get("api_key", "")
    client_name = request.form.get("client_name", "Client")
    if not validate_api_key(api_key):
        return jsonify({"error": "Invalid API Key"}), 403
    if "file" not in request.files:
        return jsonify({"error": "No primary file uploaded"}), 400
    file1 = request.files["file"]
    file2 = request.files.get("file2")

    try:
        df1 = load_dataframe_from_file(file1)
        df2 = load_dataframe_from_file(file2) if (file2 and file2.filename) else None
        result = analyze_dataset(df1, df2)
        output = build_pdf_bytes(result, client_name)
        return send_file(output, as_attachment=True, download_name="audit_report.pdf", mimetype="application/pdf")
    except Exception as e:
        return jsonify({"error": str(e)}), 400

if __name__ == "__main__":
    app.run(debug=True)
