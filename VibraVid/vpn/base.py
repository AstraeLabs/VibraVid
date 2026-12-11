# 09.12.26

import re
from dataclasses import dataclass, field

INFO_RE = re.compile(r"[：:]")


class VpnError(RuntimeError):
    """The VPN is asked for but cannot be used (provider, node or core problem); the message says what to fix."""

@dataclass(frozen=True)
class Node:
    id: str
    name: str
    kind: str                  # protocol (vless, hysteria2, ...), or the provider's own type name when it cannot run
    country: str | None
    active: bool = False       # the node selected in the provider's own app
    info: bool = False         # a subscription text entry, not a server
    proxy: dict | None = field(default=None, repr=False, compare=False)  # mihomo proxy with the credentials: never print it

    @property
    def usable(self) -> bool:
        return self.proxy is not None and not self.info


def is_info_entry(name: str) -> bool:
    return bool(INFO_RE.search(name))


class Provider:
    """A source of VPN nodes. A subclass sets ``name`` (the [VPN] provider value) and ``label``, and reads its own
    settings from ``[VPN.<name>]``."""
    name = ""
    label = ""

    def __init__(self, settings: dict | None = None):
        self.settings = dict(settings or {})

    def load_nodes(self) -> list[Node]:
        raise NotImplementedError

    def location(self) -> str:
        """Where the nodes come from (a folder, a file), for messages and to tell two setups apart."""
        return self.label

    def core_binary(self) -> str | None:
        """A mihomo binary the provider ships, if any (v2rayN has one in bin/mihomo)."""
        return None
