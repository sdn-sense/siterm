# pylint: disable=missing-function-docstring,missing-module-docstring,too-many-instance-attributes,arguments-differ,protected-access
"""Tests for SiteRMLibs.QoSValidator."""

import pytest

from SiteRMLibs.QoSValidator import (
    MAX_CONFIG_SIZE,
    QoSValidationError,
    parseRateMbit,
    validateQoSConfig,
)

DEVS = {"eth0": 99000, "eth1": 10000}

GOOD = """# admin qos
interface46 eth0 eth0-out output rate 100gbit mtu 9000 quantum 200000 burst 300000 cburst 300000 qdisc sfq balanced
  class atlas commit 32gbit max 100gbit prio 1
    match6 dst 2001:db8:1::/64
    match src 10.0.0.0/8
    match6 sport 1094
  class cms commit 32gbit max 100gbit
    match6 src 2001:db8:2::/64
  class default commit 20gbit max 100gbit
    match all
interface eth0 eth0-in input rate 100gbit
  class atlas commit 10gbit max 50%
    match dport 1094
"""


def fail(config, devices=None, line=None, text=None):
    with pytest.raises(QoSValidationError) as exc:
        validateQoSConfig(config, DEVS if devices is None else devices)
    if line is not None:
        assert exc.value.line == line
        assert str(exc.value).startswith(f"line {line}: ")
    if text:
        assert text in exc.value.message
    return exc.value


def test_valid_config_committed_is_larger_direction_and_default_not_counted():
    assert validateQoSConfig(GOOD, DEVS) == {"eth0": 64000}


def test_empty_and_comments_only():
    assert validateQoSConfig("", DEVS) == {}
    assert validateQoSConfig("\n# only a comment\n\n", DEVS) == {}


def test_crlf_and_indentation():
    cfg = "interface eth1 e1 output rate 1gbit\r\n\tclass a commit 100mbit\r\n    match all\r\n"
    assert validateQoSConfig(cfg, DEVS) == {"eth1": 100}


@pytest.mark.parametrize("char", ["$", "`", ";", "|", "&", "<", ">", "'", '"', "\\", "("])
def test_rejected_characters(char):
    fail(f"interface eth0 x output rate 1gbit\n  class a{char}b commit 1mbit\n", line=2, text="invalid token")
    fail(f"# ok\ninterface eth0 x{char} output rate 1gbit\n", line=2)
    fail(f"interface eth0 x output rate 1gbit\n  class a commit 1mbit\n    match dst 10.0.0.0/8{char}\n", line=3)


def test_command_substitution_and_inline_comment_rejected():
    fail("interface eth0 x output rate 1gbit\n  class a commit $(id)mbit\n", line=2)
    fail("interface eth0 x output rate 1gbit # note\n", line=1)


def test_non_ascii_and_control_chars_rejected():
    fail("# caf\u00e9\n", line=1, text="non-printable")
    fail("interface eth0 x output rate 1gbit\x00\n", line=1)


@pytest.mark.parametrize("char", ["$", "`", ";", "|", "&", "<", ">", "'", '"', "\\", "("])
def test_shell_chars_rejected_in_comments(char):
    fail(f"# ok\n# bad {char}\n", line=2, text="comment")


def test_unknown_keyword_and_params():
    fail("rm -rf /\n", line=1, text="unknown keyword")
    fail("interface eth0 x output rate 1gbit\n  server foo\n", line=2, text="unknown keyword")
    fail("interface eth0 x output rate 1gbit evil 1\n", line=1, text="not allowed")
    fail("interface eth0 x output rate 1gbit\n  class a commit 1mbit prio x\n", line=2, text="needs a number")
    fail("interface eth0 x output rate 1gbit\n  class a qdisc foo\n", line=2, text="qdisc")
    fail("interface eth0 x output rate 1gbit mtu\n", line=1)
    fail("interface eth0 x output rate 1gbit mtu 1 mtu 2\n", line=1, text="duplicate")
    fail("interface eth0 x output rate 1gbit\n  class a commit 1mbit commit 2mbit\n", line=2, text="duplicate")


def test_prio_not_allowed_on_interface():
    fail("interface eth0 x output rate 1gbit prio 1\n", line=1)


