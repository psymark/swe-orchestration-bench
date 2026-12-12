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
# Static checks (DESIGN §6 step 4b): ruff and mypy wheels from PyPI, checked by sha256 and
# unpacked below into /opt/lint, off PATH. Only the lint container runs them. Versions and hashes
# from PyPI's JSON API on 2026-12-12; mypy's wheels are built for the image's Python 3.13.
ADD --checksum=sha256:2efb76d650e55ea77211887e8ebfad1ba419e289fe17ec2db543bdc07553489f \
    https://files.pythonhosted.org/packages/7f/91/9dba1e7cc912be9b9936688a48a49856bf3d5122a1f8120484c91eb8920a/ruff-0.17.7-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl \
    /fetch/lint/
ADD --checksum=sha256:1fb70621535c22fd4b1a0450d37ed1d6c5eb39656a1cebfb189084c12de54ba7 \
    https://files.pythonhosted.org/packages/a2/45/089b4724b85f0f408941be5298f817ee89181c1ce031a73d60ebb150c2c7/mypy-2.4.1-cp313-cp313-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl \
    /fetch/lint/
ADD --checksum=sha256:481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8 \
    https://files.pythonhosted.org/packages/49/d3/b8441a820a491ddfc024b0b0cf0393375b75ea13866d9c66727e54c2fc80/typing_extensions-4.16.0-py3-none-any.whl \
    /fetch/lint/
ADD --checksum=sha256:993e7a20aa5671eb41a7132cf555af30062da99729601601b9a8382b11cae768 \
    https://files.pythonhosted.org/packages/b5/99/7b1adac7e97ce7bbda34792dc6e9b2f5cc5cffd1875883f78a818b2a2687/mypy_extensions-1.2.0-py3-none-any.whl \
    /fetch/lint/
ADD --checksum=sha256:a00ce642f577bf7f473932318056212bc4f8bfdf53128c78bbd5af0b9b20b189 \
    https://files.pythonhosted.org/packages/f1/d9/7fb5aa316bc299258e68c73ba3bddbc499654a07f151cba08f6153988714/pathspec-1.1.1-py3-none-any.whl \
    /fetch/lint/
ADD --checksum=sha256:e3dad4792d84979f5f1aaa46d22cd062b15f4551bcadc7d2b695d42aac971bf5 \
    https://files.pythonhosted.org/packages/a1/9a/0c3ab8deb865fae9b18a25f951fffa28d1c5af3458f6f8134d9cad24780c/librt-0.17.0-cp313-cp313-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl \
    /fetch/lint/
ADD --checksum=sha256:9f99786e0d62082a5b121b3437f3167562133711df22128de1e9886f57f0b226 \
    https://files.pythonhosted.org/packages/c5/fa/da311559dd3dae9af5825cf21660775a929b970f72e3786af3f2cd667944/ast_serialize-0.13.1-cp39-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl \
    /fetch/lint/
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
# Unpack the lint wheels without pip: a wheel is a zip of the files to install. The wheels are
# bind-mounted from the fetch stage, so they add no layer.
RUN --mount=type=bind,from=fetch,source=/fetch/lint,target=/mnt/lint python3 -I - <<'EOF'
import zipfile
from pathlib import Path, PurePosixPath
site, bindir = Path("/opt/lint/site"), Path("/opt/lint/bin")
for whl in sorted(Path("/mnt/lint").glob("*.whl")):
    with zipfile.ZipFile(whl) as z:
        for info in z.infolist():
            p = PurePosixPath(info.filename)
            if p.is_absolute() or ".." in p.parts or info.is_dir():
                continue
            if p.parts[0].endswith(".data"):
                if p.parts[1] == "scripts" and p.name == "ruff":
                    dest, mode = bindir / "ruff", 0o755
                elif p.parts[1] in ("purelib", "platlib"):
                    dest, mode = site.joinpath(*p.parts[2:]), 0o644
                else:
                    continue
            else:
                dest, mode = site.joinpath(*p.parts), 0o644
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(z.read(info))
            dest.chmod(mode)
EOF
RUN /opt/lint/bin/ruff --version \
 && python3 -I -c "import sys; sys.path[:0] = ['/opt/lint/site']; import mypy.version as v; print('mypy', v.__version__)"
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
