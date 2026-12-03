"""A stand-in for one machine's Kingdom, used by demo.py.

It answers every path with its own name, so you can see which machine a
request reached:

    python fake_machine.py <machine-name> <port>

HTTP       {"machine": ..., "path": ..., "query": ..., "headers": {...}}
WebSocket  sends {"machine": ..., "hello": <path>}, then echoes every message
           back as "<machine>:<message>"

On a real machine the tunnel client forwards to the Kingdom on :2000
(TUNNEL_LOCAL_TARGET), and the Kingdom passes each route on to its service.
"""
from gevent import monkey

monkey.patch_all()

import json  # noqa: E402
import sys  # noqa: E402

from flask import Flask, request  # noqa: E402
from gevent.pywsgi import WSGIServer  # noqa: E402
from geventwebsocket.handler import WebSocketHandler  # noqa: E402

NAME, PORT = sys.argv[1], int(sys.argv[2])
app = Flask(__name__)


@app.route("/", defaults={"path": ""}, websocket=True)
@app.route("/<path:path>", websocket=True)
def ws_echo(path):
    ws = request.environ.get("wsgi.websocket")
    ws.send(json.dumps({"machine": NAME, "hello": "/" + path}))
    while True:
        msg = ws.receive()
        if msg is None:
            return ""
        ws.send(f"{NAME}:{msg}")


@app.route("/", defaults={"path": ""}, methods=["GET", "POST"])
@app.route("/<path:path>", methods=["GET", "POST"])
def echo(path):
    return {
        "machine": NAME,
        "path": "/" + path,
        "query": request.query_string.decode(),
        "headers": {k.lower(): v for k, v in request.headers.items()},
    }


WSGIServer(("127.0.0.1", PORT), app, handler_class=WebSocketHandler, log=None).serve_forever()
