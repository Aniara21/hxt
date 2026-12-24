"""config.py: closed key sets, no silent defaults where the user must choose, the fee disclosure."""

from __future__ import annotations

import copy
import tomllib
from decimal import Decimal as D
from pathlib import Path

import pytest

from hxt import config as cf
from hxt.peg import FlattenInBand, HoldAndAlert
from hxt.sessions import Phase

ACCOUNT = "0x" + "1" * 40
BUILDER = "0x8c967e73e7b15087c42a10d344cff4c96d877f1d"

BASE = {
    "account": {"address": ACCOUNT, "key_file": "~/.hxt/agent.key", "network": "mainnet"},
    "builder": {"address": BUILDER, "fee_tenths_bp": 10},
    "guard": {"max_mark_gap_bps": 50, "max_limit_gap_bps": 100, "max_exit_band_bps": 300},
    "peg": {"on_bracket_failure": "flatten", "flatten_band_bps": 50},
}


def doc(**over):
    d = copy.deepcopy(BASE)
    for path, value in over.items():
        table, _, key = path.partition("__")
        if value is ...:
            if key:
                del d[table][key]
            else:
                del d[table]
        elif key:
            d.setdefault(table, {})[key] = value
        else:
            d[table] = value
    return d


def test_a_full_config_parses():
    c = cf.parse(doc())
    assert c.account == ACCOUNT and c.mainnet and c.live is False  # dry run unless the file says otherwise
    assert c.builder is not None and c.builder.fee_tenths_bp == 10
    assert c.guard.max_mark_gap_bps == D(50) and c.guard.allowed_phases == frozenset({Phase.REGULAR})
    assert c.on_bracket_failure == FlattenInBand(D(50)) and c.bracket_retries == 2
    assert c.key_file == Path("~/.hxt/agent.key").expanduser()
    assert c.stop_file.name == "STOP"


def test_the_peg_choice_has_no_default():
    assert cf.parse(doc(peg=...)).on_bracket_failure is None
    assert cf.parse(doc(peg={"on_bracket_failure": "hold_and_alert"})).on_bracket_failure == HoldAndAlert()


@pytest.mark.parametrize(
    "over",
    [
        {"extra": {}},  # unknown table
        {"guard": ...},  # required table
        {"account__keyfile": "x"},  # a typo is an unknown key, never a default
        {"account__network": "devnet"},
        {"account__live": "yes"},
        {"account__address": "0x" + "A" * 40},  # mixed case
        {"builder__fee_tenths_bp": 101},  # above the venue's 0.1 %
        {"builder__fee_tenths_bp": 1.5},
        {"builder__address": ACCOUNT},  # the account paying itself
        {"guard__max_mark_gap_bps": 0},
        {"guard__max_mark_gap_bps": 5000},
        {"guard__max_mark_gap_bps": True},
        {"guard__allowed_sessions": ["internal"]},  # off-hours stays reduce-only
        {"guard__allowed_sessions": []},
        {"peg__on_bracket_failure": "ignore"},
        {"peg__flatten_band_bps": ...},  # flatten without a band
        {"peg": {"on_bracket_failure": "hold_and_alert", "flatten_band_bps": 10}},
        {"peg__bracket_retries": 9},
        {"sessions": {"xyz:KRE": "weekends"}},
        {"sessions": {"KRE": "us_regular"}},
    ],
)
def test_refusals(over):
    with pytest.raises(cf.ConfigError):
        cf.parse(doc(**over))


def test_extended_sessions_and_overrides():
    c = cf.parse(doc(guard__allowed_sessions=["regular", "extended"], sessions={"xyz:KRE": "us_regular"}))
    assert c.guard.allowed_phases == frozenset({Phase.REGULAR, Phase.EXTENDED})
    assert c.sessions == {"xyz:KRE": "us_regular"}


def test_disclosure_names_the_fee_and_the_address():
    c = cf.parse(doc())
    text = cf.disclosure(c.builder)
    assert BUILDER in text and "1 bp" in text and "0.01 %" in text and "approved" in text
    assert "none" in cf.disclosure(None)
    carries, rest = text.split("The whole-position stop and take-profit")
    assert (
        "entries" in carries
        and "hxt close once it is approved" in carries
        and "every order of hxt peg" in carries
    )
    free = rest.split(".")[0]  # the pair v1 adds has no builder field
    assert "hxt order, protect and cancel" in free and "no fee" in free and "peg" not in free
    assert "10 bp (0.1 %" in cf.disclosure(cf.parse(doc(builder__fee_tenths_bp=100)).builder)


def test_load_reads_toml(tmp_path):
    p = tmp_path / "hxt.toml"
    p.write_text(
        f'[account]\naddress = "{ACCOUNT}"\nkey_file = "k"\nnetwork = "testnet"\n'
        "[guard]\nmax_mark_gap_bps = 50\nmax_limit_gap_bps = 100\nmax_exit_band_bps = 300\n"
    )
    c = cf.load(p)
    assert not c.mainnet and c.builder is None
    p.write_text("[account\n")
    with pytest.raises(cf.ConfigError, match="not TOML"):
        cf.load(p)
    with pytest.raises(cf.ConfigError, match="no such file"):
        cf.load(tmp_path / "missing.toml")


def test_the_info_budget_is_bounded_by_the_venues_limit():
    assert cf.parse(doc()).info_budget == 600
    assert cf.parse(doc(info={"budget_per_minute": 60})).info_budget == 60
    for bad in (0, 1201, 60.5, "60"):
        with pytest.raises(cf.ConfigError):
            cf.parse(doc(info={"budget_per_minute": bad}))
    with pytest.raises(cf.ConfigError):
        cf.parse(doc(info={"budget": 60}))


def test_the_shipped_example_parses_once_its_addresses_are_filled_and_ships_disarmed() -> None:
    text = (Path(__file__).parents[1] / "hxt.example.toml").read_text(encoding="utf-8")
    with pytest.raises(cf.ConfigError):  # the placeholders are refused, never sent to
        cf.parse(tomllib.loads(text))
    filled = text.replace("0xYOUR_ACCOUNT", "0x" + "11" * 20).replace("0xBUILDER_ADDRESS", "0x" + "22" * 20)
    cfg = cf.parse(tomllib.loads(filled))
    assert not cfg.live
    assert cfg.mainnet  # a dry run on real prices; the builder is approvable only where it holds its balance
    assert cfg.builder is not None
    assert cfg.builder.fee_tenths_bp == 10
    doc = tomllib.loads(filled)
    del doc["builder"]
    assert cf.parse(doc).builder is None
