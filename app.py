from flask import Flask, request, jsonify
from flask_cors import CORS
import json
import traceback
import threading
import time
from collections import defaultdict

from Utilities.until import load_accounts
from Api.Account import get_authorization
from Api.InGame import get_player_personal_show, get_player_stats, search_account_by_keyword


PLAYER_NOT_FOUND_MSG = (
    "Player not found in any region or not registered in Free Fire database."
)

# Server search priority. Any configured server not listed here is appended
# in config order after these.
SERVER_PRIORITY = ["IND", "BD", "PK", "SG", "ID", "MY", "TH", "VN", "BR", "US", "RU", "SA"]


# ----------------------------- Custom Exceptions -----------------------------
class GarenaAPIError(Exception):
    def __init__(self, message, status_code=500, code="GARENA_API_ERROR"):
        self.message = message
        self.status_code = status_code
        self.code = code
        super().__init__(message)


class TokenGenerationException(GarenaAPIError):
    def __init__(self, details=""):
        msg = f"Token generation failed: {details}" if details else "Token generation failed."
        super().__init__(msg, 401, "TOKEN_GENERATION_FAILED")


# ----------------------------- Known Garena error mapping -----------------------------
# Values are (status, code, message) — matches _classify_exception output.
GARENA_FRIENDLY_MESSAGES = {
    "BR_ACCOUNT_NOT_FOUND": (404, "PLAYER_NOT_FOUND",    PLAYER_NOT_FOUND_MSG),
    "ACCOUNT_NOT_FOUND":    (404, "PLAYER_NOT_FOUND",    PLAYER_NOT_FOUND_MSG),
    "PLAYER_NOT_FOUND":     (404, "PLAYER_NOT_FOUND",    PLAYER_NOT_FOUND_MSG),
    "INVALID_TOKEN":        (401, "UNAUTHORIZED",        "Authorization token is invalid or expired."),
    "TOKEN_INVALID":        (401, "UNAUTHORIZED",        "Authorization token is invalid."),
    "TOKEN_EXPIRED":        (401, "UNAUTHORIZED",        "Authorization token has expired."),
    "RATE_LIMIT_EXCEEDED":  (429, "RATE_LIMIT_EXCEEDED", "Too many requests. Please try again later."),
    "TOO_MANY_REQUESTS":    (429, "RATE_LIMIT_EXCEEDED", "Too many requests. Please try again later."),
    "SERVER_BUSY":          (503, "UPSTREAM_API_ERROR",  "Garena server is currently unavailable. Please try again later."),
}


# ----------------------------- Safe helpers (never raise) -----------------------------
def _safe_body(response, limit=300):
    try:
        if not hasattr(response, "text"):
            return ""
        txt = response.text
        if not isinstance(txt, str):
            return ""
        return txt[:limit]
    except Exception:
        return ""


def _extract_error_text(body):
    try:
        if not body:
            return ""
        stripped = body.strip()
        try:
            data = json.loads(stripped)
            if isinstance(data, dict):
                for key in ("error", "message", "msg", "code"):
                    if data.get(key):
                        return str(data[key])[:200]
        except Exception:
            pass
        return stripped
    except Exception:
        return ""


def _match_garena_error(text):
    try:
        if not text:
            return None
        upper = text.upper()
        for key, value in GARENA_FRIENDLY_MESSAGES.items():
            if key in upper:
                return value
    except Exception:
        pass
    return None


