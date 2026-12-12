FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY mycelium ./mycelium
RUN uv venv /opt/venv && uv pip install --python /opt/venv/bin/python --no-cache .

FROM python:3.12-slim
RUN useradd --system --create-home --uid 10001 mycelium && mkdir /data && chown mycelium /data
COPY --from=build /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" MYCELIUM_DB=/data/mycelium.db MYCELIUM_LISTEN=0.0.0.0:8080 MYCELIUM_ALLOW_OPEN=1
USER mycelium
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/healthz')"
# Binds 0.0.0.0 inside the container: publish the port on loopback or put a TLS proxy in front.
CMD ["mycelium", "serve"]
