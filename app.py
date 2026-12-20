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
# FIX #1: values are (status, code, msg) — matches what _classify_exception returns.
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
    # FIX #2: honour GarenaAPIError status/code/message instead of guessing.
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
    Return: {"IND": [ {"uid", "password"}, ... ], ...}  # always lists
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
        if pool:
            out[server.upper()] = pool
    return out


accounts = _normalize_accounts(load_accounts())

app = Flask(__name__)
CORS(app)


# ----------------------------- Token cache + rotation -----------------------------
TOKEN_CACHE_TTL   = 6 * 60 * 60      # 6 hours per uid (shared across servers)
COOLDOWN_SECONDS  = 300              # skip a 429/401'd guest on THIS server for this long
                                     # (bumped from 90s — Garena rate limits last longer)

# Token cache is keyed by `uid` only — one credential, one fetch, reused
# for every server that uses the same account.
_token_cache      = {}               # uid -> {"auth": dict, "expires_at": float}
_token_cache_lock = threading.RLock()

# Cooldown stays per (server, uid) — a 401 on SG doesn't block the same
# token from working on BD (region-locking is server-specific).
_cooldown         = {}               # (server, uid) -> monotonic expiry
_cooldown_lock    = threading.RLock()

_rr               = defaultdict(int) # server -> counter
_rr_lock          = threading.Lock()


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

    # All candidates on cooldown — pick the one that recovers soonest.
    with _cooldown_lock:
        return min(candidates,
                   key=lambda a: _cooldown.get((server, a["uid"]), 0))


def _auth_for(server, account):
    """Return auth dict for a specific guest account.

    Cache is keyed by `uid` (credential), so the same guest configured
    under several servers (SG, BD, PK, ...) only fetches ONE token.
    """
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


def _call_with_rotation(server, fn, context=""):
    """
    Run fn(auth) -> result, rotating to another guest in the same region
    whenever:
      - the guest's token cannot be generated (dead / invalid credentials), or
      - the real Garena call returns 401 / 429.
    Returns (result, uid_used).
    """
    pool = accounts.get(server, [])
    if not pool:
        raise GarenaAPIError(
            f"No guest accounts configured for server '{server}'.",
            500, "NO_ACCOUNTS",
        )

    tried = set()
    last_exc = None
    last_status, last_code, last_msg = 500, "INTERNAL_SERVER_ERROR", "Unknown error"

    for _ in range(len(pool)):
        account = _pick_account(server, exclude_uids=tried)
        uid = account["uid"]
        if uid in tried:
            break              # all guests already attempted
        tried.add(uid)

        # (1) Get a token for THIS specific guest.
        try:
            auth = _auth_for(server, account)
        except Exception as e:
            last_exc = e
            last_status, last_code, last_msg = _classify_exception(
                e, context=f"auth(server={server})"
            )
            print(f"[rotation] auth failed for {server}/{uid} "
                  f"({last_code}), trying next guest")
            _mark_cooldown(server, uid)
            _invalidate_authorization(uid)
            continue

        # (2) Real Garena call.
        try:
            return fn(auth), uid
        except Exception as e:
            last_exc = e
            last_status, last_code, last_msg = _classify_exception(e, context=context)
            if last_status in (429, 401):
                _mark_cooldown(server, uid)
                _invalidate_authorization(uid)
                print(f"[rotation] {server}/{uid} -> {last_code}, trying next guest")
                continue
            # Non-rotatable (404 player-not-found, validation, 5xx) → stop.
            raise

    # Every guest in this region was attempted and failed.
    if isinstance(last_exc, TokenGenerationException):
        raise last_exc
    if last_status == 429:
        raise GarenaAPIError(last_msg, 429, "ALL_GUESTS_EXHAUSTED")
    raise last_exc or GarenaAPIError(
        "All guest accounts for this region are rate-limited or unavailable.",
        429, "ALL_GUESTS_EXHAUSTED",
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
            servers_to_try = []
            if "IND" in accounts:
                servers_to_try.append("IND")
            for s in accounts.keys():
                if s not in servers_to_try:
                    servers_to_try.append(s)

        # FIX #3: track the real failure reason across servers instead of
        # blindly falling through to a 404 PLAYER_NOT_FOUND.
        last_error = None
        last_status = None
        last_code = None
        last_msg = None
        saw_not_found = False
        saw_upstream_error = False

        for server in servers_to_try:
            try:
                print(f"[accinfo] trying server={server} uid={uid_int}")
                result, _uid_used = _call_with_rotation(
                    server,
                    lambda auth: get_player_personal_show(
                        auth["serverUrl"], auth["token"],
                        uid_int, bool(need_gallery_info), call_sign_src_int,
                    ),
                    context=f"accinfo(server={server})",
                )
                if result:
                    print(f"[accinfo] player found uid={uid_int} server={server} guest={_uid_used}")
                    return json.dumps(result, indent=2, ensure_ascii=False), 200, {
                        "Content-Type": "application/json; charset=utf-8",
                    }
                # Empty result -> player genuinely not on this server
                saw_not_found = True
                print(f"[accinfo] player not found on server={server}")

            except Exception as e:
                last_error = e
                status, code, message = _classify_exception(
                    e, context=f"accinfo(server={server})"
                )
                last_status, last_code, last_msg = status, code, message

                # Region's guest pool is fully exhausted -> fail fast with 429.
                if status == 429:
                    retry_after = getattr(
                        getattr(e, "response", None), "headers", {}
                    ).get("Retry-After")
                    payload = {
                        "status": "error",
                        "error": "RATE_LIMIT_EXCEEDED",
                        "code": "RATE_LIMIT_EXCEEDED",
                        "message": message,
                        "server": server,
                    }
                    if retry_after:
                        payload["retry_after"] = retry_after
                    return jsonify(payload), 429, (
                        {"Retry-After": retry_after} if retry_after else {}
                    )

                if code == "PLAYER_NOT_FOUND":
                    saw_not_found = True
                else:
                    # 502 / 503 / 504 / 500 / etc — a real upstream failure
                    saw_upstream_error = True

                print(f"[accinfo] server={server} failed ({type(e).__name__}): {code}")
                continue

        # --- Fallback logic ------------------------------------------------
        # If any server couldn't be checked due to an upstream error, report
        # that error instead of lying with a 404 PLAYER_NOT_FOUND.
        if saw_upstream_error and last_status is not None:
            print(f"[accinfo] uid={uid_int} upstream error: {last_code} ({last_status})")
            return jsonify({
                "status": "error",
                "error": last_code,
                "code": last_code,
                "message": last_msg,
                "servers_checked": servers_to_try,
            }), last_status

        print(f"[accinfo] player uid={uid_int} not found in any server: {servers_to_try}")
        return jsonify({
            "status": "error", "error": "PLAYER_NOT_FOUND",
            "code": "PLAYER_NOT_FOUND", "message": PLAYER_NOT_FOUND_MSG,
            "servers_checked": servers_to_try,
        }), 404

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
                         "guest_used": _uid_used},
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
    app.run(debug=True, host="0.0.0.0", port=5000)