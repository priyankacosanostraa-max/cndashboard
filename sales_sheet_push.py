# -*- coding: utf-8 -*-
"""
sales_sheet_push.py  -  "Push to Google Sheet" for the Repeat Orders > Transactions export.

What it does
  * The browser builds the SAME rows as "Export Excel" (all 31 columns) and sends them here in chunks.
  * Every export column is written into the Sales-tab column that has the SAME HEADER NAME
    (order of columns does not matter, so Total Sold etc. land in the right place).
  * Never written: Column A, the formula columns right after "Offline Sold" (default 2 columns),
    and any export column whose header is not in the sheet (reported back to the user).
  * Dates are written as real dates (no text / locale problems), Discount % as a real percentage.
  * After the last chunk: AT is rebuilt from Dispatch Date as an open-ended month-year
    array formula (Apr-26, Nov-26). It has no legacy row cutoff or day/month swap.
  * Leftover data rows are cleared; other array-formula spill ranges are preserved.
    Ordinary formulas are filled down and date / percent formats are applied.

Environment variables (Railway)
  GOOGLE_SERVICE_ACCOUNT_JSON   full service-account JSON (or the same JSON base64-encoded)
  SALES_SHEET_ID                15x73jlPCyunnbX3_ZtZyVmiJuyapp0gWrrTyp-TYEgQ
  SALES_TAB_NAME                (optional) default "Sales"
  SALES_FORMULA_AFTER_HEADER    (optional) default "Offline Sold"
  SALES_FORMULA_COLS            (optional) default 2  -> number of formula columns after that header
  SALES_SKIP_HEADERS            (optional) default "Row Type,Month-Year"

pip: google-auth  (requests is already used by app.py)
"""
import os
import re
import json
import time
import base64
import threading
from datetime import date
from urllib.parse import quote

from flask import request, jsonify, session
from werkzeug.security import check_password_hash

SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
_LOCK = threading.Lock()
_SESS = {"s": None}
_PUSH_PASSWORD_HASH = 'scrypt:32768:8:1$1OpuERQR2alLNiWA$36b66545b8ca05e65117fcd04cc5754c8011df2c09e6bb67121486d65ba7e1fc58ae2b66911c064304a89f8105d2984dbc58c924fb854121246ee46defd4d999'
_MONTH_COL = 45  # AT, zero-based; dedicated month-year output requested by the user.


# ───────────────────────── helpers ─────────────────────────
def norm(h):
    return re.sub(r"\s+", " ", str(h or "").replace("\u00a0", " ").replace("\u2011", "-")).strip().lower()


def col_letter(i):
    """0-based column index -> A, B, ... Z, AA ..."""
    s, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _a1(tab, rng):
    return "'%s'!%s" % (tab.replace("'", "''"), rng)


def _cfg():
    skip = os.environ.get("SALES_SKIP_HEADERS") or "Row Type,Month-Year"
    return {
        "sheet_id": (os.environ.get("SALES_SHEET_ID") or "").strip(),
        "tab": (os.environ.get("SALES_TAB_NAME") or "Sales").strip(),
        "after": (os.environ.get("SALES_FORMULA_AFTER_HEADER") or "Offline Sold").strip(),
        "nform": int(os.environ.get("SALES_FORMULA_COLS") or 2),
        "skip": {norm(x) for x in skip.split(",") if x.strip()},
    }


def _session_obj():
    if _SESS["s"] is None:
        raw = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
        if not raw:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is not set on the server")
        if not raw.startswith("{"):
            raw = base64.b64decode(raw).decode("utf-8")
        info = json.loads(raw)
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        _SESS["s"] = AuthorizedSession(creds)
    return _SESS["s"]