def _classify_exception(e, context=""):
    # GarenaAPIError carries its own truth.
    if isinstance(e, GarenaAPIError):
        return (e.status_code, e.code, e.message)

    try:
        response = getattr(e, "response", None)
        if response is not None:
            status = getattr(response, "status_code", None)
            body = _safe_body(response)
            text = _extract_error_text(body)
            match = _match_garena_error(text)
            if match:
                return match
            if status == 404:
                return (404, "PLAYER_NOT_FOUND", PLAYER_NOT_FOUND_MSG)
            if status == 429:
                return (429, "RATE_LIMIT_EXCEEDED", "Too many requests. Please try again later.")
            if status in (401, 403):
                return (401, "UNAUTHORIZED", "Authorization token is invalid or expired.")
            if status == 400:
                return (404, "PLAYER_NOT_FOUND", PLAYER_NOT_FOUND_MSG)
            if status is not None:
                return (502, "UPSTREAM_API_ERROR",
                        f"Garena service returned an error (HTTP {status}).")
    except Exception:
        pass

    try:
        ename = type(e).__name__.lower()
        if "timeout" in ename:
            return (504, "UPSTREAM_TIMEOUT", "Garena request timed out. Please try again later.")
        if "connection" in ename:
            return (502, "UPSTREAM_CONNECTION_ERROR", "Could not connect to Garena. Please try again later.")
    except Exception:
        pass

    try:
        msg = str(e)
        low = msg.lower()
        if str(context).startswith("auth(") and (
                "token provider" in low or "token api" in low):
            return (502, "TOKEN_PROVIDER_REJECTED",
                    "The token provider rejected the configured guest account or returned an invalid response. Check its credentials and provider status.")
        if "rate" in low and "limit" in low:
            return (429, "RATE_LIMIT_EXCEEDED", "Too many requests. Please try again later.")
        if ("not found" in low or "no player" in low
                or "not registered" in low or "account_not_found" in low):
            return (404, "PLAYER_NOT_FOUND", PLAYER_NOT_FOUND_MSG)
        if "token" in low or "auth" in low or "unauthor" in low:
            return (401, "TOKEN_GENERATION_FAILED", msg[:200] or "Token generation failed.")
        return (500, "INTERNAL_SERVER_ERROR", (msg or "Unknown error")[:200])
    except Exception:
        return (500, "INTERNAL_SERVER_ERROR", "Unknown error")


# ----------------------------- Account pool normalisation -----------------------------
def _normalize_accounts(raw):
    """
    Accept both:
      {"IND": {"uid": ..., "password": ...}}            # legacy
      {"IND": [{"uid": ..., "password": ...}, ...]}     # pool
    Return: {"IND": [ {"uid", "password"}, ... ], ...}  # always lists, deduped by uid
    """
    out = {}
    for server, value in (raw or {}).items():
        if isinstance(value, list):
            pool = [a for a in value
                    if isinstance(a, dict) and a.get("uid") and a.get("password")]
        elif isinstance(value, dict) and value.get("uid") and value.get("password"):
            pool = [value]
        else:
            pool = []
        # Dedupe by uid so rotation can't get stuck retrying the same guest.
        seen = set()
        unique_pool = []
        for a in pool:
            if a["uid"] not in seen:
                unique_pool.append(a)
                seen.add(a["uid"])
        if unique_pool:
            out[server.upper()] = unique_pool
    return out


accounts = _normalize_accounts(load_accounts())

app = Flask(__name__)
CORS(app)


# ----------------------------- Token cache + rotation -----------------------------
TOKEN_CACHE_TTL = 6 * 60 * 60     # 6 hours per uid (shared across servers)
COOLDOWN_SECONDS = 300            # skip a 429/401'd guest on THIS server
SHORT_COOLDOWN = 60               # skip a 5xx'd guest briefly (may be Garena-wide)

# 5xx also rotates — Garena frequently returns 500 for bad tokens or transient
# issues, and the next guest in the pool often works.
ROTATE_ON = (429, 401, 500, 502, 503, 504)

# Time budgets (Vercel Pro is 60s — stay well under).
GLOBAL_TIME_BUDGET = 30           # total seconds per /accinfo request
PER_SERVER_TIME_BUDGET = 12       # seconds per region

# Token cache keyed by uid (credential) — reused across every server.
_token_cache = {}                 # uid -> {"auth": dict, "expires_at": float}
_token_cache_lock = threading.RLock()

# Cooldown keyed by (server, uid) — region-specific.
_cooldown = {}                    # (server, uid) -> monotonic expiry
_cooldown_lock = threading.RLock()

_rr = defaultdict(int)            # server -> counter
_rr_lock = threading.Lock()

# Response cache for successful accinfo calls (cuts Garena load dramatically).
_response_cache = {}
_response_cache_lock = threading.RLock()
RESPONSE_CACHE_TTL = 60
NEGATIVE_CACHE_TTL = 30


def _cache_get(key):
    with _response_cache_lock:
        entry = _response_cache.get(key)
        if entry and entry["expires_at"] > time.monotonic():
            return entry["value"]
    return None


