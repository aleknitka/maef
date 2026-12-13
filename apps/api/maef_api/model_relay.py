"""A one-target TCP relay: the only way out of a harness container's network is to the worker's model proxy.

Standalone on purpose, like egress_proxy.py: stdlib only and no maef imports, because the worker runs this file's
source with `python -c` in a pinned Python image. The relay sits on the run's internal network (where the harness is)
and nothing else; the worker mounts the directory of its proxy's Unix socket into the relay, read-only. The relay
forwards every accepted connection to ONE fixed target (that socket, or a host:port in tests) and nothing else: the
client cannot name a destination, there is no CONNECT and no DNS lookup for the client. Clients must come from the
internal network's subnet; any other source is dropped. It never reads or logs what it carries (the model proxy
authenticates every request).

Configuration: JSON in the MAEF_RELAY_CONFIG environment variable:
{"target_unix" or "target_host" + "target_port", "client_cidrs", "port" (listen, default 8080), "max_connections",
"idle_seconds"}.
"""

import asyncio
import contextlib
import json
import os
import sys
from ipaddress import ip_address, ip_network

RELAY_PORT = 8080
DEFAULT_MAX_CONNECTIONS = 16
DEFAULT_IDLE_SECONDS = 600.0  # a model call can be slow: this bounds only a silent connection


def in_nets(addr: str, nets) -> bool:
    try:
        ip = ip_address(addr.split("%")[0])
    except ValueError:
        return False
    return any(ip in n for n in nets if n.version == ip.version)


class Relay:
    def __init__(self, target: str | tuple[str, int], client_cidrs, max_connections: int, idle_seconds: float):
        self.target, self.idle = target, idle_seconds
        self.client_nets = [ip_network(c, strict=False) for c in client_cidrs]
        self.slots = asyncio.Semaphore(max_connections)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_writer = None
        try:
            peer = (writer.get_extra_info("peername") or ("",))[0]
            if not self.client_nets or not in_nets(peer, self.client_nets) or self.slots.locked():
                return  # not a client of the internal network, or busy: drop silently
            async with self.slots:
                connect = (
                    asyncio.open_unix_connection(self.target)
                    if isinstance(self.target, str)
                    else asyncio.open_connection(*self.target)
                )
                up_reader, up_writer = await asyncio.wait_for(connect, 10)
                await asyncio.gather(self._pipe(reader, up_writer), self._pipe(up_reader, writer))
        except (TimeoutError, OSError, ConnectionError):
            pass
        finally:
            for w in (writer, up_writer):
                if w is not None:
                    with contextlib.suppress(OSError, RuntimeError):
                        w.close()

    async def _pipe(self, src, dst) -> None:
        try:
            while data := await asyncio.wait_for(src.read(65536), self.idle):
                dst.write(data)
                await dst.drain()
        except (TimeoutError, OSError, ConnectionError):
            pass
        finally:
            with contextlib.suppress(OSError, RuntimeError):
                if dst.can_write_eof():
                    dst.write_eof()
                else:
                    dst.close()


async def _main(config: dict) -> None:
    relay = Relay(
        str(config["target_unix"])
        if "target_unix" in config
        else (str(config["target_host"]), int(config["target_port"])),
        config.get("client_cidrs", []),
        int(config.get("max_connections", DEFAULT_MAX_CONNECTIONS)),
        float(config.get("idle_seconds", DEFAULT_IDLE_SECONDS)),
    )
    bind = "0.0.0.0"  # noqa: S104  in-container listener; clients are filtered by source CIDR
    server = await asyncio.start_server(relay.handle, bind, int(config.get("port", RELAY_PORT)))
    print(json.dumps({"event": "ready"}), flush=True)
    async with server:
        await server.serve_forever()


def main() -> int:
    try:
        config = json.loads(os.environ["MAEF_RELAY_CONFIG"])
        if "target_unix" not in config:
            config["target_host"], config["target_port"]
    except (KeyError, ValueError):
        print(json.dumps({"event": "fatal", "reason": "bad_config"}), flush=True)
        return 2
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main(config))
    return 0


if __name__ == "__main__":
    sys.exit(main())
