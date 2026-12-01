# Minimal tenant image: Agent binaries are installed online during initialization.
FROM node:22.21.1-bookworm-slim@sha256:25b3eb23a00590b7499f2a2ce939322727fcce1b15fdd69754fcd09536a3ae2c AS node_runtime
FROM python:3.11-slim@sha256:158caf0e080e2cd74ef2879ed3c4e697792ee65251c8208b7afb56683c32ea6c
USER root
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node_runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx && node --version && npm --version
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git bash procps postgresql-client && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir websockets==15.0.1 'psycopg[binary]==3.2.13'
RUN python -c "import urllib.request; urllib.request.urlretrieve('https://www.postgresql.org/media/keys/ACCC4CF8.asc', '/usr/share/keyrings/postgresql.asc')" \
    && echo 'deb [signed-by=/usr/share/keyrings/postgresql.asc] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main' > /etc/apt/sources.list.d/postgresql.list \
    && apt-get update && apt-get install -y --no-install-recommends postgresql-client-18 \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd -g 10000 agent && useradd -u 10000 -g 10000 -d /runtime/home -s /bin/bash agent
COPY codex /usr/local/lib/happynewmah/codex-launch
COPY runtime_codex.py runtime_codex_model.py runtime_codex_bridge.py runtime_codex_chat.py runtime_model_bridge.py /usr/local/lib/happynewmah/
COPY runtime_protocol.py /usr/local/lib/happynewmah/
COPY runtime_codex_retry.py model_errors.py /usr/local/lib/happynewmah/
COPY protocol-baselines/ /usr/local/lib/happynewmah/protocol-baselines/
COPY chat_contract.py /usr/local/lib/happynewmah/codex_chat_contract.py
RUN chmod 0755 /usr/local/lib/happynewmah/codex-launch && test ! -e /opt/codex && test ! -e /opt/hermes && ! command -v hermes
ENV HOME=/runtime/home USER=agent LOGNAME=agent CODEX_HOME=/runtime/home/.codex PATH=/runtime/codex/bin:/usr/local/bin:/usr/bin:/bin
LABEL happynewmah.workspaces="projects-v1" happynewmah.codex="1" happynewmah.hermes="removed" happynewmah.database="postgresql-v1" happynewmah.chat-sessions="sessions-v1" happynewmah.native-chat="native-v1"
USER 10000:10000
WORKDIR /runtime
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 CMD ["/usr/local/bin/python", "-I", "-B", "/usr/local/lib/happynewmah/runtime_codex.py", "health"]
ENTRYPOINT ["/usr/local/bin/python", "-I", "-B", "/usr/local/lib/happynewmah/runtime_codex.py", "serve"]
