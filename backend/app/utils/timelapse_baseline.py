"""Which videos on a printer's card a print's timelapse baseline vouches for.

A baseline is the set of video names on the card before a print began: any
other video is the print's own. Taken at print start it is exact. One taken
during the print, because the card could not be read at the start (#3412),
can already hold this print's video: a P1S creates its AVI at the first
layer and writes it all print long (#3788). Such a baseline keeps each
file's size too, and a file that has grown since is not one it vouches for.
"""

from __future__ import annotations

from collections.abc import Iterable


def video_sizes(videos: Iterable[dict]) -> dict[str, int]:
    """Name to size of each listed video, as a baseline stores them."""
    return {str(f.get("name") or ""): int(f.get("size") or 0) for f in videos}


def baseline_names_now(baseline: Iterable[str], sizes: dict | None, videos: Iterable[dict]) -> set[str]:
    """The names in *baseline* that still stand for videos that were there
    before the print, given the card's listing now.

    Without ``sizes`` every name stands. With them, a listed video whose size
    differs from the one recorded is the print's own, still being written
    when the baseline was read, and is left out. A name without a recorded
    size, or no longer on the card, stays.
    """
    names = set(baseline)
    if not sizes:
        return names
    grown = {
        name
        for name, size in video_sizes(videos).items()
        if name in names and name in sizes and int(sizes[name] or 0) != size
    }
    return names - grown