def _api(method, url, **kw):
    """Google Sheets REST call with retry on rate limit / transient errors."""
    last = None
    for attempt in range(6):
        r = _session_obj().request(method, url, timeout=120, **kw)
        if r.status_code in (429, 500, 502, 503, 504):
            last = r
            time.sleep(min(2 ** attempt, 30))
            continue
        if r.status_code >= 300:
            try:
                msg = r.json().get("error", {}).get("message", r.text)
            except Exception:
                msg = r.text
            raise RuntimeError("Google Sheets API %s: %s" % (r.status_code, msg))
        return r.json() if r.text else {}
    raise RuntimeError("Google Sheets API busy (%s). Try again in a minute." % (last.status_code if last is not None else "?"))


# ───────────────────────── value conversion ─────────────────────────
def _to_serial(v):
    if v is None or v == "":
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    s = str(v).strip()
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = (int(x) for x in m.groups())
    else:
        m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})", s)
        if not m:
            return s
        d, mo, y = (int(x) for x in m.groups())
    try:
        return (date(y, mo, d) - date(1899, 12, 30)).days
    except ValueError:
        return s


def _to_pct(v):
    if v is None or v == "":
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return round(v / 100.0, 6)
    s = str(v).strip().replace("%", "")
    try:
        return round(float(s) / 100.0, 6)
    except ValueError:
        return str(v)


def _plain(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v != v:      # NaN
        return ""
    return v


_DATE_H = {"dispatch date", "launch date"}
_PCT_H = {"discount %"}


def _converter(header):
    n = norm(header)
    if n in _DATE_H:
        return _to_serial
    if n in _PCT_H:
        return _to_pct
    return _plain


# ───────────────────────── sheet access ─────────────────────────
def _sheet_meta(cfg):
    j = _api("GET", "%s/%s" % (SHEETS, cfg["sheet_id"]), params={"fields": "sheets.properties"})
    for sh in j.get("sheets", []):
        p = sh.get("properties", {})
        if p.get("title") == cfg["tab"]:
            g = p.get("gridProperties", {})
            return {"sheetId": p["sheetId"], "rows": g.get("rowCount", 1000), "cols": g.get("columnCount", 26)}
    raise RuntimeError("Tab '%s' not found in the Google Sheet" % cfg["tab"])


def _read_headers(cfg):
    rng = quote(_a1(cfg["tab"], "1:1"), safe="")
    j = _api("GET", "%s/%s/values/%s" % (SHEETS, cfg["sheet_id"], rng))
    vals = j.get("values") or [[]]
    return [str(x) for x in vals[0]]


def build_mapping(export_headers, sheet_headers, cfg):
    """Returns (mapping, unmapped, formula_cols). mapping = [(export_idx, sheet_col_idx, header)]."""
    nh = [norm(h) for h in sheet_headers]
    if len(nh) <= _MONTH_COL or nh[_MONTH_COL] not in {"month", "month-year", "month year"}:
        raise RuntimeError("Expected the month/month-year header in AT1; no data was written.")
    after = norm(cfg["after"])
    if after not in nh:
        raise RuntimeError("Header '%s' not found in row 1 of the Sales tab" % cfg["after"])
    after_idx = nh.index(after)
    form_cols = list(range(after_idx + 1, after_idx + 1 + cfg["nform"]))
    mapping, unmapped, used = [], [], set()
    for ei, h in enumerate(export_headers):
        n = norm(h)
        if n in cfg["skip"]:
            continue
        if n not in nh:
            unmapped.append(h)
            continue
        si = nh.index(n)                       # first column carrying that header
        if si in form_cols or si in (0, _MONTH_COL) or si in used:
            unmapped.append(h)
            continue
        used.add(si)
        mapping.append((ei, si, h))
    mapped_names = {norm(h) for _, _, h in mapping}
    for req in ("dispatch date", "sku"):
        if req not in mapped_names:
            raise RuntimeError("Required column '%s' could not be matched with the Sales tab header row" % req)
    return mapping, unmapped, form_cols


def _month_formula_requests(sheet_id, dispatch_col):
    """Replace the old AT spill and any blocking values, preserving cell formatting.

    Dispatch Date is already written as a numeric Sheets date by _to_serial.
    TEXT returns the existing English mmm-yy display in the sheet's en_GB locale.
    An open-ended range also covers future grid expansion and leaves blank dates blank.
    """
    date_range = "%s2:%s" % (col_letter(dispatch_col), col_letter(dispatch_col))
    formula = '=ARRAYFORMULA(IF(%s="","",IFERROR(TEXT(%s,"mmm-yy"),"CHECK")))' % (date_range, date_range)
    column_range = {"sheetId": sheet_id, "startRowIndex": 1,
                    "startColumnIndex": _MONTH_COL, "endColumnIndex": _MONTH_COL + 1}
    return [
        {"updateCells": {"range": column_range, "fields": "userEnteredValue"}},
        {"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": 1, "columnIndex": _MONTH_COL},
            "rows": [{"values": [{"userEnteredValue": {"formulaValue": formula}}]}],
            "fields": "userEnteredValue"}},
    ]