def _cache_set(key, value, ttl=RESPONSE_CACHE_TTL):
    with _response_cache_lock:
        _response_cache[key] = {"value": value, "expires_at": time.monotonic() + ttl}
        if len(_response_cache) > 2000:
            now = time.monotonic()
            expired = [k for k, v in _response_cache.items() if v["expires_at"] <= now]
            for k in expired[:500]:
                _response_cache.pop(k, None)


def _ordered_servers(requested=None):
    """Return the ordered list of servers to try."""
    if requested:
        return [requested] if requested in accounts else []
    ordered = []
    for s in SERVER_PRIORITY:
        if s in accounts and s not in ordered:
            ordered.append(s)
    for s in accounts.keys():
        if s not in ordered:
            ordered.append(s)
    return ordered


def _rr_pick(server, candidates):
    with _rr_lock:
        i = _rr[server] % len(candidates)
        _rr[server] += 1
        return candidates[i]


def _is_healthy(server, uid):
    with _cooldown_lock:
        return _cooldown.get((server, uid), 0) <= time.monotonic()


def _mark_cooldown(server, uid, seconds=COOLDOWN_SECONDS):
    with _cooldown_lock:
        _cooldown[(server, uid)] = time.monotonic() + seconds
    print(f"[rotation] cooling down {server}/{uid} for {seconds}s")


def _get_cached_auth(uid):
    now = time.monotonic()
    with _token_cache_lock:
        cached = _token_cache.get(uid)
        if cached and cached["expires_at"] > now:
            return dict(cached["auth"])
    return None


def _store_auth(uid, auth):
    with _token_cache_lock:
        _token_cache[uid] = {
            "auth": dict(auth),
            "expires_at": time.monotonic() + TOKEN_CACHE_TTL,
        }


def _invalidate_authorization(uid=None):
    with _token_cache_lock:
        if uid is None:
            _token_cache.clear()
        else:
            _token_cache.pop(uid, None)


def _pick_account(server, exclude_uids=None):
    pool = accounts.get(server, [])
    if not pool:
        raise GarenaAPIError(
            f"No guest accounts configured for server '{server}'.",
            500, "NO_ACCOUNTS",
        )
    exclude_uids = exclude_uids or set()
    candidates = [a for a in pool if a["uid"] not in exclude_uids] or pool

    healthy = [a for a in candidates if _is_healthy(server, a["uid"])]
    if healthy:
        return _rr_pick(server, healthy)

    with _cooldown_lock:
        return min(candidates,
                   key=lambda a: _cooldown.get((server, a["uid"]), 0))


def _auth_for(server, account):
    """Return auth dict for a specific guest account (uid-keyed cache)."""
    uid = account["uid"]
    cached = _get_cached_auth(uid)
    if cached:
        return cached

    try:
        auth = get_authorization(account["uid"], account["password"], server)
    except Exception as e:
        _, _, msg = _classify_exception(e, context=f"auth(server={server})")
        print(f"[auth] token provider failed for {server}/{uid} ({type(e).__name__})")
        raise TokenGenerationException(msg)

    if not auth or not auth.get("token") or not auth.get("serverUrl"):
        raise TokenGenerationException(
            f"Empty token returned for server '{server}' uid={uid}"
        )

    _store_auth(uid, auth)
    return auth


