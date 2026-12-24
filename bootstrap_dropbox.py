"""Run interactively on the owner's trusted computer only. Does not activate the worker."""
import base64
import getpass
import hashlib
import json
import os
import secrets
import subprocess
import sys
from urllib.parse import urlencode
import urllib.request
import warnings
import webbrowser

APP = "0zhaf1avpqu1m4a"
SCOPES = {"account_info.read", "files.metadata.read", "files.content.read", "files.content.write"}
REPO = "github.com/fesrix/footballi-bot"
SECRET = "FOOTBALLI_DROPBOX_BUNDLE"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def post(endpoint, body, access=None):
    if access:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + access}
    else:
        data, headers = urlencode(body).encode(), {}
    request = urllib.request.Request("https://api.dropboxapi.com/" + endpoint, data=data, headers=headers)
    with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
        if response.status != 200:
            raise ValueError
        return json.load(response)


def github(*args, data=b""):
    # No CLI debug tracing, token arguments, clipboard, dotenv, local secret files or CLI output.
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1")
    env.pop("GH_DEBUG", None)
    result = subprocess.run(["gh", "secret", *args, "--repo", REPO], input=data, capture_output=True,
                            env=env, timeout=45, check=True)
    return result.stdout


def direct_writer():
    """Owner-only alternative to gh. No token arguments, redirect, file or clipboard."""
    from nacl.public import PublicKey, SealedBox

    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("Temporary GitHub token for repository Secrets only (hidden): ").strip()
    if not token:
        raise ValueError

    def request(path, payload=None):
        url = "https://api.github.com/repos/fesrix/footballi-bot/actions/secrets" + path
        req = urllib.request.Request(url, method="GET" if payload is None else "PUT",
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                                     data=None if payload is None else json.dumps(payload).encode())
        with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as response:
            if payload is not None:
                if response.status not in (201, 204):
                    raise ValueError
                return
            return json.load(response)

    def absent():
        page = request("?per_page=100")
        if len(page["secrets"]) != page["total_count"] or any(r["name"] == SECRET for r in page["secrets"]):
            raise ValueError

    absent()
    def save(data):
        public = request("/public-key")
        encrypted = SealedBox(PublicKey(base64.b64decode(public["key"], validate=True))).encrypt(data)
        absent()
        request("/" + SECRET, {"key_id": public["key_id"], "encrypted_value": base64.b64encode(encrypted).decode()})
    return save


def bootstrap(*, no_gh=False):
    if not sys.stdin.isatty() or not sys.stdout.isatty() or os.getenv("CI") or os.getenv("GITHUB_ACTIONS"):
        raise ValueError
    writer = direct_writer() if no_gh else None
    existing = [] if writer else json.loads(github("list", "--json", "name", "--limit", "1000"))
    if any(row["name"] == SECRET for row in existing):
        print("Secret already exists. Refusing to replace the encryption key.")
        return
    print("Confirm this is your dedicated Basic account and Footballi Media Cache uses App Folder only.")
    if input("Type APP FOLDER to open Dropbox on this device: ") != "APP FOLDER":
        return
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = dict(client_id=APP, response_type="code", code_challenge_method="S256",
                  code_challenge=challenge, token_access_type="offline", scope=" ".join(sorted(SCOPES)))
    if not webbrowser.open("https://www.dropbox.com/oauth2/authorize?" + urlencode(params)):
        raise ValueError
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        code = getpass.getpass("Paste the one-time code here only (hidden): ").strip()
    if not code:
        return
    auth = post("oauth2/token", dict(client_id=APP, grant_type="authorization_code", code=code,
                                    code_verifier=verifier))
    if set(auth["scope"].split()) != SCOPES or not auth["refresh_token"]:
        raise ValueError
    access = auth["access_token"]
    owner = post("2/users/get_current_account", None, access)
    if (owner["account_id"] != auth["account_id"] or owner["account_type"][".tag"] != "basic"
            or owner.get("team") or owner.get("disabled")):
        raise ValueError
    quota = post("2/users/get_space_usage", None, access)
    if (quota["allocation"][".tag"] != "individual" or quota["used"] < 0
            or quota["allocation"]["allocated"] - quota["used"] < 1_500_000_000):
        raise ValueError
    listing = post("2/files/list_folder", {"path": "", "limit": 100}, access)
    if listing["has_more"] or listing["entries"]:
        raise ValueError
    print("Basic plan, sufficient free space and empty application folder confirmed.")
    if input("Type SAVE to store one Actions secret on fesrix/footballi-bot (no activation): ") != "SAVE":
        return
    bundle = dict(app=APP, scopes=sorted(SCOPES), refresh=auth["refresh_token"], account=owner["account_id"],
                  key=base64.b64encode(secrets.token_bytes(32)).decode())
    encoded = base64.b64encode(json.dumps(bundle).encode())
    if writer:
        writer(encoded)
    else:
        github("set", SECRET, data=encoded)
    print("Saved. Leave FOOTBALLI_DROPBOX_LIVE unset until activation is separately approved.")


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--no-gh"]):
            raise ValueError
        bootstrap(no_gh=bool(sys.argv[1:]))
    except (Exception, KeyboardInterrupt):
        sys.exit("Setup stopped. Verify app permissions, account, quota and GitHub access locally.")
