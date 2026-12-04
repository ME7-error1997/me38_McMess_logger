"""Check that the connected ECU is the one the loaded channel database describes.

Why this exists
---------------
The M3.8 family shares a channel *list* but not a RAM *layout*. Of the 257 entries
in the list, 122 resolve to different addresses in 06A906018AQ than in 06A906018CG,
62 differ between 018CG and 018AR, and 207 between any of them and the 018D -- the
whole 0xC9xx-0xCFxx region moves, while the page-0 block (rpm, load, throttle, both
temperatures) agrees across every 256 KB image and moves only in the 018D.

That is the dangerous shape of failure. Logging an AQ through the CG database does
not raise, does not time out and does not produce obvious garbage: it reads the
neighbouring cell and returns a number in a believable range. Someone tuning from
that log would be reading fiction. So the ECU is asked who it is before any of it
is trusted.

Two questions, both answered by the ECU itself
----------------------------------------------
The McMESS responder serves any 16-bit address, and below 0xC000 that address space
is flash. So the ECU's own program image is readable over the same link that does
the logging -- no extra protocol, no extra hardware.

**Which ECU is it?** Every image carries its part number as plain ASCII in the
identification block just below 0xC000. Each database records where (0xBF0A in the
256 KB images, 0xBF06 in the 018D) and what it should say. A match is an 11-byte
read. When it does not match, the other databases on disk are tried the same way,
so the answer is not "wrong ECU" but "this is an AR, and here is its database" --
which the window acts on by loading it and connecting again.

**Does this ECU keep its channels where the database says?** The part number is not
the whole story: one part number is sold with more than one software version, and
nothing promises they share a layout. (The two 018AQ versions on hand do. That is
a fact about those two.) But the database's addresses were themselves read out of
a table in the ECU's flash, and the connected ECU has that table too. So for every
channel about to be logged, its entry is read from the ECU and compared with the
database. It costs two bytes per channel, once, and it turns "this software version
was never checked" from a silent risk into either a pass or a refusal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from mcmess.channels import Channel, ChannelSet, known_fingerprints

#: What the check concluded.
#:   ok          the ECU says it is what the database was built for, and keeps the
#:               channels being logged where the database says
#:   mismatch    the ECU identified itself as a DIFFERENT ECU -- do not log
#:   layout      the right part number, but its own address table disagrees with
#:               the database: a software version it was not built from
#:   unreadable  the fingerprint read failed or came back garbled
#:   unsupported the database carries no fingerprint (built before this existed)
STATUS = ("ok", "mismatch", "layout", "unreadable", "unsupported")


@dataclass(frozen=True)
class Identity:
    status: str
    expected: str | None = None
    found: str | None = None
    #: A database that DOES match what the ECU reported, when one exists on disk.
    suggestion: Path | None = None
    #: For "layout": (channel, address in the database, address the ECU gave).
    moved: tuple[tuple[str, int, int], ...] = field(default=())
    #: How many channels had their table entry compared.
    checked: int = 0

    @property
    def safe_to_log(self) -> bool:
        """Only a clean match is safe. Everything else needs a human decision."""
        return self.status == "ok"

    def describe(self) -> str:
        if self.status == "ok":
            text = f"ECU identifies as {self.found}, matching the loaded database"
            if self.checked:
                text += f"; its own address table agrees for all {self.checked} channels"
            return text
        if self.status == "mismatch":
            lines = [
                f"ECU IDENTIFIES AS {self.found}, but the loaded database is for "
                f"{self.expected}.",
                "Channel addresses differ across the M3.8 family, so logging now "
                "would read the wrong RAM cells and still look plausible.",
            ]
            if self.suggestion:
                lines.append(f"Use --database {self.suggestion} instead.")
            else:
                lines.append(
                    "No database for that ECU has been generated. Build one with:  "
                    "py tools/build_database.py --image <that ECU's bin>"
                )
            return "\n".join(lines)
        if self.status == "layout":
            shown = ", ".join(
                f"{name} (database 0x{want:04X}, ECU 0x{got:04X})"
                for name, want, got in self.moved[:4]
            )
            more = f" and {len(self.moved) - 4} more" if len(self.moved) > 4 else ""
            return (
                f"ECU identifies as {self.found}, the ECU this database is for, but "
                f"its own address table disagrees for {len(self.moved)} of the "
                f"{self.checked} channels to be logged: {shown}{more}.\n"
                "This is a software version the database was not built from, and "
                "its RAM is laid out differently. Logging would read the wrong "
                "cells and still look plausible.\n"
                "Build a database from this ECU's own bin:  "
                "py tools/build_database.py --image <its bin>"
            )
        if self.status == "unreadable":
            return (
                f"could not read the ECU identity (got {self.found!r}, expected "
                f"{self.expected!r}), and it matches no other database on disk. The "
                "link is answering, so this is more likely an ECU there is no "
                "database for than a bad cable."
            )
        return (
            "the loaded database carries no ECU fingerprint, so the connected ECU "
            "cannot be checked against it. Rebuild it with tools/build_database.py."
        )


def check_layout(
    session, channels: ChannelSet, selection: Sequence[Channel]
) -> tuple[list[tuple[str, int, int]], int]:
    """Compare the ECU's own address table with the database, channel by channel.

    Returns (channels that moved, how many were compared). Channels that are not
    in the table -- the hand-found extras, computed columns, a wideband -- have
    nothing to compare and are skipped.
    """
    moved: list[tuple[str, int, int]] = []
    checked = 0
    for channel in selection:
        entry = channels.table_entry(channel)
        if entry is None or getattr(channel, "is_virtual", False):
            continue
        raw = session.read_block(entry, 2)
        got = raw[0] | (raw[1] << 8)  # 80C196 is little-endian
        checked += 1
        if got != channel.addr:
            moved.append((channel.name, channel.addr, got))
    return moved, checked


def recognise(session, skip: tuple[int, int] | None = None, already: str = ""):
    """Which database on disk, if any, the connected ECU answers to.

    Tries each database's own fingerprint at that database's own address. `skip`
    and `already` carry a read that has been done, so it is not repeated.
    Returns (part number, database path) or None.
    """
    reads: dict[tuple[int, int], str] = {}
    if skip is not None:
        reads[skip] = already
    for part, path, addr, length, text in known_fingerprints():
        key = (addr, length)
        if key not in reads:
            reads[key] = session.read_identity(addr, length)
        if reads[key] == text:
            return part, path
    return None


def identify(
    session, channels: ChannelSet, selection: Sequence[Channel] | None = None
) -> Identity:
    """Ask the ECU who it is, and whether it agrees with the loaded database.

    Costs one short block read (11 bytes) on an already-open session, plus two
    bytes for each channel in `selection`.
    """
    fingerprint = channels.fingerprint
    if fingerprint is None:
        return Identity("unsupported", expected=channels.part_number)

    addr, length, expected = fingerprint
    found = session.read_identity(addr, length)

    if found == expected:
        moved, checked = check_layout(session, channels, selection or ())
        if moved:
            return Identity(
                "layout", expected=expected.strip(), found=found.strip(),
                moved=tuple(moved), checked=checked,
            )
        return Identity(
            "ok", expected=expected.strip(), found=found.strip(), checked=checked
        )

    # Not the ECU this database is for. Before calling it unknown, ask whether it
    # is one of the others: their part numbers are not all at the same address,
    # so the bytes just read may be the middle of somebody else's.
    other = recognise(session, skip=(addr, length), already=found)
    if other is not None:
        part, path = other
        return Identity(
            "mismatch", expected=expected.strip(), found=part, suggestion=path
        )
    # A part number that reads cleanly but differs is a real mismatch. One that comes
    # back with unprintable bytes means we did not find a part number at all, which
    # is a different problem and gets a different message.
    if "?" in found or not found.strip():
        return Identity("unreadable", expected=expected.strip(), found=found)
    return Identity("mismatch", expected=expected.strip(), found=found.strip())