def _call_with_rotation(server, fn, context="", deadline=None):
    """
    Run fn(auth) -> result, rotating through the whole guest pool on
    429 / 401 / 5xx. Stops rotating only on definite 404 (player not found)
    or validation errors.

    Returns (result, uid_used, attempts) where attempts is a list of
    {uid, status, code, stage} dicts — useful for error reporting.

    Raises GarenaAPIError with an accurate aggregate code if all guests fail.
    """
    pool = accounts.get(server, [])
    if not pool:
        raise GarenaAPIError(
            f"No guest accounts configured for server '{server}'.",
            500, "NO_ACCOUNTS",
        )

    tried = set()
    attempts = []
    last_exc = None
    last_status, last_code, last_msg = 500, "INTERNAL_SERVER_ERROR", "Unknown error"

    counts = {"rate_limit": 0, "auth": 0, "upstream": 0, "other": 0}
    stopped_reason = None

    for idx in range(len(pool)):
        # Respect the time budget — don't burn the whole request on one region.
        if deadline is not None and time.monotonic() >= deadline:
            stopped_reason = "deadline"
            print(f"[rotation] {server}: per-server deadline hit after {idx} attempts")
            break

        account = _pick_account(server, exclude_uids=tried)
        uid = account["uid"]
        if uid in tried:
            break  # shouldn't happen after dedupe, but be defensive
        tried.add(uid)

        # (1) Auth
        try:
            auth = _auth_for(server, account)
        except Exception as e:
            last_exc = e
            last_status, last_code, last_msg = _classify_exception(
                e, context=f"auth(server={server})"
            )
            counts["auth"] += 1
            attempts.append({"uid": uid, "stage": "auth",
                             "status": last_status, "code": last_code})
            print(f"[rotation] {server}/{uid} auth failed -> {last_code} "
                  f"({idx+1}/{len(pool)})")
            _mark_cooldown(server, uid, COOLDOWN_SECONDS)
            _invalidate_authorization(uid)
            continue

        # (2) Real Garena call
        try:
            result = fn(auth)
            attempts.append({"uid": uid, "stage": "call", "status": 200, "code": "OK"})
            return result, uid, attempts
        except Exception as e:
            last_exc = e
            last_status, last_code, last_msg = _classify_exception(e, context=context)
            attempts.append({"uid": uid, "stage": "call",
                             "status": last_status, "code": last_code})

            if last_status == 429:
                counts["rate_limit"] += 1
                print(f"[rotation] {server}/{uid} -> 429 ({idx+1}/{len(pool)}), "
                      f"cooling down and rotating")
                _mark_cooldown(server, uid, COOLDOWN_SECONDS)
                _invalidate_authorization(uid)
                continue
            if last_status == 401:
                counts["auth"] += 1
                print(f"[rotation] {server}/{uid} -> 401 ({idx+1}/{len(pool)}), "
                      f"cooling down and rotating")
                _mark_cooldown(server, uid, COOLDOWN_SECONDS)
                _invalidate_authorization(uid)
                continue
            if last_status in (500, 502, 503, 504):
                counts["upstream"] += 1
                print(f"[rotation] {server}/{uid} -> {last_status} "
                      f"({idx+1}/{len(pool)}), rotating (upstream 5xx)")
                _mark_cooldown(server, uid, SHORT_COOLDOWN)
                continue

            # 404 or validation error — don't rotate, propagate immediately.
            raise

    # --- All guests exhausted (or deadline hit) -----------------------------
    total = counts["rate_limit"] + counts["auth"] + counts["upstream"] + counts["other"]

    # Pick the most accurate aggregate code.
    if counts["rate_limit"] > 0 and counts["upstream"] == 0 and counts["auth"] == 0:
        raise GarenaAPIError(
            f"All {total} guests for region '{server}' are rate-limited.",
            429, "RATE_LIMIT_EXCEEDED",
        )
    if counts["upstream"] > 0 and counts["rate_limit"] == 0 and counts["auth"] == 0:
        raise GarenaAPIError(
            f"All {total} guests for region '{server}' hit upstream 5xx errors.",
            502, "UPSTREAM_API_ERROR",
        )
    if counts["rate_limit"] > 0:
        # Mixed failures — rate limiting is the most actionable cause.
        raise GarenaAPIError(
            f"All {total} guests for region '{server}' failed "
            f"(rate_limit={counts['rate_limit']}, upstream={counts['upstream']}, "
            f"auth={counts['auth']}).",
            429, "ALL_GUESTS_EXHAUSTED",
        )
    if counts["auth"] > 0:
        raise TokenGenerationException(last_msg)
    raise last_exc or GarenaAPIError(
        f"All {total} guests for region '{server}' failed.",
        500, "ALL_GUESTS_EXHAUSTED",
    )


# ----------------------------- Error handlers -----------------------------
@app.errorhandler(GarenaAPIError)
def handle_garena_api_error(error):
    return jsonify({
        "status": "error", "error": error.code,
        "code": error.code, "message": error.message,
    }), error.status_code


