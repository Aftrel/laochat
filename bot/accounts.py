import base64
import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import jwt
import requests
import win32crypt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(os.environ["LOCALAPPDATA"]) / "QQGroupChatBot"
ROOT.mkdir(exist_ok=True)
LOCK = threading.RLock()
AUTH = "https://auth.openai.com/api/accounts"
API = "https://api.openai.com/v1"
BASE = "http://127.0.0.1:18471"
CALLBACK = BASE + "/auth/callback"
SCOPE = "chatgpt.tokens.use.direct"
PENDING = {}


def read(name):
    with LOCK:
        path = ROOT / (name + ".dat")
        if not path.exists():
            return {}
        return json.loads(win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 0)[1])


def save(name, data):
    with LOCK:
        buf = win32crypt.CryptProtectData(json.dumps(data).encode(), None, None, None, None, 0)
        tmp = ROOT / (name + ".tmp")
        tmp.write_bytes(buf)
        tmp.replace(ROOT / (name + ".dat"))


def auth_url(*, switch=False):
    with LOCK:
        host = read("host")
        if not host:
            host = {"id": "urn:uuid:" + str(uuid.uuid4())}
            save("host", host)
        active = read("chatgpt")
        account = read("previous-registration") if switch else active
        state, nonce, verifier = [secrets.token_urlsafe(40) for _ in range(3)]
        for expired in [k for k, v in PENDING.items() if v[2] <= time.monotonic()]:
            del PENDING[expired]
        if len(PENDING) >= 16:
            del PENDING[next(iter(PENDING))]
        PENDING[state] = (nonce, verifier, time.monotonic() + 900, active.get("sub"),
                          account.get("sub"), account.get("client_id"), switch)
        params = dict(client_id=account.get("client_id", "dynamic_agent_client"),
                      ext_agent_host_id=host["id"], scope="openid email profile offline_access resource.invoke " + SCOPE,
                      resource=API, state=state, nonce=nonce, response_type="code", redirect_uri=CALLBACK,
                      code_challenge_method="S256", code_challenge=base64.urlsafe_b64encode(
                          hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="))
        if not account:
            params["agent_name_hint"] = "QQ Group Chat Bot"
        return AUTH + "/authorize?" + urlencode(params)


def exchange(form):
    r = requests.post(AUTH + "/oauth/token", data={**form, "resource": API}, timeout=20)
    r.raise_for_status()
    return r.json()


def complete_auth(query, *, check_model):
    with LOCK:
        pending = PENDING.pop(query.get("state"), None)
        if not pending or time.monotonic() > pending[2] or "error" in query:
            raise ValueError("授权已取消或过期")
        old = read("chatgpt")
        nonce, verifier, _, started_as, expected_sub, expected_client, switch = pending
        if old.get("sub") != started_as:
            raise ValueError("当前账号已变更，请重新发起授权")
        client = query.get("client_id", expected_client)
        if not client or client == "dynamic_agent_client" or expected_client and expected_client != client:
            raise ValueError("授权应用不匹配")
        token = exchange(dict(client_id=client, code=query["code"], grant_type="authorization_code",
                              code_verifier=verifier, redirect_uri=CALLBACK))
        keys = jwt.PyJWKClient("https://auth.openai.com/.well-known/jwks.json", timeout=15)
        claims = jwt.decode(token["id_token"], keys.get_signing_key_from_jwt(token["id_token"]).key,
                            algorithms=["RS256"], audience=client, issuer="https://auth.openai.com",
                            options={"require": ["exp", "sub", "nonce"]})
        if claims["nonce"] != nonce or expected_sub and claims["sub"] != expected_sub:
            raise ValueError("账号验证失败")
        if switch and claims["sub"] == started_as:
            raise ValueError("选中的是原账号，未切换")
        if SCOPE not in token.get("scope", "").split():
            raise ValueError("账号未授予套餐用量权限")
        if not token.get("refresh_token"):
            raise ValueError("未取得持续授权，原账号未变")
        model = check_model(token["access_token"])
        if switch and old:
            # Keep only the registration for reauthorization, never a second live token set.
            save("previous-registration", {"client_id": old["client_id"], "sub": old["sub"]})
        save("chatgpt", {**token, "client_id": client, "sub": claims["sub"],
                         "expires": time.time() + int(token["expires_in"])})
        PENDING.clear()
        return model


def access_token():
    with LOCK:
        old = read("chatgpt")
        if old["expires"] < time.time() + 90:
            new = exchange(dict(client_id=old["client_id"], grant_type="refresh_token",
                                refresh_token=old["refresh_token"]))
            if SCOPE not in new.get("scope", old["scope"]).split():
                raise ValueError("需要重新授权套餐用量")
            old.update(new, expires=time.time() + int(new["expires_in"]))
            save("chatgpt", old)
        return old["access_token"]


def qq_request(method, data):
    r = requests.post("https://q.qq.com/lite/" + method, json=data, timeout=15)
    r.raise_for_status()
    result = r.json()
    if int(result["retcode"]) != 0:
        raise ValueError("QQ 绑定接口返回 " + str(result["retcode"]))
    return result["data"]


def qq_begin():
    key = secrets.token_bytes(32)
    task = qq_request("create_bind_task", {"key": base64.b64encode(key).decode()})["task_id"]
    url = "https://q.qq.com/qqbot/openclaw/connect.html?" + urlencode({"task_id": task, "_wv": 2})
    return task, key, url


def qq_poll(task, key):
    data = qq_request("poll_bind_result", {"task_id": task})
    status = int(data.get("status", 0))
    if status == 2:
        raw = base64.b64decode(data["bot_encrypt_secret"], validate=True)
        secret = AESGCM(key).decrypt(raw[:12], raw[12:], None).decode()
        save("qq", {"id": str(data["bot_appid"]), "secret": secret})
    return status


def bind_existing(app_id, secret):
    app_id, secret = app_id.strip(), secret.strip()
    if not app_id.isascii() or not app_id.isdigit() or not 1 <= len(app_id) <= 32 or not 1 <= len(secret) <= 256:
        raise ValueError("请填写该机器人的 AppID 和 AppSecret。")
    response = requests.post("https://bots.qq.com/app/getAppAccessToken",
                             json={"appId": app_id, "clientSecret": secret}, timeout=15)
    response.raise_for_status()
    if not response.json().get("access_token"):
        raise ValueError("QQ 未接受这组凭证，请核对 AppID 和 AppSecret。")
    save("qq", {"id": app_id, "secret": secret})
