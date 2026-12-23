"""Explicit P25 input-adapter migration. The tape also seals the full new source digest."""

_ORIGINAL = "4fe8fbc4b1c828b6999db3ef64cacebabd6b7a921cc14b801a79167a36b5fd8c"
_ARCHIVE = "2f25fee7410a0bb776f69c0d5dbada583f0431116a67c9cd99a0d612546d7f3c"
_TRANSPORT = "c379669e5c966ab2a8c9303a7e95d909661c0f2558699eb0258c61e1dc9d001b"


_P28_FEEDS = ("8501c4d7e308c49a1c7e049e83a410962847757a1203b1f57ed58ee43cb832dd",
              "0a8a9266f3d73e26e4cfaeac32b1077d76508703a9339156f295ad9fa50c8d6b")
_P28_DIRECTORY = "e5ac48e5bd04e1980dcead3b8506b9ce100a766db4da2ed81c59eb92d0e995d7"


def strategy_sources(files):
    # Only this exact transport-only release may continue the original strategy.
    # Any change to either file or to signal/settlement code invalidates the match.
    adapters = files.get("minute_archive.py"), files.get("minute_transport.py")
    if adapters not in ((_ARCHIVE, _TRANSPORT), _P28_FEEDS):
        return files
    prior = dict(files)
    if adapters == _P28_FEEDS:
        if files.get("minute_feed.py") != _P28_DIRECTORY:
            return files
        prior["minute_feed.py"] = "37416e9853ad0d0549c88756852dff1c24d21bc229ed21f59589fade9b441986"
    prior.pop("minute_transport.py")
    prior["minute_archive.py"] = _ORIGINAL
    return prior
