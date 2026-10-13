"""
AEON Device Management — Laptops & SIM Card tracker.

Env vars:
  DATABASE_URL   required, e.g. postgresql://root:pwd@host:5432/zeabur
  PORT           optional, default 8080
  ADMIN_PASSWORD gates the /config page (DB connection settings — separate from accounts below)
  SYNC_TOKEN     shared secret for POST /api/device-management/sync (Power Automate)
  BOOTSTRAP_ADMIN_EMAIL     seeds one admin account on first run (default itdept@aeondelightasia.com)
  BOOTSTRAP_ADMIN_PASSWORD  password for that seeded account — required for the seed to happen
  EMBEDDED_IN_IFRAME        set truthy when embedded in OneView's iframe — needed for the
                            session cookie (login, DB config) to survive third-party framing
  SSO_TENANT_ID / SSO_CLIENT_ID / SSO_CLIENT_SECRET   Microsoft Entra ID sign-in (all three turn it on)
  SSO_REDIRECT_URI          optional, default <host>/api/auth/sso/callback
  PASSWORD_LOGIN            "0" to allow Microsoft sign-in only (needs SSO configured)
"""
import json
import os
import logging
from datetime import datetime, timezone

from flask import Flask, render_template, jsonify, request, session, redirect, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import db as dbmod          # engine-aware connection layer (db.py)
import accounts as acctmod   # app-level accounts + business-unit permission control
import sso as ssomod         # Microsoft Entra ID sign-in (db.py)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET", "dev-secret-change-me")
# Zeabur terminates TLS and proxies to us over plain HTTP, setting X-Forwarded-Proto.
# Without this, request.url_root (used to build the SSO redirect_uri) comes back
# "http://..." even though the real request was https — Entra's equivalent of
# Express's app.set("trust proxy", true).
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# When embedded inside OneView's iframe (aeon-oneview.zeabur.app), browsers
# treat this app as a third-party site and block the session cookie unless
# SameSite=None + Secure are set. Default OFF so local http://localhost dev
# keeps working. Zeabur prod: set EMBEDDED_IN_IFRAME=1 in Variables.
_iframe_flag = (os.environ.get("EMBEDDED_IN_IFRAME") or "").strip().lower()
_IN_IFRAME = _iframe_flag in ("1", "true", "yes", "on", "y", "t")
if _IN_IFRAME:
    app.config["SESSION_COOKIE_SAMESITE"] = "None"
    app.config["SESSION_COOKIE_SECURE"]   = True
    log.info("Session cookies: SameSite=None; Secure; Partitioned (iframe-embed mode)")
else:
    log.info(f"Session cookies: default SameSite=Lax (EMBEDDED_IN_IFRAME={_iframe_flag!r})")

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin")
SYNC_TOKEN     = os.environ.get("SYNC_TOKEN", "")
# Password sign-in can only be switched off once Microsoft sign-in works, so nobody is locked out.
PASSWORD_LOGIN = os.environ.get("PASSWORD_LOGIN") != "0" or not ssomod.enabled()
FRAME_ANCESTORS = "'self' https://aeon-oneview.zeabur.app http://localhost:8090 " + os.environ.get("FRAME_ANCESTORS", "")

query = dbmod.query


@app.after_request
def _security_headers(resp):
    # Allow OneView (and local OneView dev) to embed us; nobody else.
    resp.headers["Content-Security-Policy"] = f"frame-ancestors {FRAME_ANCESTORS.strip()}"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    # Internal system — keep it out of search engines.
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    # Flask has no native "Partitioned" cookie attribute (CHIPS); append it to our
    # own session cookie so it still works when embedded under OneView's iframe
    # with third-party cookies blocked. Harmless outside an iframe.
    if _IN_IFRAME:
        cookie_name = app.config.get("SESSION_COOKIE_NAME", "session")
        new_values = []
        for value in resp.headers.getlist("Set-Cookie"):
            if value.startswith(cookie_name + "=") and "Partitioned" not in value:
                value += "; Partitioned"
            new_values.append(value)
        if new_values:
            del resp.headers["Set-Cookie"]
            for value in new_values:
                resp.headers.add("Set-Cookie", value)
    return resp


# ── Site derivation (must mirror device_management.js categoryToSite/simSite,
#    so server-side filtering matches what the site pills already show) ─────

_SITE_ALIASES = {"MC6": "BO"}   # SIM "MC6" == laptop "BO" (same site, different code)


