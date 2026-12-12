# A task image whose HEALTHCHECK would run its own command inside every bench container.
# The derived image must turn it off.
ARG BASE
FROM ${BASE}
HEALTHCHECK --interval=1s CMD touch /tmp/healthcheck-ran
