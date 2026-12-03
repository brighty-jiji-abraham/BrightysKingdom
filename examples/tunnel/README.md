# Tunnel demo: several machines, several servers

`demo.py` runs two tunnel heads and two local machines on one computer, each
machine connected to both heads. It then works through the setups in
[Several machines, several servers](../../tunnel_server/README.md#several-machines-several-servers)
and checks that each one works.

Run it before you configure real servers. It shows each setup working, and it
prints the exact settings it uses, so you can copy them as a starting point.

## Run it

From the repository root, using the Kingdom's virtualenv:

```bash
kingdom/Scripts/python examples/tunnel/demo.py      # Windows
./kingdom/bin/python examples/tunnel/demo.py        # Linux/macOS
```

It takes about ten seconds and ends with `ALL PASSED`. If a check fails, it
keeps every process's log and prints the folder they are in.

To try requests yourself, add `--hold`. Everything starts, the checks are
skipped, and the demo prints `curl` commands to try. Ctrl+C stops it.

It does not touch your own setup. Each head reads an env file written to a
temporary folder, the machines are kept away from MongoDB, and everything binds
to `127.0.0.1`. It needs ports 19000, 19001, 19010, 19011, 18101 and 18102 to be
free.

## What it starts

| Process | Stands in for | Ports |
|---|---|---|
| `server-1` | The tunnel head on public server 1 | 19000 agent, 19001 forwarding |
| `server-2` | The tunnel head on public server 2 | 19010 agent, 19011 forwarding |
| `gpu-box` | A local machine, connected to both heads | 18101 |
| `office-pc` | Another local machine, connected to both heads | 18102 |

Each local machine runs two processes: the real tunnel client
(`proxy_server.core.tunnel_client`) and `fake_machine.py` in place of the
Kingdom. The fake Kingdom answers every request with the machine's name, the
path it received and the request headers, so you can see where each request
went.

## What each step shows

| Step | Setup | What is checked |
|---|---|---|
| 1 | D. Several heads on one server | Each head runs from its own env file. A port and token exported in the shell are ignored |
| 2 | C. One machine, several heads | Both machines connect to both heads, using a different token for each head |
| 3 | A. Each machine dials the head | `/ollama` goes to gpu-box and `/app2` to office-pc (`TUNNEL_CLIENT_ROUTES`). Other paths go to the first machine in the pool. `/@office-pc/...` and the `X-Tunnel-Client` header pick a machine directly. An unknown machine gets a 503 |
| 4 | WebSockets | They are routed the same way as HTTP |
| 5 | Spreading the load | `round_robin` on server-2 alternates between the machines |
| 6 | Two machines with the same name | The head records it as a name conflict, and the real machine takes its place back |
| 7 | A machine goes down | Its traffic moves to the other machine, `/_tunnel/status` lists it under `missing_clients`, and its history stays in `/_tunnel/metrics` |

Setup B, one gateway machine on a shared network, is not in the demo. It is
configured in the Kingdom's backends, not in the tunnel. See
[B. One gateway machine](../../tunnel_server/README.md#b-one-gateway-machine-same-network).

## From the demo to real machines

The settings printed at the start go in the same files on real machines, with
these changes:

| In the demo | On real machines |
|---|---|
| The heads' env files are in a temporary folder | `tunnel_server/.env` on each server. For a second head on the same server, `tunnel_server/heads/<name>.env` |
| `TUNNEL_PUBLIC_BIND` and `TUNNEL_LOCAL_BIND` are `127.0.0.1` | Leave both at their default. Open the public port to the internet and firewall the local port |
| Tokens like `token-for-server-1` | Generate a token for each head with `./run.sh token` |
| `ws://127.0.0.1:19000/tunnel-agent` | `wss://your-server/tunnel-agent` |
| `TUNNEL_LOCAL_TARGET` points at the fake Kingdom | Leave it out. It defaults to the Kingdom on `:2000` |
| MongoDB is turned off | If machines share one Mongo, give each machine its own `PROXY_MONGO_TUNNEL_ID`. See [Machines sharing one Mongo](../../tunnel_server/README.md#machines-sharing-one-mongo) |

| File | Purpose |
|---|---|
| `demo.py` | Starts everything, runs the checks, and cleans up afterwards |
| `fake_machine.py` | Stands in for a machine's Kingdom |
