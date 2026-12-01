"""Guard that the V2 and V3 plugin classes only differ where they must.

Like ``contracts.py``, ``__init__.py`` exists twice because the market ships
each plugin directory as a self-contained unit. The two copies may differ in
the module docstring, the host imports, ``plugin_version`` and the name of the
notification enum; everything else has to be identical, so a fix made in one
copy cannot be forgotten in the other. When this fails, copy the changed file
over and re-apply those four differences.
"""

import difflib
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGINS = {
    generation: REPO_ROOT / f"plugins.{generation}" / "directdownload" / "__init__.py"
    for generation in ("v2", "v3")
}


def normalized(generation: str) -> list:
    """The plugin source without the lines that legitimately name the host."""

    text = PLUGINS[generation].read_text(encoding="utf-8")
    text = re.sub(r'\A""".*?"""', "", text, count=1, flags=re.DOTALL)
    text = "\n".join(
        line
        for line in text.splitlines()
        if not line.startswith("from app") and not line.startswith("    plugin_version =")
    )
    return text.replace("MessageType", "NotificationType").splitlines()


def test_v2_and_v3_plugin_classes_are_identical_outside_the_host_bindings():
    v2, v3 = normalized("v2"), normalized("v3")

    assert v2 == v3, "\n".join(
        difflib.unified_diff(v2, v3, "plugins.v2", "plugins.v3", lineterm="", n=2)
    )
