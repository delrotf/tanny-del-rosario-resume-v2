#!/usr/bin/env python3
"""Patch only public portfolio URLs in the existing V1/V2 Firebase Hosting releases.
Run in an authenticated Google Cloud Shell. Dry run by default; --apply publishes.
Does not rebuild Angular, delete releases, change IAM, or touch other Hosting sites.
"""
import argparse
import gzip
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://firebasehosting.googleapis.com/v1beta1/"
SITES = (
    ("tanny-del-rosario-resume", "tanny-del-rosario-resume"),
    ("test-bfbbe", "tanny-del-rosario-v2"),
)
REPLACEMENTS = {
    b"tanny-del-rosario-resume-v2.firebaseapp.com": b"tanny-del-rosario-v2.web.app",
    b"tanny-del-rosario-resume.firebaseapp.com": b"tanny-del-rosario-resume.web.app",
    b"employee-data-management-e025e.firebaseapp.com": b"employee-data-management-e025e.web.app",
}
TOKEN = None


def patch_urls(data):
    for old, new in REPLACEMENTS.items():
        for scheme in (b"https://", b"http://"):
            data = data.replace(scheme + old + b"/", b"https://" + new + b"/")
    return data


def request(url, method="GET", data=None, authenticated=False, binary=False):
    headers = {"Cache-Control": "no-cache", "Accept-Encoding": "identity"}
    if authenticated:
        if urllib.parse.urlsplit(url).hostname not in (
            "firebasehosting.googleapis.com", "upload-firebasehosting.googleapis.com"
        ):
            raise RuntimeError("Refusing to send credentials outside Firebase Hosting APIs")
        headers["Authorization"] = "Bearer " + TOKEN
    if data is not None:
        headers["Content-Type"] = "application/octet-stream" if binary else "application/json"
        if not binary:
            data = json.dumps(data).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=90) as response:
        raw = response.read()
        if binary or not authenticated:
            if response.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw
        return json.loads(raw or b"{}")


def api(path, method="GET", data=None):
    return request(API + path, method, data, authenticated=True)


def live_version(site):
    channel = api(f"sites/{site}/channels/live")
    version = channel["release"]["version"]["name"]
    if not version.startswith(f"sites/{site}/versions/"):
        raise RuntimeError(f"Unexpected live version for {site}")
    return version


def manifest(version):
    entries = {}
    page = ""
    while True:
        q = urllib.parse.urlencode({"pageSize": 1000, "status": "ACTIVE", **(
            {"pageToken": page} if page else {}
        )})
        result = api(f"{version}/files?{q}")
        for item in result.get("files", []):
            path = "/" + item["path"].lstrip("/")
            sha = item["hash"]
            if not re.fullmatch(r"[0-9a-f]{64}", sha) or path in entries:
                raise RuntimeError(f"Unexpected manifest item: {path}")
            entries[path] = sha
        page = result.get("nextPageToken", "")
        if not page:
            return entries


def fetch_file(site, path):
    url = f"https://{site}.web.app" + urllib.parse.quote(path, safe="/")
    return request(url + "?resume-link-check=" + str(time.time_ns()))


def plan(project, site):
    info = api(f"projects/{project}/sites/{site}")
    if info.get("defaultUrl", "").rstrip("/") != f"https://{site}.web.app":
        raise RuntimeError(f"Site verification failed: {site}")
    old = live_version(site)
    version = api(old)
    files = manifest(old)
    if not files or int(version["fileCount"]) != len(files):
        raise RuntimeError(f"Incomplete manifest for {site}; no changes made")
    changes = {}
    print(f"\n{site}: {len(files)} currently deployed files; prior version {old}")
    for path in sorted(files):
        if not path.lower().endswith((".html", ".htm", ".js", ".css", ".json")):
            continue
        data = fetch_file(site, path)
        revised = patch_urls(data)
        if revised != data:
            # Refuse to patch pages protected by script/style subresource integrity.
            # This conservative check prevents publishing a page with stale SRI.
            if path.lower().endswith((".html", ".htm")) and re.search(rb"\bintegrity\s*=", data, re.I):
                raise RuntimeError(f"Subresource integrity present in {path}; review manually")
            changes[path] = revised
            print("  URL correction:", path)
    # An index with integrity attributes could reference changed JS or CSS.
    if changes and any(p.lower().endswith((".js", ".css")) for p in changes):
        for path in files:
            if path.lower().endswith((".html", ".htm")) and re.search(
                rb"\bintegrity\s*=", fetch_file(site, path), re.I
            ):
                raise RuntimeError(f"Subresource integrity present in {path}; review manually")
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed while inspecting {site}; rerun")
    if not changes:
        print("  No matching old URLs remain.")
    return site, old, version, files, changes