@app.errorhandler(Exception)
def handle_any_error(error):
    try:
        traceback.print_exc()
    except Exception:
        pass
    try:
        status, code, msg = _classify_exception(error, "unhandled")
    except Exception:
        status, code, msg = 500, "INTERNAL_SERVER_ERROR", "An unexpected error occurred."
    try:
        return jsonify({"status": "error", "error": code, "code": code, "message": msg}), status
    except Exception:
        return (
            '{"status":"error","error":"INTERNAL_SERVER_ERROR",'
            '"code":"INTERNAL_SERVER_ERROR","message":"An unexpected error occurred."}',
            status,
            {"Content-Type": "application/json"},
        )


# ----------------------------- Routes -----------------------------
@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "message": "INFO API is running",
        "endpoints": ["/accinfo", "/stats", "/search"],
        "priority": SERVER_PRIORITY,
        "regions": {k: len(v) for k, v in accounts.items()},
    }), 200


@app.route("/accinfo", methods=["GET"])
def get_account_info():
    try:
        requested_server = request.args.get("server")
        uid = request.args.get("uid")
        need_gallery_info = request.args.get("need_gallery_info", "false")
        call_sign_src = request.args.get("call_sign_src", "7")

        if not uid:
            return jsonify({"status": "error", "error": "MISSING_UID",
                            "code": "MISSING_UID",
                            "message": "Empty 'uid' parameter."}), 400

        try:
            uid_int = int(uid)
            if uid_int <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"status": "error", "error": "INVALID_UID",
                            "code": "INVALID_UID",
                            "message": "UID must be a positive integer."}), 400

        if isinstance(need_gallery_info, str):
            v = need_gallery_info.lower()
            if v in ("true", "1", "yes"):
                need_gallery_info = True
            elif v in ("false", "0", "no"):
                need_gallery_info = False
            else:
                return jsonify({"status": "error", "error": "INVALID_GALLERY_PARAM",
                                "code": "INVALID_GALLERY_PARAM",
                                "message": "need_gallery_info must be true/false, 1/0."}), 400

        try:
            call_sign_src_int = int(call_sign_src)
            if call_sign_src_int < 0:
                raise ValueError
        except (ValueError, TypeError):
            return jsonify({"status": "error", "error": "INVALID_CALL_SIGN_SRC",
                            "code": "INVALID_CALL_SIGN_SRC",
                            "message": "call_sign_src must be a non-negative integer."}), 400

        if requested_server:
            server = requested_server.upper()
            if server not in accounts:
                return jsonify({"status": "error", "error": "SERVER_NOT_FOUND",
                                "code": "SERVER_NOT_FOUND",
                                "message": f"Server '{server}' not found.",
                                "available_servers": list(accounts.keys())}), 400
            servers_to_try = [server]
        else:
            servers_to_try = _ordered_servers()

        # --- Response cache -----------------------------------------------
        cache_key = f"accinfo:{uid_int}:{int(bool(need_gallery_info))}:{call_sign_src_int}"
        cached = _cache_get(cache_key)
        if cached is not None:
            print(f"[accinfo] cache HIT uid={uid_int}")
            return json.dumps(cached, indent=2, ensure_ascii=False), 200, {
                "Content-Type": "application/json; charset=utf-8",
                "X-Cache": "HIT",
            }

        # --- Per-server outcomes for accurate reporting -------------------
        # server -> {"attempts": [...], "rate_limit": n, "upstream": n, ...}
        outcomes = {}
        global_deadline = time.monotonic() + GLOBAL_TIME_BUDGET

        for server in servers_to_try:
            if time.monotonic() >= global_deadline:
                print(f"[accinfo] global deadline hit, skipping {server}")
                break

            per_server_deadline = min(
                time.monotonic() + PER_SERVER_TIME_BUDGET,
                global_deadline,
            )

            try:
                print(f"[accinfo] trying server={server} uid={uid_int} "
                      f"pool_size={len(accounts.get(server, []))}")
                result, uid_used, attempts = _call_with_rotation(
                    server,
                    lambda auth: get_player_personal_show(
                        auth["serverUrl"], auth["token"],
                        uid_int, bool(need_gallery_info), call_sign_src_int,
                    ),
                    context=f"accinfo(server={server})",
                    deadline=per_server_deadline,
                )

                # Record this server's attempts for later reporting.
                outcomes[server] = {
                    "attempts": attempts,
                    "success": True,
                }

                if result:
                    print(f"[accinfo] player found uid={uid_int} server={server} "
                          f"guest={uid_used}")
                    _cache_set(cache_key, result, RESPONSE_CACHE_TTL)
                    return json.dumps(result, indent=2, ensure_ascii=False), 200, {
                        "Content-Type": "application/json; charset=utf-8",
                        "X-Guest": str(uid_used),
                        "X-Server": server,
                    }
                # Empty result → player genuinely not on this server.
                outcomes[server]["success"] = False
                outcomes[server]["reason"] = "empty_result"
                print(f"[accinfo] player not found on server={server}")

            except GarenaAPIError as e:
                status, code, message = _classify_exception(
                    e, context=f"accinfo(server={server})"
                )
                outcomes[server] = {
                    "status": status, "code": code, "message": message,
                    "success": False,
                }
                print(f"[accinfo] server={server} failed: {code} ({status})")

                # Region fully exhausted → continue to next server (don't
                # 429 immediately if other regions might still work).
                if status == 429:
                    continue

            except Exception as e:
                status, code, message = _classify_exception(
                    e, context=f"accinfo(server={server})"
                )
                outcomes[server] = {
                    "status": status, "code": code, "message": message,
                    "success": False,
                }
                print(f"[accinfo] server={server} failed: {code} ({status})")
                continue

        # --- Aggregate final answer ---------------------------------------
        # Look at every server we tried and return the most accurate error.
        def _out_status(o):
            return o.get("status") or 404

        def _out_code(o):
            return o.get("code") or (
                "PLAYER_NOT_FOUND" if o.get("success") is False else "UNKNOWN"
            )

        codes = [_out_code(o) for o in outcomes.values()]
        statuses = [_out_status(o) for o in outcomes.values()]

        any_rate_limit = any(
            c in ("RATE_LIMIT_EXCEEDED", "ALL_GUESTS_EXHAUSTED") for c in codes
        )
        any_upstream = any(s >= 500 for s in statuses)
        any_not_found = any(c == "PLAYER_NOT_FOUND" for c in codes)
        any_success_404 = any(o.get("reason") == "empty_result"
                              for o in outcomes.values())

        # Build a compact per-server summary so the user can SEE rotation
        # happened and WHY it failed.
        per_server = {}
        for srv, o in outcomes.items():
            if "attempts" in o:
                per_server[srv] = {
                    "tried_guests": len(o["attempts"]),
                    "guests": [
                        {"uid": a["uid"], "status": a["status"], "code": a["code"]}
                        for a in o["attempts"]
                    ],
                }
            else:
                per_server[srv] = {
                    "status": o.get("status"),
                    "code": o.get("code"),
                    "message": o.get("message"),
                    "reason": o.get("reason"),
                }

        # 1) Everything was a clean 404 → player genuinely doesn't exist.
        if (any_not_found or any_success_404) and not any_rate_limit and not any_upstream:
            _cache_set(cache_key, {"_not_found": True}, NEGATIVE_CACHE_TTL)
            return jsonify({
                "status": "error",
                "error": "PLAYER_NOT_FOUND",
                "code": "PLAYER_NOT_FOUND",
                "message": PLAYER_NOT_FOUND_MSG,
                "servers_checked": list(outcomes.keys()),
                "per_server": per_server,
            }), 404

        # 2) Rate limiting played a role → 429 with full detail.
        if any_rate_limit:
            return jsonify({
                "status": "error",
                "error": "RATE_LIMIT_EXCEEDED",
                "code": "RATE_LIMIT_EXCEEDED",
                "message": (
                    "All guest accounts across the tried regions are "
                    "rate-limited or exhausted. Try again later, add more "
                    "guest accounts, or increase COOLDOWN_SECONDS."
                ),
                "servers_checked": list(outcomes.keys()),
                "per_server": per_server,
            }), 429

        # 3) Only upstream 5xx errors → 502.
        if any_upstream:
            return jsonify({
                "status": "error",
                "error": "UPSTREAM_API_ERROR",
                "code": "UPSTREAM_API_ERROR",
                "message": (
                    "Garena returned 5xx errors for all tried guests. "
                    "This is a Garena-side problem — try again shortly."
                ),
                "servers_checked": list(outcomes.keys()),
                "per_server": per_server,
            }), 502

        # 4) Fallback.
        return jsonify({
            "status": "error",
            "error": "UNKNOWN_ERROR",
            "code": "UNKNOWN_ERROR",
            "message": "Could not complete request for an unknown reason.",
            "servers_checked": list(outcomes.keys()),
            "per_server": per_server,
        }), 500

    except GarenaAPIError as e:
        return jsonify({"status": "error", "error": e.code,
                        "code": e.code, "message": e.message}), e.status_code
    except Exception as e:
        try:
            traceback.print_exc()
        except Exception:
            pass
        status, code, msg = _classify_exception(e, "accinfo")
        return jsonify({"status": "error", "error": code,
                        "code": code, "message": msg}), status


