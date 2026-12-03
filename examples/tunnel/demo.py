"""Two public servers and two local machines, all on this computer.

Starts two tunnel heads and two machines, each machine dialling both heads,
then walks through the setups in tunnel_server/README.md ("Several machines,
several servers") and checks that each one works:

    server-1   public :19000  local :19001   /ollama -> gpu-box, /app2 -> office-pc
    server-2   public :19010  local :19011   round_robin over both machines

    gpu-box    Kingdom stand-in :18101   dials server-1 and server-2
    office-pc  Kingdom stand-in :18102   dials server-1 and server-2

Run it from the repository root with the Kingdom's virtualenv:

    kingdom/Scripts/python examples/tunnel/demo.py          # Windows
    ./kingdom/bin/python examples/tunnel/demo.py            # Linux/macOS

Add --hold to start everything, skip the checks, and leave it running so you
can send requests by hand. Ctrl+C stops it.

It does not touch your own setup: the heads read env files written to a
temporary folder, the machines are kept away from MongoDB, and everything
binds to 127.0.0.1.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import requests
import websocket

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
SERVER = os.path.join(REPO, "tunnel_server", "server.py")
PY = sys.executable

# The public servers. On real servers each of these is a tunnel_server/.env
# (or tunnel_server/heads/<name>.env for a second head on the same server).
HEADS = {
    "server-1": {
        "public": 19000, "local": 19001, "token": "token-for-server-1",
        # A: send each service to the machine that runs it.
        "settings": {"TUNNEL_CLIENT_ROUTES": "/ollama=gpu-box,/app2=office-pc"},
    },
    "server-2": {
        "public": 19010, "local": 19011, "token": "token-for-server-2",
        # Spread stateless traffic over every machine.
        "settings": {"TUNNEL_POOL_STRATEGY": "round_robin"},
    },
}

# The local machines, and the port of each one's Kingdom stand-in.
MACHINES = {"gpu-box": 18101, "office-pc": 18102}

S1 = f"http://127.0.0.1:{HEADS['server-1']['local']}"
S2 = f"http://127.0.0.1:{HEADS['server-2']['local']}"
WS1 = S1.replace("http://", "ws://")

WORK = None          # temporary folder for env files and logs
procs = {}
failures = []


# --- the settings each part runs with ----------------------------------------

def head_settings(name):
    """A head's env file. Real servers keep the default binds (0.0.0.0)."""
    head = HEADS[name]
    return {
        "TUNNEL_TOKEN": head["token"],
        "TUNNEL_PUBLIC_PORT": str(head["public"]),
        "TUNNEL_LOCAL_PORT": str(head["local"]),
        "TUNNEL_PUBLIC_BIND": "127.0.0.1",
        "TUNNEL_LOCAL_BIND": "127.0.0.1",
        **head["settings"],
    }


def machine_settings(name):
    """A machine's Kingdom .env. C: every head, one token per head, same order.

    On a real machine leave TUNNEL_LOCAL_TARGET out: it defaults to the
    Kingdom on :2000.
    """
    return {
        "TUNNEL_SERVER_URL": ",".join(
            f"ws://127.0.0.1:{h['public']}/tunnel-agent" for h in HEADS.values()),
        "TUNNEL_TOKEN": ",".join(h["token"] for h in HEADS.values()),
        "TUNNEL_CLIENT_NAME": name,
        "TUNNEL_LOCAL_TARGET": f"http://127.0.0.1:{MACHINES[name]}",
    }


def show_settings():
    blocks = [
        ("server-1", "tunnel_server/.env on public server 1", head_settings("server-1")),
        ("server-2", "tunnel_server/.env on public server 2 - or "
                     "tunnel_server/heads/server-2.env if it shares server 1 (D)",
         head_settings("server-2")),
    ] + [(name, f"the Kingdom's .env on {name}", machine_settings(name)) for name in MACHINES]
    for name, where, settings in blocks:
        print(f"\n  {name}: {where}")
        for key, value in settings.items():
            print(f"      {key}={value}")