def prepare(item):
    site, old, version, files, changes = item
    if not changes:
        return None
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed: {site}; rerun")
    new = api(f"sites/{site}/versions", "POST", {
        "config": version.get("config", {}),
        "labels": {"purpose": "resume-url-fix"},
    })["name"]
    if not new.startswith(f"sites/{site}/versions/"):
        raise RuntimeError("Unexpected new version")
    new_files = dict(files)
    uploads = {}
    for path, data in changes.items():
        compressed = gzip.compress(data, compresslevel=9, mtime=0)
        sha = hashlib.sha256(compressed).hexdigest()
        new_files[path] = sha
        uploads[sha] = compressed
    pairs = list(new_files.items())
    for start in range(0, len(pairs), 1000):
        result = api(new + ":populateFiles", "POST", {"files": dict(pairs[start:start+1000])})
        for sha in result.get("uploadRequiredHashes", []):
            if sha not in uploads:
                raise RuntimeError("Firebase requested an unchanged file; aborting before release")
            url = result["uploadUrl"].rstrip("/") + "/" + sha
            expected = "https://upload-firebasehosting.googleapis.com/upload/" + new + "/files/" + sha
            if url != expected:
                raise RuntimeError("Unexpected upload URL")
            request(url, "POST", uploads[sha], authenticated=True, binary=True)
    finalized = api(new + "?update_mask=status", "PATCH", {"status": "FINALIZED"})
    if finalized["status"] != "FINALIZED" or int(finalized["fileCount"]) != len(files):
        raise RuntimeError("Finalized version or its file count is incorrect")
    if manifest(new) != new_files:
        raise RuntimeError("Manifest verification failed; no release made")
    if finalized.get("config", {}) != version.get("config", {}):
        raise RuntimeError("Serving configuration changed; no release made")
    print(f"Verified staged version {new}: all {len(files)} file paths preserved.")
    return site, old, new, changes


def publish(prepared):
    site, old, new, changes = prepared
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed: {site}; refusing release")
    print(f"Publishing {new} (rollback version: {old})")
    api(f"sites/{site}/releases?" + urllib.parse.urlencode({"versionName": new}),
        "POST", {"message": "Correct archived resume web.app URLs"})
    if live_version(site) != new:
        raise RuntimeError(f"Could not verify new release for {site}")
    for path, expected in changes.items():
        for attempt in range(6):
            if fetch_file(site, path) == expected:
                break
            time.sleep(4)
        else:
            raise RuntimeError(f"Release exists but live bytes not yet verified: {site}{path}")
    print(f"SUCCESS: https://{site}.web.app/ — links updated, live files verified.")


def main():
    global TOKEN
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Stage and publish URL corrections")
    args = parser.parse_args()
    TOKEN = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()
    if not TOKEN:
        raise RuntimeError("Google Cloud authentication required")
    items = [plan(project, site) for project, site in SITES]
    if not args.apply:
        print("\nDry run complete. To publish, rerun with --apply.")
        return
    if not any(item[-1] for item in items):
        print("Nothing to change.")
        return
    if input("\nPublish these URL-only corrections to the two listed resume sites? [y/N] ").lower() != "y":
        print("Cancelled; no changes made.")
        return
    # Prepare both verified manifests before publishing either live release.
    prepared = [p for item in items if (p := prepare(item)) is not None]
    for p in prepared:
        publish(p)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        print(f"Firebase/HTTP request failed: {error.code} {error.reason}", file=sys.stderr)
        print(error.read().decode(errors="replace")[:1000], file=sys.stderr)
        sys.exit(1)
    except (RuntimeError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        sys.exit(1)