def _laptop_site(category):
    if not category:
        return None
    cat = str(category).strip()
    if cat == "ADG-HK-BO":
        return "BO"
    if cat.startswith("ADG-HK-Site-"):
        return cat[len("ADG-HK-Site-"):]
    if cat.startswith("ADG-HK-"):
        return cat[len("ADG-HK-"):]
    return cat


def _sim_site(contract_site):
    if not contract_site:
        return None
    s = str(contract_site).strip()
    return _SITE_ALIASES.get(s, s)


# ── Device Management (read) ────────────────────────────────────────

def fetch_device_management(allowed_sites=None):
    """allowed_sites=None means unrestricted (admin). Otherwise only rows
    whose derived site is in that set are returned — enforced here, not just
    hidden client-side, so a scoped account can't read other sites via the API."""
    laptops = query("""
        SELECT serial_number, device_name, unique_device, enrollment_date,
               manufacturer, model, category, primary_user_upn,
               primary_user_display_name, device_per_user, remarks, status
        FROM laptops
        ORDER BY primary_user_display_name NULLS LAST, serial_number
    """)
    # `count_day_of_sim_contract_end` is computed live (contract_end_date - today)
    # so the "Days" column reflects current age without needing a re-import.
    sims = query("""
        SELECT sim_no, telcom, contract_site, contract_no, monthly_fee,
               sim_owner, contract_start_date, contract_end_date,
               site_contract,
               CASE
                   WHEN contract_end_date IS NULL THEN NULL
                   ELSE (contract_end_date - CURRENT_DATE)::INTEGER
               END AS count_day_of_sim_contract_end
        FROM sim_cards
        ORDER BY
            CASE WHEN contract_end_date IS NULL THEN 1 ELSE 0 END,
            contract_end_date ASC,
            sim_owner
    """)
    sync = query("SELECT last_synced, laptops_count, sims_count FROM device_mgmt_sync WHERE id=1", fetchone=True)

    def serialise(row):
        out = {}
        for k, v in row.items():
            if hasattr(v, "isoformat"):
                out[k] = v.isoformat()
            elif v is None:
                out[k] = None
            else:
                # Convert Decimal / other non-JSON-native types to string
                try:
                    json.dumps(v)
                    out[k] = v
                except (TypeError, ValueError):
                    out[k] = str(v)
        return out

    laptops = [serialise(r) for r in laptops]
    sims = [serialise(r) for r in sims]

    if allowed_sites is not None:
        laptops = [r for r in laptops if _laptop_site(r["category"]) in allowed_sites]
        sims = [r for r in sims if _sim_site(r["contract_site"]) in allowed_sites]

    return {
        "laptops":  laptops,
        "sims":     sims,
        "summary": {
            "total_laptops":   len(laptops),
            "spared_laptops":  sum(1 for r in laptops if (r["primary_user_display_name"] or "").strip().lower() in ("", "spare", "spared", "-")),
            "total_sims":      len(sims),
            "expiring_30d":    sum(1 for r in sims if r["count_day_of_sim_contract_end"] is not None and r["count_day_of_sim_contract_end"] <= 30),
        },
        "last_synced":   sync["last_synced"].isoformat() if sync and sync["last_synced"] else None,
    }


# ── Device Management (write helpers) ──────────────────────────────

