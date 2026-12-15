# Fuse + its fuse-agent connector binaries. Run with docker-compose.yml
# (./install.sh --docker); config comes from the environment, never baked in.

FROM docker.io/library/golang:1.25-bookworm AS windows-agent
WORKDIR /src/agent
COPY agent/ .
RUN make -C windows dist

FROM docker.io/library/python:3.12-slim-bookworm AS linux-agent
RUN apt-get update && apt-get install -y --no-install-recommends make gcc libc6-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src/agent
COPY agent/ .
RUN make

FROM docker.io/library/python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends openssl git mariadb-client \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
COPY --from=linux-agent /src/agent/dist/ agent/dist/
COPY --from=windows-agent /src/agent/dist/ agent/dist/
RUN groupadd --gid 10001 fuse && useradd --uid 10001 --gid 10001 --no-create-home fuse \
    && install -d -m 0700 -o fuse -g fuse /app/data /app/certs
USER 10001:10001
EXPOSE 8088
CMD ["scripts/docker-entrypoint.sh"]