# --- processes -----------------------------------------------------------------

def child_env(settings):
    # Drop tunnel and Mongo settings from this shell so they cannot leak in.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TUNNEL_", "PROXY_MONGO"))}
    env.update(
        PYTHONUNBUFFERED="1",
        # Nothing answers on port 1, so the machines skip MongoDB and run on
        # exactly the settings given here (a reachable Mongo would win).
        PROXY_MONGO_URL="mongodb://127.0.0.1:1/none",
        PROXY_MONGO_TIMEOUT_MS="200",
    )
    env.update(settings)
    return env


def start(name, args, cwd, settings=None):
    log = open(os.path.join(WORK, f"{name}.log"), "w", encoding="utf-8")
    proc = subprocess.Popen(args, cwd=cwd, env=child_env(settings or {}),
                            stdout=log, stderr=subprocess.STDOUT)
    procs[name] = (proc, log)


def stop(name):
    entry = procs.pop(name, None)
    if entry:
        proc, log = entry
        proc.kill()
        proc.wait()
        log.close()


def start_head(name, **exported):
    path = os.path.join(WORK, f"{name}.env")
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(f"{k}={v}\n" for k, v in head_settings(name).items())
    start(name, [PY, SERVER], WORK, {"TUNNEL_ENV_FILE": path, **exported})


def start_machine(name, proc_name=None, **overrides):
    """The machine's service, then its tunnel client (`proc_name` for an impostor)."""
    proc_name = proc_name or name
    if proc_name == name:
        start(f"{name}.service", [PY, os.path.join(HERE, "fake_machine.py"), name,
                                  str(MACHINES[name])], HERE)
    start(f"{proc_name}.tunnel", [PY, "-m", "proxy_server.core.tunnel_client"], REPO,
          {**machine_settings(name), **overrides,
           "LOG_FILE": os.path.join(WORK, f"{proc_name}.proxy.log")})


def remove_work():
    # On Windows a venv's python.exe is a launcher: the interpreter it started
    # can hold its log open for a moment after the launcher is killed.
    for _ in range(20):
        shutil.rmtree(WORK, ignore_errors=True)
        if not os.path.exists(WORK):
            return
        time.sleep(0.25)
    print(f"Could not remove {WORK}")


