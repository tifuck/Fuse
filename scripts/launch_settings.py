"""Resolve only start.sh's launch options without evaluating shell code."""
import os
import sys

from dotenv import dotenv_values


OPTIONS = ("HOST", "PORT", "FORWARDED_ALLOW_IPS", "LIMIT_CONCURRENCY", "SSL_CERTFILE", "SSL_KEYFILE")


def launch_settings():
    values = {**dotenv_values("config.env"), **dotenv_values(".env"), **os.environ}
    for name in OPTIONS:
        value = values.get(name) or ""
        if "\0" in value or "\n" in value or "\r" in value:
            raise ValueError(f"Invalid {name}")
        if name in ("PORT", "LIMIT_CONCURRENCY") and value:
            if not value.isascii() or not value.isdecimal() or int(value) < 1 or (name == "PORT" and int(value) > 65535):
                raise ValueError(f"Invalid {name}")
        yield f"{name}={value}"


if __name__ == "__main__":
    sys.stdout.buffer.write(os.fsencode("\0".join(launch_settings()) + "\0"))
