# What an NL2Repo-Pro verifier image adds for grading: the hidden tests, the source's per-test
# deadline plugin and its install program (DESIGN §3.3.2). BASE is an image with a pytest.
ARG BASE
FROM ${BASE}
COPY repo /selftest/repo
COPY plugin /selftest/plugin
COPY config /selftest/config
COPY install_tree.sh /selftest/install_tree.sh
