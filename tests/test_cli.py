"""The command line over the mock venue: the disclosure first, dry by default, refusals send nothing, a pegged run
ends with what is open on the venue and an exit code that says how it ended."""

from __future__ import annotations

import copy
import json
import select
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from tests.conftest import SDK_TEST_KEY
from tests.test_request_budget import SNAP, Clock, World

import hxt
from hxt import cli, info

ACCOUNT = "0x" + "3" * 40
BUILDER = "0x8c967e73e7b15087c42a10d344cff4c96d877f1d"
REGULAR = datetime(2026, 12, 15, 15, 0, tzinfo=UTC)  # Tuesday 10:00 New York
WEEKEND = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)


def write_config(tmp_path, *, live=False, peg="flatten", builder=True, key_mode=0o600):
    key = tmp_path / "agent.key"
    key.write_text(SDK_TEST_KEY)
    key.chmod(key_mode)
    lines = [
        "[account]",
        f'address = "{ACCOUNT}"',
        f'key_file = "{key}"',
        'network = "mainnet"',
        f"live = {'true' if live else 'false'}",
        "[guard]",
        "max_mark_gap_bps = 50",
        "max_limit_gap_bps = 100",
        "max_exit_band_bps = 300",
        "[state]",
        f'dir = "{tmp_path / "state"}"',
    ]
    if builder:
        lines += ["[builder]", f'address = "{BUILDER}"', "fee_tenths_bp = 10"]
    if peg == "flatten":
        lines += ["[peg]", 'on_bracket_failure = "flatten"', "flatten_band_bps = 50"]
    elif peg == "hold":
        lines += ["[peg]", 'on_bracket_failure = "hold_and_alert"']
    p = tmp_path / "hxt.toml"
    p.write_text("\n".join(lines) + "\n")
    return p


def run(tmp_path, argv, *, now=REGULAR, on_sleep=None, world=None):
    clock = Clock()
    world = world or World(clock)
    world.clock = clock
    lines: list[str] = []

    def sleep(s):
        clock.sleep(s)
        if on_sleep is not None:
            on_sleep(world)

    deps = cli.Deps(
        out=lines.append, now=lambda: now, info_transport=httpx.MockTransport(world.info),
        exchange_transport=httpx.MockTransport(world.exchange), sleep=sleep, clock=clock,
    )  # fmt: skip
    code = cli.main(argv, deps)
    return code, lines, world


ORDER = ["--coin", "xyz:TSLA", "--buy", "--size", "1", "--limit", "353.70", "--tp", "370", "--sl", "340:338"]
PEG = ["--coin", "xyz:TSLA", "--buy", "--size", "2", "--tp", "370", "--sl", "340:338", "--experimental"]


def test_check_prints_the_disclosure_first_and_vets_the_key(tmp_path):
    code, lines, world = run(tmp_path, ["check", "--config", str(write_config(tmp_path))])
    assert code == 0 and lines[0].startswith("Builder fee: 1 bp") and BUILDER in lines[0]
    assert any("agent key: 0x" in x for x in lines)
    # check reads whose key it is and the builder approval, nothing else
    assert [t for _, t, _ in world.info_log] == ["userRole", "maxBuilderFee"]
    code, lines, _ = run(tmp_path, ["check", "--config", str(write_config(tmp_path, key_mode=0o644))])
    assert code == cli.REFUSED_EXIT and "REFUSED" in lines[-1]


def test_an_order_is_dry_by_default_and_sends_nothing(tmp_path):
    code, lines, world = run(tmp_path, ["order", "--config", str(write_config(tmp_path)), *ORDER])
    assert code == 0 and lines[0].startswith("Builder fee") and "DRY RUN" in lines[1]
    action = json.loads(next(x for x in lines if x.startswith("action: "))[8:])
    assert action["grouping"] == "normalTpsl" and action["builder"] == {"b": BUILDER, "f": 10}
    assert world.exchange_log == []