# ───────────────────────── one chunk ─────────────────────────
def push_chunk(export_headers, rows, offset, total, first, last):
    cfg = _cfg()
    if not cfg["sheet_id"]:
        raise RuntimeError("SALES_SHEET_ID is not set on the server")
    sid = cfg["sheet_id"]
    tab = cfg["tab"]
    meta = _sheet_meta(cfg)
    sheet_headers = _read_headers(cfg)
    mapping, unmapped, form_cols = build_mapping(export_headers, sheet_headers, cfg)

    # 1) make sure the grid is long enough (first chunk only)
    if first and meta["rows"] < total + 2:
        _api("POST", "%s/%s:batchUpdate" % (SHEETS, sid), json={"requests": [{
            "updateSheetProperties": {
                "properties": {"sheetId": meta["sheetId"], "gridProperties": {"rowCount": total + 50}},
                "fields": "gridProperties.rowCount"}}]})
        meta["rows"] = total + 50

    # 2) write this chunk, column by column (one API call for all columns)
    n = len(rows)
    r0, r1 = offset + 2, offset + 1 + n
    data = []
    for ei, si, h in mapping:
        conv = _converter(h)
        L = col_letter(si)
        data.append({
            "range": _a1(tab, "%s%d:%s%d" % (L, r0, L, r1)),
            "majorDimension": "COLUMNS",
            "values": [[conv(r[ei]) for r in rows]],
        })
    if n:
        _api("POST", "%s/%s/values:batchUpdate" % (SHEETS, sid),
             json={"valueInputOption": "RAW", "data": data})

    result = {"ok": True, "written": n, "offset": offset, "unmapped": unmapped,
              "mapped": len(mapping), "warnings": []}
    if not last:
        return result

    # 3) LAST chunk: clean-up, formulas, formats
    # 3b) fill formulas down for rows that did not exist before (template = row 2)
    f_first, f_last = col_letter(form_cols[0]), col_letter(form_cols[-1])
    existing = _api("GET", "%s/%s/values/%s" % (SHEETS, sid, quote(_a1(tab, "%s2:%s" % (f_first, f_first)), safe="")))
    old_n = len(existing.get("values") or [])                       # filled rows (from row 2) in 1st formula col
    tmpl = _api("GET", "%s/%s/values/%s" % (SHEETS, sid, quote(_a1(tab, "%s2:%s2" % (f_first, f_last)), safe="")),
                params={"valueRenderOption": "FORMULA"})
    trow = (tmpl.get("values") or [[]])[0]
    # Do not clear a portion of an array spill (Google Sheets rejects that).
    # AT is rebuilt atomically below; other array formulas remain untouched.
    array_cols = {c for k, c in enumerate(form_cols)
                  if k < len(trow) and "ARRAYFORMULA" in str(trow[k]).upper()}
    clear_cols = [si for _, si, _ in mapping] + [
        c for c in form_cols if c != _MONTH_COL and c not in array_cols]
    _api("POST", "%s/%s/values:batchClear" % (SHEETS, sid), json={"ranges": [
        _a1(tab, "%s%d:%s" % (col_letter(c), total + 2, col_letter(c))) for c in clear_cols]})

    dispatch_col = next(si for _, si, h in mapping if norm(h) == "dispatch date")
    reqs = _month_formula_requests(meta["sheetId"], dispatch_col)
    if total > old_n:
        for k, c in enumerate(form_cols):
            if c == _MONTH_COL:
                continue
            f = trow[k] if k < len(trow) else ""
            if not (isinstance(f, str) and f.startswith("=")):
                result["warnings"].append("Formula column %s has no formula in row 2 - not filled down." % col_letter(c))
                continue
            if "ARRAYFORMULA" in f.upper():
                continue            # array formulas fill themselves
            reqs.append({"copyPaste": {
                "source": {"sheetId": meta["sheetId"], "startRowIndex": 1, "endRowIndex": 2,
                           "startColumnIndex": c, "endColumnIndex": c + 1},
                "destination": {"sheetId": meta["sheetId"], "startRowIndex": max(old_n + 1, 2),
                                "endRowIndex": total + 1, "startColumnIndex": c, "endColumnIndex": c + 1},
                "pasteType": "PASTE_FORMULA"}})
    # 3c) number formats
    for _, si, h in mapping:
        nm = norm(h)
        fmt = None
        if nm in _DATE_H:
            fmt = {"type": "DATE", "pattern": "dd/mm/yyyy"}
        elif nm in _PCT_H:
            fmt = {"type": "PERCENT", "pattern": "0.0%"}
        if fmt:
            reqs.append({"repeatCell": {
                "range": {"sheetId": meta["sheetId"], "startRowIndex": 1, "endRowIndex": total + 1,
                          "startColumnIndex": si, "endColumnIndex": si + 1},
                "cell": {"userEnteredFormat": {"numberFormat": fmt}},
                "fields": "userEnteredFormat.numberFormat"}})
    if reqs:
        _api("POST", "%s/%s:batchUpdate" % (SHEETS, sid), json={"requests": reqs})
    result["total"] = total
    result["old_rows"] = old_n
    return result


