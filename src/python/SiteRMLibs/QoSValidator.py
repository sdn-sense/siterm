#!/usr/bin/env python3
"""Validator for admin supplied FireQOS text (stdlib only, shared by Frontend and Agent).

fireqos.conf is sourced by bash, so free text would be root code execution on the host.
Only an allowlisted subset of FireQOS is accepted, line by line:

    # comment (printable ASCII, without the characters rejected below)      blank lines
    interface|interface46 <dev> <name> input|output|bidirectional rate <rate> [params]
    class <name> [commit <rate>] [max <rate>] [prio N] [params]
    match|match6 src|dst <ip/prefix>      (match: IPv4, match6: IPv6)
    match|match6 all
    match|match6 sport|dport <number>

Allowed params (interface and class lines):
    mtu|mpu|quantum|burst|cburst <number>
    qdisc sfq|fq_codel|codel|pfifo              balanced | sfq | fq_codel
minrate is rejected: an interface minrate is an implied commit for every class and would escape the capacity check.
Every token must match [A-Za-z0-9_.:/%-]+, so $ ` ; | & < > quotes backslash ( and inline comments are rejected.
Rates are <int>(kbit|mbit|gbit) or <int>% (of the enclosing interface rate), converted to mbit (1gbit = 1000mbit).
FireQOS does bash integer arithmetic on them: no decimals and no leading zeros (also for plain numbers). Class name `group` is reserved.

Committed bandwidth is the sum over named classes of max(commit, interface rate / 100): FireQOS raises every class to
at least 1% of the interface rate, also a class without commit. `class default` is not counted. It is summed per
device and direction (bidirectional counts for both) and the larger direction is the device's committed value.
Commits must leave at least 1mbit of the available capacity: 0 available is read downstream as "no limit" for SENSE.

Calling: validateQoSConfig(config, {device: available_mbit}) -> {device: committed_mbit}
Raises QoSValidationError (message, line) on the first violation.
"""

import ipaddress
import math
import re

MAX_CONFIG_SIZE = 65536

_TOKEN = re.compile(r"^[A-Za-z0-9_.:/%-]+$")
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_NUM = re.compile(r"^(0|[1-9]\d{0,11})$")
_RATE = re.compile(r"^([1-9]\d{0,11})(kbit|mbit|gbit)$")
_PERCENT = re.compile(r"^([1-9]\d{0,2})%$")
_UNSAFE = re.compile(r"[^\x20-\x7e\t]")
_SHELL = re.compile(r"""[$`;|&<>'"\\(]""")  # rejected even inside comments, defense in depth for a file sourced by bash
_UNITS = {"kbit": 0.001, "mbit": 1, "gbit": 1000}
_NUM_PARAMS = {"mtu", "mpu", "quantum", "burst", "cburst"}
_QDISCS = {"sfq", "fq_codel", "codel", "pfifo"}
_FLAGS = {"balanced", "sfq", "fq_codel"}


class QoSValidationError(Exception):
    """Validation failure. line is 1-based or None when not tied to a line."""

    def __init__(self, message, line=None):
        super().__init__(message)
        self.message = message
        self.line = line

    def __str__(self):
        return f"line {self.line}: {self.message}" if self.line else self.message


def parseRateMbit(token, base_mbit=None):
    """Convert a FireQOS rate token to mbit. Raises ValueError. Percent needs base_mbit."""
    match = _PERCENT.match(token)
    if match:
        if base_mbit is None:
            raise ValueError(f"percent rate '{token}' not allowed here")
        if int(match.group(1)) > 100:
            raise ValueError(f"percent rate '{token}' must be 1-100%")
        return base_mbit * int(match.group(1)) / 100
    match = _RATE.match(token)
    if not match:
        raise ValueError(f"bad rate '{token[:40]}', use <int>kbit|mbit|gbit or <int>%")
    return int(match.group(1)) * _UNITS[match.group(2)]


def _parseOpts(tokens, base, classOpts):
    """Parse trailing options; returns {commit|max|prio: value} for class lines."""
    out, seen, i = {}, set(), 0
    while i < len(tokens):
        key = tokens[i]
        if key in seen:
            raise ValueError(f"duplicate option '{key}'")
        seen.add(key)
        if key in _FLAGS:
            i += 1
            continue
        if i + 1 >= len(tokens):
            raise ValueError(f"option '{key}' needs a value or is not allowed")
        val = tokens[i + 1]
        if key in _NUM_PARAMS or (classOpts and key == "prio"):
            if not _NUM.match(val):
                raise ValueError(f"option '{key}' needs a number, got '{val[:40]}'")
            out[key] = int(val)
        elif key == "qdisc":
            if val not in _QDISCS:
                raise ValueError(f"qdisc must be one of {sorted(_QDISCS)}")
        elif classOpts and key in ("commit", "max"):
            out[key] = parseRateMbit(val, base)
        else:
            raise ValueError(f"option '{key[:40]}' is not allowed")
        i += 2
    return out


