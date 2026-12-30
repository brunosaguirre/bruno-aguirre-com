#!/usr/bin/env python3
"""Deterministic review of the bruno-aguirre.com static site.

Checks tracked HTML pages for broken internal links/assets/anchors, SEO and
social metadata, accessibility basics, standard web files, live deployment
drift, soft-404 fallbacks and broken download links.

Exit code 0 = no fail findings, 1 = at least one fail.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

SITE = "https://www.bruno-aguirre.com"
UA = "bruno-aguirre-site-review/1.0"
SKIP_HTML = {"404.html"}  # no metadata expectations on the error page


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _ignored(repo: Path, rel: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "check-ignore", "-q", rel],
            capture_output=True,
        ).returncode
        == 0
    )


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lang = None
        self.title = ""
        self.metas: dict[str, str] = {}
        self.links: list[dict[str, str]] = []
        self.scripts: list[dict[str, str]] = []
        self.anchors: list[dict[str, str]] = []
        self.images: list[dict[str, str]] = []
        self.ids: list[str] = []
        self.headings: list[tuple[str, str]] = []
        self.jsonld = False
        self._in_title = False
        self._in_heading: str | None = None
        self._heading_buf = ""
        self.text_parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html" and "lang" in a:
            self.lang = a["lang"]
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = a.get("name") or a.get("property") or ""
            if key:
                self.metas[key.lower()] = a.get("content", "")
            if a.get("charset"):
                self.metas["charset"] = a["charset"]
        elif tag == "link":
            self.links.append(a)
        elif tag == "script":
            if a.get("type", "").lower() == "application/ld+json":
                self.jsonld = True
            if a.get("src"):
                self.scripts.append(a)
        elif tag == "a" and a.get("href") is not None:
            self.anchors.append(a)
        elif tag == "img":
            self.images.append(a)
        if a.get("id"):
            self.ids.append(a["id"])
        if tag in ("script", "style"):
            self._skip_depth += 1
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._in_heading = tag
            self._heading_buf = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in ("script", "style") and self._skip_depth:
            self._skip_depth -= 1
        if tag == self._in_heading:
            text = " ".join(self._heading_buf.split())
            self.headings.append((tag, text))
            self._in_heading = None

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._in_heading:
            self._heading_buf += data
        if self._skip_depth == 0:
            self.text_parts.append(data)

    def visible_text(self) -> str:
        return " ".join(" ".join(self.text_parts).split())


def parse_html(text: str) -> PageParser:
    p = PageParser()
    p.feed(text)
    p.close()
    return p


def normalize_text_for_live(text: str) -> str:
    """Strip Cloudflare email-obfuscation and scripts for drift comparison."""
    s = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.S | re.I)
    s = re.sub(r"<style[^>]*>.*?</style>", " ", s, flags=re.S | re.I)
    # Cloudflare rewrites every email address: hires it, wraps it in an
    # element carrying class __cf_email__, and rewrites mailto: hrefs to its
    # /cdn-cgi/l/email-protection endpoint. Collapse all of those to one token.
    s = re.sub(
        r"<([a-zA-Z0-9]+)[^>]*class=\"[^\"]*__cf_email__[^\"]*\"[^>]*>.*?</\1>",
        "X",
        s,
        flags=re.S | re.I,
    )
    s = re.sub(
        r'href="(?:mailto:[^"]*|/cdn-cgi/l/email-protection[^"]*)"',
        'href="mailto:X"',
        s,
        flags=re.I,
    )
    s = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "X", s)
    return s


def http_get(url: str, timeout: float = 15.0) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("content-type", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("content-type", ""), b""
    except Exception:
        return 0, "", b""


def http_head(url: str, timeout: float = 12.0) -> tuple[int, str]:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("content-type", "")
    except Exception:
        return 0, ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--json", default="")
    ap.add_argument("--no-live", action="store_true")
    ap.add_argument("--external", action="store_true", help="check external links too (slow)")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    findings: list[dict[str, str]] = []

    def add(severity: str, check: str, file: str, detail: str) -> None:
        findings.append(
            {"severity": severity, "check": check, "file": file, "detail": detail}
        )

    tracked_raw = git(repo, "ls-files").splitlines()
    tracked = [t for t in tracked_raw if not t.startswith("company/")]
    html_files = [
        t for t in tracked if t.endswith(".html") and not t.startswith("pages/")
    ]
    if "index.html" not in html_files:
        add("fail", "site", "index.html", "index.html is not tracked")

    docs: dict[str, PageParser] = {}
    raw: dict[str, str] = {}
    for rel in html_files:
        path = repo / rel
        if not path.exists():
            add("fail", "files", rel, "tracked HTML file is missing on disk")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        raw[rel] = text
        docs[rel] = parse_html(text)

    # ---- per-page checks -------------------------------------------------
    for rel, p in docs.items():
        if rel in SKIP_HTML:
            continue
        title = " ".join(p.title.split())
        if not title:
            add("fail", "seo", rel, "missing <title>")
        elif len(title) > 65:
            add("warn", "seo", rel, f"title {len(title)} chars (>65): {title[:70]}")
        if not p.lang:
            add("fail", "a11y", rel, "<html> has no lang attribute")
        if not p.metas.get("description"):
            add("warn", "seo", rel, "missing meta description")
        elif not 50 <= len(p.metas.get("description", "")) <= 165:
            add(
                "warn",
                "seo",
                rel,
                f"meta description {len(p.metas.get('description', ''))} chars (want 50-165)",
            )
        if not any(l.get("rel") == "canonical" and l.get("href") for l in p.links):
            add("warn", "seo", rel, "missing canonical link")
        for prop in ("og:title", "og:description", "og:type", "og:url", "og:image"):
            if not p.metas.get(prop):
                add("warn", "social", rel, f"missing {prop}")
        if not p.metas.get("twitter:card"):
            add("warn", "social", rel, "missing twitter:card")
        h1s = [t for tag, t in p.headings if tag == "h1"]
        if len(h1s) == 0:
            add("fail", "a11y", rel, "no <h1>")
        elif len(h1s) > 1:
            add("warn", "a11y", rel, f"{len(h1s)} <h1> elements")
        dup_ids = sorted({i for i in p.ids if p.ids.count(i) > 1})
        if dup_ids:
            add("warn", "html", rel, f"duplicate ids: {', '.join(dup_ids[:5])}")
        for img in p.images:
            if "alt" not in img:
                add("warn", "a11y", rel, f"img without alt: {img.get('src', '?')}")
        # JSON-LD on the main landing page
        if rel == "index.html" and not p.jsonld:
            add("warn", "seo", rel, "missing JSON-LD structured data")
        # stale copyright year
        years = re.findall(r"©\s*(\d{4})", p.visible_text())
        cur = str(time.gmtime().tm_year)
        for y in years:
            if y < cur:
                add("warn", "freshness", rel, f"copyright year {y} < {cur}")

    # ---- local links and anchors ----------------------------------------
    id_sets = {rel: set(p.ids) for rel, p in docs.items()}
    local_assets: list[tuple[str, str]] = []
    external_links: set[str] = set()
    for rel, p in docs.items():
        base = (repo / rel).parent
        refs: list[tuple[str, str]] = [("a", a.get("href", "")) for a in p.anchors]
        refs += [(l.get("rel", "link"), l.get("href", "")) for l in p.links if l.get("href")]
        refs += [("script", s.get("src", "")) for s in p.scripts]
        refs += [("img", i.get("src", "")) for i in p.images if i.get("src")]
        for kind, ref in refs:
            ref = ref.strip()
            if not ref or ref.startswith(("mailto:", "tel:", "javascript:", "data:")):
                continue
            if ref.startswith(("http://", "https://", "//")):
                external_links.add(ref)
                continue
            path_part, _, frag = ref.partition("#")
            path_part = path_part.split("?")[0]
            if not path_part:
                target_rel = rel
            elif path_part == "/":
                target_rel = "index.html"
            else:
                if path_part.startswith("/"):
                    cand = repo / path_part.lstrip("/")
                else:
                    cand = (base / path_part).resolve()
                exists = cand.exists()
                if not exists and not cand.suffix:
                    if (cand / "index.html").exists():
                        cand = cand / "index.html"
                        exists = True
                    elif cand.with_suffix(".html").exists():
                        cand = cand.with_suffix(".html")
                        exists = True
                if not exists:
                    add("fail", "links", rel, f"broken local {kind}: {ref}")
                    continue
                try:
                    target_rel = str(cand.relative_to(repo))
                except ValueError:
                    add("warn", "links", rel, f"{kind} points outside repo: {ref}")
                    continue
            if frag:
                if target_rel in id_sets:
                    if frag not in id_sets[target_rel]:
                        add("fail", "links", rel, f"missing anchor #{frag} in {target_rel}")
                else:
                    add("warn", "links", rel, f"anchor target is not an HTML page: {ref}")
            suf = Path(target_rel).suffix.lower()
            if suf in (".pdf", ".zip"):
                local_assets.append((rel, target_rel))
            if target_rel in tracked:
                pass
            elif not _ignored(repo, target_rel):
                add(
                    "fail",
                    "deploy",
                    rel,
                    f"{kind} target {target_rel} exists locally but is untracked in git, so it never deploys",
                )

    # every tracked top-level HTML page should be reachable from index or a sibling
    linked_targets = set()
    for rel, p in docs.items():
        if rel == "index.html":
            continue
        name = Path(rel).name
        if any(name in a.get("href", "") for a in docs["index.html"].anchors):
            linked_targets.add(rel)
    for rel in html_files:
        if rel in ("index.html", "404.html", "cv.html", "Bruno Sebastian Aguirre - CV.html", "bruno_sebastian_aguirre_cv.html") or rel.startswith("orinoco-"):
            continue
        if rel not in linked_targets:
            add("warn", "content", rel, "page is not linked from index.html")

    # ---- standard files --------------------------------------------------
    for req in ("robots.txt", "sitemap.xml", "404.html"):
        if req not in tracked and not (repo / req).exists():
            add("warn", "site", req, f"missing {req}")
    favicon = any(
        "icon" in l.get("rel", "")
        for p in docs.values()
        for l in p.links
    ) or (repo / "favicon.ico").exists()
    if not favicon:
        add("warn", "site", " favicon", "no favicon declared or present")

    # ---- live deployment checks -----------------------------------------
    live_summary: dict[str, str] = {}
    if not args.no_live:
        status, ctype, body = http_get(SITE + "/")
        live_summary["home"] = f"{status} {ctype}"
        if status != 200 or "text/html" not in ctype:
            add("fail", "live", "/", f"homepage returned {status} {ctype}")

        # soft 404: missing path must not serve the homepage with 200
        probe_url = SITE + "/__site-review-missing-probe__"
        st, ct, b = http_get(probe_url)
        if st == 200 and b"<title" in b[:3000].lower():
            add(
                "fail",
                "live",
                probe_url,
                "missing path returns 200 homepage (soft 404; add 404.html)",
            )

        # standard files live behaviour
        for rel, min_len in (("robots.txt", 10), ("sitemap.xml", 40)):
            if (repo / rel).exists() or rel in tracked:
                st, ct, b = http_get(f"{SITE}/{rel}")
                if st != 200 or "text/html" in ct or len(b) < min_len:
                    add("fail", "live", rel, f"live {rel}: {st} {ct} ({len(b)} bytes)")
            else:
                add("warn", "live", rel, f"/{rel} not published")

        # downloads linked from pages must return their real content type
        for rel, target in sorted(set(local_assets)):
            url = f"{SITE}/{urllib.parse.quote(target)}"
            st, ct, b = http_get(url, timeout=20)
            live_summary[f"asset {target}"] = f"{st} {ct} {len(b)}"
            if st != 200:
                add("fail", "live", target, f"linked from {rel}: live HTTP {st}")
            elif "text/html" in ct and target.lower().endswith((".pdf", ".zip")):
                add(
                    "fail",
                    "live",
                    target,
                    f"linked from {rel}: live serves HTML instead of the file (soft 404)",
                )

        # deployed HEAD vs live content drift
        for rel in html_files:
            if rel in SKIP_HTML or rel.startswith("orinoco-"):
                continue
            try:
                # tracked symlinks store the link target as blob text; compare the target's content
                link_target = os.readlink(repo / rel) if (repo / rel).is_symlink() else None
                if link_target:
                    tgt = (repo / rel).parent / link_target
                    head_text = git(repo, "show", "HEAD:" + str(tgt.resolve().relative_to(repo)))
                else:
                    head_text = git(repo, "show", f"HEAD:{rel}")
            except subprocess.CalledProcessError:
                continue
            url_path = "/" if rel == "index.html" else "/" + rel
            st, ct, body = http_get(SITE + urllib.parse.quote(url_path), timeout=25)
            live_summary[f"page {rel}"] = f"{st} {ct} {len(body)}"
            if st != 200 or "text/html" not in ct:
                add("fail", "live", rel, f"live page returned {st} {ct}")
                continue
            live_text = normalize_text_for_live(body.decode("utf-8", "replace"))
            head_text = normalize_text_for_live(head_text)
            local_hash = hashlib.sha256(" ".join(head_text.split()).encode()).hexdigest()[:12]
            live_hash = hashlib.sha256(" ".join(live_text.split()).encode()).hexdigest()[:12]
            if local_hash != live_hash:
                add(
                    "warn",
                    "live",
                    rel,
                    "live HTML differs from committed HEAD (deploy drift or pending deploy)",
                )

    # ---- optional external link check -----------------------------------
    if args.external:
        for url in sorted(external_links):
            st, ct = http_head(url)
            if st == 0 or st >= 400 and st not in (403, 429, 999):
                add("warn", "links", "external", f"{url}: HTTP {st}")

    # ---- output ----------------------------------------------------------
    order = {"fail": 0, "warn": 1}
    findings.sort(key=lambda f: (order.get(f["severity"], 9), f["check"], f["file"]))
    fails = [f for f in findings if f["severity"] == "fail"]
    warns = [f for f in findings if f["severity"] == "warn"]

    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {
                    "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "repo": str(repo),
                    "files_checked": len(html_files),
                    "fail": len(fails),
                    "warn": len(warns),
                    "findings": findings,
                    "live": live_summary,
                },
                indent=1,
            )
            + "\n",
            encoding="utf-8",
        )

    print(f"site-review: {len(html_files)} HTML files, {len(fails)} fail, {len(warns)} warn")
    if fails:
        print("\nFAIL")
        for f in fails:
            print(f"  [{f['check']}] {f['file']}: {f['detail']}")
    if warns:
        print("\nWARN")
        for f in warns:
            print(f"  [{f['check']}] {f['file']}: {f['detail']}")
    if not fails and not warns:
        print("clean")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