def _write_devmgmt_to_db(laptops, sims):
    """Shared write path used by both /sync (PA push) and /upload (manual UI).
    Replaces all rows (TRUNCATE + INSERT). Returns (laptops_count, sims_count).
    Currently PostgreSQL-only — writes are not wired for MSSQL."""
    conn = dbmod.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE laptops")
            for r in laptops:
                cur.execute("""
                    INSERT INTO laptops (
                        serial_number, device_name, unique_device, enrollment_date,
                        manufacturer, model, category, primary_user_upn,
                        primary_user_display_name, device_per_user, remarks, status
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (serial_number) DO NOTHING
                """, (
                    r.get("serial_number") or r.get("Serial number") or r.get("Serial Number"),
                    r.get("device_name") or r.get("Device name") or r.get("Device Name"),
                    r.get("unique_device") or r.get("Unique Device"),
                    r.get("enrollment_date") or r.get("Enrollment Date"),
                    r.get("manufacturer") or r.get("Manufacturer"),
                    r.get("model") or r.get("Model"),
                    r.get("category") or r.get("Category"),
                    r.get("primary_user_upn") or r.get("Primary user UPN") or r.get("Primary User UPN"),
                    r.get("primary_user_display_name") or r.get("Primary user display name") or r.get("Primary User Display Name"),
                    r.get("device_per_user") or r.get("Device per user"),
                    r.get("remarks") or r.get("Remarks"),
                    r.get("status") or r.get("Status"),
                ))

            cur.execute("TRUNCATE sim_cards")
            for r in sims:
                cur.execute("""
                    INSERT INTO sim_cards (
                        sim_no, telcom, contract_site, contract_no, monthly_fee,
                        sim_owner, contract_start_date, contract_end_date,
                        site_contract, count_day_of_sim_contract_end
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (sim_no) DO NOTHING
                """, (
                    str(r.get("sim_no") or r.get("SIM No") or r.get("SIM no")),
                    r.get("telcom") or r.get("Telcom"),
                    r.get("contract_site") or r.get("Contract Site"),
                    str(r.get("contract_no") or r.get("Contract No") or ""),
                    r.get("monthly_fee") or r.get("Monthly Fee"),
                    r.get("sim_owner") or r.get("SIM Owner"),
                    r.get("contract_start_date") or r.get("Contract Start Date"),
                    r.get("contract_end_date") or r.get("Contract End Date"),
                    r.get("site_contract") or r.get("Site Contract"),
                    r.get("count_day_of_sim_contract_end") or r.get("Count Day of SIM Contract End"),
                ))

            cur.execute("""
                UPDATE device_mgmt_sync
                SET last_synced=NOW(), laptops_count=%s, sims_count=%s
                WHERE id=1
            """, (len(laptops), len(sims)))
        conn.commit()
        log.info(f"Device Management synced: {len(laptops)} laptops, {len(sims)} sims")
        return len(laptops), len(sims)
    except Exception:
        conn.rollback()
        raise
    finally:
        dbmod.putconn(conn)


def _parse_excel_devmgmt(file_stream):
    """Parse the uploaded .xlsx workbook and return (laptops_list, sims_list).
    Expects two named sheets: 'Laptop' and 'SIM'."""
    import datetime as _dt
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise RuntimeError("openpyxl not installed on server")

    wb = load_workbook(file_stream, read_only=True, data_only=True)
    if "Laptop" not in wb.sheetnames or "SIM" not in wb.sheetnames:
        raise ValueError(f"File must have 'Laptop' and 'SIM' sheets. Found: {wb.sheetnames}")

    def _val(v):
        if isinstance(v, (_dt.datetime, _dt.date)):
            return v.strftime("%Y-%m-%d")
        return v

    def _rows(sheet_name, wanted_headers=None):
        ws = wb[sheet_name]
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = rows[0]
        out = []
        for row in rows[1:]:
            if not row or len(row) < 2 or row[1] in (None, ""):   # skip rows without ID in col 2
                continue
            d = {}
            for i, v in enumerate(row):
                if i < len(headers) and headers[i]:
                    h = headers[i]
                    if wanted_headers is None or h in wanted_headers:
                        d[h] = _val(v)
            out.append(d)
        return out

    laptops = _rows("Laptop")  # all columns
    SIM_WANT = {"Telcom","SIM No","Contract Site","Contract No","Monthly Fee",
                "SIM Owner","Contract Start Date","Contract End Date",
                "Site Contract","Count Day of SIM Contract End"}
    sims = _rows("SIM", SIM_WANT)
    return laptops, sims


# ── Device Management (sync from Power Automate) ────────────────────

@app.route("/api/device-management/sync", methods=["POST"])
def api_devmgmt_sync():
    # Auth via Bearer token
    auth = request.headers.get("Authorization", "")
    if not SYNC_TOKEN or auth != f"Bearer {SYNC_TOKEN}":
        return jsonify({"ok": False, "message": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    laptops = payload.get("laptops") or []
    sims    = payload.get("sim_cards") or payload.get("sims") or []

    try:
        lc, sc = _write_devmgmt_to_db(laptops, sims)
        return jsonify({"ok": True, "laptops_count": lc, "sims_count": sc})
    except Exception as e:
        log.exception("device-management sync failed")
        return jsonify({"ok": False, "message": str(e)}), 500


# ── Device Management (manual Excel upload from dashboard UI) ───────

@app.route("/api/device-management/upload", methods=["POST"])
@acctmod.admin_required
def api_devmgmt_upload():
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"ok": False, "message": "No file uploaded (expected multipart field 'file')"}), 400
    if not f.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "message": f"Only .xlsx supported. Got: {f.filename}"}), 400

    try:
        laptops, sims = _parse_excel_devmgmt(f.stream)
        lc, sc = _write_devmgmt_to_db(laptops, sims)
        return jsonify({"ok": True, "laptops_count": lc, "sims_count": sc, "filename": f.filename})
    except ValueError as e:
        return jsonify({"ok": False, "message": str(e)}), 400
    except Exception as e:
        log.exception("device-management upload failed")
        return jsonify({"ok": False, "message": str(e)}), 500


