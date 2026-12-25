"""Resolve only start.sh's launch options without evaluating shell code."""
import os
import resource
import sys

from dotenv import dotenv_values


OPTIONS = ("HOST", "PORT", "FORWARDED_ALLOW_IPS", "LIMIT_CONCURRENCY", "SSL_CERTFILE", "SSL_KEYFILE")


def _socket_budget(requested):
    # One client and one upstream socket, plus DB, REPL pipes and background work.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    reserve = 1024 if hard == resource.RLIM_INFINITY else min(1024, hard // 2)
    if hard != resource.RLIM_INFINITY:
        requested = min(requested, (hard - reserve) // 2)
    if requested < 1:
        raise ValueError("File descriptor limit too low to serve requests")
    target = requested * 2 + reserve
    return requested, target if soft != resource.RLIM_INFINITY and soft < target else 0


def launch_settings():
    values = {**dotenv_values("config.env"), **dotenv_values(".env"), **os.environ}
    for name in OPTIONS:
        value = values.get(name) or ""
        if "\0" in value or "\n" in value or "\r" in value:
            raise ValueError(f"Invalid {name}")
        if name in ("PORT", "LIMIT_CONCURRENCY") and value:
            if not value.isascii() or not value.isdecimal() or int(value) < 1 or (name == "PORT" and int(value) > 65535):
                raise ValueError(f"Invalid {name}")
        if name == "LIMIT_CONCURRENCY":
            value, nofile = _socket_budget(int(value or 4096))
        yield f"{name}={value}"
    yield f"FUSE_NOFILE={nofile}"


if __name__ == "__main__":
    sys.stdout.buffer.write(os.fsencode("\0".join(launch_settings()) + "\0"))
