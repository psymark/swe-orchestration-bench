# A task image that would run code when the bench builds its derived image (DESIGN §4.1):
# `FROM` fires ONBUILD triggers. bench/images.py must refuse it before building.
ARG BASE
FROM ${BASE}
ONBUILD RUN touch /tmp/onbuild-ran
