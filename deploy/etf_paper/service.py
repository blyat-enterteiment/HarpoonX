"""KEY 60/30 Paper host. Publish only engine identity and readiness."""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from importlib import metadata
from tempfile import TemporaryDirectory
from account_bootstrap import startup_receipt, inspect_account, paper_reader
import paper_preview as preview
from operational_acceptance import run_receipt
from ops08_evidence import run_evidence
from ops11_audit import run_audit
from broker_sync import SyncGate, run_sync

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
state = dict(engine="KEY6030", limit=0.90, readiness="starting", mode="preview")
sync_gate = SyncGate(os.getenv("RENDER_GIT_COMMIT","local"))


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/healthz"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.end_headers()
        self.wfile.write(json.dumps(state).encode())


def status(value):
    if value != state['readiness']:
        state['readiness']=value
        print("KEY6030",value,flush=True)


RUNTIME_VERSIONS = {"pandas":"2.2.3","numpy":"2.3.5","python-dateutil":"4.0.0",
                    "pytz":"2026.6","tzdata":"2026.6"}
RUNTIME_LOCK = Path(__file__).resolve().with_name("requirements-runtime.lock")

def runtime_dependencies_ready() -> bool:
    try:
        return all(metadata.version(name)==expected for name,expected in RUNTIME_VERSIONS.items())
    except metadata.PackageNotFoundError:
        return False

def ensure_runtime_dependencies() -> None:
    if runtime_dependencies_ready():
        return
    # Current Render build command cannot be edited by the connector. The fallback
    # therefore uses only binary, hash-locked wheels and no inherited API credentials.
    with TemporaryDirectory(prefix="harpoonx-pip-") as home:
        clean_env={"HOME":home,"PATH":os.defpath,"LANG":"C.UTF-8","PIP_CONFIG_FILE":os.devnull}
        subprocess.run([sys.executable,"-I","-m","pip","--isolated","install",
                        "--disable-pip-version-check","--no-input","--no-cache-dir",
                        "--index-url","https://pypi.org/simple","--only-binary=:all:",
                        "--require-hashes","-r",str(RUNTIME_LOCK)],
                       env=clean_env,check=True,timeout=180)
    if not runtime_dependencies_ready():
        raise RuntimeError("runtime_dependency_lock_mismatch")

def monitor():
    ensure_runtime_dependencies()
    from quant.key6030 import paper
    if not all(os.getenv(k) for k in ("APCA_API_KEY_ID","APCA_API_SECRET_KEY","KEY6030_PAPER_ACCOUNT_ID")):
        status("paper_binding_or_credentials_missing")
        return
    reader=paper_reader(os.environ["APCA_API_KEY_ID"],os.environ["APCA_API_SECRET_KEY"])
    receipt=inspect_account(reader,os.environ["KEY6030_PAPER_ACCOUNT_ID"])
    if receipt["binding"]!="match" or receipt["status"]!="reconciled":
        status("paper_account_checks_blocked")
        return
    try:
        # Runtime-only mounted volume. This is the preview journal, not the order ledger.
        with preview.closing(preview.open_journal()) as db:
            key,new=preview.anchor(db,receipt["account_fingerprint"])
            print("KEY6030_PREVIEW_JOURNAL "+preview.payload(
                dict(anchor=key, resumed=not new, instance=os.getenv("RENDER_INSTANCE_ID"),
                     commit=os.getenv("RENDER_GIT_COMMIT"), submissions_enabled=False)),flush=True)
            try:
                # Do not delay the opening loop during the opening window.
                from datetime import datetime
                now = datetime.now(preview.MARKET)
                if now.hour < 9 or now.hour >= 16 or (now.hour == 9 and now.minute < 20):
                    preview.data_preflight(paper, emit=lambda x:print(x,flush=True))
            except Exception as exc:
                print("KEY6030_DATA_PREFLIGHT_FAILED "+type(exc).__name__,flush=True)
            while True:
                try:
                    status(preview.cycle(paper,db,emit=lambda x:print(x,flush=True),funded_gate=sync_gate.require_flat))
                except preview.Block as exc:
                    status(str(exc))
                except preview.StageFailure as exc:
                    status(f"preview_failed_{exc.stage}_{exc.kind}_{exc.http_status or 'unknown'}")
                except Exception as exc:
                    status("preview_failed_"+type(exc).__name__)
                time.sleep(15)
    except preview.Block as exc:
        status(str(exc))


def run():
    print("KEY6030 host started",os.getenv("RENDER_GIT_COMMIT","local"),flush=True)
    def worker():
        try:
            startup_receipt(emit=lambda line: print(line,flush=True))
            monitor()
        except Exception as exc:
            status("startup_failed_"+type(exc).__name__)
    threading.Thread(target=worker,daemon=True).start()
    # Independent bounded GET-only receipt; never delays or authorizes preview.
    threading.Thread(target=run_receipt, kwargs={"emit":lambda line: print(line,flush=True)},daemon=True).start()
    threading.Thread(target=run_audit, kwargs={"emit":lambda line: print(line,flush=True)},daemon=True).start()
    threading.Thread(target=run_sync,kwargs={"on_result":sync_gate.publish},daemon=True).start()
    threading.Thread(target=run_evidence, kwargs={"emit":lambda line: print(line,flush=True)},daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",int(os.getenv("PORT","10000"))),Health).serve_forever()


if __name__=="__main__":
    run()