def _push_password_ok(value):
    # Store a salted hash, never the password, in source/configuration.
    expected = os.environ.get("SALES_PUSH_PASSWORD_HASH") or _PUSH_PASSWORD_HASH
    return isinstance(value, str) and bool(value) and check_password_hash(expected, value)


# ───────────────────────── Flask endpoint ─────────────────────────
def register(app):
    @app.route("/api/verify-sales-push-password", methods=["POST"])
    def verify_sales_push_password():
        if session.get("role") != "admin":
            return jsonify({"error": "admin only"}), 403
        d = request.get_json(silent=True) or {}
        if not isinstance(d, dict) or not _push_password_ok(d.get("push_password")):
            return jsonify({"error": "Incorrect sheet-push password."}), 403
        return jsonify({"ok": True})

    @app.route("/api/push-sales-sheet", methods=["POST"])
    def api_push_sales_sheet():
        # admin only (the global guard already requires a login session for /api/*)
        if session.get("role") != "admin":
            return jsonify({"error": "admin only"}), 403
        d = request.get_json(silent=True) or {}
        if not isinstance(d, dict) or not _push_password_ok(d.get("push_password")):
            return jsonify({"error": "Incorrect sheet-push password."}), 403
        headers = d.get("headers") or []
        rows = d.get("rows") or []
        try:
            offset = int(d.get("offset") or 0)
            total = int(d.get("total") or 0)
        except (TypeError, ValueError):
            return jsonify({"error": "bad offset/total"}), 400
        if not headers or total <= 0:
            return jsonify({"error": "no data"}), 400
        if any(len(r) != len(headers) for r in rows):
            return jsonify({"error": "row/header length mismatch"}), 400
        with _LOCK:
            try:
                res = push_chunk(headers, rows, offset, total, bool(d.get("first")), bool(d.get("last")))
            except Exception as e:                      # noqa: BLE001 - message goes back to the user
                import traceback
                traceback.print_exc()
                return jsonify({"error": str(e)}), 500
        return jsonify(res)
