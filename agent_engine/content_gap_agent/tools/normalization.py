"""
Compatibility alias: this module IS ``agent_engine.common.normalization``.

The indexer and coverage agents used to keep diverging copies of this file
(audit F-12). Both import paths now resolve to the same module object, so
behaviour, registries and monkeypatching are shared.
"""
import sys

from agent_engine.common import normalization as _shared

sys.modules[__name__] = _shared