def test_live_needs_both_the_config_and_the_flag(tmp_path):
    code, lines, world = run(tmp_path, ["order", "--config", str(write_config(tmp_path)), *ORDER, "--live"])
    assert code == 0 and any("running dry" in x for x in lines) and world.exchange_log == []
    said = [x for x in lines if "a stop of the whole position" in x]  # sent after the fill, so say it here
    assert len(said) == 1 and "After a full fill" in said[0] and "either can close" not in said[0]
    code, lines, world = run(
        tmp_path, ["order", "--config", str(write_config(tmp_path, live=True)), *ORDER, "--live"]
    )
    # the order, then a position stop: an order's own legs are never read as cover
    assert code == 0 and "LIVE" in lines[1] and [t for _, t in world.exchange_log] == ["order", "order"]


@pytest.mark.parametrize(
    ("argv", "now", "match"),
    [
        (["--coin", "xyz:TSLA", "--buy", "--size", "1", "--limit", "353.70"], REGULAR, "--sl"),
        ([*ORDER[:6], "360", *ORDER[7:]], REGULAR, "limit"),  # 1.7 % from the oracle
        (ORDER, WEEKEND, "reduce-only mode"),
        ([*ORDER, "--tif", "Gtc"], REGULAR, "--watch"),  # a resting entry left alone can hold a bare fill
    ],
)
def test_refusals_send_nothing_and_exit_2(tmp_path, argv, now, match):
    code, lines, world = run(
        tmp_path, ["order", "--config", str(write_config(tmp_path, live=True)), *argv, "--live"], now=now
    )
    assert code == cli.REFUSED_EXIT and match in lines[-1] and world.exchange_log == []


def test_a_peg_without_the_experimental_flag_is_refused_and_sends_nothing(tmp_path):
    """The design rule: the pegged entry is not part of v1; it runs only when asked for by name."""
    argv = [a for a in PEG if a != "--experimental"]
    code, lines, world = run(
        tmp_path, ["peg", "--config", str(write_config(tmp_path, live=True)), *argv, "--live"]
    )
    assert code == cli.REFUSED_EXIT and world.exchange_log == [] and world.info_log == []
    assert "experimental" in lines[-1] and "not for funds you cannot watch" in lines[-1]


def test_a_peg_with_the_flag_says_it_is_experimental_first(tmp_path):
    _, lines, _ = run(tmp_path, ["peg", "--config", str(write_config(tmp_path)), *PEG])
    assert lines[0].startswith(
        "experimental: works an order by inferring state; not for funds you cannot watch"
    )


def test_a_peg_without_the_failure_choice_refuses(tmp_path):
    code, lines, world = run(
        tmp_path, ["peg", "--config", str(write_config(tmp_path, live=True, peg=None)), *PEG, "--live"]
    )
    assert code == cli.REFUSED_EXIT and "no default" in lines[-1] and world.exchange_log == []


def test_a_live_peg_runs_to_done_and_says_what_is_open(tmp_path):
    def fill_all(world):
        entries = [c for c, s in world.orders.items() if s == "open"]
        if world.pos == 0 and entries:
            world.pos = D(2)
            world.orders[entries[0]] = "filled"

    code, lines, world = run(
        tmp_path,
        ["peg", "--config", str(write_config(tmp_path, live=True)), *PEG, "--live"],
        on_sleep=fill_all,
    )
    assert code == 0, lines
    assert lines[-2] == "ended: done"
    assert lines[-1].startswith("open on the venue: position 2 on xyz:TSLA; bracket 2 under")
    assert [t for _, t in world.exchange_log] == ["order", "order"]  # the entry, then its bracket


def test_a_status_stop_mid_run_exits_6_and_says_what_is_open(tmp_path):
    def delist(world):
        snap = copy.deepcopy(SNAP["metaAndAssetCtxs"]["xyz"])
        i = next(i for i, r in enumerate(snap[0]["universe"]) if r["name"] == "xyz:TSLA")
        snap[0]["universe"][i]["isDelisted"] = True
        world.meta = snap

    code, lines, _ = run(
        tmp_path, ["peg", "--config", str(write_config(tmp_path, live=True)), *PEG, "--live", "--max-minutes", "5"],
        on_sleep=delist,
    )  # fmt: skip
    assert code == 6, lines
    assert "StatusStop" in lines[-2] and lines[-1].startswith("open on the venue:")
    assert "resting entry none" in lines[-1]  # the engine cancelled it on the way out


