from flask import Flask, request, jsonify
from flask_cors import CORS
import json
import traceback
import threading
import time
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict

from Utilities.until import load_accounts
from Api.Account import get_authorization
from Api.InGame import get_player_personal_show, get_player_stats, search_account_by_keyword


PLAYER_NOT_FOUND_MSG = (
    "Player not found in any region or not registered in Free Fire database."
)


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
GARENA_FRIENDLY_MESSAGES = {
    "BR_ACCOUNT_NOT_FOUND":   ("PLAYER_NOT_FOUND",   404, PLAYER_NOT_FOUND_MSG),
    "ACCOUNT_NOT_FOUND":      ("PLAYER_NOT_FOUND",   404, PLAYER_NOT_FOUND_MSG),
    "PLAYER_NOT_FOUND":       ("PLAYER_NOT_FOUND",   404, PLAYER_NOT_FOUND_MSG),
    "INVALID_TOKEN":          ("UNAUTHORIZED",       401, "Authorization token is invalid or expired."),
    "TOKEN_INVALID":          ("UNAUTHORIZED",       401, "Authorization token is invalid."),
    "TOKEN_EXPIRED":          ("UNAUTHORIZED",       401, "Authorization token has expired."),
    "RATE_LIMIT_EXCEEDED":    ("RATE_LIMIT_EXCEEDED",429, "Too many requests. Please try again later."),
    "TOO_MANY_REQUESTS":      ("RATE_LIMIT_EXCEEDED",429, "Too many requests. Please try again later."),
    "SERVER_BUSY":            ("UPSTREAM_API_ERROR", 503, "Garena server is currently unavailable. Please try again later."),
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


# ----------------------------- Grouped config normalisation -----------------------------
def _normalize_accounts(raw):
    """
    Accept both:
      {"IND": [{"uid":..., "password":...}]}                    # legacy
      {"IND": {"servers": ["IND"], "accounts": [...]}}          # group

    Return: {"GROUP": {"servers": [...], "accounts": [{uid, password}, ...]}}
    """
    out = {}
    for key, value in (raw or {}).items():
        if isinstance(value, dict) and "servers" in value:
            servers = value.get("servers", [])
            accs = value.get("accounts", [])
            if not isinstance(servers, list) or not isinstance(accs, list):
                continue
            norm_accs = [
                {"uid": str(a["uid"]), "password": a["password"]}
                for a in accs
                if isinstance(a, dict) and a.get("uid") and a.get("password")
            ]
            norm_servers = [s.upper() for s in servers if isinstance(s, str)]
            if norm_servers and norm_accs:
                out[key.upper()] = {"servers": norm_servers, "accounts": norm_accs}
        elif isinstance(value, list):
            norm_accs = [
                {"uid": str(a["uid"]), "password": a["password"]}
                for a in value
                if isinstance(a, dict) and a.get("uid") and a.get("password")
            ]
            if norm_accs:
                out[key.upper()] = {"servers": [key.upper()], "accounts": norm_accs}
    return out


groups = _normalize_accounts(load_accounts())

# server (e.g. "BR") -> group name (e.g. "AMERICAS")
server_to_group = {}
for group_name, group in groups.items():
    for server in group["servers"]:
        server_to_group[server] = group_name

# Backwards-compatible view: accounts[server] -> that server's group pool
accounts = {}
for group_name, group in groups.items():
    for server in group["servers"]:
        accounts[server] = group["accounts"]


def _primary_server_for(group_name):
    """First server in a group's list. Used for MajorLogin auth. Tokens are
    generated once per group and reused across every server in that group."""
    group = groups.get(group_name)
    if group and group["servers"]:
        return group["servers"][0]
    return group_name


app = Flask(__name__)
CORS(app)


# ----------------------------- Token cache + per-group/per-endpoint rate limiting -----------------------------
TOKEN_CACHE_TTL = 6 * 60 * 60
AUTH_FAILURE_COOLDOWN_SECONDS = 90
RATE_LIMIT_COOLDOWN_SECONDS = 5 * 24 * 60 * 60   # 5 days
COOLDOWN_FILE = os.path.join(os.path.dirname(__file__), "Configuration", "rate_limits.json")

_token_cache = {}
_token_cache_lock = threading.RLock()
_rr = defaultdict(int)
_rr_lock = threading.Lock()
_cooldown_lock = threading.RLock()
# Rate limit key: (group, uid, endpoint)
#   - Group-level: an account rate-limited on AMERICAS/accinfo is still usable
#     on GLOBAL/accinfo and on AMERICAS/stats|search.
_account_cooldowns = {}


def _load_cooldowns():
    try:
        with open(COOLDOWN_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        now = time.time()
        for key, expiry in data.get("account_cooldowns", {}).items():
            parts = key.split("|", 2)
            if len(parts) != 3:
                continue
            group, uid, endpoint = parts
            if float(expiry) > now:
                _account_cooldowns[(group, uid, endpoint)] = float(expiry)
    except FileNotFoundError:
        return
    except Exception as exc:
        print(f"[rotation] could not load cooldown state ({type(exc).__name__})")


def _save_cooldowns_locked():
    try:
        os.makedirs(os.path.dirname(COOLDOWN_FILE), exist_ok=True)
        data = {
            "account_cooldowns": {
                "|".join(k): v for k, v in _account_cooldowns.items()
                if v > time.time()
            },
        }
        tmp = COOLDOWN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, COOLDOWN_FILE)
    except Exception as exc:
        print(f"[rotation] could not persist cooldown state ({type(exc).__name__})")


_load_cooldowns()


def _endpoint_name(context):
    value = str(context or "").lower()
    if value.startswith("accinfo"):
        return "accinfo"
    if value.startswith("stats"):
        return "stats"
    if value.startswith("search"):
        return "search"
    return value.split("(", 1)[0] or "unknown"


def _group_of(server):
    return server_to_group.get(server.upper(), server.upper())


def _is_healthy(server, uid, endpoint):
    """Healthy iff that exact (group, uid, endpoint) key is not in cooldown.
    Different endpoints are independent."""
    group = _group_of(server)
    now = time.time()
    with _cooldown_lock:
        return _account_cooldowns.get((group, str(uid), endpoint), 0) <= now


def _mark_rate_limited(server, uid, endpoint, seconds=RATE_LIMIT_COOLDOWN_SECONDS):
    """Mark this account for this endpoint within its group."""
    group = _group_of(server)
    expiry = time.time() + seconds
    with _cooldown_lock:
        _account_cooldowns[(group, str(uid), endpoint)] = expiry
        _save_cooldowns_locked()
    print(f"[rotation] rate limit {group}/{uid}/{endpoint} for {seconds // 3600}h")


def _mark_auth_cooldown(server, uid, seconds=AUTH_FAILURE_COOLDOWN_SECONDS):
    group = _group_of(server)
    expiry = time.time() + seconds
    with _cooldown_lock:
        _account_cooldowns[(group, str(uid), "auth")] = expiry
        _save_cooldowns_locked()
    print(f"[rotation] auth cooldown {group}/{uid} for {seconds}s")


def _get_cached_auth(server, uid):
    group = _group_of(server)
    now = time.monotonic()
    with _token_cache_lock:
        cached = _token_cache.get((group, str(uid)))
        if cached and cached["expires_at"] > now:
            return dict(cached["auth"])
    return None


def _store_auth(server, uid, auth):
    group = _group_of(server)
    with _token_cache_lock:
        _token_cache[(group, str(uid))] = {
            "auth": dict(auth),
            "expires_at": time.monotonic() + TOKEN_CACHE_TTL,
        }


def _invalidate_authorization(server, uid=None):
    group = _group_of(server)
    with _token_cache_lock:
        if uid is None:
            for key in [k for k in _token_cache if k[0] == group]:
                _token_cache.pop(key, None)
        else:
            _token_cache.pop((group, str(uid)), None)


def _rr_pick(server, candidates):
    group = _group_of(server)
    with _rr_lock:
        idx = _rr[group] % len(candidates)
        _rr[group] += 1
        return candidates[idx]


def _pick_account(server, endpoint, exclude_uids=None):
    pool = accounts.get(server, [])
    if not pool:
        raise GarenaAPIError(
            f"No guest accounts configured for server '{server}'.",
            500, "NO_ACCOUNTS",
        )
    exclude_uids = exclude_uids or set()
    candidates = [a for a in pool if str(a["uid"]) not in exclude_uids]
    if not candidates:
        raise GarenaAPIError(
            f"All configured accounts for {server} have been tried.",
            429, "NO_HEALTHY_GUESTS",
        )
    healthy = [
        a for a in candidates
        if _is_healthy(server, a["uid"], endpoint)
        and _is_healthy(server, a["uid"], "auth")
    ]
    if healthy:
        return _rr_pick(server, healthy)

    # No healthy account in remaining candidates — report clearest reason.
    group = _group_of(server)
    now = time.time()
    with _cooldown_lock:
        endpoint_expiries = [
            _account_cooldowns.get((group, str(a["uid"]), endpoint), 0)
            for a in candidates
        ]
        auth_expiries = [
            _account_cooldowns.get((group, str(a["uid"]), "auth"), 0)
            for a in candidates
        ]

    if auth_expiries and all(expiry > now for expiry in auth_expiries):
        retry_seconds = max(1, int(min(auth_expiries) - now))
        raise GarenaAPIError(
            f"All configured guest accounts for {group} are temporarily failing authentication. "
            f"Retry in approximately {retry_seconds} seconds.",
            503, "TOKEN_PROVIDER_UNAVAILABLE",
        )

    if endpoint_expiries and all(expiry > now for expiry in endpoint_expiries):
        retry_seconds = max(1, int(min(endpoint_expiries) - now))
        raise GarenaAPIError(
            f"All configured accounts for {group}/{endpoint} are rate limited. "
            f"Retry in approximately {retry_seconds} seconds.",
            429, "RATE_LIMIT_COOLDOWN",
        )

    raise GarenaAPIError(
        f"No currently healthy guest account is available for {group}.",
        503, "NO_HEALTHY_GUESTS",
    )


def _auth_for(server, account):
    """Get a group-level authorization. The MajorLogin is performed against
    the group's primary server, and the resulting {token, serverUrl} is cached
    under (group, uid) so subsequent servers in the same group reuse it."""
    group = _group_of(server)
    uid = str(account["uid"])
    cached = _get_cached_auth(server, uid)
    if cached:
        return cached

    primary = _primary_server_for(group)
    try:
        auth = get_authorization(account["uid"], account["password"], primary)
    except Exception as exc:
        _, _, msg = _classify_exception(exc, context=f"auth(server={primary})")
        print(f"[auth] token provider failed for {group}/{uid} via {primary} ({type(exc).__name__})")
        raise TokenGenerationException(msg)
    if not auth or not auth.get("token") or not auth.get("serverUrl"):
        raise TokenGenerationException(f"Empty token returned for group '{group}'.")
    _store_auth(server, uid, auth)
    return auth


def _call_with_rotation(server, fn, context=""):
    """
    Cycle through the server's group account pool.
      - 429  -> mark THIS account for THIS endpoint (5d) in THIS group, next account.
      - 401  -> invalidate token, mark auth cooldown, next account.
      - other -> raise immediately.
    """
    endpoint = _endpoint_name(context)
    pool = accounts.get(server, [])
    if not pool:
        raise GarenaAPIError(
            f"No guest accounts configured for server '{server}'.",
            500, "NO_ACCOUNTS",
        )

    tried = set()
    last_exc = None
    rate_limit_encountered = False

    for _ in range(len(pool)):
        try:
            account = _pick_account(server, endpoint, exclude_uids=tried)
        except GarenaAPIError:
            if not tried:
                raise
            break

        uid = str(account["uid"])
        tried.add(uid)

        try:
            auth = _auth_for(server, account)
        except Exception as exc:
            last_exc = exc
            print(f"[rotation] auth failed for {server}/{uid}; trying another configured guest")
            _mark_auth_cooldown(server, uid)
            _invalidate_authorization(server, uid)
            continue

        try:
            return fn(auth), uid
        except Exception as exc:
            last_exc = exc
            status, code, message = _classify_exception(exc, context=context)
            if status == 429:
                _mark_rate_limited(server, uid, endpoint)
                rate_limit_encountered = True
                print(f"[rotation] rate limit for {server}/{uid}/{endpoint}; trying next account")
                continue
            if status == 401:
                _invalidate_authorization(server, uid)
                _mark_auth_cooldown(server, uid)
                print(f"[rotation] invalid token for {server}/{uid}; trying another guest")
                continue
            raise

    if rate_limit_encountered:
        raise GarenaAPIError(
            f"Rate limit exceeded for {server}/{endpoint}. All configured accounts are rate limited.",
            429, "RATE_LIMIT_COOLDOWN",
        )
    if last_exc:
        status, code, message = _classify_exception(last_exc, context=context)
        raise GarenaAPIError(message, status, code)
    raise GarenaAPIError("No usable guest account is available.", 429, "NO_HEALTHY_GUESTS")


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
        "groups": {
            name: {
                "servers": g["servers"],
                "accounts": len(g["accounts"]),
            }
            for name, g in groups.items()
        },
        "regions": {k: len(v) for k, v in accounts.items()},
    }), 200


