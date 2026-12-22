# The bench base image with a pytest installed outside the submitted tree, as in a task image
# (DESIGN §6). The folder is the one Debian's python3 reads, whatever its version.
ARG BASE
FROM ${BASE}
COPY pytest.py /usr/lib/python3/dist-packages/pytest.py
