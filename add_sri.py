#!/usr/bin/env python3
"""Adds Subresource Integrity hashes to every pinned third-party <script src="https://..."> in index.html.

Usage (run once on your machine, then again whenever you change a CDN URL):
    python add_sri.py path/to/index.html

It downloads each script, computes sha384, and rewrites the tag with
integrity="sha384-..." crossorigin="anonymous". Scripts whose URL is not
version-pinned (e.g. https://js.puter.com/v2/) are SKIPPED on purpose: an SRI
hash on a mutable URL would break the site the day the file changes.
"""

import base64, hashlib, re, sys, urllib.request

PINNED = re.compile(
    r"@\d+\.\d+\.\d+|/\d+\.\d+\.\d+/"
)  # jsdelivr@x.y.z or gstatic/x.y.z/


def sri(url, fetch=None):
    data = (fetch or (lambda u: urllib.request.urlopen(u, timeout=30).read()))(url)
    return "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode()


def process(html, fetch=None):
    def repl(m):
        tag, url = m.group(0), m.group(1)
        if "integrity=" in tag:
            return tag
        if not PINNED.search(url):
            print("skip (not version-pinned):", url)
            return tag
        h = sri(url, fetch)
        print("sri", h[:24], url)
        return tag.replace(
            f'src="{url}"', f'src="{url}" integrity="{h}" crossorigin="anonymous"'
        )

    return re.sub(r'<script\s+[^>]*src="(https://[^"]+)"[^>]*>', repl, html)


if __name__ == "__main__":
    path = sys.argv[1]
    raw = open(path, "rb").read().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    out = process(raw.replace("\r\n", "\n")).replace("\n", nl)
    open(path, "wb").write(out.encode("utf-8"))
