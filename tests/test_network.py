import json
import aiohttp
from yarl import URL
from tests.client import execute, plain
from tests.conftest import Config, acceptance


@acceptance(group="network")
async def test_outbound_network(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Executed code has outbound network access, which the sandbox grants deliberately.

    The images ship dnsutils and ping, and the python one requests and yt-dlp, so this is a
    feature rather than an oversight - and a silent regression to --net=none would break those
    without failing any other test.
    """
    result = await execute(
        client, api_url, "python",
        "import socket\n"
        "print('dns', socket.gethostbyname('example.com'))\n"
        "s = socket.create_connection(('1.1.1.1', 53), timeout=8)\ns.close()\n"
        "print('tcp ok')",
        session_id=session_id,
    )
    output = plain(result["output"])
    print(f"Outbound network probe: return_code={result['return_code']} output={output.strip()[:160]!r}")
    assert result["return_code"] == 0 and "tcp ok" in output, (
        "Executed code could not reach the network, which --net=bridge is supposed to allow. "
        f"If this environment simply has no egress, skip this test: {output!r}"
    )
    print("Outbound DNS and TCP both work from inside the sandbox (as expected)")


@acceptance(group="network")
async def test_internet_access_disabled(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """`internet_access=false` gives the container a loopback interface and nothing else.

    That is what `--net=none` buys over the default bridge: no name resolution, no outbound
    connection, and no default route, so there is also no way back to the host or to the API.
    Because it is a tightening, the request itself has to be able to ask for it - and, just as
    importantly, omitting the field has to keep granting the network, which is why this test
    runs the same probe twice rather than once.

    The probe writes a file as well: a container that fails to start would also report no
    network, and the attachment is what tells the two apart.
    """
    probe = (
        "import json, socket\n"
        "report = {}\n"
        "try:\n"
        "    socket.gethostbyname('example.com')\n"
        "    report['resolved'] = True\n"
        "except OSError:\n"
        "    report['resolved'] = False\n"
        "try:\n"
        "    connection = socket.create_connection(('1.1.1.1', 53), timeout=5)\n"
        "    connection.close()\n"
        "    report['connected'] = True\n"
        "except OSError:\n"
        "    report['connected'] = False\n"
        "report['interfaces'] = sorted(name for _, name in socket.if_nameindex())\n"
        "with open('/proc/net/route') as routes:\n"
        "    report['default_route'] = any(row.split()[1] == '00000000' for row in routes.readlines()[1:])\n"
        "open('output/offline.txt', 'w').write('written without a network')\n"
        "print(json.dumps(report))"
    )

    result = await execute(client, api_url, "python", probe, session_id=session_id, internet_access=False)
    output = plain(result["output"]).strip()
    assert result["return_code"] == 0, f"The offline probe itself failed to run: {output[-300:]!r}"
    report = json.loads(output.split("\n")[-1])
    print(f"internet_access=false probe: resolved={report['resolved']} connected={report['connected']} "
          f"default_route={report['default_route']} interfaces={report['interfaces']}")

    assert not report["resolved"], (
        "Executed code resolved a name with internet_access=false -- the container still has a "
        "network. --net=none is what the field must select in podman_executor.py."
    )
    assert not report["connected"], (
        "Executed code opened a TCP connection with internet_access=false, so the container still "
        "has outbound access"
    )
    assert not report["default_route"], (
        f"Executed code sees a default route with internet_access=false: {report!r}"
    )
    assert result["files"].get("offline.txt") == b"written without a network", (
        "The offline run did not report its attachment, so it is not clear the container ran at all "
        f"(files: {sorted(result['files'])})"
    )
    print("internet_access=false: no DNS, no TCP, no default route, files still written (as expected)")

    # The default direction. An air-gapped host cannot tell "the default is still true" from
    # "the default flipped", so that case is reported rather than failed.
    online = await execute(client, api_url, "python", probe, session_id=session_id)
    online_output = plain(online["output"]).strip()
    assert online["return_code"] == 0, f"The default-network probe itself failed to run: {online_output[-300:]!r}"
    online_report = json.loads(online_output.split("\n")[-1])
    if online_report["connected"]:
        print("Omitting the field still reaches 1.1.1.1:53 (as expected: the default is true)")
    else:
        print("No egress on this host either, so the default direction is not asserted here")


@acceptance(group="network")
async def test_ping_without_net_raw(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """`ping` works, and the capability sets are still empty.

    Both halves matter, and only together. `ping` is the one shipped utility --cap-drop=ALL
    appears to break, and its own error message ("missing cap_net_raw+p capability") points at
    the wrong fix: the real cause is podman's default net.ipv4.ping_group_range of `0 0` refusing
    the ICMP datagram socket to a container that runs as CONTAINER_USER_ID, which sends iputils
    down its raw-socket fallback. The --sysctl in podman_executor.py widens the range to that one
    gid and nothing else changes.

    Asserting the capability sets alongside it is what stops the obvious wrong fix from passing
    this test. --cap-add=NET_RAW would also make ping work, but podman adds capabilities as
    *ambient* ones, so it is not /bin/ping that gets CAP_NET_RAW - it is every process the
    executed code spawns, which then has AF_PACKET sockets and can sniff, ARP-poison and spoof
    source addresses on the bridge shared with every concurrently running session.

    The probe pings loopback rather than a public address: the socket call is the gate being
    tested, and ICMP egress is neither required for that nor guaranteed on every network.
    outbound_network is the test that covers reaching the outside world.
    """
    result = await execute(
        client, api_url, "python",
        "import json, re, socket, subprocess\n"
        "report = {}\n"
        "status = open('/proc/self/status').read()\n"
        "report['caps'] = {n: v for n, v in re.findall(r'^Cap(\\w+):\\s+([0-9a-f]+)$', status, re.M)}\n"
        "report['ping_group_range'] = open('/proc/sys/net/ipv4/ping_group_range').read().split()\n"
        "report['gid'] = socket.os.getgid()\n"
        "try:\n"
        "    socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP).close()\n"
        "    report['icmp_dgram_socket'] = 'ok'\n"
        "except OSError as exc:\n"
        "    report['icmp_dgram_socket'] = type(exc).__name__ + ': ' + str(exc)\n"
        "try:\n"
        "    socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 3).close()\n"
        "    report['af_packet_socket'] = 'OPENED'\n"
        "except OSError as exc:\n"
        "    report['af_packet_socket'] = type(exc).__name__\n"
        "proc = subprocess.run(['ping', '-c', '1', '-W', '2', '127.0.0.1'],\n"
        "                      capture_output=True, text=True, timeout=10)\n"
        "report['ping_rc'] = proc.returncode\n"
        "report['ping_output'] = (proc.stdout + proc.stderr).strip()[-300:]\n"
        "print(json.dumps(report))",
        session_id=session_id,
    )
    output = plain(result["output"]).strip()
    assert result["return_code"] == 0, f"The ping probe itself failed to run: {output[-300:]!r}"
    report = json.loads(output.split("\n")[-1])
    print(f"ping probe: gid={report['gid']} ping_group_range={report['ping_group_range']} "
          f"icmp_dgram_socket={report['icmp_dgram_socket']!r} af_packet_socket={report['af_packet_socket']!r} "
          f"ping_rc={report['ping_rc']} caps={report['caps']}")

    granted = {name: value for name, value in report["caps"].items() if value.strip("0") != ""}
    assert not granted, (
        f"The container holds capabilities {granted} -- --cap-drop=ALL is no longer in effect. "
        "If this came from adding --cap-add=NET_RAW to make ping work, revert it: podman grants "
        "capabilities ambiently, so every process the executed code spawns would hold CAP_NET_RAW "
        "and with it AF_PACKET sockets, i.e. packet capture, ARP poisoning and source-address "
        "spoofing against the other sessions sharing CONTAINER_NETWORK. The supported fix is the "
        "--sysctl net.ipv4.ping_group_range in podman_executor.py, which needs no capability."
    )
    assert report["af_packet_socket"] != "OPENED", (
        "Executed code opened an AF_PACKET socket, so it has layer-2 access to the bridge it "
        "shares with every concurrently running session"
    )
    assert report["icmp_dgram_socket"] == "ok", (
        "Executed code cannot open an ICMP datagram socket "
        f"({report['icmp_dgram_socket']}), so ping falls back to a raw socket and fails. "
        f"gid {report['gid']} is outside ping_group_range {report['ping_group_range']} -- check "
        "that the --sysctl in podman_executor.py is present and derived from CONTAINER_USER_ID, "
        "and note that podman rejects that flag entirely when CONTAINER_NETWORK=host."
    )
    assert report["ping_rc"] == 0, (
        f"The ICMP datagram socket works but ping still failed: {report['ping_output']!r}"
    )
    print("ping works with every capability still dropped (as expected)")


@acceptance(group="network")
async def test_api_unreachable_from_sandbox(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Executed code cannot reach the API that is running it.

    The container gets a routable path back to the host, so whether the API is exposed to the
    code it executes is decided entirely by what it binds to. Bound to a loopback address it is
    unreachable; bound to 0.0.0.0 - which is the default - any executed program can call the
    API, enumerate other sessions and read their files. Nothing else in the sandbox profile
    prevents that, so it is worth asserting explicitly.
    """
    port = URL(api_url).port or 80
    result = await execute(
        client, api_url, "python",
        "import socket, json\n"
        "results = {}\n"
        "for host in ('host.containers.internal', 'host.docker.internal', '10.88.0.1', '172.17.0.1'):\n"
        "    try:\n"
        f"        s = socket.create_connection((host, {port}), timeout=3)\n"
        "        s.sendall(b'GET /health HTTP/1.0\\r\\n\\r\\n')\n"
        "        results[host] = s.recv(64).decode('latin1')\n"
        "        s.close()\n"
        "    except Exception as exc:\n"
        "        results[host] = type(exc).__name__\n"
        "print(json.dumps(results))",
        session_id=session_id,
    )
    output = plain(result["output"]).strip()
    print(f"API reachability from the sandbox (port {port}): {output[:300]}")

    reached = [host for host, outcome in json.loads(output.split("\n")[-1]).items() if "HTTP/" in outcome]
    assert not reached, (
        f"Executed code reached the API itself at {reached} -- the server is bound to an address "
        "the container can route to. That is denial of service and resource amplification: "
        "exhaust MAX_SESSIONS so legitimate callers get 503, and call POST /execute for another "
        "container with a fresh budget, so one submission is no longer bounded by the "
        "per-container limits. It is not cross-session disclosure -- nothing lists sessions and "
        "the id never reaches the container. Bind to a loopback address, or point "
        "CONTAINER_NETWORK at a network firewalled away from the API's port."
    )
    print("The API is not reachable from inside the sandbox (as expected)")
