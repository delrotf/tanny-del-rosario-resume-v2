#!/usr/bin/env python3
"""Patch only public portfolio URLs in the existing V1/V2 Firebase Hosting releases.
Run in an authenticated Google Cloud Shell. Dry run by default; --apply publishes.
Does not rebuild Angular, delete releases, change IAM, or touch other Hosting sites.
"""
import argparse
import base64
import html
from html.parser import HTMLParser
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



def public_text_path(path):
    # Preserve tool metadata and dotfiles verbatim; never read or patch them.
    return not any(part.startswith(".") for part in path.split("/") if part) and path.lower().endswith(
        (".html", ".htm", ".js", ".css", ".json")
    )


def sri_value(algorithm, data):
    return base64.b64encode(hashlib.new(algorithm, data).digest()).decode("ascii")


def replace_attr(tag, name, value):
    pattern = re.compile(
        r"(\s" + re.escape(name) + r"\s*=\s*)(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", re.I
    )
    result, count = pattern.subn(lambda m: m.group(1) + '"' + html.escape(value, quote=True) + '"', tag, count=1)
    if count != 1:
        raise RuntimeError(f"Could not safely update {name} attribute")
    return result


def update_html_asset_refs(data, site, path, original_files, changes):
    """Keep unrelated SRI attributes byte-for-byte; refresh changed local assets."""
    text = data.decode("utf-8")
    edits = {}
    origin = f"https://{site}.web.app"
    page_url = origin + path

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag not in ("script", "link"):
                return
            attrs = dict(attrs)
            attr = "src" if tag == "script" else "href"
            raw_url = attrs.get(attr)
            if not raw_url:
                return
            resolved = urllib.parse.urlsplit(urllib.parse.urljoin(page_url, raw_url))
            if resolved.scheme != "https" or resolved.netloc != f"{site}.web.app":
                return
            asset = urllib.parse.unquote(resolved.path)
            if asset not in changes or not asset.lower().endswith((".js", ".css")):
                return
            raw_tag = self.get_starttag_text()
            revised = raw_tag
            integrity = attrs.get("integrity")
            if integrity:
                new_tokens = []
                matched_original = False
                for token in integrity.split():
                    match = re.fullmatch(r"(sha256|sha384|sha512)-([^?]+)(\?.*)?", token)
                    if not match:
                        raise RuntimeError(f"Unsupported local integrity token for {asset}")
                    algorithm, digest, options = match.groups()
                    if sri_value(algorithm, original_files[asset]) == digest:
                        matched_original = True
                    new_tokens.append(algorithm + "-" + sri_value(algorithm, changes[asset]) + (options or ""))
                if not matched_original:
                    raise RuntimeError(f"Existing integrity does not match downloaded asset {asset}")
                revised = replace_attr(revised, "integrity", " ".join(new_tokens))
            # Asset paths remain intact. A content-derived query invalidates stale browser caches.
            u = urllib.parse.urlsplit(raw_url)
            query = u.query
            key = "resume-links=" + hashlib.sha256(changes[asset]).hexdigest()[:12]
            query = query + "&" + key if query else key
            updated_url = urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, query, u.fragment))
            revised = replace_attr(revised, attr, updated_url)
            edits[raw_tag] = revised
            print("  Updated local asset reference:", asset, "(SRI refreshed)" if integrity else "(cache-busted)")
        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

    parser = Parser(convert_charrefs=True)
    parser.feed(text)
    parser.close()
    # Replace entire original start tags without reserializing the historical HTML.
    for old, new in edits.items():
        text = text.replace(old, new)
    return text.encode("utf-8")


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
    original_files = {}
    print(f"\n{site}: {len(files)} currently deployed files; prior version {old}")
    for path in sorted(files):
        if not public_text_path(path):
            continue
        data = fetch_file(site, path)
        original_files[path] = data
        revised = patch_urls(data)
        if revised != data:
            changes[path] = revised
            print("  URL correction:", path)
    if any(p.lower().endswith((".js", ".css")) for p in changes):
        for path, original in original_files.items():
            if not path.lower().endswith((".html", ".htm")):
                continue
            base = changes.get(path, original)
            revised = update_html_asset_refs(base, site, path, original_files, changes)
            if revised != base:
                changes[path] = revised
                print("  Asset reference correction:", path)
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed while inspecting {site}; rerun")
    if not changes:
        print("  No matching old URLs remain.")
    return site, old, version, files, changes


