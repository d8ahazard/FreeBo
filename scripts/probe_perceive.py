"""One-shot live probe: grab a frame from the running app, run it through the VLM eyes' v2 perceive
(with an optional focus), and print the structured caption + how the navigator parses it."""
from __future__ import annotations

import base64
import json
import sys
import urllib.request

APP = "http://127.0.0.1:8200"
VLM = "http://127.0.0.1:8360"

focus = sys.argv[1] if len(sys.argv) > 1 else ""
snap = urllib.request.urlopen(APP + "/api/snapshot.jpg", timeout=15).read()
print(f"frame bytes: {len(snap)}")
body = json.dumps({"frames_b64": [base64.b64encode(snap).decode()], "robot_name": "Autobot",
                   "focus": focus}).encode()
req = urllib.request.Request(VLM + "/vlm/perceive", data=body,
                             headers={"Content-Type": "application/json"})
res = json.load(urllib.request.urlopen(req, timeout=90))
text = res.get("text", "")
print("--- caption ---")
print(text)
print("--- parsed clearance ---")
sys.path.insert(0, ".")
from autobot.brain import navigator  # noqa: E402

c = navigator.parse_clearance(text)
print(f"structured={c.structured} badframe={c.badframe} left={c.left} center={c.center} "
      f"right={c.right} close_ahead={c.close_ahead}")