def port_free(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


# --- helpers for the checks ----------------------------------------------------

def section(title, text):
    print(f"\n== {title} ==")
    print("   " + text)


def check(label, cond, detail=""):
    print(("   PASS " if cond else "   FAIL ") + label + (f"  -- {detail}" if not cond and detail else ""))
    if not cond:
        failures.append(label)


def wait_for(fn, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def status(base):
    return requests.get(base + "/_tunnel/status", timeout=5).json()


def attached(base):
    return sorted(c["name"] for c in status(base)["clients"])


def get(base, path, **kw):
    r = requests.get(base + path, timeout=10, **kw)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r, body


def ws_hello(url):
    ws = websocket.create_connection(url, timeout=5)
    try:
        hello = json.loads(ws.recv())
        ws.send("ping")
        return hello, ws.recv()
    finally:
        ws.close()


# --- the walk-through -----------------------------------------------------------

def start_everything():
    # D: a port and token exported in the shell must not beat a head's own
    # file. server-2 is started with server-1's port and a wrong token exported.
    start_head("server-1")
    start_head("server-2", TUNNEL_PUBLIC_PORT=str(HEADS["server-1"]["public"]),
               TUNNEL_TOKEN="exported-in-the-shell")
    if not wait_for(lambda: status(S1) and status(S2)):
        raise RuntimeError("the heads did not start")
    for name in MACHINES:
        start_machine(name)
    if not wait_for(lambda: attached(S1) == attached(S2) == sorted(MACHINES)):
        raise RuntimeError("the machines did not attach to both heads")


def walk_through():
    section("D. Several heads on one server",
            "Each head runs from its own env file, as tunnel_server/heads/<name>.env would.")
    # Had it taken the exported port it could not have started (server-1 holds
    # it), and with the exported token no machine could have attached to it.
    check("server-2 runs on its own file's name, port and token, not the exported ones",
          status(S2)["head"] == "server-2" and attached(S2) == sorted(MACHINES))

    section("C. One machine, several heads",
            "Each machine lists both heads in TUNNEL_SERVER_URL, with one token per head.")
    check("gpu-box and office-pc are attached to server-1",
          attached(S1) == ["gpu-box", "office-pc"], attached(S1))
    check("gpu-box and office-pc are attached to server-2",
          attached(S2) == ["gpu-box", "office-pc"], attached(S2))

    section("A. Each machine dials the head",
            "server-1 sends each service to the machine that runs it (TUNNEL_CLIENT_ROUTES).")
    r, b = get(S1, "/ollama/api/tags")
    check("/ollama -> gpu-box, prefix kept",
          b.get("machine") == "gpu-box" and b.get("path") == "/ollama/api/tags", b)
    r, b = get(S1, "/app2/thing?q=1")
    check("/app2 -> office-pc, query string kept",
          b.get("machine") == "office-pc" and b.get("query") == "q=1", b)
    check("the response names the machine in X-Tunnel-Client",
          r.headers.get("X-Tunnel-Client") == "office-pc", dict(r.headers))
    r, b = get(S1, "/app1/x")
    check("an unrouted path -> the first machine in the pool (failover)",
          b.get("machine") == "gpu-box", b)
    r, b = get(S1, "/@office-pc/app1/y")
    check("/@office-pc/... -> office-pc, with /@office-pc removed",
          b.get("machine") == "office-pc" and b.get("path") == "/app1/y", b)
    r, b = get(S1, "/@OFFICE-PC/app1/y")
    check("machine names ignore letter case", b.get("machine") == "office-pc", b)
    r, b = get(S1, "/app1/z", headers={"X-Tunnel-Client": "office-pc"})
    check("X-Tunnel-Client: office-pc -> office-pc, header not passed on",
          b.get("machine") == "office-pc" and "x-tunnel-client" not in b.get("headers", {}), b)
    r, b = get(S1, "/@nobody/x")
    check("an unknown machine -> 503 that names it",
          r.status_code == 503 and "'nobody' is not connected" in b.get("detail", ""), b)
    s = status(S1)
    check("/_tunnel/status lists both machines, none missing",
          len(s["clients"]) == 2 and s["missing_clients"] == [] and not s["degraded"], s)

    section("WebSockets", "They follow the same addresses and routes as HTTP.")
    hello, echo = ws_hello(WS1 + "/@office-pc/socket")
    check("ws /@office-pc/socket -> office-pc as /socket",
          hello == {"machine": "office-pc", "hello": "/socket"} and echo == "office-pc:ping",
          (hello, echo))
    hello, _ = ws_hello(WS1 + "/app2/socket")
    check("ws /app2/socket follows TUNNEL_CLIENT_ROUTES", hello.get("machine") == "office-pc", hello)

    section("Spreading the load", "server-2 uses TUNNEL_POOL_STRATEGY=round_robin.")
    seen = [get(S2, "/svc")[1].get("machine") for _ in range(4)]
    check("requests alternate between the machines",
          sorted(seen) == ["gpu-box", "gpu-box", "office-pc", "office-pc"] and seen[0] != seen[1],
          seen)

    section("Two machines with the same name",
            "A second process dials in as gpu-box. Names must be unique; this is the mistake.")
    start_machine("gpu-box", proc_name="impostor",
                  TUNNEL_LOCAL_TARGET=f"http://127.0.0.1:{MACHINES['office-pc']}")
    time.sleep(2)
    m = requests.get(S1 + "/_tunnel/metrics", timeout=5).json()
    check("the head counts it as a name conflict, not as gpu-box going offline",
          m["tunnel_connected"] and m["clients"]["gpu-box"]["online"], m["clients"])
    stop("impostor.tunnel")
    # Reconnect backoff tops out at 30s, so allow a little more.
    check("the real gpu-box takes its place again",
          wait_for(lambda: get(S1, "/app1/x")[1].get("machine") == "gpu-box", timeout=35))

    section("A machine goes down", "gpu-box's tunnel stops; then office-pc's.")
    stop("gpu-box.tunnel")
    wait_for(lambda: attached(S1) == ["office-pc"])
    r, b = get(S1, "/app1/x")
    check("its traffic moves to office-pc", b.get("machine") == "office-pc", b)
    r, b = get(S1, "/@gpu-box/app1/x")
    check("addressing gpu-box directly -> 503", r.status_code == 503, b)
    s = status(S1)
    check("server-1 reports gpu-box as missing (it is named in TUNNEL_CLIENT_ROUTES)",
          s["missing_clients"] == ["gpu-box"] and s["degraded"], s)
    check("server-2 keeps serving through office-pc",
          get(S2, "/svc")[1].get("machine") == "office-pc")

    stop("office-pc.tunnel")
    wait_for(lambda: attached(S1) == [])
    r, b = get(S1, "/app1/x")
    check("with no machine attached -> 503 'no tunnel client is connected'",
          r.status_code == 503 and b.get("detail") == "no tunnel client is connected", b)
    m = requests.get(S1 + "/_tunnel/metrics", timeout=5).json()
    check("/_tunnel/metrics keeps each machine's history after it leaves",
          set(m["clients"]) == set(MACHINES)
          and not any(c["online"] for c in m["clients"].values())
          and not m["tunnel_connected"], m["clients"])

    print("\n   B (one gateway machine on a shared network) is Kingdom backend")
    print("   configuration, not tunnel configuration: see tunnel_server/README.md.")


def hold():
    print(f"""
Running. Each response says which machine served it, in its body and in the
X-Tunnel-Client header. Try, from another terminal:

  curl -i {S1}/ollama/api/tags              server-1 -> gpu-box
  curl -i {S1}/app2/x                       server-1 -> office-pc
  curl -i {S1}/@office-pc/anything          server-1 -> office-pc, as /anything
  curl -i -H "X-Tunnel-Client: office-pc" {S1}/x
  curl -i {S2}/x                            server-2 -> each machine in turn
  curl {S1}/_tunnel/status

Logs: {WORK}
Ctrl+C stops everything.""")
    while True:
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description="Two tunnel heads and two machines, all on this computer.")
    parser.add_argument("--hold", action="store_true",
                        help="start everything, skip the checks, and keep it running until Ctrl+C")
    args = parser.parse_args()

    ports = [p for h in HEADS.values() for p in (h["public"], h["local"])] + list(MACHINES.values())
    busy = [p for p in ports if not port_free(p)]
    if busy:
        print(f"Ports already in use: {busy}. Stop whatever holds them and try again.")
        return 2

    global WORK
    WORK = tempfile.mkdtemp(prefix="tunnel-demo-")
    print("Settings in use. The same lines go in the real files; see examples/tunnel/README.md.")
    show_settings()
    try:
        print("\nStarting two heads and two machines...")
        start_everything()
        if args.hold:
            hold()
        else:
            walk_through()
    except KeyboardInterrupt:
        if not args.hold:
            failures.append("stopped with Ctrl+C before the end")
    except Exception as e:
        failures.append(f"{type(e).__name__}: {e}")
        print(f"\n   STOPPED: {type(e).__name__}: {e}")
    finally:
        for name in list(procs):
            stop(name)

    print()
    if args.hold and not failures:
        remove_work()
        return 0
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        print(f"Logs kept in {WORK}")
        return 1
    remove_work()
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