# ── HTTP routes ─────────────────────────────────────────────────────

@app.route("/")
@acctmod.login_required
def device_management():
    return render_template("device_management.html", user=acctmod.current_user())


@app.route("/api/device-management")
@acctmod.login_required
def api_devmgmt_read():
    try:
        user = acctmod.current_user()
        allowed = None if user["role"] == "admin" else set(user["sites"])
        return jsonify({"ok": True, "data": fetch_device_management(allowed)})
    except Exception as e:
        log.exception("device-management read failed")
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "ts": datetime.now(timezone.utc).isoformat()})


# ── Accounts: sign-in, session, self-service password change ───────

@app.route("/robots.txt")
def robots_txt():
    return "User-agent: *\nDisallow: /\n", 200, {"Content-Type": "text/plain"}


@app.route("/login", methods=["GET"])
def login_page():
    acctmod.ensure_schema()
    ssomod.ensure_schema()
    if acctmod.current_user():
        return redirect(url_for("device_management"))
    return render_template("login.html")


@app.route("/api/auth/options")
def api_auth_options():
    return jsonify({"sso": ssomod.enabled(), "password": PASSWORD_LOGIN})


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    acctmod.ensure_schema()
    if not PASSWORD_LOGIN:
        return jsonify({"ok": False, "message": "請使用 Microsoft 帳戶登入 · Please sign in with Microsoft."}), 403
    payload = request.get_json(silent=True) or {}
    user = acctmod.verify_login(payload.get("email"), payload.get("password"))
    if not user:
        return jsonify({"ok": False, "message": "Wrong email or password."}), 401
    acctmod.login_session(user)
    return jsonify({"ok": True, "user": user})


def _safe_next(next_path):
    next_path = str(next_path or "")
    if next_path.startswith("//") or not next_path.startswith("/") or next_path.startswith("/login"):
        return "/"
    return next_path


@app.route("/api/auth/sso/start")
def api_auth_sso_start():
    acctmod.ensure_schema()
    ssomod.ensure_schema()
    if not ssomod.enabled():
        return redirect(url_for("login_page", sso_error="Microsoft sign-in is not configured."))
    url = ssomod.start_url(request, _safe_next(request.args.get("next")), request.args.get("popup") == "1")
    return redirect(url)


def _popup_page(message):
    import json as _json
    payload = {"type": "devmgmt-sso"}
    payload.update(message)
    safe_json = _json.dumps(payload).replace("<", "\\u003c")
    text = message.get("error") or "Signed in — you can close this window."
    close_script = "" if message.get("error") else "window.close();"
    html = f"""<!doctype html><meta charset="utf-8"><title>Signing in…</title><body style="font-family:sans-serif;padding:24px">
<p>{text}</p>
<script>try {{ window.opener.postMessage({safe_json}, location.origin); }} catch (e) {{}}
{close_script}</script>"""
    return html, 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}


@app.route("/api/auth/sso/callback")
def api_auth_sso_callback():
    acctmod.ensure_schema()
    popup = False
    try:
        result = ssomod.finish(request.args)
        popup = result.get("popup", False)
        row = acctmod.sso_account(result["email"], result.get("name"))
        if not row:
            raise ValueError(
                f"{result['email']} 未獲授權使用本系統,請聯絡管理員。 · "
                f"{result['email']} has no active account here — ask an admin to add you in Account Management."
            )
        if popup:
            return _popup_page({"code": ssomod.handoff(row["email"])})
        acctmod.login_session({"email": row["email"]})
        return redirect(_safe_next(result.get("next")))
    except Exception as e:
        log.warning(f"SSO sign-in failed: {e}")
        is_popup = popup or getattr(e, "popup", False)
        if is_popup:
            return _popup_page({"error": str(e)})
        return redirect(url_for("login_page", sso_error=str(e)))


