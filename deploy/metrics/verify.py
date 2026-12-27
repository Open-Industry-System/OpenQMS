"""Offline integrity check for the reviewed A7s snapshot and its browser pin."""

import base64
import hashlib
from pathlib import Path

site = Path(__file__).with_name("site")
tracker = (site / "a7s-privacy.js").read_bytes()
digest = hashlib.sha256(tracker).hexdigest()
if digest != "4aad9a85a81001557f896dc4bb10338ab99967b7f042975d68f696599ee23d6c":
    raise SystemExit("A7s script differs from the reviewed version")
if f"SHA-256: {digest}" not in (site / "a7s-privacy.LICENSE.txt").read_text():
    raise SystemExit("A7s provenance does not match the reviewed version")
sri = base64.b64encode(hashlib.sha384(tracker).digest()).decode("ascii")
if f'integrity="sha384-{sri}"' not in (site / "index.html").read_text():
    raise SystemExit("A7s browser integrity check does not match the reviewed version")
