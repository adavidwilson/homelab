#!/usr/bin/env python3
"""Send a progress notification to the user's ntfy topic without printing it."""

import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
topic = (ROOT / "secrets" / "ntfy-topic").read_text().strip()
title = sys.argv[1] if len(sys.argv) > 1 else "incusos-wifi"
body = " ".join(sys.argv[2:]) if len(sys.argv) > 2 else ""
data = body.encode()[:3800]
req = urllib.request.Request(
    f"https://ntfy.sh/{urllib.parse.quote(topic)}",
    data=data,
    headers={"Title": title, "Tags": "wrench", "Priority": "default"},
    method="POST",
)
with urllib.request.urlopen(req, timeout=15) as r:
    print("ntfy:", r.status)