@app.route("/accinfo", methods=["GET"])
def get_account_info():
    try:
        requested_server = request.args.get("server") or request.args.get("region")
        uid = request.args.get("uid")
        need_gallery_info = request.args.get("need_gallery_info", "false")
        need_spark_info = request.args.get("need_spark_info", "false")
        need_blacklist = request.args.get("need_blacklist", "true")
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

        def parse_bool(name, value):
            if isinstance(value, bool):
                return value
            value = str(value).strip().lower()
            if value in ("true", "1", "yes", "on"):
                return True
            if value in ("false", "0", "no", "off"):
                return False
            raise ValueError(f"{name} must be true/false, 1/0, yes/no.")

        try:
            need_gallery_info = parse_bool("need_gallery_info", need_gallery_info)
            need_spark_info = parse_bool("need_spark_info", need_spark_info)
            need_blacklist = parse_bool("need_blacklist", need_blacklist)
            call_sign_src_int = int(call_sign_src)
            if call_sign_src_int < 0:
                raise ValueError("call_sign_src must be a non-negative integer.")
        except ValueError as exc:
            return jsonify({"status": "error", "error": "INVALID_PARAMETER",
                            "code": "INVALID_PARAMETER", "message": str(exc)}), 400

        if requested_server:
            server = requested_server.upper()
            if server not in accounts:
                return jsonify({"status": "error", "error": "SERVER_NOT_FOUND",
                                "code": "SERVER_NOT_FOUND",
                                "message": f"Server '{server}' not found.",
                                "available_servers": list(accounts.keys())}), 400
            servers_to_try = [server]
        else:
            # IND first (own group), then everything else. Remaining scanned 2-2.
            servers_to_try = (["IND"] if "IND" in accounts else [])
            servers_to_try += [s for s in accounts if s != "IND"]

        def fetch_region(server):
            print(f"[accinfo] trying server={server} uid={uid_int}")
            result, guest_uid = _call_with_rotation(
                server,
                lambda auth: get_player_personal_show(
                    auth["serverUrl"], auth["token"], uid_int,
                    need_gallery_info=need_gallery_info,
                    call_sign_src=call_sign_src_int,
                    need_blacklist=need_blacklist,
                    need_spark_info=need_spark_info,
                ),
                context="accinfo",
            )
            return server, guest_uid, result

        if requested_server:
            try:
                server, guest_uid, result = fetch_region(servers_to_try[0])
                if result:
                    return jsonify(result), 200
                return jsonify({"status": "error", "error": "PLAYER_NOT_FOUND",
                                "code": "PLAYER_NOT_FOUND",
                                "message": PLAYER_NOT_FOUND_MSG,
                                "servers_checked": [server]}), 404
            except GarenaAPIError as exc:
                return jsonify({"status": "error", "error": exc.code,
                                "code": exc.code, "message": exc.message}), exc.status_code

        checked = []
        errors = []
        remaining = list(servers_to_try)

        # IND first, alone.
        if remaining and remaining[0] == "IND":
            try:
                server, guest_uid, result = fetch_region("IND")
                checked.append("IND")
                if result:
                    print(f"[accinfo] player found uid={uid_int} server=IND")
                    return jsonify(result), 200
            except Exception as exc:
                checked.append("IND")
                if isinstance(exc, GarenaAPIError):
                    status, code, message = exc.status_code, exc.code, exc.message
                else:
                    status, code, message = _classify_exception(exc, "accinfo")
                errors.append((status, code, message))
                print(f"[accinfo] IND failed: {code}")
            remaining = remaining[1:]

        # Remaining servers, 2-2 in parallel.
        # Grouped accounts share tokens: e.g. NA, BR, SAC, LATAM all reuse the
        # AMERICAS token cached under (AMERICAS, uid). 2 IDs active at once.
        for offset in range(0, len(remaining), 2):
            batch = remaining[offset:offset + 2]
            with ThreadPoolExecutor(max_workers=2) as executor:
                future_map = {executor.submit(fetch_region, server): server for server in batch}
                for future in as_completed(future_map):
                    server = future_map[future]
                    try:
                        found_server, guest_uid, result = future.result()
                        checked.append(found_server)
                        if result:
                            print(f"[accinfo] player found uid={uid_int} server={found_server}")
                            for pending in future_map:
                                if pending is not future:
                                    pending.cancel()
                            return jsonify(result), 200
                    except GarenaAPIError as exc:
                        checked.append(server)
                        errors.append((exc.status_code, exc.code, exc.message))
                        print(f"[accinfo] server={server} failed: {exc.code}")
                    except Exception as exc:
                        checked.append(server)
                        status, code, message = _classify_exception(exc, "accinfo")
                        errors.append((status, code, message))
                        print(f"[accinfo] server={server} failed: {code}")

        if errors and all(item[0] == 429 for item in errors) and len(checked) == len(servers_to_try):
            return jsonify({"status": "error", "error": "RATE_LIMIT_COOLDOWN",
                            "code": "RATE_LIMIT_COOLDOWN",
                            "message": "All checked regions are cooling down for this endpoint.",
                            "servers_checked": checked}), 429

        upstream_errors = [item for item in errors if item[0] >= 500]
        if upstream_errors:
            return jsonify({"status": "error", "error": "UPSTREAM_API_ERROR",
                            "code": "UPSTREAM_API_ERROR",
                            "message": "One or more game regions returned an upstream error.",
                            "servers_checked": checked}), 502

        auth_errors = [item for item in errors if item[0] == 401]
        if auth_errors and not any(item[0] == 404 for item in errors):
            return jsonify({"status": "error", "error": auth_errors[-1][1],
                            "code": auth_errors[-1][1],
                            "message": auth_errors[-1][2],
                            "servers_checked": checked}), 401

        return jsonify({"status": "error", "error": "PLAYER_NOT_FOUND",
                        "code": "PLAYER_NOT_FOUND",
                        "message": PLAYER_NOT_FOUND_MSG,
                        "servers_checked": checked}), 404

    except GarenaAPIError as exc:
        return jsonify({"status": "error", "error": exc.code,
                        "code": exc.code, "message": exc.message}), exc.status_code
    except Exception as exc:
        traceback.print_exc()
        status, code, message = _classify_exception(exc, "accinfo")
        return jsonify({"status": "error", "error": code,
                        "code": code, "message": message}), status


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

        data, _uid_used = _call_with_rotation(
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
            "metadata": {"server": server, "uid": uid,
                         "gamemode": gamemode, "matchmode": matchmode,
                         "guest_used": _uid_used,
                         "group": _group_of(server)},
        }), 200

    except GarenaAPIError as e:
        return jsonify({"success": False, "error": e.code, "message": e.message}), e.status_code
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

        result, _uid_used = _call_with_rotation(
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
    app.run(debug=False, host="0.0.0.0", port=5000)