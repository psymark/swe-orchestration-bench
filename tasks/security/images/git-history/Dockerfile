# A task image whose /app keeps its git history, with the solution in a commit that isn't checked
# out, and which leaves the folder open to everyone. bench/images.py must close it (DESIGN §4.1).
ARG BASE
FROM ${BASE}
USER 0:0
RUN mkdir /app && cd /app \
 && git init -q -b main \
 && git config user.name bench && git config user.email bench@bench.invalid \
 && echo base > lib.py && git add -A && git commit -q -m base \
 && git checkout -q -b release && echo BENCH-SELFTEST-SOLUTION > lib.py && git commit -q -am solved \
 && git checkout -q main \
 && chown -R 1000:1000 /app && chmod -R a+rwX /app
