#!/usr/bin/env python3
"""Path builder request models, RFC 9457 problem helper and JSON schema."""

import ipaddress
import re
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from SiteFE.Intents.network import MAX_VLAN, NO_END

NAME_RE = r"^[A-Za-z0-9_.:/-]{1,128}$"
# Switch ports may contain single inner spaces (Dell OS10 "Port-channel 102", "Ethernet 1/1/1:1").
PORT_RE = r"^[A-Za-z0-9_.:/-]+( [A-Za-z0-9_.:/-]+)*$"
PROBLEM_BASE = "https://sdn-sense.github.io/errors/"
_UNION_TAGS = {"int", "str", "bool", "float", "list", "dict", "none"}
MAX_CLASS_MBPS = 10000000


class IntentError(Exception):
    """Path builder error carrying an RFC 9457 problem document."""

    def __init__(self, status, slug, title, detail, errors=None, extra=None):
        super().__init__(detail)
        self.status = status
        self.slug = slug
        self.title = title
        self.detail = detail
        self.errors = errors or []
        self.extra = extra or {}

    def problem(self) -> dict[str, Any]:
        """Return the RFC 9457 problem dict."""
        out = {"type": f"{PROBLEM_BASE}{self.slug}", "title": self.title, "status": self.status, "detail": self.detail}
        if self.errors:
            out["errors"] = self.errors
        out.update(self.extra)
        return out


def _pointer(loc) -> str:
    """Build an RFC 6901 pointer from a pydantic error location, dropping union tags."""
    parts = []
    for item in loc:
        if isinstance(item, str) and (item in _UNION_TAGS or item.startswith(("literal[", "function-"))):
            continue
        parts.append(str(item).replace("~", "~0").replace("/", "~1"))
    return "/" + "/".join(parts) if parts else ""


def validationProblem(exc: ValidationError) -> dict[str, Any]:
    """Convert a pydantic ValidationError into a 422 problem dict."""
    errors = [{"pointer": _pointer(err["loc"]), "detail": err["msg"]} for err in exc.errors()]
    return IntentError(422, "invalid-intent", "Invalid intent", "The intent failed validation.", errors).problem()


class Bandwidth(BaseModel):
    """Bandwidth request."""

    model_config = ConfigDict(extra="forbid")
    qos_class: Literal["guaranteedCapped", "softCapped", "bestEffort"] = "bestEffort"
    capacity: int | None = Field(default=None, gt=0)
    unit: Literal["mbps", "gbps"] = "mbps"

    @model_validator(mode="after")
    def _checkCapacity(self):
        """Capacity is required for capped classes and forbidden for bestEffort."""
        if self.qos_class == "bestEffort" and self.capacity is not None:
            raise ValueError("capacity is not allowed for bestEffort")
        if self.qos_class != "bestEffort" and self.capacity is None:
            raise ValueError(f"capacity is required for {self.qos_class}")
        return self

    def mbps(self) -> int | None:
        """Return capacity in Mbit/s."""
        if self.capacity is None:
            return None
        return self.capacity * 1000 if self.unit == "gbps" else self.capacity


def _checkPrefixLen(net) -> None:
    """Reject IPv6 networks longer than /64."""
    if net.version == 6 and net.prefixlen > 64:
        raise ValueError("IPv6 prefix length must be <= 64")


class IpPool(BaseModel):
    """IP address pool request."""

    model_config = ConfigDict(extra="forbid")
    prefix: str

    @field_validator("prefix")
    @classmethod
    def _checkPrefix(cls, value):
        """Prefix must be a strict CIDR network."""
        try:
            net = ipaddress.ip_network(value, strict=True)
        except ValueError as ex:
            raise ValueError(f"invalid prefix: {ex}") from ex
        _checkPrefixLen(net)
        return str(net)


class Hop(BaseModel):
    """Optional path hint: a node, a node and port, or a port URI."""

    model_config = ConfigDict(extra="forbid")
    node: str | None = Field(default=None, pattern=NAME_RE)
    port: str | None = Field(default=None, pattern=PORT_RE, max_length=128)
    uri: str | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def _checkForm(self):
        """Exactly one of node[+port] or uri."""
        if self.port and not self.node:
            raise ValueError("port requires node")
        if bool(self.node) == bool(self.uri):
            raise ValueError("give either node (with optional port) or uri")
        return self

    def toDict(self) -> dict[str, str]:
        """Return the resolver form."""
        if self.uri:
            return {"uri": self.uri}
        return {"node": self.node, "port": self.port} if self.port else {"node": self.node}