def wait_for_manifest(name, expected, config, status):
    # Full manifest validation is authoritative; some responses omit fileCount.
    for attempt in range(12):
        version = api(name)
        current = manifest(name)
        if version.get("status") == status and current == expected:
            count = version.get("fileCount")
            if status != "FINALIZED" or count is None or int(count) == len(expected):
                if version.get("config", {}) != config:
                    raise RuntimeError("Serving configuration changed; no release made")
                return
        if attempt < 11:
            time.sleep(3)
    raise RuntimeError(f"{status} version/manifest verification failed; no release made")


def clone_unchanged(site, old, paths, files, config):
    # Firebase's documented incremental update flow clones a release, excluding
    # the exact files to be replaced. Existing blobs never need reuploading.
    patterns = ["^/?" + re.escape(path.lstrip("/")) + "$" for path in sorted(paths)]
    op = api(f"sites/{site}/versions:clone", "POST", {
        "sourceVersion": old,
        "finalize": False,
        "exclude": {"regexes": patterns},
    })
    name = op.get("name", "").lstrip("/")
    if not re.fullmatch(r"projects/[^/]+/operations/[^/]+", name):
        raise RuntimeError(f"Unexpected clone operation name: {name}")
    print(f"Cloning unchanged files from {old}")
    for attempt in range(120):
        if op.get("done"):
            break
        time.sleep(2)
        op = api(name)
    else:
        raise RuntimeError("Clone did not complete; no release made")
    if op.get("error"):
        raise RuntimeError("Clone failed: " + str(op["error"]))
    new = op.get("response", {}).get("name", "").lstrip("/")
    if not new.startswith(f"sites/{site}/versions/"):
        raise RuntimeError(f"Unexpected cloned version: {new}")
    print(f"Staging version {new}")
    unchanged = {p: h for p, h in files.items() if p not in paths}
    wait_for_manifest(new, unchanged, config, "CREATED")
    print(f"Verified {len(unchanged)} unchanged cloned file paths.")
    return new


def prepare(item, reusable=None):
    site, old, version, files, changes = item
    if not changes:
        return None
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed: {site}; rerun")
    config = version.get("config", {})
    new_files = dict(files)
    uploads = {}
    modified = {}
    for path, data in changes.items():
        compressed = gzip.compress(data, compresslevel=9, mtime=0)
        sha = hashlib.sha256(compressed).hexdigest()
        new_files[path] = sha
        modified[path] = sha
        uploads[sha] = compressed
    # Reuse an earlier fully staged version only if every hash, configuration,
    # and finalized status still matches this run's planned changes.
    if reusable:
        wait_for_manifest(reusable, new_files, config, "FINALIZED")
        print(f"Reusing verified staged version {reusable}: all {len(files)} file paths preserved.")
        return site, old, reusable, changes
    new = clone_unchanged(site, old, set(modified), files, config)
    pairs = list(modified.items())
    for start in range(0, len(pairs), 1000):
        result = api(new + ":populateFiles", "POST", {"files": dict(pairs[start:start+1000])})
        for sha in result.get("uploadRequiredHashes", []):
            if sha not in uploads:
                raise RuntimeError("Unexpected file upload request; no release made")
            url = result["uploadUrl"].rstrip("/") + "/" + sha
            expected = "https://upload-firebasehosting.googleapis.com/upload/" + new + "/files/" + sha
            if url != expected:
                raise RuntimeError("Unexpected upload URL")
            request(url, "POST", uploads[sha], authenticated=True, binary=True)
    result = api(new + "?update_mask=status", "PATCH", {"status": "FINALIZED"})
    if result.get("status") not in (None, "FINALIZED"):
        raise RuntimeError("Firebase did not finalize the staged version")
    wait_for_manifest(new, new_files, config, "FINALIZED")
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
    parser.add_argument("--reuse-version", action="append", default=[],
                        help="Reuse a previously finalized sites/SITE/versions/VERSION if its manifest matches")
    args = parser.parse_args()
    reusable = {}
    for name in args.reuse_version:
        match = re.fullmatch(r"sites/([^/]+)/versions/([A-Za-z0-9_-]+)", name)
        if not match or match.group(1) not in {site for _, site in SITES} or match.group(1) in reusable:
            parser.error("Specify one valid staged version per target site")
        reusable[match.group(1)] = name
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
    prepared = [p for item in items if (p := prepare(item, reusable.get(item[0]))) is not None]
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
