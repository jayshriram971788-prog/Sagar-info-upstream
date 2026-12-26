import json
import requests

import Proto.compiled.PlayerPersonalShow_pb2
import Proto.compiled.PlayerStats_pb2
import Proto.compiled.PlayerCSStats_pb2
import Proto.compiled.SearchAccountByName_pb2
from Configuration.APIConfiguration import RELEASEVERSION, DEBUG
from Utilities.until import encode_protobuf, decode_protobuf


def _headers(token):
    return {
        "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 13; A063 Build/TKQ1.221220.001)",
        "Connection": "Keep-Alive",
        "Accept-Encoding": "gzip",
        "Authorization": f"Bearer {token}",
        "X-Unity-Version": "2018.4.11f1",
        "X-GA": "v1 1",
        "ReleaseVersion": RELEASEVERSION,
        "Content-Type": "application/x-www-form-urlencoded",
    }


def search_account_by_keyword(server_url, token, keyword):
    payload = encode_protobuf({"keyword": str(keyword)}, Proto.compiled.SearchAccountByName_pb2.request())
    response = requests.post(
        f"{server_url}/FuzzySearchAccountByName",
        data=payload, headers=_headers(token), timeout=20,
    )
    response.raise_for_status()
    return decode_protobuf(response.content, Proto.compiled.SearchAccountByName_pb2.response)


def get_player_personal_show(
    server_url,
    token,
    account_id,
    need_gallery_info=False,
    call_sign_src=7,
    need_blacklist=True,
    need_spark_info=False,
):
    """Fetch player personal information with optional gallery/blacklist/spark data."""

    proto = Proto.compiled.PlayerPersonalShow_pb2.request()
    fields = proto.DESCRIPTOR.fields_by_name

    data = {
        "accountId": int(account_id),
        "callSignSrc": int(call_sign_src),
    }

    # Only set fields present in the compiled schema, so older generated
    # protobuf modules remain compatible.
    optional_values = {
        "needGalleryInfo": bool(need_gallery_info),
        "needBlacklist": bool(need_blacklist),
        "needSparkInfo": bool(need_spark_info),
    }
    for field_name, value in optional_values.items():
        if field_name in fields:
            data[field_name] = value

    payload = encode_protobuf(data, proto)

    response = requests.post(
        f"{server_url}/GetPlayerPersonalShow",
        data=payload,
        headers=_headers(token),
        timeout=30,
    )

    # Garena can return 400 when the requested account cannot
    # be returned by this endpoint.
    if response.status_code == 400:
        return None

    response.raise_for_status()

    return decode_protobuf(
        response.content,
        Proto.compiled.PlayerPersonalShow_pb2.response
    )

def get_player_stats(token, server_url, mode, uid, match_type="CAREER"):
    if not str(uid).isdigit():
        raise ValueError("UID must be numeric")
    mode = mode.lower()
    match_type = match_type.upper()
    if mode not in ("br", "cs"):
        raise ValueError("Gamemode must be 'br' or 'cs'")
    if match_type not in ("CAREER", "NORMAL", "RANKED"):
        raise ValueError("Matchmode must be CAREER, NORMAL, or RANKED")

    if mode == "br":
        mapping = {"CAREER": 0, "NORMAL": 1, "RANKED": 2}
        url = f"{server_url}/GetPlayerStats"
        proto = Proto.compiled.PlayerStats_pb2
        data = {"accountid": int(uid), "matchmode": mapping[match_type]}
    else:
        mapping = {"CAREER": 0, "NORMAL": 1, "RANKED": 6}
        url = f"{server_url}/GetPlayerTCStats"
        proto = Proto.compiled.PlayerCSStats_pb2
        data = {"accountid": int(uid), "gamemode": 15, "matchmode": mapping[match_type]}

    payload = encode_protobuf(data, proto.request())
    response = requests.post(url, data=payload, headers=_headers(token), timeout=30)
    response.raise_for_status()
    return decode_protobuf(response.content, proto.response)
