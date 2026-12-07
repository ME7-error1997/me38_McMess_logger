"""Checks for the rest of the M3.8 family. No hardware needed.

    py tests/test_family.py

One database per ECU, and the question that matters is never "does it load" but
"can the logger end up reading one ECU through another's addresses". So most of
this file plugs every simulated ECU into a logger holding every database and
checks who is let through.

The simulated ECU is built from a database (mcmess.simulator.flash_image): it
has that ECU's part number where that ECU keeps it and that ECU's own address
table. That makes these checks circular about the *contents* of a database --
whether 0xCEEA really is LDSHK in an 018AR is a question for the image and the
car, not for this file -- and exact about the logger's behaviour given them.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcmess.channels import (  # noqa: E402
    available_databases,
    known_fingerprints,
    load_channels,
)
from mcmess.derived import expand_selection  # noqa: E402
from mcmess.profile import DEFAULT_PROFILE, load_profile  # noqa: E402
from mcmess.recorder import Recorder  # noqa: E402
from mcmess.simulator import flash_image, make_demo_serial  # noqa: E402

FAILURES: list[str] = []

FAMILY = (
    "06A906018AQ", "06A906018AR", "06A906018BB",
    "06A906018CG", "06A906018D", "06A906018R",
    "8D0907558E",
)
#: The 128 KB M3.8.2 ECUs, on a 12 MHz crystal. The rest are 256 KB at 16 MHz.
TWELVE_MHZ = ("06A906018D", "8D0907558E")
#: Pairs of part numbers that are different ECUs with the same RAM layout.
SAME_LAYOUT = {frozenset(("06A906018AQ", "06A906018R")),
               frozenset(("06A906018AR", "06A906018BB"))}


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}\n         got  {got!r}\n         want {want!r}")
        FAILURES.append(label)


def wait_for(predicate, timeout: float = 10.0, interval: float = 0.01) -> bool:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def plug_in(loaded, ecu, names, tamper=None):
    """Connect a logger holding `loaded` to a simulated `ecu`. Returns the recorder.

    `tamper(fake)` may change the fake ECU before the logger talks to it.
    """
    selection, derivations = expand_selection(loaded, names, knock_base=0)

    def factory():
        fake = make_demo_serial(ecu, rtt_s=0.0)
        if tamper is not None:
            tamper(fake)
        return fake

    recorder = Recorder(
        port="SIM", channels=selection, highspeed=True, capacity=500,
        serial_factory=factory, channel_set=loaded, derivations=derivations,
    )
    recorder.start()
    wait_for(lambda: recorder.state in ("running", "error"), 10.0)
    return recorder


def main() -> int:
    sets = {part: load_channels(part) for part in FAMILY}
    preset = load_profile(DEFAULT_PROFILE).log

    print("One database per ECU")
    check("all seven are on disk", sorted(available_databases()), sorted(FAMILY))
    for part, cs in sets.items():
        addr, length, text = cs.fingerprint
        check(f"{part}: fingerprint is its own part number", text.strip(), part)
        check(f"{part}: fingerprint is 11 bytes of flash below 0xC000",
              (length, 0xBE00 <= addr < 0xC000), (11, True))
        check(f"{part}: knows where its address table is",
              cs.table_offset is not None and 0x0800 < cs.table_offset < 0x0C00, True)
        check(f"{part}: names the software it was read from",
              all(n.startswith("1037") and len(n) == 10 for n in cs.software)
              and len(cs.software) >= 1, True)
        missing = [n for n in preset if n not in cs.by_name
                   and not n.startswith(("KR_CYL", "KNK_CYL", "ML_GS"))]
        check(f"{part}: has every channel of the shipped preset", missing, [])

    print("\nLog files are named after the ECU")
    from mcmess.recorder import auto_log_path

    stamp = time.strptime("2026-01-02 03:04:05", "%Y-%m-%d %H:%M:%S")
    check("a two-letter suffix",
          auto_log_path("nowhere", "06A906018AR", now=stamp).name,
          "2026-01-02_03-04-05_018AR.csv")
    check("a one-letter suffix",
          auto_log_path("nowhere", "06A906018D", now=stamp).name,
          "2026-01-02_03-04-05_018D.csv")
    check("a part number that is not a 06A906018",
          auto_log_path("nowhere", "8D0907558E", now=stamp).name,
          "2026-01-02_03-04-05_558E.csv")

    print("\nWhat the images said about each other")
    check("the 018D keeps its part number somewhere else",
          (sets["06A906018D"].fingerprint[0], sets["06A906018CG"].fingerprint[0]),
          (0xBF06, 0xBF0A))
    check("two 018AQ software versions, one layout",
          sets["06A906018AQ"].software, ["1037358108", "1037359525"])
    for pair in SAME_LAYOUT:
        a, b = (sets[p] for p in sorted(pair))
        same = all(a.by_name[c.name].addr == c.addr for c in b if c.name in a.by_name)
        check(f"{' and '.join(sorted(pair))} share a layout", same, True)

    def differing(a: str, b: str) -> int:
        return sum(1 for c in sets[a] if c.name in sets[b].by_name
                   and sets[b].by_name[c.name].addr != c.addr)

    check("the 018AR is not the 018CG", differing("06A906018AR", "06A906018CG") > 50, True)
    check("the 018AR is not the 018AQ", differing("06A906018AR", "06A906018AQ") > 100, True)
    check("the 018D moves even rpm", sets["06A906018D"].by_name["N40"].addr, 0xA2)
    check("which no other image does",
          {sets[p].by_name["N40"].addr for p in FAMILY if p != "06A906018D"}, {0xA4})

    print("\nThe crystal: 16 MHz in the 256 KB ECUs, 12 MHz in the 128 KB ones")
    clocks = {part: cs.meta.get("clock_mhz") for part, cs in sets.items()}
    check("clock per ECU", clocks, {p: (12 if p in TWELVE_MHZ else 16) for p in FAMILY})
    ti_d = sets["06A906018D"].by_name["TI0"].physical(1000)
    ti_cg = sets["06A906018CG"].by_name["TI0"].physical(1000)
    check("injection time is 4/3 longer per count at 12 MHz",
          round(ti_d / ti_cg, 4), round(16 / 12, 4))
    check("load is not clock-scaled",
          sets["06A906018D"].by_name["TL"].physical(100),
          sets["06A906018CG"].by_name["TL"].physical(100))

    print("\nThe ECU the DAMOS was written for")
    own = sets["8D0907558E"]
    held = own.meta.get("damos_addresses") or {}
    check("its table agrees with its DAMOS on all but one channel",
          (held.get("named"), held.get("same"),
           [line.split(":")[0] for line in held.get("different", [])]),
          (234, 233, ["TLROH"]))
    check("its injection time is the DAMOS's, unscaled",
          own.by_name["TI0"].physical(1000), ti_d)
    check("no other database claims a DAMOS of its own",
          [p for p in FAMILY if p != "8D0907558E" and sets[p].meta.get("damos_addresses")], [])
    check("it is not the 018D, though both run at 12 MHz",
          differing("8D0907558E", "06A906018D") > 150, True)
    check("and it keeps its part number where the 256 KB ECUs do",
          own.fingerprint[0], 0xBF0A)

    print("\nDoubted channels are said to be doubted")
    doubts = sets["06A906018D"].meta.get("doubts") or {}
    check("six on the 018D", sorted(doubts),
          ["ATV", "FLGLRH", "TVLR", "TVLRH", "USHK", "USVK"])
    check("and the description leads with it",
          sets["06A906018D"].by_name["USVK"].about.startswith("ADDRESS NOT CONFIRMED"), True)
    check("none on the others",
          [p for p in FAMILY if p != "06A906018D" and sets[p].meta.get("doubts")], [])

    print("\nEvery ECU plugged into every database")
    for ecu_part in FAMILY:
        for loaded_part in FAMILY:
            recorder = plug_in(sets[loaded_part], sets[ecu_part], preset)
            identity = recorder.identity
            if loaded_part == ecu_part:
                sampled = wait_for(lambda: recorder.stats().samples >= 5, 10.0)
                state = recorder.state
                recorder.stop()
                check(f"{ecu_part} through its own database logs",
                      (state, sampled, identity.status, identity.checked > 10),
                      ("running", True, "ok", True))
            else:
                state = recorder.state
                samples = recorder.stats().samples
                recorder.stop()
                check(f"{ecu_part} through {loaded_part[6:]}: refused, and told which",
                      (state, samples, identity.status, identity.found,
                       identity.suggestion.name if identity.suggestion else None),
                      ("error", 0, "mismatch", ecu_part,
                       f"m38_{ecu_part[6:].lower()}.json"))

    print("\nThe right part number with the wrong software")
    aq = sets["06A906018AQ"]
    moved_to = aq.by_name["LDSHK"].addr + 2

    def other_software(fake) -> None:
        # An 018AQ whose LDSHK sits two bytes further on: what a software
        # version nobody has seen would look like to the logger.
        entry = aq.table_entry(aq.by_name["LDSHK"])
        fake.memory[entry] = moved_to & 0xFF
        fake.memory[entry + 1] = moved_to >> 8

    recorder = plug_in(aq, aq, preset, tamper=other_software)
    identity = recorder.identity
    recorder.stop()
    check("it is refused", (recorder.stats().last_error != "", identity.status),
          (True, "layout"))
    check("naming the channel and both addresses", identity.moved,
          (("LDSHK", aq.by_name["LDSHK"].addr, moved_to),))
    check("in words", "LDSHK" in identity.describe()
          and f"0x{moved_to:04X}" in identity.describe(), True)
    check("with no other database to offer", identity.suggestion, None)

    print("\nAn ECU nobody has a database for")
    stranger = dict(flash_image(aq))
    addr, length, _text = aq.fingerprint
    for i, ch in enumerate("06A906018ZZ"):
        stranger[addr + i] = ord(ch)

    def unknown_ecu(fake) -> None:
        fake.memory.update(stranger)

    recorder = plug_in(sets["06A906018CG"], aq, preset, tamper=unknown_ecu)
    identity = recorder.identity
    recorder.stop()
    check("is a mismatch with nothing to suggest",
          (identity.status, identity.found, identity.suggestion),
          ("mismatch", "06A906018ZZ", None))
    check("every database's own address was tried",
          len({(a, n) for _p, _path, a, n, _t in known_fingerprints()}), 2)

    print("\nThe window follows the ECU")
    from PySide6 import QtWidgets

    from gui.window import SIM_PORT, MainWindow, default_args

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def pump(seconds: float, until) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents()
            if until():
                return True
            time.sleep(0.01)
        return False

    import tempfile

    scratch = Path(tempfile.mkdtemp(prefix="mcmess-family-"))
    args = default_args()
    args.demo = True
    args.demo_ecu = "06A906018AR"
    args.log_dir = str(scratch)
    args.knock_base = 0
    warnings: list[str] = []
    window = MainWindow(load_channels("06A906018CG"), args)
    window._warn = lambda title, message: warnings.append(title)
    window.reconnect_delay_ms = 60
    window._refresh_ports()
    window.port_combo.setCurrentIndex(window.port_combo.findData(SIM_PORT))
    check("starts on the database it was given", window.channel_set.part_number, "06A906018CG")
    check("connect is accepted", window.connect(), True)
    check("it ends up logging",
          pump(20.0, lambda: window.channel_set.part_number == "06A906018AR"
               and window.recorder is not None and window.recorder.state == "running"
               and window.source is not None and window.source.n_rows >= 5), True)
    check("through the AR database", window.channel_set.part_number, "06A906018AR")
    check("without a dialog in the way", warnings, [])
    check("and says which ECU on the status bar",
          window.ecu_label.text().startswith("06A906018AR"), True)
    check("and in the title", "06A906018AR" in window.windowTitle(), True)
    check("reading the AR's cell for LDSHK",
          [c.addr for c in window.recorder.channels if c.name == "LDSHK"],
          [sets["06A906018AR"].by_name["LDSHK"].addr])
    window._disconnect()

    print("\n...but only once")
    # A fake that claims to be an AR to a CG logger, and a CG to an AR logger,
    # cannot be followed. The second refusal is reported, not chased.
    window.use_database("06A906018CG")
    flip = {"n": 0}

    def liar(port):
        flip["n"] += 1
        ecu = sets["06A906018AR"] if window.channel_set.part_number == "06A906018CG" \
            else sets["06A906018CG"]
        selection, derivations = expand_selection(window.channel_set, preset, knock_base=0)
        return Recorder(
            port="SIM", channels=selection, highspeed=True, capacity=200,
            serial_factory=lambda: make_demo_serial(ecu, rtt_s=0.0),
            channel_set=window.channel_set, derivations=derivations,
        )

    window.recorder_factory = liar
    window.connect()
    check("it stops and says so", pump(20.0, lambda: bool(warnings)), True)
    check("after exactly one retry", (flip["n"], warnings), (2, ["Link failed"]))
    check("and is not connected", window.recorder, None)

    window.close()
    for key in window.settings.allKeys():
        if "mcmess-family-" in key:
            window.settings.remove(key)
    import shutil

    shutil.rmtree(scratch, ignore_errors=True)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
