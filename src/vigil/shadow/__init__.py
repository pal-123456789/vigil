"""Shadow mode: plan and render everything, write nothing.

A dry run that is only a flag is a dry run the next refactor can forget. This one is enforced by
swapping the FORGE for one that cannot write, so the guarantee is structural: even a bug in a phase
cannot post, because the object it holds refuses.
"""

from vigil.shadow.forge import ShadowForge, ShadowRecord
from vigil.shadow.render import render_shadow, shadow_diff

__all__ = ["ShadowForge", "ShadowRecord", "render_shadow", "shadow_diff"]
