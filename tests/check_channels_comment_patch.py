from pathlib import Path
import sys
from mediahub.channels_comment_patch import PATH,transform

raw=(Path(sys.argv[1])/PATH).read_bytes()
fixed,status=transform(raw)
assert status=="applied",status
compile(fixed,PATH,"exec")
assert transform(fixed)==(None,"already_fixed")
assert transform(raw.replace(b"\n",b"\r\n"))==(fixed.replace(b"\n",b"\r\n"),"applied")
assert transform(raw+b"\n# local change\n")== (None,"skipped_unrecognized_source")
assert b"capture.ingest(resp.url, resp.status, body, payload)" in fixed
assert b"Do not click an unscoped first comment button" in fixed
print("Channels native comment response scope, idempotence and syntax verified")