def test_a_peg_that_never_fills_stops_at_its_time_limit(tmp_path):
    code, lines, world = run(
        tmp_path,
        ["peg", "--config", str(write_config(tmp_path, live=True)), *PEG, "--live", "--max-minutes", "2"],
    )
    assert code == 6 and "time limit" in "".join(lines) and "resting entry none" in lines[-1]
    assert [t for _, t in world.exchange_log] == ["order", "cancelByCloid"]


def test_approve_builder_prepares_and_never_sends(tmp_path):
    code, lines, world = run(
        tmp_path, ["approve-builder", "--print", "--config", str(write_config(tmp_path))]
    )
    assert code == 0 and lines[0].startswith("Builder fee")
    typed = json.loads(next(x for x in lines if x.startswith("typed data: "))[12:])
    assert typed["primaryType"] == "HyperliquidTransaction:ApproveBuilderFee"
    assert typed["message"]["builder"] == BUILDER and typed["message"]["maxFeeRate"] == "0.01%"
    assert any(x.startswith("digest") for x in lines) and world.exchange_log == [] and world.info_log == []
    code, lines, _ = run(
        tmp_path, ["approve-builder", "--config", str(write_config(tmp_path, builder=False))]
    )
    assert code == cli.REFUSED_EXIT


def test_ctrl_c_during_a_peg_cancels_the_entry_and_says_what_is_open(tmp_path):
    def interrupt(world):
        raise KeyboardInterrupt

    code, lines, world = run(
        tmp_path,
        ["peg", "--config", str(write_config(tmp_path, live=True)), *PEG, "--live"],
        on_sleep=interrupt,
    )
    assert code == 6, lines
    assert any(x.startswith("interrupted:") for x in lines) and "keyboard" in "".join(lines)
    assert lines[-2] == "ended: stopped" and "resting entry none" in lines[-1]
    assert [t for _, t in world.exchange_log] == ["order", "cancelByCloid"]


def test_a_second_ctrl_c_exits_saying_nothing_is_confirmed(tmp_path):
    def interrupt(world):
        world_exchange = world.exchange

        def interrupt_the_cancel(request):  # the second Ctrl-C lands while the cancel is on its way
            if json.loads(request.content)["action"]["type"] == "cancelByCloid":
                raise KeyboardInterrupt
            return world_exchange(request)

        world.exchange = interrupt_the_cancel
        raise KeyboardInterrupt

    clock = Clock()
    world = World(clock)
    lines: list[str] = []

    def sleep(s):
        clock.sleep(s)
        interrupt(world)

    deps = cli.Deps(
        out=lines.append, now=lambda: REGULAR, info_transport=httpx.MockTransport(world.info),
        exchange_transport=httpx.MockTransport(lambda r: world.exchange(r)), sleep=sleep, clock=clock,
    )  # fmt: skip
    code = cli.main(["peg", "--config", str(write_config(tmp_path, live=True)), *PEG, "--live"], deps)
    assert code == 6, lines
    assert "nothing below is confirmed" in lines[-2]
    assert lines[-1].startswith("open on the venue: position not read") and "resting entry 0x" in lines[-1]


def test_an_unlisted_coin_is_a_refusal_not_a_traceback(tmp_path):
    for cmd in (["order", *ORDER], ["peg", *PEG]):
        argv = [cmd[0], "--config", str(write_config(tmp_path, live=True)), *cmd[1:], "--live"]
        argv[argv.index("xyz:TSLA")] = "xyz:NOPE"
        code, lines, world = run(tmp_path, argv)
        assert (
            code == cli.REFUSED_EXIT
            and lines[-1].startswith("REFUSED, nothing sent:")
            and "NOPE" in lines[-1]
        )
        assert world.exchange_log == []


def test_a_venue_refusal_says_nothing_placed_not_nothing_sent(tmp_path):
    world = World(Clock())
    posted = []

    def refuse(request):
        posted.append(json.loads(request.content)["action"]["type"])
        return httpx.Response(200, json={"status": "err", "response": "Insufficient margin to place order."})

    world.exchange = refuse
    code, lines, _ = run(
        tmp_path, ["order", "--config", str(write_config(tmp_path, live=True)), *ORDER, "--live"], world=world
    )
    assert code == cli.REFUSED_EXIT and posted == ["order"]
    said = next(x for x in lines if x.startswith("REFUSED by the venue, nothing placed:"))
    assert "Insufficient margin" in said