@app.route("/api/auth/sso/redeem", methods=["POST"])
def api_auth_sso_redeem():
    acctmod.ensure_schema()
    payload = request.get_json(silent=True) or {}
    email = ssomod.redeem(payload.get("code"))
    if not email:
        return jsonify({"ok": False, "message": "Sign-in expired — please try again."}), 401
    row = acctmod.get_account_raw(email)
    if not row or not row["active"]:
        return jsonify({"ok": False, "message": "Sign-in expired — please try again."}), 401
    acctmod.login_session({"email": row["email"]})
    return jsonify({"ok": True})


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    acctmod.logout_session()
    return jsonify({"ok": True})


@app.route("/api/auth/me")
def api_auth_me():
    user = acctmod.current_user()
    if not user:
        return jsonify({"ok": False, "message": "Not signed in"}), 401
    return jsonify({"ok": True, "user": user})


@app.route("/api/auth/change-password", methods=["POST"])
@acctmod.login_required
def api_auth_change_password():
    payload = request.get_json(silent=True) or {}
    user = acctmod.current_user()
    try:
        acctmod.set_own_password(user["email"], payload.get("current_password"), payload.get("new_password"))
        return jsonify({"ok": True})
    except ValueError as e:
        return jsonify({"ok": False, "message": str(e)}), 400


# ── Accounts: management page (admin-gated) ─────────────────────────

@app.route("/accounts")
@acctmod.admin_required
def accounts_page():
    return render_template("account_management.html", user=acctmod.current_user())


@app.route("/api/accounts")
@acctmod.admin_required
def api_accounts_list():
    return jsonify({"ok": True, "accounts": acctmod.list_accounts(), "sites": acctmod.list_business_units(active_only=True)})


def _check_directory(email, payload):
    """An SSO account must match an enabled user in the company directory
    (Entra ID). Fills in the name from the directory when it was left blank."""
    u = ssomod.directory_user(email)
    if not u:
        raise ssomod.DirectoryError(
            f"{email} 不在公司目錄 (AD) 中,無法建立 SSO 帳戶。請檢查電郵是否正確,或改用 Email 類型。 · "
            f"{email} was not found in the company directory (Entra ID / AD), so it can't sign in with the "
            f"company account. Check the address, or use the Email account type.",
            status=422, code="not_in_directory",
        )
    if not u["enabled"]:
        raise ssomod.DirectoryError(
            f"{email} 的公司帳戶已停用。 · The company account {email} is disabled in the directory.",
            status=422, code="directory_disabled",
        )
    if not str(payload.get("name") or "").strip() and u["displayName"]:
        payload["name"] = u["displayName"]


def _fail_account(e):
    status = getattr(e, "status", 400)
    code = getattr(e, "code", None)
    return jsonify({"ok": False, "message": str(e), "code": code}), status


@app.route("/api/accounts", methods=["POST"])
@acctmod.admin_required
def api_accounts_create():
    payload = request.get_json(silent=True) or {}
    account_type = payload.get("accountType")
    try:
        if account_type == "sso" and ssomod.enabled():
            _check_directory(str(payload.get("email") or "").strip().lower(), payload)
        user = acctmod.create_account(
            payload.get("email"), payload.get("name"), payload.get("password"),
            payload.get("role") or "user", payload.get("sites") or [],
            account_type=account_type, allow_no_password=ssomod.enabled(),
        )
        return jsonify({"ok": True, "account": user})
    except (ValueError, ssomod.DirectoryError) as e:
        return _fail_account(e)


@app.route("/api/accounts/<email>", methods=["PUT"])
@acctmod.admin_required
def api_accounts_update(email):
    payload = request.get_json(silent=True) or {}
    account_type = payload.get("accountType")
    demoting = payload.get("role") != "admin" or payload.get("active") is False
    cur = acctmod.get_account_raw(email)
    cur_user = acctmod.row_to_user(cur) if cur else None
    if cur_user and cur_user["role"] == "admin" and cur_user["active"] and demoting and acctmod.count_active_admins(email) == 0:
        return jsonify({"ok": False, "message": "At least one active admin account is required."}), 400
    try:
        # Checked when an account becomes SSO (new type, or it had a password until now).
        if account_type == "sso" and ssomod.enabled() and cur_user and cur_user["accountType"] != "sso":
            _check_directory(str(email).strip().lower(), payload)
        user = acctmod.update_account(
            email, payload.get("name"), payload.get("role") or "user",
            payload.get("active", True), payload.get("sites") or [],
            password=payload.get("password") or None,
            account_type=account_type, allow_no_password=ssomod.enabled(),
        )
        return jsonify({"ok": True, "account": user})
    except (ValueError, ssomod.DirectoryError) as e:
        return _fail_account(e)


