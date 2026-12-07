"""KEY 60/30 Paper host. Publish only engine identity and readiness."""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from account_bootstrap import startup_receipt

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
state = dict(engine="KEY6030", limit=0.90, readiness="starting", mode="preview")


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


def monitor():
    try:
        import pandas
    except ImportError:
        subprocess.run([sys.executable,"-m","pip","install","pandas==2.2.3","numpy==2.3.5"],check=True)
    from quant.key6030 import paper
    while True:
        if not all(os.getenv(k) for k in ("APCA_API_KEY_ID","APCA_API_SECRET_KEY")):
            status("paper_credentials_missing")
            time.sleep(60)
            continue
        try:
            account=paper.api("/v2/account")
            if account["id"]!=os.getenv("KEY6030_PAPER_ACCOUNT_ID"):
                status("paper_account_binding_required")
            elif account["trading_blocked"] or account["account_blocked"]:
                status("account_blocked")
            else:
                path=os.getenv("KEY6030_JOURNAL")
                submit=False  # This bootstrap deployment is irrevocably preview-only.
                if submit and (not path or not os.path.ismount(Path(path).parent)):
                    raise RuntimeError("Persistent mount required")
                with sqlite3.connect(path or ":memory:") as db:
                    result=paper.cycle(db,submit)
                state['mode']="paper" if submit else "preview"
                status(result if isinstance(result,str) else "preview_ready")
        except Exception as exc:
            status("preflight_or_cycle_failed_"+type(exc).__name__)
        time.sleep(2 if state["mode"]=="paper" and state["readiness"]!="outside opening window" else 30)


def run():
    print("KEY6030 host started",os.getenv("RENDER_GIT_COMMIT","local"),flush=True)
    def worker():
        try:
            startup_receipt(emit=lambda line: print(line,flush=True))
            monitor()
        except Exception as exc:
            status("startup_failed_"+type(exc).__name__)
    threading.Thread(target=worker,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",int(os.getenv("PORT","10000"))),Health).serve_forever()


if __name__=="__main__":
    run()