def test_markets_prints_each_class_and_the_coverage_line(tmp_path):
    code, lines, world = run(tmp_path, ["markets", "--config", str(write_config(tmp_path)), "--dex", "xyz"])
    assert code == 0 and lines[0].startswith("Builder fee")
    assert [t for _, t, _ in world.info_log] == ["perpDexs", "metaAndAssetCtxs"] and world.exchange_log == []
    tsla = next(x for x in lines if x.startswith("xyz:TSLA "))
    assert "us_24_5" in tsla and tsla.split()[-1] == "regular"
    last = lines[-1]
    assert (
        last.startswith("the session table classes ")
        and " markets listed on xyz at 2026-12-15 15:00Z" in last
    )
    classed, listed = int(last.split()[4]), int(last.split()[7])
    assert 0 < classed < listed and listed == sum(1 for x in lines if x.startswith("xyz:"))
    assert sum(1 for x in lines if x.startswith("xyz:") and x.split()[1] == "unknown") == listed - classed


def test_each_line_leaves_at_once_even_through_a_pipe(tmp_path):
    """`approve-builder` waits after printing the page's address: a buffered line would hide it."""
    src = Path(cli.__file__).parents[1]
    code = "import time; from hxt import cli; cli.Deps().out('address'); time.sleep(30)"
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, env={"PYTHONPATH": str(src)})
    try:
        assert select.select([p.stdout], [], [], 15)[0] and p.stdout.readline() == b"address\n"
    finally:
        p.kill()
        p.communicate()


def test_the_version_is_printed_without_a_configuration(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0 and capsys.readouterr().out.strip() == f"hxt {hxt.__version__}"


def test_the_package_and_the_project_file_agree_on_the_version():
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    assert project["project"]["version"] == hxt.__version__


def test_a_dry_run_refuses_an_order_against_the_held_side_as_a_live_one_does(tmp_path):
    sell = ["--coin", "xyz:TSLA", "--sell", "--size", "2", "--limit", "353.70", "--sl", "360"]
    for live in (False, True):
        world = World(Clock())
        world.pos = D(1)
        argv = [
            "order",
            "--config",
            str(write_config(tmp_path, live=live)),
            *sell,
            *(["--live"] if live else []),
        ]
        code, lines, world = run(tmp_path, argv, world=world)
        # live also reads the position back and finds it without a stop: 5, UNPROTECTED
        assert code == (5 if live else cli.REFUSED_EXIT) and world.exchange_log == []
        said = next(x for x in lines if x.startswith("REFUSED, nothing sent:"))
        assert "position 1" in said and "is on the other side" in said
        assert not any(x.startswith("action:") for x in lines) or live


def test_a_mistyped_dex_is_a_refusal_that_says_what_to_type(tmp_path):
    cfg = str(write_config(tmp_path))
    wrong = [a.replace("xyz:", "abc:") for a in ORDER]
    for argv in (["order", "--config", cfg, *wrong], ["markets", "--config", cfg, "--dex", "XYZ"]):
        code, lines, world = run(tmp_path, argv)
        assert code == cli.REFUSED_EXIT and world.exchange_log == []
        assert lines[-1].startswith("REFUSED, nothing sent: Hyperliquid lists no dex named ")
        assert "case sensitive" in lines[-1]


def test_the_help_matches_what_the_commands_do(capsys):
    def shown(*argv):
        with pytest.raises(SystemExit):
            cli.main([*argv, "--help"])
        return " ".join(capsys.readouterr().out.split())

    top = shown()
    assert "approve-builder is separate: it sends the approval you sign" in top and "**" not in top
    order, peg = shown("order"), shown("peg")
    assert "--no-bracket" not in order + peg
    assert "stop-loss, required: TRIGGER (a market stop) or TRIGGER:LIMIT" in order
    assert "stop-loss, required: TRIGGER:LIMIT" in peg
    assert "with --sl, protect what an entry filled; then cancel it" in top


def test_no_bracket_is_refused_even_with_a_stop(tmp_path):
    code, lines, world = run(
        tmp_path, ["order", "--config", str(write_config(tmp_path)), *ORDER, "--no-bracket"]
    )
    assert code == cli.REFUSED_EXIT and "--no-bracket" in lines[-1] and world.exchange_log == []


def test_requests_name_the_version_that_sends_them():
    assert f"hxt/{hxt.__version__}" == info.USER_AGENT
