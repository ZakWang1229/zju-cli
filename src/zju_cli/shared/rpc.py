"""Shared loopback RPC constants."""

RPC_HOST = "127.0.0.1"
RPC_PORT = 28765
MAX_REQUEST = 4 * 1024 * 1024


def endpoint():
    return RPC_HOST, RPC_PORT