def _parseMatch(tokens):
    if len(tokens) < 2 or tokens[1] != "all" and len(tokens) != 3:
        raise ValueError("match needs: all | src|dst <ip/prefix> | sport|dport <number>")
    if tokens[1] == "all":
        if len(tokens) != 2:
            raise ValueError("match all takes no arguments")
    elif tokens[1] in ("sport", "dport"):
        if not _NUM.match(tokens[2]) or not 0 < int(tokens[2]) < 65536:
            raise ValueError(f"{tokens[1]} needs a port number 1-65535")
    elif tokens[1] in ("src", "dst"):
        try:
            net = ipaddress.ip_network(tokens[2], strict=False)
        except ValueError as ex:
            raise ValueError(f"bad address '{tokens[2][:60]}'") from ex
        if net.version != (6 if tokens[0] == "match6" else 4):
            raise ValueError(f"{tokens[0]} needs an IPv{6 if tokens[0] == 'match6' else 4} address")
    else:
        raise ValueError(f"unknown match type '{tokens[1][:40]}'")


def _addCommit(tokens, devices, state):
    """Validate a class line and add its commit to the device sums, checking available capacity."""
    block = state["block"]
    block["inclass"] = True
    commit = _class(tokens, block)
    for direction in block["dirs"]:
        total = state["sums"][block["dev"]][direction] = state["sums"][block["dev"]][direction] + commit
        if total > 0 and math.ceil(round(total, 6)) >= devices[block["dev"]]:
            raise ValueError(f"device {block['dev']} {direction} commits {math.ceil(round(total, 6))}mbit exceed the available {devices[block['dev']]}mbit (at least 1mbit must stay free for SENSE)")


def _checkLine(raw, devices, state):
    """Validate one line, updating state (names, sums, block). Raises ValueError."""
    if _UNSAFE.search(raw):
        raise ValueError("non-printable or non-ASCII character")
    line = raw.strip()
    if line.startswith("#"):
        if _SHELL.search(line):
            raise ValueError("shell metacharacter in comment")
        return
    tokens = line.split()
    for tok in tokens:
        if not _TOKEN.match(tok):
            raise ValueError(f"invalid token '{tok[:40]}', allowed characters: A-Z a-z 0-9 _ . : / % -")
    if not tokens:
        return
    kind = tokens[0]
    if kind in ("interface", "interface46"):
        state["block"] = _interface(tokens, devices, state["names"])
        state["sums"].setdefault(state["block"]["dev"], {"input": 0.0, "output": 0.0})
    elif kind not in ("class", "match", "match6"):
        raise ValueError(f"unknown keyword '{kind[:40]}'")
    elif state["block"] is None:
        raise ValueError(f"'{kind}' before any interface line")
    elif kind == "class":
        _addCommit(tokens, devices, state)
    elif not state["block"]["inclass"]:
        raise ValueError("match before any class line")
    else:
        _parseMatch(tokens)


def validateQoSConfig(config, devices):
    """Validate config; devices maps name -> available mbit. Returns {device: committed mbit}."""
    if not isinstance(config, str):
        raise QoSValidationError("config must be text")
    if len(config.encode("utf-8", "surrogatepass")) > MAX_CONFIG_SIZE:
        raise QoSValidationError(f"config larger than {MAX_CONFIG_SIZE} bytes")
    state = {"names": set(), "block": None, "sums": {}}  # sums: device -> {"input": mbit, "output": mbit}
    for lineno, raw in enumerate(config.replace("\r\n", "\n").split("\n"), 1):
        try:
            _checkLine(raw, devices, state)
        except ValueError as ex:
            raise QoSValidationError(str(ex), lineno) from ex
    return {dev: math.ceil(round(max(vals.values()), 6)) for dev, vals in state["sums"].items()}


def _interface(tokens, devices, names):
    """Validate an interface line, returns the new block state."""
    if len(tokens) < 6 or tokens[4] != "rate":
        raise ValueError("expected: interface|interface46 <dev> <name> input|output|bidirectional rate <rate> [params]")
    _, dev, name, direction = tokens[:4]
    if dev not in devices:
        raise ValueError(f"unknown device '{dev[:40]}', allowed: {sorted(devices)}")
    if not _NAME.match(name) or name in names:
        raise ValueError(f"interface name '{name[:40]}' is invalid or duplicate")
    if direction not in ("input", "output", "bidirectional"):
        raise ValueError("direction must be input, output or bidirectional")
    rate = parseRateMbit(tokens[5])
    _parseOpts(tokens[6:], rate, False)
    names.add(name)
    return {"dev": dev, "rate": rate, "dirs": ("input", "output") if direction == "bidirectional" else (direction,), "inclass": False}


def _class(tokens, block):
    """Validate a class line, returns the mbit to count as committed (0 for class default)."""
    if len(tokens) < 2 or not _NAME.match(tokens[1]) or tokens[1] == "group":
        raise ValueError("expected: class <name> [commit <rate>] [max <rate>] [prio N] [params]")
    opts = _parseOpts(tokens[2:], block["rate"], True)
    if "commit" in opts and "max" in opts and opts["commit"] > opts["max"]:
        raise ValueError("commit is larger than max")
    return 0 if tokens[1] == "default" else max(opts.get("commit", 0), block["rate"] / 100)  # FireQOS floor: 1% of the interface rate
