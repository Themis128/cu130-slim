#!/usr/bin/env python3
"""Audit and lightly repair LinkedIn newsletter packages before SocialAuto enqueue."""
import argparse, json, re
from html.parser import HTMLParser
from pathlib import Path

DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"
TITLE_MIN, TITLE_MAX = 45, 75
SEO_TITLE_MAX = 60
SEO_DESC_MIN, SEO_DESC_MAX = 130, 170

class TextParser(HTMLParser):
    def __init__(self):
        super().__init__(); self.text=[]; self.links=[]; self.imgs=[]; self.headings=[]; self._a=None; self._h=None
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag=="a": self._a={"href":a.get("href",""),"text":""}
        if tag in ("h1","h2","h3"): self._h={"level":tag,"text":""}
        if tag=="img": self.imgs.append(a)
    def handle_endtag(self, tag):
        if tag=="a" and self._a: self.links.append(self._a); self._a=None
        if tag in ("h1","h2","h3") and self._h: self.headings.append(self._h); self._h=None
    def handle_data(self, data):
        self.text.append(data)
        if self._a is not None: self._a["text"] += data
        if self._h is not None: self._h["text"] += data

def parse_html(src):
    p=TextParser(); p.feed(src); return p

def visible_text(html):
    return re.sub(r"\s+"," ", "".join(parse_html(html).text)).strip()

def words(text): return re.findall(r"\b[\w']+\b", text, flags=re.UNICODE)
def syllables(word):
    groups=re.findall(r"[aeiouy]+", word.lower()); return max(1,len(groups))
def readability(text):
    ws=words(text); sentences=max(1,len(re.findall(r"[.!?]+", text)))
    if not ws: return 0
    sy=sum(syllables(w) for w in ws)
    return 206.835 - 1.015*(len(ws)/sentences) - 84.6*(sy/len(ws))

def check(status, name, detail, fix=None): return {"status":status,"name":name,"detail":detail,"fix":fix}

def scrub_dashes(text):
    out=text
    for ch in DASHES: out=out.replace(ch, ", ")
    out=re.sub(r"(?m)^\s*,\s*", "", out)
    return re.sub(r"\s+,", ",", out)

