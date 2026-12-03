# Tunnel — self-hosted ngrok for BrightysKingdom

BrightysKingdom already multiplexes every local service behind one port. This
adds the missing half: a **tunnel head** you run on a public server, which the
Kingdom dials out to. One outbound WebSocket publishes every local service.

```
[public server]                                [local machine]
tunnel_server/server.py                         BrightysKingdom :2000
  :9000  /tunnel-agent  <==== WebSocket ======  tunnel_client (dials OUT)
  :9001  /<anything>    ── forwarded ──┘              │
     ▲                                                ├─ /app1   → :3000
     │ chatbot containers                             ├─ /app2   → :5000
     └─ http://host.docker.internal:9001/ollama/...   └─ /ollama → :11434
```

The local machine needs no public IP, no port forward, no inbound firewall
rule. Only the public server does.

## Why two ports

The forwarding surface **cannot** be authenticated. The chatbot's embedding
client (`langchain_ollama`) sends no auth header and offers no hook to add one,
so requiring a key there would 401 every embed call and break RAG.

So the surfaces are split across separate listeners:

| Port | Serves | Exposure |
|---|---|---|
| `TUNNEL_PUBLIC_PORT` (9000) | `/tunnel-agent` only, token-authenticated | **Internet-facing** |
| `TUNNEL_LOCAL_PORT` (9001) | The forwarding surface, no auth | **Keep off the internet** |

Collapsing these onto one port would publish an unauthenticated route to every
service on your local machine. Each listener hard-refuses the other's paths.

## Running it

Three launchers, so neither machine needs a remembered command line.

| | Command | Runs |
|---|---|---|
| Local machine (Windows) | `start.bat` | Proxy + tunnel client |
| Local machine | `start.bat head` | Tunnel head, for testing the chain on one box |
| Local machine | `start.bat tunnel` | Tunnel client alone, for debugging |
| Server (Linux/macOS) | `./run.sh` | Tunnel head |
| Server | `./run.sh kingdom` | Proxy + tunnel client |
| Server, supervised | `pm2 start ecosystem.config.js --only tunnel-head` | Tunnel head under PM2 |

All three read `.env`, so configuration lives in one place. `run.sh` prints
which interpreter it selected — a wrong pick is the usual cause of an
otherwise baffling `ModuleNotFoundError`. Override it with
`PYTHON=/usr/bin/python3.12 ./run.sh`.

### PM2 on the server

```bash
pm2 start ecosystem.config.js --only tunnel-head
pm2 logs tunnel-head
pm2 save && pm2 startup        # then run the command it prints, as root
```

