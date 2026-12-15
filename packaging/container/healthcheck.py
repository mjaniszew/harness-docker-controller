"""Container HEALTHCHECK: the daemon is healthy when it holds a LISTEN
socket on its configured port (it binds only gateway IPs, and a TLS probe
from the host namespace would be refused by the source-network gate)."""

import configparser
import sys

cfg = configparser.ConfigParser(interpolation=None)
cfg.read(sys.argv[1] if len(sys.argv) > 1 else "/etc/dockerctl/dockerctl.ini")
port = int(cfg.get("server", "listen_port", fallback="8443"))
for table in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        with open(table, encoding="ascii") as fh:
            next(fh)
            for line in fh:
                fields = line.split()
                if fields[3] == "0A" and int(fields[1].rsplit(":", 1)[1], 16) == port:
                    sys.exit(0)
    except OSError:
        continue
sys.exit(1)