@app.route("/stats", methods=["GET"])
def get_player_stat():
    try:
        server = request.args.get("server", "IND").upper()
        uid = request.args.get("uid")
        gamemode = request.args.get("gamemode", "br").lower()
        matchmode = request.args.get("matchmode", "CAREER").upper()

        if not uid:
            return jsonify({"success": False, "error": "MISSING_UID",
                            "message": "UID parameter is required"}), 400
        if not uid.isdigit():
            return jsonify({"success": False, "error": "INVALID_UID",
                            "message": "UID must be a numeric value"}), 400
        if server not in accounts:
            return jsonify({"success": False, "error": "INVALID_SERVER",
                            "message": f"Server '{server}' not found."}), 400
        if gamemode not in ("br", "cs"):
            return jsonify({"success": False, "error": "INVALID_GAMEMODE",
                            "message": "Gamemode must be 'br' or 'cs'"}), 400
        if matchmode not in ("CAREER", "NORMAL", "RANKED"):
            return jsonify({"success": False, "error": "INVALID_MATCHMODE",
                            "message": "Matchmode must be CAREER, NORMAL, or RANKED"}), 400

        data, uid_used, attempts = _call_with_rotation(
            server,
            lambda auth: get_player_stats(
                auth["token"], auth["serverUrl"], gamemode, uid, matchmode
            ),
            context="stats",
        )
        if not data:
            return jsonify({"success": False, "error": "PLAYER_NOT_FOUND",
                            "message": PLAYER_NOT_FOUND_MSG}), 404

        return jsonify({
            "success": True, "data": data,
            "metadata": {
                "server": server, "uid": uid,
                "gamemode": gamemode, "matchmode": matchmode,
                "guest_used": uid_used,
                "guests_tried": len(attempts),
            },
        }), 200

    except GarenaAPIError as e:
        return jsonify({"success": False, "error": e.code,
                        "message": e.message}), e.status_code
    except ValueError as e:
        return jsonify({"success": False, "error": "INVALID_REQUEST",
                        "message": str(e)}), 400
    except Exception as e:
        try:
            traceback.print_exc()
        except Exception:
            pass
        status, code, msg = _classify_exception(e, "stats")
        return jsonify({"success": False, "error": code, "message": msg}), status


@app.route("/search", methods=["GET"])
def get_search_account_by_keyword():
    try:
        region = request.args.get("server", "IND").upper()
        term = request.args.get("keyword")

        if not term:
            return jsonify({"error": "MISSING_KEYWORD",
                            "message": "Keyword parameter is required"}), 400
        if len(term.strip()) < 3:
            return jsonify({"error": "INVALID_KEYWORD",
                            "message": "Keyword must be at least 3 characters long"}), 400
        if region not in accounts:
            return jsonify({"error": "INVALID_SERVER",
                            "message": f"Invalid server: {region}",
                            "available_servers": list(accounts.keys())}), 400

        result, uid_used, attempts = _call_with_rotation(
            region,
            lambda auth: search_account_by_keyword(
                auth["serverUrl"], auth["token"], term
            ),
            context="search",
        )
        return jsonify(result), 200

    except GarenaAPIError as e:
        return jsonify({"error": e.code, "message": e.message}), e.status_code
    except Exception as e:
        try:
            traceback.print_exc()
        except Exception:
            pass
        status, code, msg = _classify_exception(e, "search")
        return jsonify({"error": code, "message": msg}), status


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)