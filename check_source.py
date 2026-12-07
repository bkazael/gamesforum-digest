#!/usr/bin/env python3
"""Zero-quota check of one profile source, from the runner: does its listing give links, and
do the first few articles have a readable text and a publication date? Writes nothing.

    SOURCE=Gamesforum python check_source.py
"""
import os

import gamesforum_pipeline as P
import runtime
import sources

name = os.environ.get("SOURCE", "Gamesforum")
src = next(s for s in runtime.load_profile()["sources"] if s["name"] == name)
items = sources.from_html(src) if src["kind"] == "html" else sources.from_rss(src)
print(f"{name}: {len(items)} links from the listing")
for it in items[:8]:
    art = P.fetch_article(it["url"]) or {}
    print(f"  {it['url']}\n    published={art.get('published')!r} words={len((art.get('text') or '').split())} "
          f"title={str(art.get('title'))[:70]!r}")
