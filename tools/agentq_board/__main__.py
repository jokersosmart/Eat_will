"""python -B -m tools.agentq_board [--check | --open]"""
import argparse
import json
from http.server import ThreadingHTTPServer
import os
import shutil
import sys
import webbrowser

from .paths import ROOT, STATE, INSTANCE
from .server import LiveBoard, Handler, TaskRelay, health


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=int(os.getenv("AGENTQ_PORT","8767")))
    parser.add_argument("--open", action="store_true", help="open in the default browser")
    parser.add_argument("--check", action="store_true", help="sync once and print a local summary")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be 1024..65535")
    if not shutil.which("git"):
        print("Git unavailable. Local specifications only.", file=sys.stderr)
    args.project = args.isolated = ROOT
    args.state_dir = STATE
    args.governance_interval, args.branch_interval = 60, 45
    board = LiveBoard(args)
    if args.check:
        board._refresh("governance")
        snap = board.snapshot()
        print(json.dumps(dict(mode=snap["live"]["governanceState"], instance=INSTANCE,
            tasks=len(snap["tasks"]), cards=[
                dict(id=c["id"],**c.get("sharedProgress",{})) for c in snap["cards"]])))
        return
    # Multiple copies can run concurrently; never reopen a different checkout.
    for port in range(args.port, min(args.port+32,65536)):
        url = f"http://127.0.0.1:{port}/"
        try:
            server = ThreadingHTTPServer(("127.0.0.1",port),Handler)
        except OSError:
            if args.open and health(port):
                webbrowser.open(url)
                return
            continue
        break
    else:
        parser.error("no available loopback port")
    with server:
        server.board = board
        board.relay = TaskRelay.Relay(board)
        board.start()
        board.relay.thread.start()
        print(url,flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            board.relay.stop.set()
            board.stop()


if __name__ == "__main__":
    main()