def test_unknown_device():
    fail("interface eth9 x output rate 1gbit\n", line=1, text="unknown device")
    fail("interface eth0 x output rate 1gbit\n", devices={}, line=1)


def test_class_or_match_before_interface():
    fail("class a commit 1mbit\n", line=1, text="before any interface")
    fail("# c\nmatch all\n", line=2, text="before any interface")
    fail("interface eth0 x output rate 1gbit\n  match all\n", line=2, text="before any class")


def test_interface_line_shape():
    fail("interface eth0 x output\n", line=1)
    fail("interface eth0 x sideways rate 1gbit\n", line=1, text="direction")
    fail("interface eth0 x output speed 1gbit\n", line=1)
    fail("interface eth0 x output rate 1gbit\ninterface eth1 x output rate 1gbit\n", line=2, text="duplicate")
    fail("interface eth0 x output rate 50%\n", line=1, text="percent")


def test_class_line_shape():
    fail("interface eth0 x output rate 1gbit\n  class\n", line=2)
    fail("interface eth0 x output rate 1gbit\n  class a/b commit 1mbit\n", line=2)
    fail("interface eth0 x output rate 1gbit\n  class a commit 2gbit max 1gbit\n", line=2, text="larger than max")
    fail("interface eth0 x output rate 1gbit\n  class a commit\n", line=2)


@pytest.mark.parametrize(
    "token,expected",
    [("500kbit", 0.5), ("10mbit", 10), ("32gbit", 32000), ("100mbit", 100)],
)
def test_parse_rate_units(token, expected):
    assert parseRateMbit(token) == pytest.approx(expected)


def test_parse_rate_percent():
    assert parseRateMbit("50%", 10000) == 5000
    assert parseRateMbit("100%", 10) == 10
    with pytest.raises(ValueError):
        parseRateMbit("50%")


@pytest.mark.parametrize("token", ["", "0mbit", "-1mbit", "10", "10mb", "10Mbit", "1e3mbit", "0%", "101%", "5.5%", "mbit", "10 mbit", "1..2mbit", "1.5gbit", "0.5mbit", "08mbit", "010mbit", "00mbit", "05%", "1000%"])
def test_parse_rate_bad(token):
    with pytest.raises(ValueError):
        parseRateMbit(token, 100)


def test_percent_commit_uses_interface_rate():
    cfg = "interface eth0 x output rate 10gbit\n  class a commit 25% max 100%\n"
    assert validateQoSConfig(cfg, DEVS) == {"eth0": 2500}


def test_kbit_commit_rounds_up():
    assert validateQoSConfig("interface eth0 x output rate 150mbit\n  class a commit 1600kbit\n", DEVS) == {"eth0": 2}


def test_class_counts_at_least_one_percent_of_interface_rate():
    # FireQOS floor: a class without commit, or with a smaller one, still takes interface_rate/100
    cfg = "interface eth1 x output rate 10gbit\n  class a\n  class b commit 1mbit\n  class c commit 500mbit\n"
    assert validateQoSConfig(cfg, DEVS) == {"eth1": 700}
    fail("interface eth1 x output rate 10gbit\n  class a commit 9900mbit\n  class b\n", line=3, text="exceed")


@pytest.mark.parametrize("line", ["mtu 09000", "mtu 9000 burst 007", "quantum 0123"])
def test_leading_zero_numbers_rejected(line):
    fail(f"interface eth0 x output rate 1gbit {line}\n", line=1, text="needs a number")


def test_zero_number_ok_leading_zero_port_and_prio_rejected():
    validateQoSConfig("interface eth1 x output rate 1gbit mtu 0\n  class a prio 0\n", DEVS)
    fail("interface eth1 x output rate 1gbit\n  class a prio 01\n", line=2)
    fail("interface eth1 x output rate 1gbit\n  class a\n    match dport 0080\n", line=3)


def test_class_group_reserved():
    fail("interface eth1 x output rate 1gbit\n  class group commit 1mbit\n", line=2)


def test_bad_rate_reports_line():
    fail("interface eth0 x output rate 1gbit\n  class a commit fast\n", line=2, text="bad rate")
    fail("interface eth0 x output rate fast\n", line=1, text="bad rate")


