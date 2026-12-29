"""The metadata that HACS reads stays in line with the code.

HACS only offers the integration to Home Assistant installs that meet the
minimum version in hacs.json. When the code imports a Home Assistant API that
older releases don't have, that minimum has to move up with it; otherwise
those installs download a version that partly can't work.
"""

from __future__ import annotations

import json
from pathlib import Path

from awesomeversion import AwesomeVersion

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "blackmagic_camera"

# Home Assistant APIs the integration imports that older releases lack:
# name -> (module that imports it, first Home Assistant release with it).
NEWER_APIS: dict[str, tuple[str, str]] = {
    # Used by the repair flow for a changed camera certificate.
    "RepairsFlowResult": ("repairs.py", "2026.6.0"),
}


def _hacs_minimum() -> AwesomeVersion:
    data = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    return AwesomeVersion(data["homeassistant"])


def test_hacs_minimum_covers_newer_apis() -> None:
    """hacs.json asks for a Home Assistant release that has every API we use."""
    minimum = _hacs_minimum()
    for name, (module, since) in NEWER_APIS.items():
        source = (INTEGRATION / module).read_text(encoding="utf-8")
        assert name in source, f"{module} no longer uses {name}; update NEWER_APIS"
        assert minimum >= AwesomeVersion(since), (
            f"{module} uses {name}, which needs Home Assistant {since}, "
            f"but hacs.json allows {minimum}"
        )