def audit_package(pkg, fix=False):
    pkg=Path(pkg); html_p=pkg/"newsletter.html"; desc_p=pkg/"post_description.txt"; meta_p=pkg/"newsletter-meta.json"
    checks=[]; missing=[str(p) for p in (html_p,desc_p,meta_p) if not p.exists()]
    if missing:
        return {"package":str(pkg),"score":0,"checks":[check("fail","package complete","missing: "+", ".join(missing))]}
    html=html_p.read_text(encoding="utf-8"); desc=desc_p.read_text(encoding="utf-8")
    meta=json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {}
    parsed=parse_html(html); text=visible_text(html); allvis=text+"\n"+desc
    bad=sorted(set(ch for ch in allvis if ch in DASHES))
    checks.append(check("fail" if bad else "pass", "no visible dashes", "unicode dash chars: "+("".join(bad) if bad else "none"), "replace with commas or sentence breaks"))
    if fix and bad:
        html_p.write_text(scrub_dashes(html),encoding="utf-8"); desc_p.write_text(scrub_dashes(desc),encoding="utf-8")
    hyphenated=sorted(set(re.findall(r"\b[A-Za-z]+-[A-Za-z]+\b", allvis)))
    checks.append(check("warn" if hyphenated else "pass", "hyphenated compounds", str(len(hyphenated))+" visible compounds"+(": "+", ".join(hyphenated[:12]) if hyphenated else ""), "rewrite when natural"))
    title=meta.get("title",""); st=meta.get("seo_title") or title; sd=meta.get("seo_description","")
    checks.append(check("pass" if TITLE_MIN<=len(title)<=TITLE_MAX else "warn", "title length", f"{len(title)} chars", "target 45 to 75"))
    checks.append(check("pass" if len(st)<=SEO_TITLE_MAX else "fail", "SEO title length", f"{len(st)} chars", "60 chars maximum"))
    checks.append(check("pass" if SEO_DESC_MIN<=len(sd)<=SEO_DESC_MAX else "warn", "SEO description length", f"{len(sd)} chars", "target 130 to 170"))
    wc=len(words(text)); checks.append(check("pass" if 700<=wc<=1300 else "warn", "article length", f"{wc} words", "deep dives can exceed range consciously"))
    fre=readability(text); checks.append(check("pass" if fre>=35 else "warn", "readability", f"Flesch Reading Ease {fre:.1f}", "technical deep dives may be dense"))
    h2=sum(1 for h in parsed.headings if h["level"]=="h2"); checks.append(check("pass" if h2>=4 else "warn", "scannability", f"{h2} H2 sections", "use informative sections"))
    cites=sorted(set(re.findall(r"\[(\d{1,2})\]", html)), key=int); hrefs=[l["href"] for l in parsed.links if l["href"].startswith("http")]
    checks.append(check("pass" if len(cites)>=8 and len(hrefs)>=8 else "fail", "citation density", f"{len(cites)} numbered citations, {len(hrefs)} links", "use numbered citations plus source list"))
    weak=[l["text"].strip().lower() for l in parsed.links if l["text"].strip().lower() in {"here","this","link","read more","source"}]
    checks.append(check("pass" if not weak else "warn", "descriptive links", f"{len(weak)} weak anchors", "anchor the source or claim"))
    combined=html+"\n"+desc+"\n"+json.dumps(meta)
    checks.append(check("fail" if "cloudless.com" in combined else "pass", "mandatory domain", "cloudless.com present" if "cloudless.com" in combined else "only approved cloudless.gr usage", "replace with cloudless.gr"))
    ctas=[u for u in hrefs if "cloudless.gr" in u]
    utm_ok=any(all(k in u for k in ("utm_source=linkedin","utm_medium=","utm_campaign=")) for u in ctas)
    checks.append(check("pass" if utm_ok else "fail", "CTA attribution", "cloudless.gr CTA with UTM" if utm_ok else "missing tracked cloudless.gr CTA", "add source/medium/campaign UTM"))
    media=meta.get("media",[]) or meta.get("images",[])
    media_files=[]; missing_media=[]; missing_alt=[]
    for item in media:
        f=item.get("file") or item.get("path") or item.get("filename","")
        if f:
            media_files.append(f)
            if not (pkg/f).exists(): missing_media.append(f)
        if not item.get("alt"): missing_alt.append(f or item.get("asset_id","unknown"))
    status="pass" if media_files and not missing_media and not missing_alt else ("warn" if media_files else "fail")
    detail=f"{len(media_files)} media entries; missing files {missing_media or 'none'}; missing alt {missing_alt or 'none'}"
    checks.append(check(status,"media metadata",detail,"add local files and alt text"))
    brand=(meta.get("brand") or {}).get("name","") or "Cloudless"
    checks.append(check("pass" if "cloudless" in (brand+html).lower() else "warn", "Cloudless branding", brand, "include wordmark, colors, domain"))
    passed=sum(c["status"]=="pass" for c in checks); warned=sum(c["status"]=="warn" for c in checks); failed=sum(c["status"]=="fail" for c in checks)
    score=round(100*(passed+0.5*warned)/max(1,len(checks)))
    return {"package":str(pkg),"score":score,"summary":{"pass":passed,"warn":warned,"fail":failed},"checks":checks,"facts":{"word_count":wc,"flesch":round(fre,1),"citations":len(cites),"links":len(hrefs)}}

def settings(pkg):
    meta=json.loads((Path(pkg)/"newsletter-meta.json").read_text(encoding="utf-8"))
    return {"newsletter_name":meta.get("newsletter_name","Cloudless Security Briefing"),"description":meta.get("newsletter_description","Practical security engineering briefings from cloudless.gr"),"cadence":meta.get("cadence","weekly"),"title":meta.get("title"),"seo_title":meta.get("seo_title"),"seo_description":meta.get("seo_description"),"commentary":(Path(pkg)/"post_description.txt").read_text(encoding="utf-8"),"comments":meta.get("comments","on"),"notes":"Set newsletter name, description, cadence, logo, SEO fields, cover media, scheduling, and comments in LinkedIn editor; SocialAuto supplies what its API supports."}

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--package",required=True); ap.add_argument("--mode",choices=["audit","fix","settings"],default="audit"); ns=ap.parse_args()
    if ns.mode=="settings": out=settings(ns.package)
    else:
        out=audit_package(ns.package, fix=ns.mode=="fix")
        if ns.mode=="fix": (Path(ns.package)/"newsletter-audit.json").write_text(json.dumps(out,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    print(json.dumps(out,indent=2,ensure_ascii=False))
    if ns.mode in {"audit","fix"} and any(c["status"]=="fail" for c in out.get("checks",[])): raise SystemExit(1)
if __name__=="__main__": main()
