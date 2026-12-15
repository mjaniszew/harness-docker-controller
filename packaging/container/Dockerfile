# dockerctl daemon image (task 09) - build from the repo root:
#   docker build -f packaging/container/Dockerfile -t dockerctl:0.1.0 .
# Base images are pinned by digest (refresh deliberately; never :latest).
ARG PYTHON_IMAGE=python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG DOCKER_CLI_IMAGE=docker:cli@sha256:7033d6e9290fd5ef08d3844decb87257ec87670a62865d5be57f8fa10bbb3a08

FROM ${DOCKER_CLI_IMAGE} AS dockercli

FROM ${PYTHON_IMAGE}
# openssl: CA/cert provisioning in init.sh; the daemon itself is stdlib-only
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose \
     /usr/local/libexec/docker/cli-plugins/docker-compose
COPY dockerctl /opt/dockerctl/dockerctl
COPY config /opt/dockerctl/config
COPY confirm_helper.py install.sh /opt/dockerctl/
COPY packaging/container/init.sh packaging/container/healthcheck.py /opt/dockerctl/
RUN printf '#!/bin/sh\nexec python3 /opt/dockerctl/confirm_helper.py --state-dir /var/lib/dockerctl "$@"\n' \
      > /usr/local/bin/dockerctl-confirm \
 && chmod 0755 /usr/local/bin/dockerctl-confirm /opt/dockerctl/init.sh \
 && find /opt/dockerctl -name __pycache__ -prune -exec rm -rf {} +
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/dockerctl
# Runs as root on purpose: /var/run/docker.sock is root-equivalent anyway and
# Docker Desktop exposes it root:root. NEVER attach this container to an agent
# network (it uses network_mode: host; see docs/RUNBOOK.md section R).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python3", "/opt/dockerctl/healthcheck.py"]
ENTRYPOINT ["python3", "-m", "dockerctl.dockerctl"]
CMD ["--config", "/etc/dockerctl/dockerctl.ini"]
