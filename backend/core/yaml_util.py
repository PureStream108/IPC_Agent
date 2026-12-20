from __future__ import annotations

from typing import Any

import yaml

# LibYAML's C parser is ~10x faster than the pure-Python SafeLoader and is
# bundled with the PyYAML wheels used in the image; keep the safe-fallback.
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_LOADER)
