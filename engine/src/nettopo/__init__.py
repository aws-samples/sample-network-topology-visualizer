"""Define the version of the read-only AWS network collector package.

The engine does not know about the renderer (invariant 3). The only contract
between them is schema/topology.schema.json.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
