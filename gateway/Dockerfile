# The gateway / read-path PEP (gateway/pep.py).
#
# Built because gateway/oidc.py now verifies tokens with PyJWT over the
# `cryptography` backend instead of hand-written RSA. Everything else in
# gateway/ is still stdlib; only the pinned, hash-checked packages in
# requirements.txt are added.
#
# Build context is the repo root: docker build -f gateway/Dockerfile .
FROM python:3.11.9-slim

WORKDIR /app
COPY gateway/requirements.txt /tmp/requirements.txt
# --require-hashes + --no-deps: only the pinned wheels listed there, verified.
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY gateway/ /app/gateway/

RUN useradd --system --uid 10001 --no-create-home pep
USER 10001

ENTRYPOINT ["python", "-u", "/app/gateway/pep.py"]