def test_oversubscription_summed_across_classes():
    cfg = "interface eth1 x output rate 10gbit\n  class a commit 6gbit\n  class b commit 3gbit\n"
    assert validateQoSConfig(cfg, DEVS) == {"eth1": 9000}
    fail(cfg + "  class c commit 1gbit\n", line=4, text="exceed")


def test_commit_must_leave_capacity_for_sense():
    # Zero left is read as "no limit" by the SENSE bandwidth checks
    fail("interface eth1 x output rate 10gbit\n  class a commit 10gbit\n", line=2, text="free for SENSE")
    assert validateQoSConfig("interface eth1 x output rate 10gbit\n  class a commit 9999mbit\n", DEVS) == {"eth1": 9999}


@pytest.mark.parametrize("params", ["minrate 100%", "minrate 1gbit"])
def test_minrate_rejected(params):
    # An interface minrate is an implied commit of every class, so it would bypass the capacity check
    fail(f"interface eth0 x output rate 10gbit {params}\n  class a\n", line=1, text="minrate")
    fail(f"interface eth0 x output rate 10gbit\n  class a {params}\n", line=2, text="minrate")


def test_lone_surrogate_is_validation_error():
    fail("# \ud800")


def test_oversubscription_summed_across_blocks_of_one_device():
    cfg = "interface eth1 x output rate 10gbit\n  class a commit 6gbit\ninterface eth1 y output rate 10gbit\n  class b commit 5gbit\n"
    fail(cfg, line=4, text="exceed")


def test_input_and_output_checked_separately():
    cfg = "interface eth1 i input rate 10gbit\n  class a commit 8gbit\ninterface eth1 o output rate 10gbit\n  class b commit 9gbit\n"
    assert validateQoSConfig(cfg, DEVS) == {"eth1": 9000}


def test_bidirectional_counts_both_directions():
    cfg = "interface eth1 b bidirectional rate 10gbit\n  class a commit 6gbit\ninterface eth1 o output rate 10gbit\n  class b commit 5gbit\n"
    fail(cfg, line=4, text="output")


def test_class_default_not_counted_and_not_checked():
    cfg = "interface eth1 x output rate 10gbit\n  class default commit 10gbit\n"
    assert validateQoSConfig(cfg, DEVS) == {"eth1": 0}


def test_devices_only_listed_if_in_config():
    assert set(validateQoSConfig("interface eth1 x output rate 1gbit\n  class a commit 1mbit\n", DEVS)) == {"eth1"}


@pytest.mark.parametrize(
    "match,ok",
    [
        ("match dst 10.1.0.0/16", True),
        ("match src 10.1.2.3", True),
        ("match6 dst 2001:db8::/32", True),
        ("match6 src 2001:db8::1", True),
        ("match all", True),
        ("match6 all", True),
        ("match sport 22", True),
        ("match6 dport 65535", True),
        ("match dst 2001:db8::/32", False),
        ("match6 dst 10.0.0.0/8", False),
        ("match dst 10.0.0.0/33", False),
        ("match dst notanip", False),
        ("match dst", False),
        ("match all extra", False),
        ("match sport 0", False),
        ("match dport 65536", False),
        ("match dport http", False),
        ("match proto tcp", False),
        ("match", False),
    ],
)
def test_match_lines(match, ok):
    cfg = f"interface eth1 x output rate 1gbit\n  class a commit 1mbit\n    {match}\n"
    if ok:
        validateQoSConfig(cfg, DEVS)
    else:
        fail(cfg, line=3)


def test_size_limit():
    assert validateQoSConfig("#" * (MAX_CONFIG_SIZE - 1) + "\n", DEVS) == {}
    err = fail("#" * MAX_CONFIG_SIZE + "\n")
    assert err.line is None and "larger than" in str(err) and not str(err).startswith("line")


def test_size_limit_counts_bytes():
    fail("\u00e9" * (MAX_CONFIG_SIZE // 2 + 1))


def test_non_string_config():
    fail(None)
    fail(b"interface eth0 x output rate 1gbit")


def test_error_str_without_line():
    err = QoSValidationError("boom")
    assert str(err) == "boom" and err.line is None and err.message == "boom"
    assert str(QoSValidationError("boom", 3)) == "line 3: boom"
