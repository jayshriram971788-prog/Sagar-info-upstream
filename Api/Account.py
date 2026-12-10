import json
import requests

from Configuration.APIConfiguration import TOKEN_API_URL, TOKEN_API_TIMEOUT, SERVER_URLS, DEBUG


def get_authorization(uid, password, region):
    """Get the game authorization token from the configured external token API.

    Raises on failure so the caller (app.py) can surface the real reason:
      - requests.RequestException  -> HTTPError / Timeout / ConnectionError
                                      (has .response attached for HTTP errors)
      - ValueError                 -> invalid JSON, success=false, empty token,
                                      unsupported region
    """
    region = (region or "IND").upper()

    # 1. Network / HTTP errors are NOT swallowed — raise_for_status() throws
    #    requests.HTTPError with .response attached, which app.py's classifier reads.
    response = requests.get(
        TOKEN_API_URL,
        params={"uid": str(uid), "password": str(password)},
        timeout=TOKEN_API_TIMEOUT,
    )
    if not response.ok:
        # Never include response.url or the raw requests exception: the URL may
        # contain the guest password as a query parameter.
        raise RuntimeError(f"Token provider returned HTTP {response.status_code}")

    # 2. Invalid JSON — raise with a snippet of the body for debugging
    try:
        data = response.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Token provider returned invalid JSON") from None

    # 3. Token API said success=false — surface its own reason
    if not isinstance(data, dict) or data.get("success") is not True:
        reason = "unknown reason"
        if isinstance(data, dict):
            reason = (
                data.get("message")
                or data.get("error")
                or data.get("msg")
                or reason
            )
        else:
            reason = "non-object response"
        # Provider messages can contain account details; keep logs generic.
        raise ValueError(f"Token provider refused to issue a token ({str(reason)[:100]})")

    # 4. Missing token / unsupported region — raise instead of returning None
    token = data.get("token")
    response_region = str(data.get("region") or region).upper()
    server_url = SERVER_URLS.get(response_region) or SERVER_URLS.get(region)

    if not token:
        raise ValueError(
            f"Token API succeeded but returned empty token (region={response_region})"
        )
    if not server_url:
        raise ValueError(
            f"Unsupported region '{response_region}'. "
            f"Known regions: {list(SERVER_URLS.keys())}"
        )

    if DEBUG:
        print(f"[TokenAPI] token generated successfully for region={response_region}")
    return {"token": token, "serverUrl": server_url, "region": response_region}