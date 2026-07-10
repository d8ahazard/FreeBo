import base64, json, time, urllib.request
APP = "http://127.0.0.1:8200"; VLM = "http://127.0.0.1:8360"
jpg = urllib.request.urlopen(APP + "/api/snapshot.jpg", timeout=15).read()
open(r"data\captures\clearance_frame.jpg", "wb").write(jpg)
body = json.dumps({"frames_b64": [base64.b64encode(jpg).decode()]}).encode()
req = urllib.request.Request(VLM + "/vlm/clearance", data=body, headers={"Content-Type": "application/json"})
res = json.loads(urllib.request.urlopen(req, timeout=60).read())
print(json.dumps(res))
