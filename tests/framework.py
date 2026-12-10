"""Home Assistant's test helpers, from whichever test package is installed.

pytest-homeassistant covers Home Assistant 2026.12 and later; the oldest
supported release still runs on pytest-homeassistant-custom-component.
"""

from __future__ import annotations

try:
    from pytest_homeassistant.common import MockConfigEntry

    PACKAGE = "pytest_homeassistant"
except ImportError:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    PACKAGE = "pytest_homeassistant_custom_component"

__all__ = ["PACKAGE", "MockConfigEntry"]