@app.route("/api/accounts/<email>", methods=["DELETE"])
@acctmod.admin_required
def api_accounts_delete(email):
    me = acctmod.current_user()
    if str(email).strip().lower() == me["email"]:
        return jsonify({"ok": False, "message": "You can't delete your own account."}), 400
    cur = acctmod.get_account_raw(email)
    cur_user = acctmod.row_to_user(cur) if cur else None
    if cur_user and cur_user["role"] == "admin" and cur_user["active"] and acctmod.count_active_admins(email) == 0:
        return jsonify({"ok": False, "message": "At least one active admin account is required."}), 400
    acctmod.delete_account(email)
    return jsonify({"ok": True})


# ── Configuration page (admin-gated) ────────────────────────────────

def _is_admin():
    return session.get("is_admin") is True


@app.route("/config/login", methods=["GET", "POST"])
@acctmod.admin_required
def config_login():
    if request.method == "POST":
        pw = (request.form.get("password") or "").strip()
        if pw == ADMIN_PASSWORD:
            session["is_admin"] = True
            return redirect(url_for("config_page"))
        return render_template("db_config_login.html", error="Wrong password.")
    return render_template("db_config_login.html")


@app.route("/config/logout")
def config_logout():
    session.pop("is_admin", None)
    return redirect(url_for("config_login"))


@app.route("/config")
@acctmod.admin_required
def config_page():
    if not _is_admin():
        return redirect(url_for("config_login"))
    acctmod.ensure_schema()
    cfg = dbmod.load_config()
    return render_template("db_config.html", cfg=cfg)


# ── Configuration: Business Unit management (same admin gate as /config) ───

@app.route("/api/config/business-units")
@acctmod.admin_required
def api_cfg_bu_list():
    if not _is_admin():
        return jsonify({"ok": False, "message": "unauthorized"}), 401
    return jsonify({"ok": True, "business_units": acctmod.list_business_units()})


@app.route("/api/config/business-units", methods=["POST"])
@acctmod.admin_required
def api_cfg_bu_create():
    if not _is_admin():
        return jsonify({"ok": False, "message": "unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    try:
        acctmod.create_business_unit(payload.get("code"), payload.get("name"))
        return jsonify({"ok": True})
    except ValueError as e:
        return jsonify({"ok": False, "message": str(e)}), 400


@app.route("/api/config/business-units/<code>", methods=["PUT"])
@acctmod.admin_required
def api_cfg_bu_update(code):
    if not _is_admin():
        return jsonify({"ok": False, "message": "unauthorized"}), 401
    payload = request.get_json(silent=True) or {}
    try:
        acctmod.update_business_unit(code, payload.get("name"), payload.get("active", True))
        return jsonify({"ok": True})
    except ValueError as e:
        return jsonify({"ok": False, "message": str(e)}), 400


@app.route("/api/config/test", methods=["POST"])
@acctmod.admin_required
def api_config_test():
    if not _is_admin():
        return jsonify({"ok": False, "message": "unauthorized"}), 401
    cfg = request.get_json(silent=True) or {}
    return jsonify(dbmod.test_connection(cfg))


@app.route("/api/config/save", methods=["POST"])
@acctmod.admin_required
def api_config_save():
    if not _is_admin():
        return jsonify({"ok": False, "message": "unauthorized"}), 401
    cfg = request.get_json(silent=True) or {}
    # Sanity: run a test first to avoid saving broken config
    result = dbmod.test_connection(cfg)
    if not result.get("ok"):
        return jsonify({"ok": False, "message": f"Test failed — not saved. {result.get('message')}"}), 400
    try:
        dbmod.save_config(cfg)
        dbmod.reset_pool()
        return jsonify({"ok": True, "message": "Saved and pool rebuilt."})
    except Exception as e:
        log.exception("save config failed")
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/config/reset", methods=["POST"])
@acctmod.admin_required
def api_config_reset():
    if not _is_admin():
        return jsonify({"ok": False, "message": "unauthorized"}), 401
    try:
        dbmod.delete_config()
        dbmod.reset_pool()
        return jsonify({"ok": True, "message": "Reverted to DATABASE_URL env."})
    except Exception as e:
        log.exception("reset config failed")
        return jsonify({"ok": False, "message": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    log.info(f"Device Management starting on :{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
