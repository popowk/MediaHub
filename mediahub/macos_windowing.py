"""Best-effort restore of the user's previous macOS app after background Chrome opens.

This does not hide or minimize the browser, simulate visibility, change browser
fingerprints, or operate on arbitrary windows. No Accessibility or Apple Events
permission is requested: the helper only uses AppKit through system JXA.
"""
from __future__ import annotations
import subprocess
import sys

_SNAPSHOT = """
ObjC.import('AppKit');
function run() {
    const app=$.NSWorkspace.sharedWorkspace.frontmostApplication;
    return app ? String(app.processIdentifier) : '0';
}
"""
_RESTORE = """
ObjC.import('AppKit');
function run(argv) {
    const pid=Number(argv[0]);
    if (!Number.isInteger(pid) || pid<=0) return '0';
    const front=$.NSWorkspace.sharedWorkspace.frontmostApplication;
    if (!front || Number(front.processIdentifier)===pid) return '0';
    const id=String(ObjC.unwrap(front.bundleIdentifier)||'');
    const chromium=['com.google.Chrome','com.google.Chrome.canary',
        'com.google.Chrome.beta','com.google.Chrome.dev','org.chromium.Chromium',
        'com.microsoft.edgemac','com.microsoft.edgemac.Beta',
        'com.microsoft.edgemac.Dev','com.microsoft.edgemac.Canary'];
    if (!chromium.includes(id)) return '0';
    const previous=$.NSRunningApplication.runningApplicationWithProcessIdentifier(pid);
    if (!previous || previous.terminated) return '0';
    // Check again immediately before activating. Never steal focus back if the
    // user has already switched to an unrelated application.
    const current=$.NSWorkspace.sharedWorkspace.frontmostApplication;
    if (!current || Number(current.processIdentifier)!==Number(front.processIdentifier)) return '0';
    return previous.activateWithOptions(2) ? '1' : '0';
}
"""


def run_script(script,*args):
    if sys.platform!="darwin":
        return ""
    try:
        r=subprocess.run(["/usr/bin/osascript","-l","JavaScript","-e",script,*args],
                         capture_output=True,text=True,timeout=3,check=False)
        return r.stdout.strip() if r.returncode==0 else ""
    except (OSError,subprocess.SubprocessError,ValueError):
        return ""


def foreground_pid():
    value=run_script(_SNAPSHOT)
    return int(value) if value.isascii() and value.isdigit() and len(value)<=10 else 0


def restore_previous_app(pid):
    if type(pid) is not int or not 0<pid<2**31:
        return False
    return run_script(_RESTORE,str(pid))=="1"