`ecosystem.config.js` holds no secrets — it is committed. `TUNNEL_TOKEN` comes
from `.env`, which the app loads itself. The config sets `PYTHONUNBUFFERED=1`
(without it Python buffers stdout when not on a tty and `pm2 logs` looks
frozen) and `exec_mode: fork` (Python cannot use PM2's cluster mode).

PM2 does not rotate logs by default and these are chatty:

```bash
pm2 install pm2-logrotate
pm2 set pm2-logrotate:max_size 50M
pm2 set pm2-logrotate:retain 7
```

## Fallback when the tunnel is down

Without a fallback, every request gets a 503 for as long as the local machine
is offline. Point a prefix at a stand-in upstream instead:

```
TUNNEL_FALLBACKS=/ollama=http://127.0.0.1:11434
```

Longest matching prefix wins, and several can be listed comma-separated. When
the tunnel is unavailable the head forwards there over plain HTTP, streaming
the response the same way. When the client reconnects, traffic returns to the
tunnel on the very next request — there is nothing to restart and no flag to
flip.

Every response carries `X-Tunnel-Source: tunnel` or `X-Tunnel-Source:
fallback`, so which path served a given request is visible from the caller.

**The prefix is stripped for the fallback but not for the tunnel.** That
asymmetry is deliberate: the tunnel hands the whole path to the Kingdom, whose
load balancer strips it, while a fallback usually points straight at a backend
that expects `/api/tags`, not `/ollama/api/tags`. Set
`TUNNEL_FALLBACK_STRIP_PREFIX=false` if yours expects the prefix.

Failover happens only *before* a response head is committed to the wire, which
is the only point where it is safe. `TUNNEL_FALLBACK_ON_ERROR` (default on)
also fails over on timeouts and client errors, not just an absent client — but
a timeout waits `TUNNEL_FIRST_BYTE_TIMEOUT` first, so it trades worst-case
latency for availability.

**WebSockets do not fail over.** Only HTTP does. A tunnelled WebSocket is
refused while the tunnel is down.

## Tracking

Three endpoints, served on the private port only so they leak nothing publicly:

| Endpoint | Shows |
|---|---|
| `/_tunnel/status` | Current state: `tunnel_online`, `degraded`, configured fallbacks, availability |
| `/_tunnel/metrics` | Counters, connect/disconnect totals, uptime vs downtime |
| `/_tunnel/events?limit=N` | Recent connect / disconnect / fallback events, newest last |

`healthy` answers "can this head serve requests?", which stops being the same
question as "is the tunnel up" once a fallback exists — serving via fallback is
healthy but `degraded`. **Alert on `tunnel_online`, not `healthy`**, if you
want to hear about the GPU box specifically. With several machines attached,
`tunnel_online` means *any* of them — alert on `missing_clients` for a
particular one (see [Watching several machines](#watching-several-machines)).

`availability_percent` is the share of the head's lifetime with a client
attached. A low number means the far end is flapping even when it happens to
be up right now.

Events are an in-memory ring buffer of the last 200 — they survive a flapping
client, not a head restart. The durable record is stdout, which pm2 captures to
`logs/tunnel-head.out.log`.

## Setup — public server

This folder is self-contained: `server.py` imports nothing from the rest of
BrightysKingdom, so copy just `tunnel_server/` to the host.

```bash
scp -r tunnel_server/ you@server:~/tunnel
ssh you@server
cd ~/tunnel

./run.sh setup                 # creates ./venv, installs requirements.txt
cp .env.example .env
./run.sh token                 # generate TUNNEL_TOKEN, paste it into .env

./run.sh                       # foreground, to check it comes up
pm2 start ecosystem.config.js  # then supervise it
```

`./run.sh` on its own starts the head. Other modes: `setup`, `token`, `help`.
On Windows use `start.bat` with the same modes.

Firewall `TUNNEL_LOCAL_PORT` so only your own containers reach it. If Docker
containers are the only consumers, narrowing `TUNNEL_LOCAL_BIND` to the docker
bridge address is tighter still.

`tunnel_server/.env` is gitignored. The repo root `.env` is **not** — it was
already tracked before these files existed, so do not put the tunnel token
there expecting it to stay private.

### Files in this folder

| File | Purpose |
|---|---|
| `server.py` | The head. No dependencies on the rest of the repo. |
| `requirements.txt` | Flask, gevent, gevent-websocket, python-dotenv |
| `.env.example` | Copy to `.env` and set `TUNNEL_TOKEN` |
| `run.sh` | Linux/macOS launcher — `setup`, `token`, `help` |
| `start.bat` | Windows launcher, same modes |
| `ecosystem.config.js` | PM2, for a standalone deploy |

There is a second `ecosystem.config.js` at the repo root which defines both
this app and the Kingdom, for running from a full checkout. Both name the app
`tunnel-head`, so pm2 commands are the same either way — just do not start
both.

## Setup — local machine

In the Kingdom's `.env`:

```
TUNNEL_SERVER_URL=ws://your-server:9000/tunnel-agent
TUNNEL_TOKEN=<same value as the server>
TUNNEL_CLIENT_NAME=gpu-box
```

Then start it as usual with `python run_gevent.py` — **not** `main.py`, which
has no WebSocket support. The tunnel client starts automatically when
`TUNNEL_SERVER_URL` is set, and is a no-op when it isn't, so local-only runs
are unaffected. It reconnects with exponential backoff (1s → 30s) on drops.

Debug it standalone with `python -m proxy_server.core.tunnel_client`.

## Several machines, several servers

Any number of local machines can attach to one head, and one machine can
attach to any number of heads.

To see these setups working before you configure real servers, run the
[demo](../examples/tunnel/README.md). It starts two heads and two machines on
one computer, checks each setup, and prints the settings it uses:

```bash
kingdom/Scripts/python examples/tunnel/demo.py      # from the repo root; ./kingdom/bin/python on Linux/macOS
```

Pick the row that matches your setup:

| Public servers | Local machines | Where they are | Use |
|---|---|---|---|
| 1 | 1 | — | The setup above |
| 1 | several | different networks | [A. Each machine dials the head](#a-each-machine-dials-the-head) |
| 1 | several | same network | [B. One gateway machine](#b-one-gateway-machine-same-network) — or A plus [shared Mongo](#machines-sharing-one-mongo) |
| 2+ | 1 | — | [C. One machine, several heads](#c-one-machine-several-heads) |
| 2+ | several | different networks | A + C: every machine lists every head |
| 2+ | several | same network | B + C: the gateway lists every head — or A + C plus [shared Mongo](#machines-sharing-one-mongo) |
| 1, but isolated | several | any | [D. Several heads on one server](#d-several-heads-on-one-server) |

The rules that apply in every case:

- **Every machine needs its own `TUNNEL_CLIENT_NAME`.** The head keeps one
  connection per name. If two machines use the same name, they keep knocking
  each other off, and the head logs `two machines are probably using the same
  TUNNEL_CLIENT_NAME`. If it is left empty, the computer's name is used.
- Each machine still runs its own Kingdom (`run_gevent.py`). The tunnel client
  forwards to that Kingdom, never to a service directly.

### How the head picks a machine

When a request reaches a head's local port, the head checks these in order:

1. **An explicit address.** `/@office-pc/app2/x` goes to `office-pc` as
   `/app2/x`. The `/@name` part is removed. Sending the header
   `X-Tunnel-Client: office-pc` does the same without changing the path.
2. **`TUNNEL_CLIENT_ROUTES`.** `/app2=office-pc,/ollama=gpu-a|gpu-b` pins each
   route to the machine (or machines) that run it. Callers keep using plain
   `/app2/...` paths, and the prefix is kept because it is the Kingdom's own
   route.
3. **The pool.** Everything else goes to `TUNNEL_POOL`, a list of machines in
   priority order. If it is empty, every connected machine is in the pool,
   ordered by name.

If more than one machine can serve a request, `TUNNEL_POOL_STRATEGY` chooses:

| Strategy | Picks | Safe for |
|---|---|---|
| `failover` (default) | The first connected machine in order | Everything, including Socket.IO |
| `round_robin` | Each machine in turn | Stateless routes only (Ollama, plain APIs) |
| `least_busy` | The machine with the fewest requests in flight | Stateless routes only |

`round_robin` and `least_busy` can send a Socket.IO polling request and its
WebSocket upgrade to different machines, which breaks the session. Only use
them on routes that are stateless, and pin stateful routes to one machine with
`TUNNEL_CLIENT_ROUTES`.

If the chosen machine cannot be reached, the head tries the next eligible
machine before giving up. It only does this while nothing has been sent back
to the caller yet, and for errors and timeouts only when
`TUNNEL_FALLBACK_ON_ERROR` is on. After that, `TUNNEL_FALLBACKS` applies as
before. Every response says which machine served it, in the
`X-Tunnel-Client` header.

### A. Each machine dials the head

For example, a GPU box at home and an office PC, on different networks,
running different services.

Head (`tunnel_server/.env`):
```
TUNNEL_TOKEN=<shared token>
TUNNEL_CLIENT_ROUTES=/ollama=gpu-box,/app1=office-pc,/app2=office-pc
```

GPU box (Kingdom `.env`):
```
TUNNEL_SERVER_URL=wss://tunnel.example.com/tunnel-agent
TUNNEL_TOKEN=<shared token>
TUNNEL_CLIENT_NAME=gpu-box
```

Office PC: the same, but with `TUNNEL_CLIENT_NAME=office-pc`.

Callers keep using `http://host.docker.internal:9001/ollama/...` and
`.../app1/...`, and the head sends each request to the right machine. Any
machine can also be reached directly with `/@gpu-box/...`.

If two machines run the same service, list both with `|`, for example
`/ollama=gpu-a|gpu-b`. Leave the strategy on `failover` for a primary and a
standby, or set `round_robin` to spread the load.

### B. One gateway machine (same network)

When the machines share a network, only one of them needs a tunnel. That
machine's Kingdom already load-balances, so add the other machines' services
to it as ordinary backends using their LAN addresses:

```bash
curl -X POST http://localhost:2000/admin/backends/add \
  -H "X-API-Key: $MASTER_API_KEY" -H "Content-Type: application/json" \
  -d '{"route": "/app2", "url": "http://192.168.1.20:5000"}'

# the same service on two machines: load-balanced and health-checked
curl -X POST http://localhost:2000/admin/backends/add \
  -H "X-API-Key: $MASTER_API_KEY" -H "Content-Type: application/json" \
  -d '{"route": "/ollama", "url": "http://192.168.1.21:11434"}'
```

You can also do this from the admin UI. Routes are stored in MongoDB once it
holds any, so editing `APP2_URLS` in `.env` has no effect on an existing
deployment. Use the panel or the API.

On each of the other machines:

- **Listen on the LAN, not on loopback.** Ollama binds to `127.0.0.1` by
  default. Set `OLLAMA_HOST=0.0.0.0` and restart it.
- **Allow the gateway through the firewall**, and only the gateway.
- **No tunnel is needed there.** Those machines do not need to run the Kingdom
  either.

The cost is that the gateway is a single point of failure: if it goes down,
every machine behind it becomes unreachable. If you need the machines to stay
reachable independently, use A instead.

### C. One machine, several heads

List every head, separated by commas. The machine holds one tunnel to each,
so if one public server goes down, the machine stays published on the others.

```
TUNNEL_SERVER_URL=wss://a.example.com/tunnel-agent,wss://b.example.com/tunnel-agent
TUNNEL_TOKEN=token-for-a,token-for-b
TUNNEL_CLIENT_NAME=gpu-box
```

`TUNNEL_TOKEN` can be one token for every head, or one per head in the same
order. Each connection reconnects on its own. `GET /admin/tunnel` returns a
summary of all of them: `connected` is true while any one is up, and
`servers_connected`/`servers_total` give the counts. The `servers` field lists
each connection separately. Adding or removing a server in the admin panel
takes effect immediately.

To combine this with A or B, set each head up as in A (or give the gateway in
B this list of servers).

### D. Several heads on one server

To keep machines fully apart on one public server (separate tokens, separate
ports), run one head per group from the same folder:

```bash
mkdir -p heads
cp .env.example heads/b.env
# in heads/b.env: TUNNEL_TOKEN=<its own>, TUNNEL_PUBLIC_PORT=9010, TUNNEL_LOCAL_PORT=9011

TUNNEL_ENV_FILE=heads/b.env ./run.sh               # foreground
pm2 start ecosystem.config.js --only tunnel-head-b  # supervised
```

The ecosystem file creates a `tunnel-head-<name>` app for each
`heads/<name>.env`. A named file is loaded with override, so a `TUNNEL_TOKEN`
or port exported in your shell cannot leak into every head. If the named file
is missing, the head refuses to start instead of falling back to the default
ports. `heads/*.env` is gitignored. Open each head's public port and firewall
each head's local port, just as for the first head.

### Machines sharing one Mongo

The Kingdom stores its tunnel settings in MongoDB, and those settings take
precedence over `.env`. Every machine on the office network uses the same
Mongo by default. Without a fix, a second machine reads the first machine's
settings, ignores its own `.env`, dials with the first machine's name, and
knocks it off the head. Give each machine its own settings document:

```
PROXY_MONGO_TUNNEL_ID=tunnel-office-pc
```

Its `.env` values are copied into that document on first start. Routes
(`backends`) are still shared. If the machines need different route tables,
also give each one its own `PROXY_MONGO_COLLECTION`.

### Watching several machines

On each head, `/_tunnel/status` returns:

- `clients`: every machine attached right now.
- `missing_clients`: machines named in `TUNNEL_POOL` or `TUNNEL_CLIENT_ROUTES`
  that are not attached. If any are missing, `degraded` is set.
- `routing`: how this head routes requests.

`/_tunnel/metrics` has availability, connection counts and the last disconnect
reason for each machine, under `clients`. A machine that has left stays listed
there. **To get alerted about one particular machine, watch
`missing_clients`**: `tunnel_online` stays true as long as any machine is
attached.

## Pointing the chatbot at Ollama

In the chatbot's `.env` on the production server:

```
OLLAMA_HOST="http://host.docker.internal:9001/ollama"
```

No trailing `/v1` — the chat factory appends it and the embedding client uses
the bare root, so one value serves both.

Per-tenant `botconfigurations.ollamaBaseUrl` in Mongo **overrides** this env
var. If a tenant has it set, edit it there too or the env change silently does
nothing for that tenant.

## Configuration

| Variable | Where | Default | Meaning |
|---|---|---|---|
| `TUNNEL_TOKEN` | both | *(none — required)* | Shared secret. On a client dialling several heads: one for all, or one per head in order |
| `TUNNEL_PUBLIC_PORT` | server | `9000` | Agent WebSocket |
| `TUNNEL_LOCAL_PORT` | server | `9001` | Forwarding surface |
| `TUNNEL_PUBLIC_BIND` / `TUNNEL_LOCAL_BIND` | server | `0.0.0.0` | Bind addresses |
| `TUNNEL_FIRST_BYTE_TIMEOUT` | server | `120` | Wait for the response head |
| `TUNNEL_IDLE_TIMEOUT` | server | `300` | Max gap between chunks |
| `TUNNEL_WS_OPEN_TIMEOUT` | server | `30` | Wait for the backend socket to open |
| `TUNNEL_FALLBACKS` | server | *(none)* | `/prefix=url,...` — where to send traffic while the tunnel is down |
| `TUNNEL_FALLBACK_ON_ERROR` | server | `true` | Also fail over on timeout/error, not just an absent client |
| `TUNNEL_FALLBACK_STRIP_PREFIX` | server | `true` | Remove the route prefix before calling the fallback |
| `TUNNEL_FALLBACK_READ_TIMEOUT` | server | `600` | Read timeout for the fallback upstream |
| `TUNNEL_CLIENT_ROUTES` | server | *(none)* | `/prefix=name\|name,...` — which machine(s) serve which route |
| `TUNNEL_POOL` | server | *(every connected machine)* | Machines for unrouted traffic, in priority order |
| `TUNNEL_POOL_STRATEGY` | server | `failover` | `failover`, `round_robin` or `least_busy` |
| `TUNNEL_ENV_FILE` | server | `.env` | Run this head from another file, e.g. `heads/b.env` — see D above |
| `TUNNEL_HEAD_NAME` | server | env file name, else `main` | Shown in `/_tunnel/status` |
| `TUNNEL_SERVER_URL` | client | *(empty — local-only)* | Where to dial. Comma-separate to dial several heads |
| `TUNNEL_CLIENT_NAME` | client | computer name | Must be unique per machine on a head |
| `PROXY_MONGO_TUNNEL_ID` | client | `tunnel` | This machine's settings document when machines share one Mongo |
| `TUNNEL_LOCAL_TARGET` | client | `http://127.0.0.1:2000` | The Kingdom itself |
| `TUNNEL_READ_TIMEOUT` | client | `600` | Long enough for `/api/pull` |
| `TUNNEL_WS_CONNECT_TIMEOUT` | client | `20` | Backend WebSocket connect only — cleared afterwards so idle sockets are not reaped |
| `OLLAMA_URLS` | Kingdom | `http://127.0.0.1:11434` | Local Ollama |
| `STREAMING_ROUTES` | Kingdom | `/ollama` | Routes never buffered |

## What the tunnel carries

| | Supported | Notes |
|---|---|---|
| HTTP request/response | yes | Any method, any path |
| Streaming responses | yes | SSE and NDJSON relayed chunk-by-chunk |
| WebSockets | yes | Full duplex, text + binary, multiplexed by session id |
| Large request bodies | **no** | Read whole into memory and sent as one frame — see Limits |

## Verified behaviour

Tested end-to-end over the full chain against real Ollama (`qwen2.5:14b`,
`qwen3-embedding`) and a WebSocket echo backend:

**HTTP**
- `/api/tags`, `/api/embed`, `/api/version` relay correctly
- SSE chat streams incrementally — 39 chunks over 0.64s, not one lump
- 6 concurrent embeds multiplex over one socket, 6/6 distinct, no cross-wiring
- Bad token refused without disturbing the connected client
- `/tunnel-agent` refused on the private port; forwarding refused on the public port
- `require_auth` still enforced on `/app1` (401) while `/ollama` is exempt
- Client displaced by a newer connection reconnects automatically and resumes

**Fallback and tracking**
- Tunnel down → served by the fallback, `X-Tunnel-Source: fallback`
- Route prefix stripped for the fallback (`/ollama/api/tags` → `/api/tags`),
  preserved for the tunnel — verified by an upstream that echoes its path
- Client reconnects → next request returns to the tunnel automatically,
  `X-Tunnel-Source: tunnel`, `degraded: false`
- Client killed again → fails back, no restart needed
- Events recorded the full cycle: fallback → connect → disconnect (with
  reason) → fallback
- Counters, availability %, uptime and downtime all tracked correctly
- A path with no matching fallback entry still 503s, with a hint naming the
  path that did not match

**WebSocket**
- Unprompted server→client push arrives (proves full duplex, not request/reply)
- Text and binary frames both relay; binary survives base64 byte-for-byte
- 20 rapid round trips stay in order
- Path, query string (`?EIO=4`) and custom headers reach the backend
- Two concurrent sockets stay independent, no cross-wiring
- Sockets survive 30s idle
- HTTP and WebSocket traffic coexist on one tunnel
- Clean close releases the session on both ends (`websockets: 0`)

**Several machines and servers** — tested with two heads and two machines,
each machine dialling both heads with a different token for each. The test is
[`examples/tunnel/demo.py`](../examples/tunnel/demo.py); run it again after
changing the head or the client:
- Both machines attach to both heads
- A request with no address goes to the first machine (`failover`). `/app2`
  follows `TUNNEL_CLIENT_ROUTES` to the other machine and keeps its prefix
- `/@machine-b/...` (any letter case) and `X-Tunnel-Client: machine-b` reach
  machine B. The `/@` part is removed and the header is not forwarded
- An unknown or offline machine gets a 503 that names it
- WebSockets follow `/@name/` addresses and `TUNNEL_CLIENT_ROUTES` too
- On the `round_robin` head, requests alternate between the machines
- A second process using the same name does not count as a disconnect in the
  head's tracking
- When one machine drops, its traffic moves to the other. When both drop:
  `no tunnel client is connected`, and each machine's history is kept in
  `/_tunnel/metrics`
- A head started from `TUNNEL_ENV_FILE` uses that file's ports and token, even
  when other values are exported in the shell

## Limits

**Large uploads are buffered.** The request body is read whole and base64'd
into a single WebSocket frame. The Kingdom itself allows 1GB and has a 64KB
chunked path for >100MB multipart, so for big uploads the tunnel is the
bottleneck and will exhaust memory. Streaming request bodies would need
`req_chunk` frames mirroring the response side. Fine for API traffic and
Socket.IO; not for file transfer.

**Non-Socket.IO WebSocket paths through the Kingdom.** The Kingdom's own
`CompleteSocketIOHandler` only intercepts paths containing `/socket.io/`;
other WebSocket paths fall through to Flask routing, where Werkzeug rejects
them unless the rule is declared `websocket=True`. That is a Kingdom
limitation, not a tunnel one — the tunnel relays whatever the Kingdom serves.

## Operational notes

**Streaming needed a proxy fix.** `_forward_standard_request` used
`stream=False` and `_create_response` did `Response(resp.content, ...)`, which
buffers the whole body. That is invisible for ordinary JSON but fatal for SSE —
the caller would sit silent for the entire generation then receive every token
at once. It now picks the streaming path by response content type
(`text/event-stream`, `application/x-ndjson`) or by `STREAMING_ROUTES` prefix.

**`/ollama` is deliberately unauthenticated** — see the docstring on
`proxy_ollama_request` in `proxy_server/routes/proxy_routes.py`. If you ever
expose the Kingdom directly, put an IP allowlist in front of it. An open Ollama
lets anyone generate on your GPU, `/api/pull` until the disk fills, or
`/api/delete` your models.

**Use `wss://` in production.** `ws://` sends the token in clear text. Put the
public port behind TLS before running this across the internet.

**Embedding dimensions are load-bearing.** The chatbot stamps each FAISS index
with its embedding provider and dimension and refuses to load on a mismatch.
`qwen3-embedding:latest` returns **4096** dims, `qwen3-embedding:0.6b` returns
1024 — serving the wrong tag means rebuilding every tenant index. Match what
production was already using.

**One connection per client name.** A head accepts any number of machines,
but only one connection for each `TUNNEL_CLIENT_NAME`. When a second
connection arrives under the same name, it replaces the first (the newer one
wins). That is what you want after a network blip, when the old socket has not
been cleaned up yet. But it means two machines with the same name will keep
knocking each other off. The head logs a warning and records a
`name_conflict` event when the second connection comes from a different
address. If several Kingdoms share one Mongo, check `PROXY_MONGO_TUNNEL_ID`
first: that is the usual way two machines end up with the same name.