class Terminal(BaseModel):
    """Connection endpoint."""

    model_config = ConfigDict(extra="forbid")
    node: str | None = Field(default=None, pattern=NAME_RE)
    port: str | None = Field(default=None, pattern=PORT_RE, max_length=128)
    uri: str | None = Field(default=None, max_length=512)
    vlan_tag: int | str = "any"
    assign_ip: bool | str = False

    @model_validator(mode="after")
    def _checkForm(self):
        """Exactly one of node+port or uri."""
        if self.uri:
            if self.node or self.port:
                raise ValueError("give either node and port or uri, not both")
        elif not (self.node and self.port):
            raise ValueError("node and port are both required when uri is not given")
        return self

    @field_validator("vlan_tag", mode="before")
    @classmethod
    def _checkVlan(cls, value):
        """Accept 1..4094, any or A-B."""
        if isinstance(value, bool):
            raise ValueError("vlan_tag must be an int, any or A-B")  # noqa: TRY004  pydantic only reports ValueError
        if isinstance(value, int):
            lo = hi = value
        elif isinstance(value, str) and value == "any":
            return value
        elif isinstance(value, str) and (match := re.fullmatch(r"(\d{1,4})-(\d{1,4})", value)):
            lo, hi = int(match.group(1)), int(match.group(2))
        else:
            raise ValueError("vlan_tag must be an int, any or A-B")
        if not 1 <= lo <= hi <= MAX_VLAN:
            raise ValueError(f"vlan_tag must satisfy 1 <= A <= B <= {MAX_VLAN}")
        return value

    @field_validator("assign_ip")
    @classmethod
    def _checkAssignIp(cls, value):
        """A string must be an interface address with an explicit prefix length."""
        if isinstance(value, str):
            if "/" not in value:
                raise ValueError("assign_ip address needs an explicit /prefix length")
            try:
                iface = ipaddress.ip_interface(value)
            except ValueError as ex:
                raise ValueError(f"invalid assign_ip address: {ex}") from ex
            _checkPrefixLen(iface.network)
        return value

    def vlanRange(self) -> tuple[int, int]:
        """Return the requested VLAN range as (lo, hi)."""
        if self.vlan_tag == "any":
            return 1, MAX_VLAN
        if isinstance(self.vlan_tag, int):
            return self.vlan_tag, self.vlan_tag
        lo, hi = self.vlan_tag.split("-")
        return int(lo), int(hi)

    def toDict(self) -> dict[str, Any]:
        """Return the resolver form."""
        out = {"uri": self.uri} if self.uri else {"node": self.node, "port": self.port}
        out["vlan"] = list(self.vlanRange())
        out["assign_ip"] = self.assign_ip
        return out


class Connection(BaseModel):
    """One requested connection."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME_RE, max_length=64)
    bandwidth: Bandwidth = Field(default_factory=Bandwidth)
    ip_address_pool: IpPool | None = None
    hops: list[Hop] = Field(default_factory=list, max_length=32)
    terminals: list[Terminal] = Field(min_length=2, max_length=64)

    @model_validator(mode="after")
    def _checkAddresses(self):
        """Explicit addresses must lie inside the pool when both are given."""
        if self.ip_address_pool:
            pool = ipaddress.ip_network(self.ip_address_pool.prefix)
            for term in self.terminals:
                if isinstance(term.assign_ip, str):
                    iface = ipaddress.ip_interface(term.assign_ip)
                    if iface.version != pool.version or iface.ip not in pool:
                        raise ValueError(f"assign_ip {term.assign_ip} is outside ip_address_pool {pool}")
        return self


class Schedule(BaseModel):
    """Connection lifetime."""

    model_config = ConfigDict(extra="forbid")
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None

    @model_validator(mode="after")
    def _checkOrder(self):
        """End must be after start."""
        if self.start and self.end and self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class Intent(BaseModel):
    """Path builder request."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["path"] = "path"
    alias: str | None = Field(default=None, pattern=NAME_RE, max_length=64)
    connections: list[Connection] = Field(min_length=1, max_length=16)
    schedule: Schedule | None = None

    def toResolverDict(self, now: int) -> dict[str, Any]:
        """Return the plain dict the resolver consumes."""
        sched = self.schedule or Schedule()
        conns = []
        for conn in self.connections:
            conns.append(
                {
                    "name": conn.name,
                    "qos_class": conn.bandwidth.qos_class,
                    "capacity_mbps": conn.bandwidth.mbps(),
                    "pool": conn.ip_address_pool.prefix if conn.ip_address_pool else None,
                    "hops": [hop.toDict() for hop in conn.hops],
                    "terminals": [term.toDict() for term in conn.terminals],
                }
            )
        return {
            "alias": self.alias,
            "schedule": {"start": int(sched.start.timestamp()) if sched.start else now, "end": int(sched.end.timestamp()) if sched.end else NO_END},
            "connections": conns,
        }


