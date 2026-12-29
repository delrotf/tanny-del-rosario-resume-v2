#!/usr/bin/env python3
"""Synchronize V1 and V2 résumé content with the current public V3 profile.
Run in an authenticated Google Cloud Shell. Dry run by default; --apply stages and publishes only the two listed sites.
Preserves the old designs, all original paths, Firebase serving settings, and rollback releases.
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


ADAPTER = '/* Shared public résumé data adapter. Preserves legacy assets while providing responsive screen and print layouts. */\n(function () {\n  \'use strict\';\n  const snapshot = /*__PROFILE__*/ null;\n  const source = \'https://tanny-del-rosario-resume-v3.web.app/profile.json\';\n  const version3 = \'https://tanny-del-rosario-resume-v3.web.app/\';\n  const months = [\'jan\',\'feb\',\'mar\',\'apr\',\'may\',\'jun\',\'jul\',\'aug\',\'sep\',\'oct\',\'nov\',\'dec\'];\n  const esc = value => String(value == null ? \'\' : value).replace(/[&<>"\']/g, c => ({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',\'"\':\'&quot;\',"\'":\'&#39;\'}[c]));\n  const safeUrl = value => { try { const u = new URL(value); return u.protocol === \'https:\' || u.protocol === \'http:\' ? u.href : \'\'; } catch (_) { return \'\'; } };\n  const dateKey = (value, yearOnly = false) => {\n    const date = String(value || \'\').trim().toLowerCase();\n    if (date === \'present\') return Number.MAX_SAFE_INTEGER;\n    if (yearOnly && /^\\d{4}$/.test(date)) return Number(date)*12;\n    const numeric = /^(\\d{4})[-/](\\d{1,2})(?:[-/]\\d{1,2})?$/.exec(date);\n    if (numeric) return Number(numeric[2])>=1 && Number(numeric[2])<=12 ? Number(numeric[1])*12+Number(numeric[2])-1 : -1;\n    const named = /^([a-z]+)\\.?\\s+(\\d{4})$/.exec(date);\n    const m = named ? months.indexOf(named[1].slice(0,3)) : -1;\n    return m>=0 ? Number(named[2])*12+m : -1;\n  };\n  function valid(p) {\n    return !!p && p.name === \'Tanny del Rosario\' && typeof p.headline === \'string\' &&\n      [\'summary\',\'skillGroups\',\'experience\',\'projects\',\'education\',\'certifications\',\'development\',\'awards\',\'languages\'].every(k => Array.isArray(p[k])) &&\n      p.experience.length > 0 && p.projects.length > 0 &&\n      p.experience.every(x => x && typeof x.title === \'string\' && typeof x.company === \'string\' && Array.isArray(x.highlights)) &&\n      p.projects.every(x => x && typeof x.title === \'string\') &&\n      p.skillGroups.every(x => x && typeof x.title === \'string\' && Array.isArray(x.skills)) &&\n      p.source && typeof p.source.capturedAt === \'string\';\n  }\n  function totals(p, asOf = new Date()) {\n    const now = asOf.getFullYear()*12+asOf.getMonth();\n    function interval(x) {\n      const start = dateKey(x.start), end = Math.min(dateKey(x.end),now);\n      return start >= 0 && start <= now && end >= start ? {start,end,role:x} : null;\n    }\n    const dated = p.experience.map(interval).filter(Boolean);\n    const work = dated.length ? Math.max(...dated.map(x=>x.end))-Math.min(...dated.map(x=>x.start)) : 0;\n    const leadPattern = /\\b(?:(?:software(?: engineering| development)?|engineering|development|technical|technology|it|project|program|delivery) manager|(?:technical|tech|engineering|development|team|software) lead|lead (?:software|engineering|developer)|(?:engineering|technology|development) director|director of (?:engineering|technology|development)|head of (?:engineering|technology|development)|cto|chief technology officer)\\b/i;\n    const b=p.leadershipBaseline, bm=b?dateKey(b.asOf):-1;\n    const baseline=!!b && bm>=0 && bm<=now && Number.isFinite(b.years) && b.years>=0;\n    const spans=dated.filter(x=>x.role.leadership===undefined?leadPattern.test(x.role.title):x.role.leadership)\n      .concat(p.projects.filter(x=>x.leadership===true).map(interval).filter(Boolean))\n      .map(x=>({start:baseline?Math.max(x.start,bm):x.start,end:x.end})).filter(x=>x.end>x.start).sort((a,b)=>a.start-b.start);\n    let duration=0, end=-Infinity;\n    for (const x of spans) { duration+=Math.max(0,x.end-Math.max(x.start,end)); end=Math.max(end,x.end); }\n    return {experienceYears:Math.floor(work/12),leadershipYears:Math.floor((baseline?b.years:0)+duration/12)};\n  }\n  const fmt = (s,t) => String(s || \'\').replace(/\\{\\{experienceYears\\}\\}/g,t.experienceYears).replace(/\\{\\{leadershipYears\\}\\}/g,t.leadershipYears);\n  const updateDate = p => [\'capturedAt\',\'reviewedAt\',\'projectsReviewedAt\',\'importedAt\'].map(k=>p.source[k]).filter(x=>typeof x===\'string\' && /^\\d{4}-\\d{2}-\\d{2}$/.test(x) && !Number.isNaN(Date.parse(x+\'T00:00:00Z\'))).sort().pop()||\'\';\n  const projectDate = x => x.start && x.end ? x.start===x.end?x.start:x.start+\' – \'+x.end : x.start?\'Started \'+x.start:x.end && x.end!==\'Present\'?\'Ended \'+x.end:\'\';\n  const sortedProjects = p => p.projects.slice().sort((a,b)=>dateKey(b.start,true)-dateKey(a.start,true)||dateKey(b.end,true)-dateKey(a.end,true));\n  const items = a => (a||[]).map(x=>\'<li>\'+esc(x)+\'</li>\').join(\'\');\n  const list = (a,cls) => \'<ul class="\'+cls+\'">\'+items(a)+\'</ul>\';\n  const chips = (a,bootstrap) => bootstrap ? (a||[]).map(x=>\'<span class="badge badge-pill badge-light mr-1 mb-1 resume-sync-chip">\'+esc(x)+\'</span>\').join(\' \') : esc((a||[]).join(\', \'));\n  const link = (url,text,cls=\'\') => safeUrl(url)?\'<a class="\'+cls+\'" href="\'+esc(safeUrl(url))+\'" target="_blank" rel="noopener noreferrer">\'+esc(text)+\'</a>\':esc(text);\n  const roster = (p,t) => [p.headline,p.specialties,t.experienceYears+\' years of experience · \'+t.leadershipYears+\' years in management and technical leadership\'];\n  const summary = (p,t) => items([p.introduction,...p.summary.map(x=>fmt(x,t))]);\n  function credentialGroups(p,v2) {\n    const proof = [\'\',\'\', \'/assets/cloudbadge.JPG\',\'/assets/SCWCD.png\',\'/assets/SCJP2.png\',\'/assets/SCJP1.png\'];\n    const proofByTitle={\n      \'IBM Certified Application Developer – Cloud Platform V1\':proof[2],\n      \'Sun Certified Web Component Developer for J2EE 1.4 (SCWCD)\':proof[3],\n      \'Sun Certified Programmer for the Java 2 Platform 1.2\':proof[4],\n      \'Sun Certified Programmer for Java 1.1 Releases\':proof[5]\n    };\n    const certs=p.certifications.map(c=>\'<li><strong>\'+esc(c.title)+\'</strong>\'+esc([c.issuer,c.date].filter(Boolean).join(\' · \') ? \' — \'+[c.issuer,c.date].filter(Boolean).join(\' · \') : \'\')+(v2 && proofByTitle[c.title]?\' · <a href="\'+proofByTitle[c.title]+\'" target="_blank" rel="noopener">View certificate</a>\':\'\')+\'</li>\').join(\'\');\n    const education=p.education.map(x=>\'<li><strong>\'+esc(x.degree)+\'</strong> — \'+esc(x.institution)+\' · \'+esc(x.dates)+\'</li>\').join(\'\');\n    const awards=p.awards.map(x=>\'<li><strong>\'+esc(x.title)+\'</strong> — \'+esc(x.organization)+\'</li>\').join(\'\');\n    return [\n      {id:\'education\',title:\'Education\',entries:education},\n      {id:\'certifications\',title:\'Certifications\',entries:certs},\n      {id:\'development\',title:\'Professional Development\',entries:items(p.development)},\n      {id:\'awards\',title:\'Honors and Awards\',entries:awards},\n      {id:\'languages\',title:\'Languages\',entries:(v2?p.languages.map(x=>\'<li><strong>\'+esc(x.name)+\'</strong> — \'+esc(x.proficiency)+\'</li>\').join(\'\'):items(p.languages.map(x=>x.name+\' — \'+x.proficiency)))}\n    ];\n  }\n  function credentials(p,v2) {\n    return credentialGroups(p,v2).map(g=>\'<h3>\'+g.title+\'</h3><ul>\'+g.entries+\'</ul>\').join(\'\');\n  }\n  function v1Credentials(p) {\n    const groups=credentialGroups(p,false);\n    return [groups[1],groups[0],...groups.slice(2)];\n  }\n  function v1CredentialCards(p) {\n    return v1Credentials(p).map(g=>\'<section id="resume-v1-\'+g.id+\'" class="resume-sync-credential-card" aria-labelledby="resume-v1-heading-\'+g.id+\'"><h2 id="resume-v1-heading-\'+g.id+\'">\'+g.title+\'</h2><ul class="resume-sync-credential-list">\'+g.entries+\'</ul></section>\').join(\'\');\n  }\n\n  function role(x,v2) {\n    return \'<li class="resume-sync-role"><article class="article-history-item"><h3>\'+esc(x.title)+\'</h3><h6>\'+esc(x.company)+\'</h6><p><span class="period">\'+esc(projectDate(x))+\'</span>\'+(x.arrangement?\' · \'+esc(x.arrangement):\'\')+\'</p>\'+list(x.highlights,\'list-history-detail\')+(x.technologies?.length?\'<p><strong>Technologies:</strong> \'+chips(x.technologies,v2)+\'</p>\':\'\')+\'</article></li>\';\n  }\n  // Preserve the two legacy portfolio destinations on their V1 project cards.\n  // The canonical profile may later provide an updated URL for either project.\n  const v1ProjectLinks = {\n    \'project-management-portal\':\'https://project-management-portal.herokuapp.com/\',\n    \'employee-data\':\'https://employee-data-management-e025e.web.app/\'\n  };\n  function project(x,v2,index,total,desktop) {\n    const url=safeUrl(x.url)||(!v2?safeUrl(v1ProjectLinks[x.id]):\'\');\n    const title=esc(x.title)+(url?\' \'+link(url,\'Open site\',v2?\'btn btn-sm btn-outline-secondary\':\'resume-sync-link\'):\'\');\n    const meta=[x.associatedWith,projectDate(x)].filter(Boolean).map(esc).join(\' · \');\n    const desc=x.description?\'<p>\'+esc(x.description)+\'</p>\':\'\';\n    const tech=x.skills?.length?\'<p><strong>Skills:</strong> \'+chips(x.skills,v2)+\'</p>\':\'\';\n    if(v2) {\n      const number=total-index, anchor=\'resume-project-\'+number;\n      return \'<li class="timeline-inverted resume-sync-project">\'+(desktop?\'<span class="anchor" id="\'+anchor+\'"></span><div class="timeline-badge">\'+number+\'</div>\':\'\')+\'<div class="timeline-panel"><div class="timeline-heading"><h4>\'+title+\'</h4><h6>\'+meta+\'</h6></div><div class="timeline-body">\'+desc+tech+\'</div></div></li>\';\n    }\n    return \'<li class="card resume-sync-project"><article><h5>\'+title+\'</h5><p>\'+meta+\'</p>\'+desc+tech+\'</article></li>\';\n  }\n  function v1PrintHtml(p,t,projects,date) {\n    const urlLabel=(url)=>link(url,safeUrl(url).replace(/^https?:\\/\\//,\'\').replace(/\\/$/,\'\'));\n    const section=(title,content,cls=\'\')=>\'<section class="\'+cls+\'"><h2>\'+esc(title)+\'</h2>\'+content+\'</section>\';\n    const roles=p.experience.map(x=>\'<article class="print-entry"><h3>\'+esc(x.title)+\' — \'+esc(x.company)+\'</h3><p class="print-meta">\'+esc([projectDate(x),x.arrangement].filter(Boolean).join(\' · \'))+\'</p>\'+list(x.highlights,\'print-highlights\')+(x.technologies?.length?\'<p><strong>Technologies:</strong> \'+chips(x.technologies,false)+\'</p>\':\'\')+\'</article>\').join(\'\');\n    const projectEntries=projects.map(x=>{\n      const url=safeUrl(x.url)||safeUrl(v1ProjectLinks[x.id]);\n      return \'<article class="print-entry"><h3>\'+esc(x.title)+\'</h3><p class="print-meta">\'+esc([x.associatedWith,projectDate(x)].filter(Boolean).join(\' · \'))+\'</p>\'+(x.description?\'<p>\'+esc(x.description)+\'</p>\':\'\')+(x.skills?.length?\'<p><strong>Skills:</strong> \'+chips(x.skills,false)+\'</p>\':\'\')+(url?\'<p>\'+urlLabel(url)+\'</p>\':\'\')+\'</article>\';\n    }).join(\'\');\n    return \'<div class="print-heading"><h1>\'+esc(p.firstName||\'Tanny\')+\' <span class="resume-sync-family">\'+esc(p.lastName||\'del Rosario\')+\'</span></h1><p class="print-headline">\'+esc(p.headline)+\'</p><p>\'+esc(p.specialties)+\'</p><p>\'+esc(roster(p,t)[2])+\'</p><p class="print-contact">\'+esc(p.location)+(p.contactEmail?\' · \'+esc(p.contactEmail):\'\')+(safeUrl(p.linkedinUrl)?\' · \'+urlLabel(p.linkedinUrl):\'\')+\'</p><p class="print-contact">\'+urlLabel(version3)+\'</p></div>\'+\n      section(\'Professional Profile\',[p.introduction,...p.summary.map(x=>fmt(x,t))].map(x=>\'<p>\'+esc(x)+\'</p>\').join(\'\'),\'print-summary\')+\n      section(\'Career History\',roles)+\n      section(\'Key Skills\',\'<ul class="print-credentials">\'+p.skillGroups.map(g=>\'<li><strong>\'+esc(g.title)+\':</strong> \'+chips(g.skills,false)+\'</li>\').join(\'\')+\'</ul>\')+\n      v1Credentials(p).map(g=>section(g.title,\'<ul class="print-credentials">\'+g.entries+\'</ul>\')).join(\'\')+\n      section(\'Projects (\'+projects.length+\')\',projectEntries)+\n      (date?\'<p class="print-updated">Last updated: \'+esc(date)+\'</p>\':\'\');\n  }\n  function setupV1Print(p,t,projects,date) {\n    let print=document.getElementById(\'resume-v1-print\');\n    if(!print){print=document.createElement(\'article\');print.id=\'resume-v1-print\';print.className=\'resume-sync-generated\';document.body.append(print);}\n    if(print.dataset.revision!==String(revision)) {\n      print.innerHTML=v1PrintHtml(p,t,projects,date);\n      print.dataset.revision=String(revision);\n    }\n  }\n  // Render directly from the same live profile as the screen résumé. The\n  // print document is isolated from the legacy Angular/Bootstrap cards.\n  function v2PrintHtml(p,t,projects,date) {\n    const urlLabel=url=>link(url,safeUrl(url).replace(/^https?:\\/\\//,\'\').replace(/\\/$/,\'\'));\n    const section=(title,content,cls=\'\')=>\'<section class="v2-print-section \'+cls+\'"><h2>\'+esc(title)+\'</h2>\'+content+\'</section>\';\n    const entries=content=>\'<ul class="v2-print-facts">\'+content+\'</ul>\';\n    const roles=p.experience.map(x=>\'<article class="v2-print-entry v2-print-role"><h3>\'+esc(x.title)+\'</h3><p class="v2-print-company">\'+esc(x.company)+\'</p><p class="v2-print-meta">\'+esc([projectDate(x),x.arrangement].filter(Boolean).join(\' · \'))+\'</p>\'+list(x.highlights,\'v2-print-highlights\')+(x.technologies?.length?\'<p><strong>Technologies:</strong> \'+chips(x.technologies,false)+\'</p>\':\'\')+\'</article>\').join(\'\');\n    const projectEntries=projects.map(x=>{\n      const url=safeUrl(x.url);\n      return \'<article class="v2-print-entry v2-print-project"><h3>\'+esc(x.title)+\'</h3><p class="v2-print-meta">\'+esc([x.associatedWith,projectDate(x)].filter(Boolean).join(\' · \'))+\'</p>\'+(x.description?\'<p>\'+esc(x.description)+\'</p>\':\'\')+(x.skills?.length?\'<p><strong>Skills:</strong> \'+chips(x.skills,false)+\'</p>\':\'\')+(url?\'<p class="v2-print-url">\'+urlLabel(url)+\'</p>\':\'\')+\'</article>\';\n    }).join(\'\');\n    const proof={\n      \'IBM Certified Application Developer – Cloud Platform V1\':\'cloudbadge.JPG\',\n      \'Sun Certified Web Component Developer for J2EE 1.4 (SCWCD)\':\'SCWCD.png\',\n      \'Sun Certified Programmer for the Java 2 Platform 1.2\':\'SCJP2.png\',\n      \'Sun Certified Programmer for Java 1.1 Releases\':\'SCJP1.png\'\n    };\n    const certs=p.certifications.map(c=>\'<li><strong>\'+esc(c.title)+\'</strong>\'+([c.issuer,c.date].filter(Boolean).length?\' — \'+esc([c.issuer,c.date].filter(Boolean).join(\' · \')):\'\')+(proof[c.title]?\' · \'+link(\'https://tanny-del-rosario-v2.web.app/assets/\'+proof[c.title],\'Certificate\'):\'\')+\'</li>\').join(\'\');\n    return \'<div class="v2-print-heading"><h1>\'+esc(p.firstName||\'Tanny\')+\' <span class="resume-sync-family">\'+esc(p.lastName||\'del Rosario\')+\'</span></h1><p class="v2-print-headline">\'+esc(p.headline)+\'</p><p>\'+esc(p.specialties)+\'</p><p>\'+esc(roster(p,t)[2])+\'</p><p class="v2-print-contact">\'+esc(p.location)+(p.contactEmail?\' · \'+esc(p.contactEmail):\'\')+(safeUrl(p.linkedinUrl)?\' · \'+urlLabel(p.linkedinUrl):\'\')+\'</p><p class="v2-print-contact">Latest résumé: \'+urlLabel(version3)+\'</p></div>\'+\n      section(\'Professional Profile\',[p.introduction,...p.summary.map(x=>fmt(x,t))].filter(Boolean).map(x=>\'<p>\'+esc(x)+\'</p>\').join(\'\'),\'v2-print-summary\')+\n      section(\'Career History\',roles)+\n      section(\'Key Skills\',entries(p.skillGroups.map(g=>\'<li><strong>\'+esc(g.title)+\':</strong> \'+chips(g.skills,false)+\'</li>\').join(\'\')))+\n      section(\'Education\',entries(p.education.map(x=>\'<li><strong>\'+esc(x.degree)+\'</strong> — \'+esc(x.institution)+\' · \'+esc(x.dates)+\'</li>\').join(\'\')))+\n      section(\'Certifications\',entries(certs))+\n      section(\'Professional Development\',entries(items(p.development)))+\n      section(\'Honors and Awards\',entries(p.awards.map(x=>\'<li><strong>\'+esc(x.title)+\'</strong> — \'+esc(x.organization)+\'</li>\').join(\'\')))+\n      section(\'Languages\',entries(p.languages.map(x=>\'<li><strong>\'+esc(x.name)+\'</strong> — \'+esc(x.proficiency)+\'</li>\').join(\'\')))+\n      section(\'Projects (\'+projects.length+\')\',projectEntries)+\n      (date?\'<p class="v2-print-updated">Last updated: \'+esc(date)+\'</p>\':\'\');\n  }\n  function setupV2Print(p,t,projects,date) {\n    let print=document.getElementById(\'resume-v2-print\');\n    if(!print){print=document.createElement(\'article\');print.id=\'resume-v2-print\';print.className=\'resume-sync-generated\';document.body.append(print);}\n    if(print.dataset.revision!==String(revision)){\n      print.innerHTML=v2PrintHtml(p,t,projects,date);\n      print.dataset.revision=String(revision);\n    }\n    // Optional printer-friendly preview; the existing Print résumé button\n    // on the normal page still opens the browser\'s native print dialog.\n    if(new URLSearchParams(location.search).get(\'print\')===\'1\'){\n      document.documentElement.setAttribute(\'data-resume-print-preview\',\'\');\n      if(!document.getElementById(\'resume-v2-print-tools\')){\n        const tools=document.createElement(\'nav\');\n        tools.id=\'resume-v2-print-tools\';tools.setAttribute(\'aria-label\',\'Print preview controls\');\n        tools.innerHTML=\'<a class="v2-preview-back" href="https://tanny-del-rosario-v2.web.app/">Back to online résumé</a><button type="button" class="v2-preview-print">Print or save as PDF</button>\';\n        tools.querySelector(\'button\').addEventListener(\'click\',()=>window.print());\n        print.before(tools);\n      }\n    }\n  }\n  const seen = new WeakMap();\n  let profile=snapshot, revision=0, scheduled=false;\n  function stamp(node,html,tag,cls) {\n    // Preserve original Angular-managed nodes. Hide them, and render the shared\n    // data alongside them; Angular can unmount/recreate the tab normally.\n    if(!node) return;\n    const prev=seen.get(node);\n    if(prev?.revision===revision && prev.generated?.isConnected) return;\n    if(prev?.generated) prev.generated.remove();\n    const next=document.createElement(tag || node.tagName.toLowerCase());\n    next.className=cls==null?node.className:cls;\n    next.classList.add(\'resume-sync-generated\');\n    if(node.hasAttribute(\'reversed\')) next.setAttribute(\'reversed\',\'\');\n    next.innerHTML=html;\n    // Keep Angular emulated-encapsulation styling for original component CSS.\n    const attrs=[...node.attributes].filter(a=>a.name.startsWith(\'_ngcontent-\'));\n    for(const el of [next,...next.querySelectorAll(\'*\')]) for(const a of attrs)el.setAttribute(a.name,\'\');\n    node.classList.add(\'resume-sync-original\');\n    node.setAttribute(\'aria-hidden\',\'true\');\n    node.after(next);\n    seen.set(node,{revision,generated:next});\n  }\n  const original = (root,selector) => [...root.querySelectorAll(selector)].filter(x=>!x.closest(\'.resume-sync-generated\'));\n  const first = (root,selector) => original(root,selector)[0];\n  // V1 keeps its own recognizable palette, portrait and certificate badges.\n  // The print-only document uses a separate ink-saving layout with the same profile.\n  const v1LayoutStyle = `\n@media screen {\n html[data-resume-version=v1] body {margin:0;background:#6e6c5a;color:#37402d;font-family:"Segoe UI",Arial,sans-serif;line-height:1.48}\n html[data-resume-version=v1] header,html[data-resume-version=v1] footer {width:min(calc(100% - 32px),1080px);margin:0 auto;padding:14px 0;color:#f3f1d6;line-height:1.8}\n html[data-resume-version=v1] header a {color:#fff;text-decoration:none}\n html[data-resume-version=v1] header a:hover {text-decoration:underline}\n html[data-resume-version=v1] header::after {color:#f3f1d6}\n html[data-resume-version=v1] header.resume-sync-print-header {display:flex;justify-content:flex-end;align-items:center;padding:12px 0}\n html[data-resume-version=v1] header.resume-sync-print-header::after {content:none}\n html[data-resume-version=v1] .resume-sync-print {display:inline-flex;align-items:center;gap:8px;background:#f3f1d6;color:#303c29;border:1px solid #c9ce9e;border-radius:8px;font:600 .9rem "Segoe UI",Arial,sans-serif;padding:8px 13px;cursor:pointer}\n html[data-resume-version=v1] .resume-sync-print:hover {background:#c9ce9e}\n html[data-resume-version=v1] .resume-sync-print:focus-visible {outline:2px solid #fff;outline-offset:3px}\n html[data-resume-version=v1] .resume-sync-print img {width:21px;height:21px;object-fit:contain;vertical-align:middle;margin:0}\n html[data-resume-version=v1] main {width:min(calc(100% - 32px),1080px);margin:0 auto;display:block}\n html[data-resume-version=v1] main>.divflex {width:100%;max-width:none;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px;align-items:start;margin:0 0 26px}\n html[data-resume-version=v1] main>.divflex>.divflex {display:contents}\n html[data-resume-version=v1] main>.divflex>.article-skill {grid-column:1/-1}\n html[data-resume-version=v1] .resume-sync-credential-sections {display:grid;grid-column:1/-1;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px;align-items:start;width:100%;max-width:none;margin:0;padding:0}\n html[data-resume-version=v1] .resume-sync-credential-card {width:100%;min-width:0;background:#f3f1d6;border-radius:14px;overflow:hidden;box-shadow:0 4px 12px #0002}\n html[data-resume-version=v1] #resume-v1-certifications {grid-column:1/-1}\n html[data-resume-version=v1] .resume-sync-credential-card .resume-sync-credential-list {background:transparent;box-shadow:none;margin:0;padding:5px 18px;list-style:none}\n html[data-resume-version=v1] .resume-sync-credential-list>li {padding:10px 0;line-height:1.5;border-bottom:1px solid #c8c6a0}\n html[data-resume-version=v1] .resume-sync-credential-list>li:last-child {border-bottom:0}\n\n html[data-resume-version=v1] #profilecard {grid-column:1/-1;display:grid;grid-template-columns:minmax(250px,30%) minmax(0,1fr);grid-template-rows:auto 1fr;gap:5px 24px;width:100%;max-width:none;margin:0;padding:0;border-radius:16px;background:#b7bf84;align-items:stretch;overflow:hidden;transform:none}\n html[data-resume-version=v1] #profilecard figure {display:contents}\n html[data-resume-version=v1] #profilepic {grid-column:1;grid-row:1/3;display:block;width:100%;max-width:none;height:100%;min-height:0;align-self:stretch;object-fit:cover;object-position:center;border-radius:0;margin:0;padding:0}\n html[data-resume-version=v1] #profilecard figcaption {grid-column:2;grid-row:1;min-width:0;align-self:end;padding:14px 20px 0 0}\n html[data-resume-version=v1] #profilecard h1 {font-size:clamp(1.65rem,4vw,2.7rem);line-height:1.12;letter-spacing:-.035em;background:none;text-align:left;margin:0;color:#303c29}\n html[data-resume-version=v1] #profilecard h1::first-letter {font-size:inherit}\n html[data-resume-version=v1] #profilecard figcaption p {text-align:left;margin:6px 0 0}\n html[data-resume-version=v1] #profilecard figcaption a {color:#303c29;text-decoration:underline}\n html[data-resume-version=v1] #profilecard>article {grid-column:2;grid-row:2;min-width:0;align-self:start;padding:0 20px 14px 0}\n html[data-resume-version=v1] #profilecard .list-styleless {text-align:left;margin:0 0 8px;line-height:1.35;padding:0}\n html[data-resume-version=v1] #profilecard .list-styleless li:first-child {font-size:1.2rem;font-weight:700;margin-bottom:3px}\n html[data-resume-version=v1] #profilecard .article-certification {justify-content:flex-start;gap:10px;flex-wrap:wrap}\n html[data-resume-version=v1] #profilecard .badge {max-width:50px;max-height:50px;width:auto;height:auto;flex:0 0 auto;object-fit:contain;margin:0;padding:0}\n html[data-resume-version=v1] #profilecard .badge:hover {transform:scale(1.08)}\n html[data-resume-version=v1] main>.divflex>.article-profile {grid-column:1/-1}\n html[data-resume-version=v1] .article-profile,html[data-resume-version=v1] .article-skill,html[data-resume-version=v1] .article-course {width:100%;max-width:none;min-width:0;flex:none;margin:0;padding:0;background:#f3f1d6;border-radius:14px;overflow:hidden;box-shadow:0 4px 12px #0002}\n html[data-resume-version=v1] main h2 {font-size:1.15rem;line-height:1.4;font-weight:700;border-radius:12px 12px 0 0;background:#c9ce9e;color:#303c29;box-shadow:none;padding:13px 18px;margin:0;border-bottom:1px solid #999d6d}\n html[data-resume-version=v1] main h2::first-letter {font-size:inherit}\n html[data-resume-version=v1] .article-profile .resume-sync-generated,html[data-resume-version=v1] .article-skill .resume-sync-generated {background:transparent;box-shadow:none;margin:0;padding:8px 18px;list-style:none}\n html[data-resume-version=v1] .article-profile .resume-sync-generated>li,html[data-resume-version=v1] .article-skill .resume-sync-generated>li {padding:10px 0;margin:0;background:transparent;border-bottom:1px solid #c8c6a0;line-height:1.5}\n html[data-resume-version=v1] .article-profile .resume-sync-generated>li:last-child,html[data-resume-version=v1] .article-skill .resume-sync-generated>li:last-child {border-bottom:0}\n html[data-resume-version=v1] .article-course .resume-sync-credentials {background:transparent;box-shadow:none;margin:0;padding:10px 18px 18px}\n html[data-resume-version=v1] .article-course .resume-sync-credentials h3 {font-size:1rem;color:#38482f;padding-bottom:5px;border-bottom:1px solid #c8c6a0;margin:14px 0 8px}\n html[data-resume-version=v1] .article-course .resume-sync-credentials li {padding-bottom:6px}\n html[data-resume-version=v1] main>.article-history,html[data-resume-version=v1] main>#resume-sync-all-projects {width:100%;max-width:none;margin:0 0 26px}\n html[data-resume-version=v1] main>.article-history>h2 {border-radius:12px;margin-bottom:10px}\n html[data-resume-version=v1] .article-history>.list-history.resume-sync-generated {display:grid;gap:12px;margin:0;padding:0;background:transparent;box-shadow:none;list-style:none}\n html[data-resume-version=v1] .resume-sync-role {background:#f3f1d6;border-radius:12px;padding:18px 20px!important;margin:0!important;box-shadow:0 3px 9px #0002;list-style:none}\n html[data-resume-version=v1] .resume-sync-role .article-history-item {display:block}\n html[data-resume-version=v1] .resume-sync-role h3 {display:block;font-size:1.15rem;color:#303c29;margin:0 0 5px}\n html[data-resume-version=v1] .resume-sync-role h6 {font-size:.95rem;color:#4a523a;margin:0}\n html[data-resume-version=v1] .resume-sync-role .list-history-detail {padding-left:20px}\n html[data-resume-version=v1] #resume-sync-all-projects .list-project {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;justify-content:stretch;margin:0;padding:0;list-style:none;background:transparent;box-shadow:none}\n html[data-resume-version=v1] #resume-sync-all-projects .resume-sync-project.card {width:100%;max-width:none;min-width:0;flex:none;margin:0;padding:18px;border-radius:12px;background:#f3f1d6;box-shadow:0 3px 9px #0002;transform:none;overflow-wrap:anywhere}\n html[data-resume-version=v1] #resume-sync-all-projects .resume-sync-project h5 {display:block;font-size:1.08rem;line-height:1.3;color:#303c29;margin:0 0 6px}\n html[data-resume-version=v1] #resume-sync-all-projects .resume-sync-project p {margin:7px 0}\n html[data-resume-version=v1] main a {color:#38482f;text-decoration:underline}\n html[data-resume-version=v1] footer {text-align:right}\n}\n@media screen and (max-width:760px) {\n html[data-resume-version=v1] main,html[data-resume-version=v1] header,html[data-resume-version=v1] footer {width:calc(100% - 24px)}\n html[data-resume-version=v1] main>.divflex {grid-template-columns:minmax(0,1fr);gap:16px}\n html[data-resume-version=v1] .resume-sync-credential-sections {grid-template-columns:minmax(0,1fr);gap:16px}\n html[data-resume-version=v1] #profilecard {grid-template-columns:minmax(0,1fr);grid-template-rows:auto auto auto;padding:0;gap:8px;text-align:center}\n html[data-resume-version=v1] #profilepic {grid-column:1;grid-row:1;width:100%;height:auto;max-width:none;justify-self:stretch;align-self:start;object-fit:contain}\n html[data-resume-version=v1] #profilecard figcaption {grid-column:1;grid-row:2;padding:6px 14px 0}\n html[data-resume-version=v1] #profilecard h1,html[data-resume-version=v1] #profilecard figcaption p {text-align:center}\n html[data-resume-version=v1] #profilecard>article {grid-column:1;grid-row:3;padding:0 14px 14px}\n html[data-resume-version=v1] #profilecard .list-styleless {text-align:center}\n html[data-resume-version=v1] #profilecard .article-certification {justify-content:center;gap:12px}\n html[data-resume-version=v1] #resume-sync-all-projects .list-project {grid-template-columns:minmax(0,1fr)}\n html[data-resume-version=v1] #resume-sync-all-projects .resume-sync-project.card {max-width:none!important;min-width:0!important}\n html[data-resume-version=v1] .resume-sync-role {padding:14px!important}\n}\n`;\n  const v1PrintStyle = `\nhtml[data-resume-version=v1] #resume-v1-print {display:none}\n@media print {\n @page resume-v1 {\n   size:A4;\n   margin:13mm 15mm 16mm;\n   @bottom-left {content:"Tanny del Rosario · Résumé";font:8pt Arial,sans-serif;color:#444}\n   @bottom-right {content:"Page " counter(page) " of " counter(pages);font:8pt Arial,sans-serif;color:#444}\n }\n html[data-resume-version=v1],html[data-resume-version=v1] body {margin:0!important;padding:0!important;background:#fff!important;color:#111!important;height:auto!important;overflow:visible!important}\n html[data-resume-version=v1] body>*:not(#resume-v1-print) {display:none!important}\n html[data-resume-version=v1] #resume-v1-print {page:resume-v1;display:block!important;box-sizing:border-box;width:100%;margin:0;padding:0;font:10.5pt/1.36 Arial,sans-serif;color:#111;overflow:visible;background:#fff}\n #resume-v1-print * {box-sizing:border-box;box-shadow:none!important;text-shadow:none!important;background:transparent!important;max-width:none;white-space:normal;overflow-wrap:anywhere}\n #resume-v1-print h1,#resume-v1-print h2,#resume-v1-print h3,#resume-v1-print p,#resume-v1-print ul {margin:0;padding:0;text-align:left;color:#111}\n #resume-v1-print h1::first-letter,#resume-v1-print h2::first-letter {font-size:inherit}\n #resume-v1-print .resume-sync-family {white-space:nowrap}\n #resume-v1-print .print-heading {border-bottom:1pt solid #222;padding:0 0 8pt;margin:0 0 10pt;break-inside:avoid;page-break-inside:avoid}\n #resume-v1-print h1 {font:700 24pt/1.12 Arial,sans-serif;letter-spacing:-.35pt;margin-bottom:3pt}\n #resume-v1-print .print-headline {font-weight:bold;font-size:13pt;margin:0 0 3pt}\n #resume-v1-print .print-contact,#resume-v1-print .print-meta {font-size:9.5pt;color:#333}\n #resume-v1-print .print-contact {margin-top:3pt}\n #resume-v1-print h2 {display:block;font-size:12pt;line-height:1.25;font-weight:bold;border-bottom:.6pt solid #777;margin:11pt 0 5pt;padding:0 0 3pt;break-after:avoid;page-break-after:avoid}\n #resume-v1-print h3 {display:block;font-size:10.8pt;font-weight:bold;line-height:1.25;margin:0 0 2pt;break-after:avoid;page-break-after:avoid}\n #resume-v1-print .print-entry {display:block;margin:0 0 8pt;padding:0;break-inside:avoid-page;page-break-inside:avoid}\n #resume-v1-print .print-entry p {margin:2pt 0}\n #resume-v1-print p,#resume-v1-print li {orphans:2;widows:2}\n #resume-v1-print .print-summary p {margin-bottom:4pt}\n #resume-v1-print ul {padding-left:13pt;list-style-position:outside}\n #resume-v1-print li {margin:0 0 2pt;padding:0;break-inside:avoid;page-break-inside:avoid}\n #resume-v1-print .print-credentials {padding:0;list-style:none}\n #resume-v1-print .print-credentials li {margin:0 0 4pt}\n #resume-v1-print a {color:#111!important;text-decoration:underline;font-weight:normal}\n #resume-v1-print .print-updated {margin-top:10pt;padding-top:5pt;border-top:.5pt solid #999;text-align:right;color:#333;font-size:9pt}\n}\n`;\n  const v2PrintStyle = `\n#resume-v2-print,#resume-v2-print-tools {display:none}\n#resume-v2-print {box-sizing:border-box;font:10.5pt/1.36 Arial,sans-serif;color:#111;background:#fff;overflow:visible;overflow-wrap:anywhere}\n#resume-v2-print * {box-sizing:border-box;box-shadow:none!important;text-shadow:none!important;background:transparent!important;max-width:none;white-space:normal;overflow-wrap:anywhere}\n#resume-v2-print h1,#resume-v2-print h2,#resume-v2-print h3,#resume-v2-print p,#resume-v2-print ul {margin:0;padding:0;text-align:left;color:#111}\n#resume-v2-print .resume-sync-family {white-space:nowrap}\n#resume-v2-print .v2-print-heading {border-bottom:1pt solid #222;padding:0 0 8pt;margin:0 0 10pt;break-inside:avoid;page-break-inside:avoid}\n#resume-v2-print h1 {font:700 24pt/1.12 Arial,sans-serif;letter-spacing:-.3pt;margin:0 0 3pt}\n#resume-v2-print .v2-print-headline {font-size:13pt;font-weight:700;margin:0 0 3pt}\n#resume-v2-print .v2-print-contact,#resume-v2-print .v2-print-meta {font-size:9.5pt;color:#333}\n#resume-v2-print .v2-print-contact {margin-top:3pt}\n#resume-v2-print h2 {font-size:12pt;line-height:1.25;font-weight:700;border-bottom:.6pt solid #777;margin:11pt 0 6pt;padding:0 0 3pt;break-after:avoid-page;page-break-after:avoid}\n#resume-v2-print h3 {font-size:10.8pt;font-weight:700;line-height:1.25;margin:0 0 2pt;break-after:avoid-page;page-break-after:avoid}\n#resume-v2-print .v2-print-company {font-weight:600}\n#resume-v2-print .v2-print-entry {display:block;margin:0 0 8pt;padding:0;break-inside:avoid-page;page-break-inside:avoid}\n#resume-v2-print .v2-print-entry p {margin:2pt 0}\n#resume-v2-print p,#resume-v2-print li {orphans:2;widows:2}\n#resume-v2-print .v2-print-summary p {margin-bottom:4pt}\n#resume-v2-print ul {padding-left:13pt;list-style-position:outside}\n#resume-v2-print li {margin:0 0 2pt;padding:0;break-inside:avoid;page-break-inside:avoid}\n#resume-v2-print .v2-print-facts {padding:0;list-style:none}\n#resume-v2-print .v2-print-facts li {margin:0 0 4pt}\n#resume-v2-print a {color:#111!important;text-decoration:underline;font-weight:normal}\n#resume-v2-print .v2-print-updated {margin-top:10pt;padding-top:5pt;border-top:.5pt solid #999;text-align:right;color:#333;font-size:9pt}\n@media screen {\n html[data-resume-version=v2][data-resume-print-preview] body {margin:0;padding:0 14px 24px;min-width:0;background:#edf0f3;color:#111}\n html[data-resume-version=v2][data-resume-print-preview] body>app-root {display:none!important}\n html[data-resume-version=v2][data-resume-print-preview] #resume-v2-print-tools {max-width:210mm;margin:14px auto;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;font:14px/1.4 Arial,sans-serif}\n #resume-v2-print-tools .v2-preview-back {color:#0056b3;text-decoration:underline}\n #resume-v2-print-tools .v2-preview-print {border:1px solid #0069d9;border-radius:5px;padding:9px 14px;background:#0069d9;color:#fff;font-weight:600;cursor:pointer}\n #resume-v2-print-tools .v2-preview-print:focus-visible {outline:3px solid #80bdff;outline-offset:2px}\n html[data-resume-version=v2][data-resume-print-preview] #resume-v2-print {display:block;width:100%;max-width:210mm;margin:0 auto;padding:13mm 15mm 16mm;box-shadow:0 2px 12px #0002}\n}\n@media screen and (max-width:600px) {\n html[data-resume-version=v2][data-resume-print-preview] #resume-v2-print {padding:18px}\n}\n@media print {\n @page resume-v2 {size:A4;margin:13mm 15mm 16mm;\n   @bottom-left {content:"Tanny del Rosario · Résumé";font:8pt Arial,sans-serif;color:#444}\n   @bottom-right {content:"Page " counter(page) " of " counter(pages);font:8pt Arial,sans-serif;color:#444}\n }\n html[data-resume-version=v2],html[data-resume-version=v2] body {margin:0!important;padding:0!important;background:#fff!important;color:#111!important;width:auto!important;min-width:0!important;height:auto!important;overflow:visible!important}\n html[data-resume-version=v2] body>*:not(#resume-v2-print) {display:none!important}\n html[data-resume-version=v2] #resume-v2-print {page:resume-v2;display:block!important;width:100%;max-width:none;margin:0;padding:0;box-shadow:none!important}\n}\n`;\n  const v2ContinuousStyle = `\nhtml[data-resume-version=v2] .resume-sync-languages {list-style:none;margin:0;padding:0;line-height:1.4}\nhtml[data-resume-version=v2] .resume-sync-languages li {margin:0 0 .5rem;padding:0;break-inside:avoid}\nhtml[data-resume-version=v2] .resume-sync-languages li:last-child {margin-bottom:0}\nhtml[data-resume-version=v2] .resume-sync-language-proficiency {display:block;white-space:normal}\n@media screen {\n html[data-resume-version=v2] {scroll-behavior:smooth;scroll-padding-top:calc(var(--resume-nav-height,56px) + 14px)}\n html[data-resume-version=v2] .resume-sync-banner-actions {display:flex;flex-wrap:wrap;justify-content:flex-end;align-items:center;gap:8px;margin-top:8px;padding:0 24px;align-self:flex-end;max-width:100%}\n html[data-resume-version=v2] .resume-sync-banner-actions .btn {border-radius:5px;min-height:40px;display:inline-flex;align-items:center;justify-content:center;gap:8px;white-space:normal;border-radius:5px!important;margin-left:0!important;flex:0 1 auto}\n html[data-resume-version=v2] .resume-sync-banner-actions .resume-sync-print-v2 {background:#0069d9;border-color:#0069d9;color:#fff;font-weight:600;cursor:pointer}\n html[data-resume-version=v2] .resume-sync-banner-actions .resume-sync-print-v2:hover {background:#0056b3;border-color:#0056b3;color:#fff}\n html[data-resume-version=v2] .resume-sync-banner-actions .resume-sync-print-v2:focus-visible {outline:3px solid #80bdff;outline-offset:2px}\n html[data-resume-version=v2] .resume-sync-tab-shell {display:none!important}\n html[data-resume-version=v2] .resume-sync-continuous {display:flex!important;flex-direction:column;min-width:0;gap:4px}\n html[data-resume-version=v2] .resume-sync-continuous>.resume-sync-about {display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:12px;margin:0;align-items:start;order:10}\n html[data-resume-version=v2] .resume-sync-continuous app-profile,html[data-resume-version=v2] .resume-sync-continuous app-contact {width:100%;max-width:100%;flex:none;padding:0}\n html[data-resume-version=v2] .resume-sync-continuous app-skills {order:30}\n html[data-resume-version=v2] .resume-sync-continuous app-courses {order:40}\n html[data-resume-version=v2] .resume-sync-continuous app-projects-md {order:50}\n html[data-resume-version=v2] .resume-sync-continuous app-career-history {order:20}\n html[data-resume-version=v2] .resume-sync-continuous .resume-sync-updated {order:60;text-align:right;color:#6c757d;font-size:.875rem;padding:0 8px 12px}\n html[data-resume-version=v2] .resume-sync-continuous>*,html[data-resume-version=v2] .resume-sync-continuous .row>* {min-width:0}\n html[data-resume-version=v2] .resume-scroll-nav {position:sticky;top:0;z-index:100;background:#fff;width:100%;max-width:100%;min-width:0;box-sizing:border-box;padding:5px;border:1px solid #ddd;border-radius:4px;box-shadow:0 2px 6px #0001;margin:0 0 8px}\n html[data-resume-version=v2] .resume-scroll-nav .nav {display:flex;gap:4px;flex-wrap:nowrap;align-items:stretch;width:100%;max-width:100%;min-width:0;position:static;inset:auto;box-shadow:none;border:0;border-radius:0;padding:0;margin:0;background:transparent;overflow-x:auto;overflow-y:hidden;overscroll-behavior-x:contain;scroll-behavior:auto;scrollbar-width:thin;scrollbar-color:#adb5bd transparent}\n html[data-resume-version=v2] .resume-scroll-nav .nav-item {min-width:max-content;flex:1 0 0}\n html[data-resume-version=v2] .resume-scroll-nav .nav-link {display:flex;align-items:center;justify-content:center;height:100%;min-height:42px;white-space:nowrap;font-size:clamp(.875rem,1.75vw,1rem);line-height:1.25;padding:9px 12px;text-align:center}\\n html[data-resume-version=v2] .resume-scroll-nav .nav-link:focus-visible {outline:2px solid #0056b3;outline-offset:-3px}\n html[data-resume-version=v2] .resume-sync-continuous [id^="resume-section-"] {scroll-margin-top:8px}\n html[data-resume-version=v2] .resume-sync-continuous .resume-sync-project {min-width:0}\n}\n@media screen and (min-width:992px) {\n html[data-resume-version=v2] .resume-sync-continuous app-projects-md .article-projects>ol.resume-sync-generated {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px 24px}\n html[data-resume-version=v2] .resume-sync-continuous app-projects-md .resume-sync-project .timeline-panel {height:100%}\n}\n@media screen and (max-width:767px) {\n html[data-resume-version=v2] .resume-sync-continuous>.resume-sync-about {grid-template-columns:minmax(0,1fr);gap:4px}\n}\n@media screen and (max-width:520px) {\n html[data-resume-version=v2] .resume-sync-banner-actions {justify-content:center;align-self:center!important;padding:0 12px!important}\n html[data-resume-version=v2] .resume-scroll-nav {padding:4px}\n html[data-resume-version=v2] .resume-scroll-nav .nav-link {font-size:.875rem;padding:8px 9px;min-height:42px}\n}\n@media print {\n html[data-resume-version=v2] .resume-sync-print-v2 {display:none!important}\n html[data-resume-version=v2] .resume-sync-continuous>.resume-sync-about {display:grid;grid-template-columns:minmax(0, 7fr) minmax(0, 5fr);gap:12px;margin:0;align-items:start}\n html[data-resume-version=v2] .resume-sync-continuous .resume-sync-updated {text-align:right;font-size:9pt;color:#444}\n html[data-resume-version=v2] .resume-sync-continuous app-profile,html[data-resume-version=v2] .resume-sync-continuous app-contact {display:block;width:100%;max-width:100%;flex:none;padding:0}\n}\n@media (prefers-reduced-motion:reduce) {html[data-resume-version=v2]{scroll-behavior:auto!important}}\n`;\n  function setupV1Header() {\n    const head=document.querySelector(\'header\');\n    if(!head||head.querySelector(\'.resume-sync-print\'))return;\n    // Read any existing project URL from the original header before moving it.\n    const byTitle={\'project management portal\':\'project-management-portal\',\'employee data management system\':\'employee-data\'};\n    for(const a of head.querySelectorAll(\'a[href]\')){\n      const key=byTitle[a.textContent.trim().toLowerCase()];\n      const href=key?safeUrl(a.href):\'\';\n      if(href)v1ProjectLinks[key]=href;\n    }\n    const oldIcon=[...head.querySelectorAll(\'img\')].find(img=>(img.getAttribute(\'onclick\')||\'\').includes(\'print\'))||head.querySelector(\'img\');\n    const button=document.createElement(\'button\');\n    button.type=\'button\';button.className=\'resume-sync-print\';\n    if(oldIcon){\n      const icon=document.createElement(\'img\');icon.src=oldIcon.src;icon.alt=\'\';icon.setAttribute(\'aria-hidden\',\'true\');button.append(icon);\n    }\n    button.append(\'Print résumé\');\n    button.addEventListener(\'click\',()=>window.print());\n    head.classList.add(\'resume-sync-print-header\');\n    head.replaceChildren(button);\n  }\n  function setupV1Order() {\n    const main=document.querySelector(\'main\');\n    if(!main)return;\n    const hero=main.querySelector(\':scope > .divflex #profilecard\')?.parentElement;\n    const history=main.querySelector(\':scope > .article-history:not(#resume-sync-all-projects)\');\n    const skills=main.querySelector(\'.article-skill\');\n    const credentials=main.querySelector(\'.article-course\');\n    const group=skills?.parentElement;\n    // Keep the original skill and credential cards together, but place the\n    // professional history ahead of them. Physical order also works in print.\n    if(hero&&history&&group&&group===credentials?.parentElement&&group.parentElement===hero)\n      history.after(group);\n  }\n  function setupContinuousV2(date) {\n    const root=document.querySelector(\'app-root > .container-fluid\');\n    if(!root) return;\n    const oldTabs=root.querySelector(\':scope > .d-print-none\');\n    const continuous=root.querySelector(\':scope > .d-none.d-print-block\');\n    if(!oldTabs||!continuous) return;\n    const about=continuous.querySelector(\':scope > .row\');\n    const contact=about?.querySelector(\'app-contact\');\n    if(!about||!about.querySelector(\'app-profile\')||!contact)return;\n    const defs=[\n      [\'About\',\':scope > .row\',\'about\'],\n      [\'Career History\',\'app-career-history\',\'career\'],\n      [\'Skills\',\'app-skills\',\'skills\'],\n      [\'Credentials\',\'app-courses\',\'credentials\'],\n      [\'Projects\',\'app-projects-md\',\'projects\']\n    ].map(([title,selector,id])=>({title,element:continuous.querySelector(selector),id:\'resume-section-\'+id}));\n    if(defs.some(x=>!x.element))return;\n    // Use the existing Angular print components as the continuous screen view.\n    // Preserve Angular component instances and arrange them in actual reading\n    // order for the screen, keyboard navigation, and the existing print view.\n    let footer=continuous.querySelector(\':scope > .resume-sync-updated\');\n    if(!footer){footer=document.createElement(\'footer\');footer.className=\'resume-sync-updated\';footer.append(\'Last updated: \',document.createElement(\'time\'));continuous.append(footer);}\n    const time=footer.querySelector(\'time\');\n    if(time.textContent!==date){time.dateTime=date;time.textContent=date;}\n    if(root.querySelector(\':scope > .resume-scroll-nav\'))return;\n    about.classList.add(\'resume-sync-about\');\n    contact.id=\'resume-section-contact\'; // Preserve older direct links.\n    for(const def of defs)continuous.append(def.element);\n    continuous.append(footer);\n    continuous.classList.add(\'resume-sync-continuous\');\n    oldTabs.classList.add(\'resume-sync-tab-shell\');\n    oldTabs.setAttribute(\'aria-hidden\',\'true\');\n    const nav=document.createElement(\'nav\');\n    nav.className=\'resume-scroll-nav d-print-none\';\n    nav.setAttribute(\'aria-label\',\'Résumé sections\');\n    const ul=document.createElement(\'ul\');ul.className=\'nav nav-pills nav-justified\';\n    for(const def of defs) {\n      def.element.id=def.id;\n      const li=document.createElement(\'li\');li.className=\'nav-item\';\n      const a=document.createElement(\'a\');a.className=\'nav-link\';a.href=\'#\'+def.id;a.textContent=def.title;li.append(a);ul.append(li);def.link=a;\n    }\n    nav.append(ul);\n    continuous.before(nav);\n    let queued=false,previousActive=null;\n    // Scroll only the navigation strip, never the page, when the current\n    // section changes or the viewport is resized. A manual swipe stays put\n    // until the active section changes.\n    function revealActive(def) {\n      if(!def||ul.scrollWidth<=ul.clientWidth)return;\n      const viewport=ul.getBoundingClientRect(),item=def.link.getBoundingClientRect();\n      const delta=item.left<viewport.left?item.left-viewport.left:item.right>viewport.right?item.right-viewport.right:0;\n      if(delta)ul.scrollLeft+=delta;\n    }\n    function updateActive(){\n      queued=false;\n      if(!nav.isConnected)return;\n      let active=defs[0];\n      const offset=nav.getBoundingClientRect().height+30;\n      for(const def of defs)if(def.element.getBoundingClientRect().top<=offset)active=def;\n      if(window.scrollY>0 && window.scrollY+window.innerHeight>=document.documentElement.scrollHeight-4)active=defs[defs.length-1];\n      defs.forEach(def=>{\n        const on=def===active;\n        def.link.classList.toggle(\'active\',on);\n        if(on)def.link.setAttribute(\'aria-current\',\'location\');else def.link.removeAttribute(\'aria-current\');\n      });\n      if(active!==previousActive){previousActive=active;revealActive(active);}\n    }\n    function queueActive(){if(!queued){queued=true;requestAnimationFrame(updateActive);}}\n    function measure(){document.documentElement.style.setProperty(\'--resume-nav-height\',Math.ceil(nav.getBoundingClientRect().height)+\'px\');revealActive(previousActive);queueActive();}\n    window.addEventListener(\'scroll\',queueActive,{passive:true});\n    window.addEventListener(\'resize\',measure,{passive:true});\n    if(typeof ResizeObserver===\'function\')new ResizeObserver(measure).observe(nav);\n    measure();\n    // Preserve deep-link entry after the asynchronous Angular mount.\n    const target=location.hash===\'#resume-section-contact\'?defs[0]:defs.find(def=>\'#\'+def.id===location.hash);\n    if(target)requestAnimationFrame(()=>target.element.scrollIntoView({block:\'start\'}));\n  }\n\n  function apply() {\n    scheduled=false;\n    if(!valid(profile)||!document.body) return;\n    const p=profile,t=totals(p),projects=sortedProjects(p), date=updateDate(p);\n    const v2=!!document.querySelector(\'app-root\');\n    document.documentElement.dataset.resumeVersion=v2?\'v2\':\'v1\';\n    document.title=\'Resume of \'+p.name+(date?\' - \'+date:\'\');\n    for(const h of document.querySelectorAll(\'h1\')) {\n      if(h.textContent.trim()===p.name && !h.querySelector(\'.resume-sync-family\')) {\n        h.innerHTML=esc(p.firstName||\'Tanny\')+\' <span class="resume-sync-family">\'+esc(p.lastName||\'del Rosario\')+\'</span>\';\n      }\n    }\n    if(!document.getElementById(\'resume-sync-style\')) {\n      const s=document.createElement(\'style\');s.id=\'resume-sync-style\';\n      s.textContent=\'.resume-sync-original{display:none!important}.resume-sync-family{white-space:nowrap}.resume-sync-generated{overflow-wrap:anywhere}.resume-sync-chip{white-space:normal;vertical-align:baseline}.resume-sync-generated .resume-sync-role{margin-bottom:1rem}.resume-sync-generated .resume-sync-link{color:inherit;text-decoration:underline}.resume-sync-generated .resume-sync-project p{white-space:normal}.resume-sync-generated h3,.resume-sync-generated h5{overflow-wrap:anywhere}.resume-sync-generated .period{white-space:normal}.resume-sync-generated .list-styleless{padding-inline-start:0}.resume-sync-project .timeline-panel{overflow-wrap:anywhere}html[data-resume-version=v1] .resume-sync-credentials{background-color:#e7e6bb;box-shadow:0 4px 8px rgba(0,0,0,.2);margin:0 10px 10px 20px;padding:12px 18px}html[data-resume-version=v1] .resume-sync-credentials h3{display:block;margin:12px 0 4px}@media(max-width:480px){.resume-sync-project.card{min-width:0!important;max-width:100%!important}.resume-sync-family{white-space:nowrap}}\';\n      s.textContent += v1LayoutStyle + v2ContinuousStyle + (v2?v2PrintStyle:v1PrintStyle);\n      document.head.append(s);\n    }\n    if(!v2) {\n      setupV1Header();\n      stamp(first(document,\'#roles\'),items(roster(p,t)));\n      stamp(first(document,\'.article-profile .list-profile\'),summary(p,t));\n      stamp(first(document,\'.article-skill .list-skill\'),p.skillGroups.map(g=>\'<li><strong>\'+esc(g.title)+\':</strong> \'+chips(g.skills,false)+\'</li>\').join(\'\'));\n      const co=first(document,\'main .article-course\');\n      if(co) stamp(co,v1CredentialCards(p),\'div\',\'resume-sync-credential-sections\');\n\n      const hist=first(document,\'.article-history .list-history\');\n      stamp(hist,p.experience.map(x=>role(x,false)).join(\'\'));\n      if(hist) {\n        let section=document.getElementById(\'resume-sync-all-projects\');\n        if(!section){section=document.createElement(\'section\');section.id=\'resume-sync-all-projects\';section.className=\'article-history resume-sync-generated\';hist.parentElement.after(section);}\n        if(section.dataset.revision!==String(revision)){section.innerHTML=\'<h2>Projects (\'+projects.length+\')</h2><ol class="list-project" reversed>\'+projects.map((x,i)=>project(x,false,i,projects.length,false)).join(\'\')+\'</ol>\';section.dataset.revision=String(revision);}\n      }\n      const foot=first(document,\'footer date\');if(foot&&foot.textContent!==date)foot.textContent=date;\n      const contact=first(document,\'#profilecard figcaption p\');\n      stamp(contact,link(p.linkedinUrl,\'LinkedIn\')+\' · \'+link(version3,\'Latest Résumé (V3)\')+\' · \'+esc(p.location)+(p.contactEmail?\' · \'+esc(p.contactEmail):\'\'),\'p\');\n      setupV1Print(p,t,projects,date);\n    } else {\n      for(const banner of document.querySelectorAll(\'app-banner\')) {\n        const lead=banner.querySelector(\'.jumbotron h6.lead\');if(lead&&lead.textContent!==p.headline)lead.textContent=p.headline;\n        stamp(first(banner,\'.jumbotron ul\'),items([p.specialties,t.experienceYears+\' years of experience\',t.leadershipYears+\' years in management and technical leadership\']));\n        const legacyPrint=banner.querySelector(\'.print-icon\');\n        if(legacyPrint&&!legacyPrint.classList.contains(\'resume-sync-original\')) {\n          legacyPrint.classList.add(\'resume-sync-original\');\n          legacyPrint.setAttribute(\'aria-hidden\',\'true\');\n        }\n        stamp(first(banner,\'.btn-group\'),link(p.linkedinUrl,\'LinkedIn\',\'btn btn-outline-primary\')+\' \'+link(version3,\'Latest Résumé (V3)\',\'btn btn-outline-primary\')+(p.contactEmail?\' <a class="btn btn-outline-primary" href="mailto:\'+esc(p.contactEmail)+\'">Email</a>\':\'\')+\' <button type="button" class="btn btn-primary resume-sync-print-v2 d-print-none" title="Print or save as PDF"><i class="fas fa-print" aria-hidden="true"></i>Print résumé</button>\',\'div\',\'btn-group align-self-end px-4 resume-sync-banner-actions\');\n        const printButton=banner.querySelector(\'.resume-sync-print-v2\');\n        if(printButton&&!printButton.dataset.printBound) {\n          printButton.dataset.printBound=\'true\';\n          printButton.addEventListener(\'click\',()=>window.print());\n        }\n      }\n      for(const x of original(document,\'.article-profile .list-profile\'))stamp(x,summary(p,t));\n      for(const x of original(document,\'.article-skill .list-skill\'))stamp(x,p.skillGroups.map(g=>\'<dt>\'+esc(g.title)+\'</dt><dd>\'+chips(g.skills,true)+\'</dd>\').join(\'\'),\'dl\',\'list-skill striped-list\');\n      for(const x of original(document,\'.article-course .list-course\')) {\n        stamp(x,credentials(p,true),\'div\',\'resume-sync-credentials\');\n        const h=x.closest(\'.article-course\')?.querySelector(\'h2\');if(h&&!h.dataset.resumeHeading){const icon=h.querySelector(\'svg,i\');h.innerHTML=\'\';if(icon)h.append(icon,\' \');h.append(\'Education and Credentials\');h.dataset.resumeHeading=\'true\';}\n      }\n      for(const x of original(document,\'.article-history .list-history\'))stamp(x,p.experience.map(r=>role(r,true)).join(\'\'));\n      for(const x of original(document,\'app-projects-md .article-projects > ol\'))stamp(x,projects.map((r,i)=>project(r,true,i,projects.length,false)).join(\'\'));\n      for(const x of original(document,\'app-projects .article-projects > ul.timeline\'))stamp(x,projects.map((r,i)=>project(r,true,i,projects.length,true)).join(\'\'));\n      for(const x of original(document,\'app-projects .col-4 > ol\'))stamp(x,projects.map((r,i)=>\'<li><a class="nav-link" href="#resume-project-\'+(projects.length-i)+\'">\'+esc(r.title)+\'</a></li>\').join(\'\'));\n      for(const x of original(document,\'app-contact .card-body\'))stamp(x,\'<dl class="row"><dt class="col-5">Location</dt><dd class="col-7">\'+esc(p.location)+\'</dd><dt class="col-5">LinkedIn</dt><dd class="col-7">\'+link(p.linkedinUrl,\'LinkedIn profile\')+\'</dd>\'+(p.contactEmail?\'<dt class="col-5">Email</dt><dd class="col-7">\'+esc(p.contactEmail)+\'</dd>\':\'\')+\'<dt class="col-5">Languages</dt><dd class="col-7"><ul class="list-unstyled mb-0 resume-sync-languages">\'+p.languages.map(x=>\'<li><strong>\'+esc(x.name)+\'</strong><span class="resume-sync-language-proficiency">\'+esc(x.proficiency)+\'</span></li>\').join(\'\')+\'</ul></dd></dl>\');\n    }\n    if(v2) {setupContinuousV2(date);setupV2Print(p,t,projects,date);}else setupV1Order();\n    document.documentElement.dataset.resumeSync=\'ready\';\n    document.documentElement.dataset.resumeProjects=String(projects.length);\n    document.documentElement.dataset.resumeExperience=String(p.experience.length);\n  }\n  function schedule(){if(!scheduled){scheduled=true;queueMicrotask(apply);}}\n  function start() {\n    // Run once synchronously, then when Angular mounts or switches tabs.\n    apply();\n    new MutationObserver(schedule).observe(document.body,{childList:true,subtree:true});\n    window.addEventListener(\'beforeprint\',apply);\n    // Refresh time-based experience figures on long-lived browser sessions.\n    let month = new Date().getMonth();\n    setInterval(()=>{const next=new Date().getMonth();if(next!==month){month=next;revision++;apply();}},60*60*1000);\n    fetch(source,{mode:\'cors\',credentials:\'omit\',cache:\'no-cache\'}).then(r=>{if(!r.ok)throw Error(\'profile unavailable\');return r.json();})\n      .then(data=>{if(valid(data)&&updateDate(data)>=updateDate(profile)&&JSON.stringify(data)!==JSON.stringify(profile)){profile=data;revision++;apply();}})\n      .catch(()=>{/* Local snapshot stays usable even when V3 is unreachable. */});\n  }\n  if(document.readyState===\'loading\')document.addEventListener(\'DOMContentLoaded\',start,{once:true});else start();\n})();\n'

def profile_date(profile):
    source = profile["source"]
    return max((source.get(k, "") for k in ("capturedAt", "reviewedAt", "projectsReviewedAt", "importedAt")), default="")


def load_profile():
    profile = json.loads(request(PROFILE_URL + "?sync=" + str(time.time_ns())))
    if profile.get("name") != "Tanny del Rosario":
        raise RuntimeError("Unexpected profile name")
    for key in ("summary", "experience", "projects", "skillGroups", "education", "certifications", "development", "awards", "languages"):
        if not isinstance(profile.get(key), list):
            raise RuntimeError("Missing profile field: " + key)
    if len(profile["experience"]) < 16 or len(profile["projects"]) < 45 or len(profile["certifications"]) < 6:
        raise RuntimeError("Live V3 profile is missing expected entries; refusing to publish")
    if profile_date(profile) < PROFILE_MIN_DATE:
        raise RuntimeError("Live V3 profile is older than the reviewed source")
    for key in ("experience", "projects"):
        ids = [row["id"] for row in profile[key]]
        if len(ids) != len(set(ids)):
            raise RuntimeError("Duplicate IDs in " + key)
    print("Current V3 profile:", profile["name"], "updated", profile_date(profile))
    for key in ("experience", "projects", "certifications", "education", "awards", "skillGroups"):
        print(f"  {len(profile[key])} {key} entries")
    return profile


def build_adapter(profile):
    return ADAPTER.replace("/*__PROFILE__*/ null", json.dumps(profile, ensure_ascii=True, separators=(",", ":")), 1).encode("utf-8")


def update_index(data, site, profile, script):
    text = data.decode("utf-8")
    asset = ASSETS[site]
    if site.endswith("-v2") and not re.search(r"<app-root\b", text, re.I):
        raise RuntimeError("V2 app shell not found")
    if site == "tanny-del-rosario-resume" and not re.search(r'class=["\'][^"\']*article-history', text, re.I):
        raise RuntimeError("V1 career history not found")
    tag = f'<script id="resume-sync-script" defer src="{asset}?v={hashlib.sha256(script).hexdigest()[:16]}" integrity="sha384-{sri_value("sha384", script)}"></script>'
    # Replace an earlier sync tag if present, otherwise add a single local asset.
    # Original Angular scripts, styles, markup, images and metadata are untouched.
    pattern = r'<script\b(?=[^>]*\bid=["\']resume-sync-script["\'])[^>]*>\s*</script\s*>'
    if re.search(pattern, text, re.I):
        text, n = re.subn(pattern, lambda _: tag, text, flags=re.I)
        if n != 1:
            raise RuntimeError("Multiple resume-sync scripts found")
    else:
        if len(re.findall(r"</body\s*>", text, re.I)) != 1:
            raise RuntimeError("Unexpected index structure")
        text = re.sub(r"</body\s*>", lambda m: tag + "\n" + m.group(0), text, count=1, flags=re.I)
    if site == "tanny-del-rosario-resume" and not re.search(r'<meta\b[^>]*\bname=["\']viewport["\']', text, re.I):
        text, n = re.subn(r"</head\s*>", '<meta name="viewport" content="width=device-width, initial-scale=1">\n</head>', text, count=1, flags=re.I)
        if n != 1:
            raise RuntimeError("Missing HTML head")
    title = "Resume of " + profile["name"] + " - " + profile_date(profile)
    text, n = re.subn(r"<title\b[^>]*>[^<]*</title>", lambda _: "<title>" + html.escape(title) + "</title>", text, count=1, flags=re.I)
    if n != 1:
        raise RuntimeError("Page title not found")
    return text.encode("utf-8")


def plan(project, site, profile, script):
    info = api(f"projects/{project}/sites/{site}")
    if info.get("defaultUrl", "").rstrip("/") != f"https://{site}.web.app":
        raise RuntimeError(f"Site verification failed: {site}")
    old = live_version(site)
    version = api(old)
    files = manifest(old)
    if "/index.html" not in files or (version.get("fileCount") is not None and int(version["fileCount"]) != len(files)):
        raise RuntimeError(f"Incomplete live manifest: {site}")
    changes = {}
    old_index = fetch_file(site, "/index.html")
    new_index = update_index(old_index, site, profile, script)
    if new_index != old_index:
        changes["/index.html"] = new_index
    asset = ASSETS[site]
    if asset not in files or fetch_file(site, asset) != script:
        changes[asset] = script
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed while inspecting {site}; rerun")
    print(f"\n{site}: {len(files)} existing files; prior version {old}")
    for path in changes:
        print("  Update" if path in files else "  Add", path)
    print(f"  {len(files)} original paths preserved; {len(set(changes)-set(files))} new file(s)")
    return site, old, version, files, changes


def manifest_difference(current, expected):
    missing = sorted(set(expected) - set(current))
    extra = sorted(set(current) - set(expected))
    wrong = sorted(p for p in set(expected) & set(current) if current[p] != expected[p])
    return f"expected {len(expected)} active files, got {len(current)}; missing={missing[:8]}, extra={extra[:8]}, mismatched hashes={wrong[:8]}"


# These two paths are Firebase Hosting's reserved, generated SDK configuration.
# Same-site clones can regenerate their content for the current project. Permit
# only hash changes, never missing/extra paths or changes to actual app files.
FIREBASE_GENERATED = frozenset(("/__/firebase/init.js", "/__/firebase/init.json"))


def manifest_matches(current, expected):
    return set(current) == set(expected) and all(
        current[p] == expected[p] or p in FIREBASE_GENERATED for p in expected
    )


def generated_changes(current, expected):
    return sorted(p for p in FIREBASE_GENERATED & set(current) & set(expected)
                  if current[p] != expected[p])


def report_generated(current, expected):
    changed = generated_changes(current, expected)
    if changed:
        print("  Firebase-managed initialization hashes regenerated:", ", ".join(changed))


def wait_for_manifest(name, expected, config, status):
    # Allow time for a long-running clone's file records to propagate.
    for attempt in range(30):
        version = api(name)
        current = manifest(name)
        if version.get("status") == status and manifest_matches(current, expected):
            count = version.get("fileCount")
            if status != "FINALIZED" or count is None or int(count) == len(expected):
                if version.get("config", {}) != config:
                    raise RuntimeError("Serving configuration changed; no release made")
                report_generated(current, expected)
                return current
        if attempt < 29:
            time.sleep(3)
    raise RuntimeError(
        f"{status} version/manifest verification failed for {name}; "
        f"actual status={version.get('status')}, fileCount={version.get('fileCount')}; "
        f"{manifest_difference(current, expected)}; config matches={version.get('config', {}) == config}; no release made"
    )


def clone_unchanged(site, old, files, modified, config):
    # Exclude only paths that already exist and will be replaced. New assets
    # do not require a clone exclusion. Clone is always within the same site.
    if not old.startswith(f"sites/{site}/versions/"):
        raise RuntimeError("Refusing cross-site clone")
    existing = set(files) & set(modified)
    patterns = ["^/?" + re.escape(path.lstrip("/")) + "$" for path in sorted(existing)]
    body = {"sourceVersion": old, "finalize": False}
    if patterns:
        body["exclude"] = {"regexes": patterns}
    op = api(f"sites/{site}/versions:clone", "POST", body)
    name = op.get("name", "").lstrip("/")
    if not re.fullmatch(r"projects/[^/]+/operations/[^/]+", name):
        raise RuntimeError(f"Unexpected clone operation name: {name}")
    print(f"Cloning unchanged source files from {old}")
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
    unchanged = {p: h for p, h in files.items() if p not in modified}
    wait_for_manifest(new, unchanged, config, "CREATED")
    print(f"Verified all {len(unchanged)} unchanged source paths (application hashes exact).")
    return new


def reusable_created(name, files, modified, config):
    # Every unchanged live file must be present. The only permitted hash
    # differences are Firebase's reserved initialization endpoints.
    try:
        version = api(name)
        current = manifest(name)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        print(f"Earlier stage {name} is no longer available.")
        return False
    unchanged = {p: h for p, h in files.items() if p not in modified}
    current_unchanged = {p: h for p, h in current.items() if p not in modified}
    allowed_changed = all(h in (files.get(p), modified.get(p)) for p, h in current.items() if p in modified)
    if version.get("status") != "CREATED" or version.get("config", {}) != config or not manifest_matches(current_unchanged, unchanged) or not allowed_changed:
        print(f"Earlier stage {name} cannot be reused: status={version.get('status')}; "
              f"{manifest_difference(current_unchanged, unchanged)}; config matches={version.get('config', {}) == config}")
        return False
    report_generated(current_unchanged, unchanged)
    print(f"Reusing earlier verified CREATED stage {name}: {len(unchanged)} unchanged paths preserved; application hashes exact.")
    return True


def prune_modified(new, files, modified, config):
    # populateFiles documents that an empty hash removes only the named path.
    # This is performed on the unreleased draft, never on the live version.
    current = manifest(new)
    existing = {p: "" for p in modified if p in current}
    if existing:
        result = api(new + ":populateFiles", "POST", {"files": existing})
        if result.get("uploadRequiredHashes"):
            raise RuntimeError("Unexpected upload request while removing replaced draft paths")
        print("Removed only paths to replace in the draft:", ", ".join(sorted(existing)))
    unchanged = {p: h for p, h in files.items() if p not in modified}
    verified = wait_for_manifest(new, unchanged, config, "CREATED")
    print(f"Verified {len(unchanged)} unchanged draft file paths (application hashes exact).")
    return verified



def prepare(item, reusable=None, created=None):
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
    if created and reusable_created(created, files, modified, config):
        new = created
    else:
        new = clone_unchanged(site, old, files, modified, config)
    # Freeze the observed generated hashes from the verified draft. Recheck
    # them alongside the other hashes at finalization (allowing only Firebase
    # to regenerate its two reserved paths again).
    verified_unchanged = prune_modified(new, files, modified, config)
    new_files = dict(verified_unchanged)
    new_files.update(modified)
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
    print(f"Verified staged version {new}: expected {len(new_files)} paths; all {len(files)} original paths preserved.")
    return site, old, new, changes


def publish(prepared):
    site, old, new, changes = prepared
    if live_version(site) != old:
        raise RuntimeError(f"Live version changed: {site}; refusing release")
    print(f"Publishing {new} (rollback version: {old})")
    api(f"sites/{site}/releases?" + urllib.parse.urlencode({"versionName": new}),
        "POST", {"message": "Synchronize legacy resume content with V3"})
    if live_version(site) != new:
        raise RuntimeError(f"Could not verify new release for {site}")
    for path, expected in changes.items():
        for attempt in range(6):
            if fetch_file(site, path) == expected:
                break
            time.sleep(4)
        else:
            raise RuntimeError(f"Release exists but live bytes not yet verified: {site}{path}")
    print(f"SUCCESS: https://{site}.web.app/ — synchronized résumé files published and verified.")


def main():
    global TOKEN
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Stage and publish résumé content synchronization")
    parser.add_argument("--reuse-version", action="append", default=[],
                        help="Reuse a previously finalized sites/SITE/versions/VERSION if its manifest matches")
    parser.add_argument("--resume-created", action="append", default=[],
                        help="Reuse an unreleased CREATED stage only if all unchanged paths and hashes match")
    args = parser.parse_args()
    def parse_stages(names):
        stages = {}
        for name in names:
            match = re.fullmatch(r"sites/([^/]+)/versions/([A-Za-z0-9_-]+)", name)
            if not match or match.group(1) not in {site for _, site in SITES} or match.group(1) in stages:
                parser.error("Specify one valid staged version per target site")
            stages[match.group(1)] = name
        return stages
    reusable = parse_stages(args.reuse_version)
    created = parse_stages(args.resume_created)
    if set(reusable) & set(created):
        parser.error("Select at most one staging version per site")
    TOKEN = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()
    if not TOKEN:
        raise RuntimeError("Google Cloud authentication required")
    profile = load_profile()
    script = build_adapter(profile)
    items = [plan(project, site, profile, script) for project, site in SITES]
    if not args.apply:
        print("\nDry run complete. To publish, rerun with --apply.")
        return
    if not any(item[-1] for item in items):
        print("Nothing to change.")
        return
    if input("\nPublish the current V3 content to the two listed legacy résumé sites? [y/N] ").lower() != "y":
        print("Cancelled; no changes made.")
        return
    # Prepare both verified manifests before publishing either live release.
    prepared = [p for item in items if (p := prepare(item, reusable.get(item[0]), created.get(item[0]))) is not None]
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
