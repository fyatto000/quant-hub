"""Explicit P25 input-adapter migration. The tape also seals the full new source digest."""

_ORIGINAL = "4fe8fbc4b1c828b6999db3ef64cacebabd6b7a921cc14b801a79167a36b5fd8c"
_ARCHIVE = "2f25fee7410a0bb776f69c0d5dbada583f0431116a67c9cd99a0d612546d7f3c"
_TRANSPORT = "c379669e5c966ab2a8c9303a7e95d909661c0f2558699eb0258c61e1dc9d001b"


def strategy_sources(files):
    # Only this exact transport-only release may continue the original strategy.
    # Any change to either file or to signal/settlement code invalidates the match.
    if files.get("minute_archive.py") != _ARCHIVE or files.get("minute_transport.py") != _TRANSPORT:
        return files
    prior = dict(files)
    prior.pop("minute_transport.py")
    prior["minute_archive.py"] = _ORIGINAL
    return prior
