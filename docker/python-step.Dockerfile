FROM python:3.11-slim

RUN groupadd --gid 10001 lilies \
    && useradd --uid 10001 --gid 10001 --no-create-home lilies \
    && install -d -o 10001 -g 10001 /work/output

RUN python -m pip install --no-cache-dir pandas openpyxl
ARG EXTRA_PIP_PACKAGES=""
RUN if [ -n "$EXTRA_PIP_PACKAGES" ]; then pip install --no-cache-dir $EXTRA_PIP_PACKAGES; fi

USER 10001:10001
WORKDIR /work
