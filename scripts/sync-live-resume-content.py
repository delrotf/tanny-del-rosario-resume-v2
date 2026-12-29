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


ADAPTER = '/* Shared public résumé data adapter. Leaves both legacy shells, styles and Angular tabs intact. */\n(function () {\n  \'use strict\';\n  const snapshot = /*__PROFILE__*/ null;\n  const source = \'https://tanny-del-rosario-resume-v3.web.app/profile.json\';\n  const version3 = \'https://tanny-del-rosario-resume-v3.web.app/\';\n  const months = [\'jan\',\'feb\',\'mar\',\'apr\',\'may\',\'jun\',\'jul\',\'aug\',\'sep\',\'oct\',\'nov\',\'dec\'];\n  const esc = value => String(value == null ? \'\' : value).replace(/[&<>"\']/g, c => ({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',\'"\':\'&quot;\',"\'":\'&#39;\'}[c]));\n  const safeUrl = value => { try { const u = new URL(value); return u.protocol === \'https:\' || u.protocol === \'http:\' ? u.href : \'\'; } catch (_) { return \'\'; } };\n  const dateKey = (value, yearOnly = false) => {\n    const date = String(value || \'\').trim().toLowerCase();\n    if (date === \'present\') return Number.MAX_SAFE_INTEGER;\n    if (yearOnly && /^\\d{4}$/.test(date)) return Number(date)*12;\n    const numeric = /^(\\d{4})[-/](\\d{1,2})(?:[-/]\\d{1,2})?$/.exec(date);\n    if (numeric) return Number(numeric[2])>=1 && Number(numeric[2])<=12 ? Number(numeric[1])*12+Number(numeric[2])-1 : -1;\n    const named = /^([a-z]+)\\.?\\s+(\\d{4})$/.exec(date);\n    const m = named ? months.indexOf(named[1].slice(0,3)) : -1;\n    return m>=0 ? Number(named[2])*12+m : -1;\n  };\n  function valid(p) {\n    return !!p && p.name === \'Tanny del Rosario\' && typeof p.headline === \'string\' &&\n      [\'summary\',\'skillGroups\',\'experience\',\'projects\',\'education\',\'certifications\',\'development\',\'awards\',\'languages\'].every(k => Array.isArray(p[k])) &&\n      p.experience.length > 0 && p.projects.length > 0 &&\n      p.experience.every(x => x && typeof x.title === \'string\' && typeof x.company === \'string\' && Array.isArray(x.highlights)) &&\n      p.projects.every(x => x && typeof x.title === \'string\') &&\n      p.skillGroups.every(x => x && typeof x.title === \'string\' && Array.isArray(x.skills)) &&\n      p.source && typeof p.source.capturedAt === \'string\';\n  }\n  function totals(p, asOf = new Date()) {\n    const now = asOf.getFullYear()*12+asOf.getMonth();\n    function interval(x) {\n      const start = dateKey(x.start), end = Math.min(dateKey(x.end),now);\n      return start >= 0 && start <= now && end >= start ? {start,end,role:x} : null;\n    }\n    const dated = p.experience.map(interval).filter(Boolean);\n    const work = dated.length ? Math.max(...dated.map(x=>x.end))-Math.min(...dated.map(x=>x.start)) : 0;\n    const leadPattern = /\\b(?:(?:software(?: engineering| development)?|engineering|development|technical|technology|it|project|program|delivery) manager|(?:technical|tech|engineering|development|team|software) lead|lead (?:software|engineering|developer)|(?:engineering|technology|development) director|director of (?:engineering|technology|development)|head of (?:engineering|technology|development)|cto|chief technology officer)\\b/i;\n    const b=p.leadershipBaseline, bm=b?dateKey(b.asOf):-1;\n    const baseline=!!b && bm>=0 && bm<=now && Number.isFinite(b.years) && b.years>=0;\n    const spans=dated.filter(x=>x.role.leadership===undefined?leadPattern.test(x.role.title):x.role.leadership)\n      .concat(p.projects.filter(x=>x.leadership===true).map(interval).filter(Boolean))\n      .map(x=>({start:baseline?Math.max(x.start,bm):x.start,end:x.end})).filter(x=>x.end>x.start).sort((a,b)=>a.start-b.start);\n    let duration=0, end=-Infinity;\n    for (const x of spans) { duration+=Math.max(0,x.end-Math.max(x.start,end)); end=Math.max(end,x.end); }\n    return {experienceYears:Math.floor(work/12),leadershipYears:Math.floor((baseline?b.years:0)+duration/12)};\n  }\n  const fmt = (s,t) => String(s || \'\').replace(/\\{\\{experienceYears\\}\\}/g,t.experienceYears).replace(/\\{\\{leadershipYears\\}\\}/g,t.leadershipYears);\n  const updateDate = p => [\'capturedAt\',\'reviewedAt\',\'projectsReviewedAt\',\'importedAt\'].map(k=>p.source[k]).filter(x=>typeof x===\'string\' && /^\\d{4}-\\d{2}-\\d{2}$/.test(x) && !Number.isNaN(Date.parse(x+\'T00:00:00Z\'))).sort().pop()||\'\';\n  const projectDate = x => x.start && x.end ? x.start===x.end?x.start:x.start+\' – \'+x.end : x.start?\'Started \'+x.start:x.end && x.end!==\'Present\'?\'Ended \'+x.end:\'\';\n  const sortedProjects = p => p.projects.slice().sort((a,b)=>dateKey(b.start,true)-dateKey(a.start,true)||dateKey(b.end,true)-dateKey(a.end,true));\n  const items = a => (a||[]).map(x=>\'<li>\'+esc(x)+\'</li>\').join(\'\');\n  const list = (a,cls) => \'<ul class="\'+cls+\'">\'+items(a)+\'</ul>\';\n  const chips = (a,bootstrap) => bootstrap ? (a||[]).map(x=>\'<span class="badge badge-pill badge-light mr-1 mb-1 resume-sync-chip">\'+esc(x)+\'</span>\').join(\' \') : esc((a||[]).join(\', \'));\n  const link = (url,text,cls=\'\') => safeUrl(url)?\'<a class="\'+cls+\'" href="\'+esc(safeUrl(url))+\'" target="_blank" rel="noopener noreferrer">\'+esc(text)+\'</a>\':esc(text);\n  const roster = (p,t) => [p.headline,p.specialties,t.experienceYears+\' years of experience · \'+t.leadershipYears+\' years in management and technical leadership\'];\n  const summary = (p,t) => items([p.introduction,...p.summary.map(x=>fmt(x,t))]);\n  function credentials(p,v2) {\n    const proof = [\'\',\'\', \'/assets/cloudbadge.JPG\',\'/assets/SCWCD.png\',\'/assets/SCJP2.png\',\'/assets/SCJP1.png\'];\n    const proofByTitle={\n      \'IBM Certified Application Developer – Cloud Platform V1\':proof[2],\n      \'Sun Certified Web Component Developer for J2EE 1.4 (SCWCD)\':proof[3],\n      \'Sun Certified Programmer for the Java 2 Platform 1.2\':proof[4],\n      \'Sun Certified Programmer for Java 1.1 Releases\':proof[5]\n    };\n    const certs=p.certifications.map(c=>\'<li><strong>\'+esc(c.title)+\'</strong>\'+esc([c.issuer,c.date].filter(Boolean).join(\' · \') ? \' — \'+[c.issuer,c.date].filter(Boolean).join(\' · \') : \'\')+(v2 && proofByTitle[c.title]?\' · <a href="\'+proofByTitle[c.title]+\'" target="_blank" rel="noopener">View certificate</a>\':\'\')+\'</li>\').join(\'\');\n    const education=p.education.map(x=>\'<li><strong>\'+esc(x.degree)+\'</strong> — \'+esc(x.institution)+\' · \'+esc(x.dates)+\'</li>\').join(\'\');\n    const awards=p.awards.map(x=>\'<li><strong>\'+esc(x.title)+\'</strong> — \'+esc(x.organization)+\'</li>\').join(\'\');\n    return \'<h3>Education</h3><ul>\'+education+\'</ul><h3>Certifications</h3><ul>\'+certs+\'</ul><h3>Professional Development</h3><ul>\'+items(p.development)+\'</ul><h3>Honors and Awards</h3><ul>\'+awards+\'</ul><h3>Languages</h3><ul>\'+items(p.languages.map(x=>x.name+\' — \'+x.proficiency))+\'</ul>\';\n  }\n  function role(x,v2) {\n    return \'<li class="resume-sync-role"><article class="article-history-item"><h3>\'+esc(x.title)+\'</h3><h6>\'+esc(x.company)+\'</h6><p><span class="period">\'+esc(projectDate(x))+\'</span>\'+(x.arrangement?\' · \'+esc(x.arrangement):\'\')+\'</p>\'+list(x.highlights,\'list-history-detail\')+(x.technologies?.length?\'<p><strong>Technologies:</strong> \'+chips(x.technologies,v2)+\'</p>\':\'\')+\'</article></li>\';\n  }\n  function project(x,v2,index,total,desktop) {\n    const url=safeUrl(x.url);\n    const title=esc(x.title)+(url?\' \'+link(url,\'Open site\',v2?\'btn btn-sm btn-outline-secondary\':\'resume-sync-link\'):\'\');\n    const meta=[x.associatedWith,projectDate(x)].filter(Boolean).map(esc).join(\' · \');\n    const desc=x.description?\'<p>\'+esc(x.description)+\'</p>\':\'\';\n    const tech=x.skills?.length?\'<p><strong>Skills:</strong> \'+chips(x.skills,v2)+\'</p>\':\'\';\n    if(v2) {\n      const number=total-index, anchor=\'resume-project-\'+number;\n      return \'<li class="timeline-inverted resume-sync-project">\'+(desktop?\'<span class="anchor" id="\'+anchor+\'"></span><div class="timeline-badge">\'+number+\'</div>\':\'\')+\'<div class="timeline-panel"><div class="timeline-heading"><h4>\'+title+\'</h4><h6>\'+meta+\'</h6></div><div class="timeline-body">\'+desc+tech+\'</div></div></li>\';\n    }\n    return \'<li class="card resume-sync-project"><article><h5>\'+title+\'</h5><p>\'+meta+\'</p>\'+desc+tech+\'</article></li>\';\n  }\n  const seen = new WeakMap();\n  let profile=snapshot, revision=0, scheduled=false;\n  function stamp(node,html,tag,cls) {\n    // Preserve original Angular-managed nodes. Hide them, and render the shared\n    // data alongside them; Angular can unmount/recreate the tab normally.\n    if(!node) return;\n    const prev=seen.get(node);\n    if(prev?.revision===revision && prev.generated?.isConnected) return;\n    if(prev?.generated) prev.generated.remove();\n    const next=document.createElement(tag || node.tagName.toLowerCase());\n    next.className=cls==null?node.className:cls;\n    next.classList.add(\'resume-sync-generated\');\n    if(node.hasAttribute(\'reversed\')) next.setAttribute(\'reversed\',\'\');\n    next.innerHTML=html;\n    // Keep Angular emulated-encapsulation styling for original component CSS.\n    const attrs=[...node.attributes].filter(a=>a.name.startsWith(\'_ngcontent-\'));\n    for(const el of [next,...next.querySelectorAll(\'*\')]) for(const a of attrs)el.setAttribute(a.name,\'\');\n    node.classList.add(\'resume-sync-original\');\n    node.setAttribute(\'aria-hidden\',\'true\');\n    node.after(next);\n    seen.set(node,{revision,generated:next});\n  }\n  const original = (root,selector) => [...root.querySelectorAll(selector)].filter(x=>!x.closest(\'.resume-sync-generated\'));\n  const first = (root,selector) => original(root,selector)[0];\n  function apply() {\n    scheduled=false;\n    if(!valid(profile)||!document.body) return;\n    const p=profile,t=totals(p),projects=sortedProjects(p), date=updateDate(p);\n    const v2=!!document.querySelector(\'app-root\');\n    document.documentElement.dataset.resumeVersion=v2?\'v2\':\'v1\';\n    document.title=\'Resume of \'+p.name+(date?\' - \'+date:\'\');\n    for(const h of document.querySelectorAll(\'h1\')) {\n      if(h.textContent.trim()===p.name && !h.querySelector(\'.resume-sync-family\')) {\n        h.innerHTML=esc(p.firstName||\'Tanny\')+\' <span class="resume-sync-family">\'+esc(p.lastName||\'del Rosario\')+\'</span>\';\n      }\n    }\n    if(!document.getElementById(\'resume-sync-style\')) {\n      const s=document.createElement(\'style\');s.id=\'resume-sync-style\';\n      s.textContent=\'.resume-sync-original{display:none!important}.resume-sync-family{white-space:nowrap}.resume-sync-generated{overflow-wrap:anywhere}.resume-sync-chip{white-space:normal;vertical-align:baseline}.resume-sync-generated .resume-sync-role{margin-bottom:1rem}.resume-sync-generated .resume-sync-link{color:inherit;text-decoration:underline}.resume-sync-generated .resume-sync-project p{white-space:normal}.resume-sync-generated h3,.resume-sync-generated h5{overflow-wrap:anywhere}.resume-sync-generated .period{white-space:normal}.resume-sync-generated .list-styleless{padding-inline-start:0}.resume-sync-project .timeline-panel{overflow-wrap:anywhere}html[data-resume-version=v1] .resume-sync-credentials{background-color:#e7e6bb;box-shadow:0 4px 8px rgba(0,0,0,.2);margin:0 10px 10px 20px;padding:12px 18px}html[data-resume-version=v1] .resume-sync-credentials h3{display:block;margin:12px 0 4px}@media(max-width:480px){.resume-sync-project.card{min-width:0!important;max-width:100%!important}.resume-sync-family{white-space:nowrap}}\';\n      document.head.append(s);\n    }\n    if(!v2) {\n      stamp(first(document,\'#roles\'),items(roster(p,t)));\n      stamp(first(document,\'.article-profile .list-profile\'),summary(p,t));\n      stamp(first(document,\'.article-skill .list-skill\'),p.skillGroups.map(g=>\'<li><strong>\'+esc(g.title)+\':</strong> \'+chips(g.skills,false)+\'</li>\').join(\'\'));\n      const co=first(document,\'.article-course ul\');\n      if(co) {\n        stamp(co,credentials(p,false),\'div\',\'resume-sync-credentials\');\n        const h=co.parentElement.querySelector(\'h2\');if(h && h.textContent!==\'Education and Credentials\')h.textContent=\'Education and Credentials\';\n      }\n      const hist=first(document,\'.article-history .list-history\');\n      stamp(hist,p.experience.map(x=>role(x,false)).join(\'\'));\n      if(hist) {\n        let section=document.getElementById(\'resume-sync-all-projects\');\n        if(!section){section=document.createElement(\'section\');section.id=\'resume-sync-all-projects\';section.className=\'article-history resume-sync-generated\';hist.parentElement.after(section);}\n        if(section.dataset.revision!==String(revision)){section.innerHTML=\'<h2>Projects (\'+projects.length+\')</h2><ol class="list-project" reversed>\'+projects.map((x,i)=>project(x,false,i,projects.length,false)).join(\'\')+\'</ol>\';section.dataset.revision=String(revision);}\n      }\n      const foot=first(document,\'footer date\');if(foot&&foot.textContent!==date)foot.textContent=date;\n      const contact=first(document,\'#profilecard figcaption p\');\n      stamp(contact,link(p.linkedinUrl,\'LinkedIn\')+\' · \'+esc(p.location)+(p.contactEmail?\' · \'+esc(p.contactEmail):\'\'),\'p\');\n      const head=document.querySelector(\'header\');\n      if(head&&!head.querySelector(\'.resume-sync-latest\')) {const a=document.createElement(\'a\');a.className=\'resume-sync-latest\';a.href=version3;a.textContent=\'Latest Résumé (V3)\';head.prepend(a,document.createTextNode(\' | \'));}\n    } else {\n      for(const banner of document.querySelectorAll(\'app-banner\')) {\n        const lead=banner.querySelector(\'.jumbotron h6.lead\');if(lead&&lead.textContent!==p.headline)lead.textContent=p.headline;\n        stamp(first(banner,\'.jumbotron ul\'),items([p.specialties,t.experienceYears+\' years of experience\',t.leadershipYears+\' years in management and technical leadership\']));\n        stamp(first(banner,\'.btn-group\'),link(p.linkedinUrl,\'LinkedIn\',\'btn btn-light\')+\' \'+link(version3,\'Latest Résumé (V3)\',\'btn btn-light\')+(p.contactEmail?\' <a class="btn btn-light" href="mailto:\'+esc(p.contactEmail)+\'">Email</a>\':\'\'),\'div\',\'btn-group align-self-end px-4\');\n      }\n      for(const x of original(document,\'.article-profile .list-profile\'))stamp(x,summary(p,t));\n      for(const x of original(document,\'.article-skill .list-skill\'))stamp(x,p.skillGroups.map(g=>\'<dt>\'+esc(g.title)+\'</dt><dd>\'+chips(g.skills,true)+\'</dd>\').join(\'\'),\'dl\',\'list-skill striped-list\');\n      for(const x of original(document,\'.article-course .list-course\')) {\n        stamp(x,credentials(p,true),\'div\',\'resume-sync-credentials\');\n        const h=x.closest(\'.article-course\')?.querySelector(\'h2\');if(h&&!h.dataset.resumeHeading){const icon=h.querySelector(\'svg,i\');h.innerHTML=\'\';if(icon)h.append(icon,\' \');h.append(\'Education and Credentials\');h.dataset.resumeHeading=\'true\';}\n      }\n      for(const x of original(document,\'.article-history .list-history\'))stamp(x,p.experience.map(r=>role(r,true)).join(\'\'));\n      for(const x of original(document,\'app-projects-md .article-projects > ol\'))stamp(x,projects.map((r,i)=>project(r,true,i,projects.length,false)).join(\'\'));\n      for(const x of original(document,\'app-projects .article-projects > ul.timeline\'))stamp(x,projects.map((r,i)=>project(r,true,i,projects.length,true)).join(\'\'));\n      for(const x of original(document,\'app-projects .col-4 > ol\'))stamp(x,projects.map((r,i)=>\'<li><a class="nav-link" href="#resume-project-\'+(projects.length-i)+\'">\'+esc(r.title)+\'</a></li>\').join(\'\'));\n      for(const x of original(document,\'app-contact .card-body\'))stamp(x,\'<dl class="row"><dt class="col-5">Location</dt><dd class="col-7">\'+esc(p.location)+\'</dd><dt class="col-5">LinkedIn</dt><dd class="col-7">\'+link(p.linkedinUrl,\'LinkedIn profile\')+\'</dd>\'+(p.contactEmail?\'<dt class="col-5">Email</dt><dd class="col-7">\'+esc(p.contactEmail)+\'</dd>\':\'\')+\'<dt class="col-5">Languages</dt><dd class="col-7">\'+esc(p.languages.map(x=>x.name+\' — \'+x.proficiency).join(\'; \'))+\'</dd><dt class="col-5">Updated</dt><dd class="col-7">\'+esc(date)+\'</dd></dl>\');\n    }\n    document.documentElement.dataset.resumeSync=\'ready\';\n    document.documentElement.dataset.resumeProjects=String(projects.length);\n    document.documentElement.dataset.resumeExperience=String(p.experience.length);\n  }\n  function schedule(){if(!scheduled){scheduled=true;queueMicrotask(apply);}}\n  function start() {\n    // Run once synchronously, then when Angular mounts or switches tabs.\n    apply();\n    new MutationObserver(schedule).observe(document.body,{childList:true,subtree:true});\n    window.addEventListener(\'beforeprint\',apply);\n    // Refresh time-based experience figures on long-lived browser sessions.\n    let month = new Date().getMonth();\n    setInterval(()=>{const next=new Date().getMonth();if(next!==month){month=next;revision++;apply();}},60*60*1000);\n    fetch(source,{mode:\'cors\',credentials:\'omit\',cache:\'no-cache\'}).then(r=>{if(!r.ok)throw Error(\'profile unavailable\');return r.json();})\n      .then(data=>{if(valid(data)&&updateDate(data)>=updateDate(profile)&&JSON.stringify(data)!==JSON.stringify(profile)){profile=data;revision++;apply();}})\n      .catch(()=>{/* Local snapshot stays usable even when V3 is unreachable. */});\n  }\n  if(document.readyState===\'loading\')document.addEventListener(\'DOMContentLoaded\',start,{once:true});else start();\n})();\n'

PROFILE_URL = "https://tanny-del-rosario-resume-v3.web.app/profile.json"
PROFILE_MIN_DATE = "2026-12-29"
ASSETS = {"tanny-del-rosario-resume": "/resume-sync.js", "tanny-del-rosario-v2": "/assets/resume-sync.js"}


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