def _toMbps(value: int, unit: str) -> int:
    """Return value in Mbit/s."""
    return value * 1000 if unit == "gbps" else value


class HostQoSClass(BaseModel):
    """One bandwidth class for a set of IP prefixes."""

    model_config = ConfigDict(extra="forbid")
    # Ends up in a model URI (<service>:conn+<tag>:qos+<name>), so no ':' or '/'.
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,32}$")
    prefixes: list[str] = Field(min_length=1, max_length=16)
    commit: int = Field(gt=0)
    max: int | None = Field(default=None, gt=0)
    unit: Literal["mbps", "gbps"] = "mbps"

    @field_validator("prefixes")
    @classmethod
    def _checkPrefixes(cls, value):
        """Each prefix must be a strict CIDR network; any length up to /128 is allowed."""
        out = []
        for item in value:
            try:
                out.append(str(ipaddress.ip_network(item, strict=True)))
            except ValueError as ex:
                raise ValueError(f"invalid prefix {item}: {ex}") from ex
        return out

    @model_validator(mode="after")
    def _checkMax(self):
        """Max must not be below commit; both are capped at 10 Tbit/s so no rate lands in the model out of range."""
        if self.max is not None and self.max < self.commit:
            raise ValueError("max must be >= commit")
        for key in ("commit", "max"):
            value = getattr(self, key)
            if value is not None and _toMbps(value, self.unit) > MAX_CLASS_MBPS:
                raise ValueError(f"{key} must be at most {MAX_CLASS_MBPS} mbps ({MAX_CLASS_MBPS // 1000} gbps)")
        return self


class HostQoSIntent(BaseModel):
    """Host QoS request: bandwidth classes for IP ranges on every host that carries them, or on one host."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["hostqos"]
    alias: str | None = Field(default=None, pattern=NAME_RE, max_length=64)
    host: str | None = Field(default=None, pattern=NAME_RE, max_length=128)
    classes: list[HostQoSClass] = Field(min_length=1, max_length=16)
    schedule: Schedule | None = None

    @model_validator(mode="after")
    def _checkClasses(self):
        """Class names are unique and no two prefixes of the intent overlap."""
        names = [cls.name for cls in self.classes]
        if len(set(names)) != len(names):
            raise ValueError("class names must be unique")
        nets = [ipaddress.ip_network(prefix) for cls in self.classes for prefix in cls.prefixes]
        for idx, net in enumerate(nets):
            for other in nets[idx + 1 :]:
                if net.version == other.version and net.overlaps(other):
                    raise ValueError(f"prefixes {net} and {other} overlap")
        return self

    def toResolverDict(self, now: int) -> dict[str, Any]:
        """Return the plain dict the host QoS resolver consumes."""
        sched = self.schedule or Schedule()
        return {
            "kind": "hostqos",
            "alias": self.alias,
            "host": self.host,
            "schedule": {"start": int(sched.start.timestamp()) if sched.start else now, "end": int(sched.end.timestamp()) if sched.end else NO_END},
            "classes": [{"name": cls.name, "prefixes": cls.prefixes, "commit_mbps": _toMbps(cls.commit, cls.unit), "max_mbps": _toMbps(cls.max or cls.commit, cls.unit)} for cls in self.classes],
        }


def parseIntent(obj: Any) -> Intent | HostQoSIntent:
    """Validate a request body as a path or host QoS intent, chosen by its kind (default path)."""
    model = HostQoSIntent if isinstance(obj, dict) and obj.get("kind") == "hostqos" else Intent
    return model.model_validate(obj)


def intentSchema() -> dict[str, Any]:
    """Return the Intent JSON schema (draft 2020-12); the host QoS request is in $defs.HostQoSIntent."""
    schema = Intent.model_json_schema(ref_template="#/$defs/{model}")
    hostqos = HostQoSIntent.model_json_schema(ref_template="#/$defs/{model}")
    schema.setdefault("$defs", {}).update(hostqos.pop("$defs", {}))
    schema["$defs"]["HostQoSIntent"] = hostqos
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return schema
