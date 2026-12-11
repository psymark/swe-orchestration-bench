#
# Base agent image (DESIGN §4, §13 M0): pinned Claude Code and Codex CLIs on a
# digest-pinned Debian. The CLIs come from their npm platform tarballs, fetched
# by URL and checked by sha256, then unpacked. No npm, no Node.js, and no
# package install scripts run.
#
# Hashes were checked against the npm registry's sha512 `dist.integrity` on
# 2026-12-10 (see DESIGN §13.1).
#
# No `# syntax=` line on purpose: that would pull a frontend image by a moving
# tag, and the frontend is what enforces ADD --checksum. The engine's built-in
# frontend (Engine 29) supports --checksum; a wrong hash fails the build.

ARG DEBIAN=debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

FROM ${DEBIAN} AS fetch
# claude-code 2.1.340, linux-x64 (glibc) native build
ADD --checksum=sha256:b5af19ef0af81a2dda69525fcb759aed71163d8190d863c94e1fd6238889ae19 \
    https://registry.npmjs.org/@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-2.1.340.tgz \
    /fetch/claude.tgz
# codex 0.174.0, x86_64-unknown-linux-musl (static) native build
ADD --checksum=sha256:8e5c8e15326c377a93e4fc713120dfe3c3bb0f29582ec89d053ac8c36fb29052 \
    https://registry.npmjs.org/@openai/codex/-/codex-0.174.0-linux-x64.tgz \
    /fetch/codex.tgz
RUN mkdir -p /opt/claude /opt/codex \
 && tar -xzf /fetch/claude.tgz -C /opt/claude --strip-components=1 package/claude \
 && tar -xzf /fetch/codex.tgz -C /opt/codex --strip-components=3 package/vendor/x86_64-unknown-linux-musl \
 && rm -rf /opt/codex/codex-resources/voice

FROM ${DEBIAN}
# Debian packages come from snapshot.debian.org at the same time as the pinned base image
# (its sources name 20261123T000000Z), so rebuilds get the same versions. Plain HTTP is fine:
# apt checks every index against the Debian archive key. Bump this with the base digest.
ARG APT_SNAPSHOT=20261123T000000Z
RUN printf '%s\n' \
      "Types: deb" "URIs: http://snapshot.debian.org/archive/debian/${APT_SNAPSHOT}" \
      "Suites: trixie trixie-updates" "Components: main" \
      "Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp" "Check-Valid-Until: no" "" \
      "Types: deb" "URIs: http://snapshot.debian.org/archive/debian-security/${APT_SNAPSHOT}" \
      "Suites: trixie-security" "Components: main" \
      "Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp" "Check-Valid-Until: no" \
      > /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git python3 procps ripgrep \
 && rm -rf /var/lib/apt/lists/*
COPY --from=fetch /opt/claude /opt/claude
COPY --from=fetch /opt/codex /opt/codex
RUN ln -s /opt/claude/claude /usr/local/bin/claude \
 && ln -s /opt/codex/bin/codex /usr/local/bin/codex \
 && groupadd -g 1000 agent && useradd -u 1000 -g 1000 -m -d /home/agent -s /bin/bash agent \
 && mkdir -p /work && chmod 1777 /work
# The harness runs containers as the host user's uid:gid (DESIGN §5.0.1). A fresh named volume
# mounted at /work copies this directory's mode, so any uid can create /work/repo and /work/home.

# Everything an agent writes lives under /work (a per-trial volume) or /tmp.
# HOME points into /work because the root filesystem is read-only.
ENV PATH=/opt/codex/codex-path:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/work/home \
    CLAUDE_CONFIG_DIR=/work/home/.claude \
    CODEX_HOME=/work/home/.codex \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
USER 1000:1000
WORKDIR /work
