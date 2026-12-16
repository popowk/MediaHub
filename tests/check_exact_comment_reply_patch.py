from pathlib import Path
import sys
from mediahub.exact_comment_reply_patch import API,RUNNER,SCHEDULER,transform,repair

root=Path(sys.argv[1])
for path in (API,RUNNER,SCHEDULER):
    raw=(root/path).read_bytes()
    fixed,status=transform(raw,path)
    assert status=="applied",(path,status)
    compile(fixed,path,"exec")
    assert transform(fixed,path)==(None,"already_fixed")
    assert transform(raw+b"\n# unknown local edit\n",path)==(None,"skipped_unrecognized_source")
    if path==RUNNER:
        assert b"exact_manual" in fixed and b'dy_write_mode=="api"' in fixed and b'xhs_mode!="api"' in fixed
assert repair(root)=="applied"
assert repair(root)=="already_fixed"
print("Pinned exact reply bridge syntax, capability guard and idempotent repair verified")
