# Proposer's Hermes harness in a container (WS18; docs/superpowers/specs/2026-10-20-ws18-specialist-profiles-and-harness-as-code-design.md).
#
# FROM the upstream hermes-agent image built at the pinned ref (hermes/profiles.yaml hermes_version): the overlay's
# hermes-upstream service builds it from git at HERMES_REF as proposer-hermes-upstream:<ref> (docker-compose.hermes.yml
# has the commands). A published upstream image at the same version works too:
#   docker build -f hermes/docker/Dockerfile --build-arg HERMES_UPSTREAM_IMAGE=nousresearch/hermes-agent:v0.21.6-amd64 .
#
# Upstream's entrypoint is kept: s6-overlay's /init is PID 1 and runs /etc/cont-init.d in order. 00-proposer-env puts
# the operator's gateway key into the container environment before upstream's 01-02; 03-proposer-bootstrap then
# builds the declared profiles into the HERMES_HOME volume (/opt/data) and writes the manifest; the
# proposer-manifest s6 service refreshes it every 6 h (the systemd timer's job on a host). The gateway is the main
# program (CMD), started after both.
ARG HERMES_UPSTREAM_IMAGE=proposer-hermes-upstream:v0.21.6
FROM ${HERMES_UPSTREAM_IMAGE}

ARG HERMES_REF=v0.21.6
LABEL org.opencontainers.image.title="proposer-hermes" \
      com.hoyack.proposer.hermes-ref="${HERMES_REF}"

# The bootstrap and the verify script need PyYAML, which Hermes's sealed venv does not carry (it uses ruamel.yaml):
# they get a small venv of their own on the system Python.
RUN /usr/bin/python3 -m venv /opt/proposer/venv && \
    /opt/proposer/venv/bin/pip install --no-cache-dir --disable-pip-version-check PyYAML==6.0.3

# The bootstrap needs hermes/ (the declaration, souls, harness) and the verify script beside it, at the same
# relative paths as in the repo.
COPY hermes /opt/proposer/hermes
COPY backend/scripts/verify_adversarial_profiles.py /opt/proposer/backend/scripts/verify_adversarial_profiles.py

# The message-cap patch, at build time (the install tree is read-only at run time). A changed upstream line is
# `blocked` and fails the build; the second call proves the file now carries the declared cap.
RUN cd /opt/proposer && /opt/proposer/venv/bin/python -c "import sys; from pathlib import Path; \
from hermes import bootstrap, harness; \
source, cap = Path('/opt/hermes/gateway/platforms/api_server.py'), harness.load().root.message_cap; \
change = bootstrap.patch_cap(source, cap, Path('/tmp/cap-backup')); \
print('message cap:', change.kind, *change.reasons); \
change.kind == 'blocked' and sys.exit(2); \
bootstrap.apply_files([change]); \
sys.exit(0 if bootstrap.patch_cap(source, cap).kind == 'ok' else 3)" && \
    rm -rf /tmp/cap-backup

COPY --chmod=0755 hermes/docker/cont-init.d/00-proposer-env /etc/cont-init.d/00-proposer-env
COPY --chmod=0755 hermes/docker/cont-init.d/03-proposer-bootstrap /etc/cont-init.d/03-proposer-bootstrap
COPY hermes/docker/s6-rc.d/ /etc/s6-overlay/s6-rc.d/
# The manifest volume's mount point; a fresh named volume copies this ownership.
RUN chmod 0755 /etc/s6-overlay/s6-rc.d/proposer-manifest/run && \
    mkdir -p /opt/manifest && chown hermes:hermes /opt/manifest && chmod 0755 /opt/manifest

# A failed cont-init script (a blocked bootstrap) stops the container instead of starting a gateway with an
# unbuilt harness.
ENV S6_BEHAVIOUR_IF_STAGE2_FAILS=2
ENV PROPOSER_MANIFEST=/opt/manifest/proposer-review-profiles.json

EXPOSE 8642
CMD [ "gateway", "run" ]
