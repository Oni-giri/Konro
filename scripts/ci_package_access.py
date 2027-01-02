"""Check GHCR before publishing. Does not upload an image or create a tag."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import sys
from urllib.parse import urlsplit


def request(
    method: str, path: str, auth: str = "", *, expect: int = 200
) -> tuple[bytes, str]:
    # Only ever contact GHCR. Never follow redirects with credentials, or
    # reproduce an error body (which could contain credentials) in the logs.
    connection = http.client.HTTPSConnection("ghcr.io", timeout=30)
    try:
        connection.request(method, path, headers={"Authorization": auth} if auth else {})
        response = connection.getresponse()
        if response.status != expect:
            raise RuntimeError(f"GHCR {method} returned HTTP {response.status}")
        return response.read(1024 * 1024), response.getheader("Location", "")
    finally:
        connection.close()


def check(image: str, actor: str, password: str) -> None:
    if image not in ("ghcr.io/oni-giri/konro", "ghcr.io/oni-giri/act-ci"):
        raise ValueError("Unexpected release repository")
    if not actor or not password:
        raise ValueError("Missing Actions credentials")
    repo = image.removeprefix("ghcr.io/")
    url = f"/token?service=ghcr.io&scope=repository:{repo}:pull"
    data, _ = request("GET", url)
    anonymous = json.loads(data)["token"]
    listing, _ = request("GET", f"/v2/{repo}/tags/list?n=1", f"Bearer {anonymous}")
    if not json.loads(listing).get("tags"):
        raise RuntimeError("Provision a public package with a non-release tag first")

    # Begin an empty OCI upload and cancel it. A token response alone can
    # silently grant fewer scopes than requested. No blob or manifest is sent.
    login = base64.b64encode(f"{actor}:{password}".encode()).decode("ascii")
    data, _ = request("GET", url + ",push", f"Basic {login}")
    auth = "Bearer " + json.loads(data)["token"]
    prefix = f"/v2/{repo}/blobs/uploads/"
    _, location = request("POST", prefix, auth, expect=202)
    target = urlsplit(location)
    if (
        target.scheme not in ("", "https")
        or target.netloc not in ("", "ghcr.io")
        or not re.fullmatch(rf"/v2/{re.escape(repo)}/blobs/uploads?/[A-Za-z0-9_-][A-Za-z0-9_.-]*", target.path)
    ):
        raise RuntimeError("Unexpected GHCR upload location")
    try:
        request("DELETE", target.path + ("?" + target.query if target.query else ""), auth, expect=204)
    except (OSError, RuntimeError, http.client.HTTPException):
        # OCI permits registries to expire an abandoned upload instead.
        print("GHCR will expire the unused upload session.")


if __name__ == "__main__":
    for key in ("KONRO_IMAGE_REPO", "KONRO_COMPAT_IMAGE_REPO"):
        try:
            check(os.environ[key], os.environ["GITHUB_ACTOR"], os.environ["GH_TOKEN"])
        except Exception:
            sys.exit(f"Check {key} is public and grants Konro Actions write access.")
        print(f"{key} is publicly readable and permits uploads.")
