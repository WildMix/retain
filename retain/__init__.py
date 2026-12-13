"""Retain — protocol-agnostic, versioned long-term memory for coding agents.

Shared across every agent, session and git worktree over Redis Stack vector search,
with a first-class CLI (daemon or direct mode), native HTTP/JSON API, stdio JSON-RPC,
and optional MCP protocol support.
"""
from __future__ import annotations

APP_NAME = "retain"
VERSION = "2.0.0"
API_VERSION = 1

__all__ = ["APP_NAME", "VERSION", "API_VERSION"]
