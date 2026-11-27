# Architecture (living document)

Populated as modules land. The authoritative design lives outside this repo (read-only during the
hackathon); this file is the engineering summary a reviewer can read without it.

Layers (enforced by `tests/dx/test_layering.py`):

```
L0  vigil.models, vigil.errors, vigil.util.*          (stdlib only)
L1  vigil.protocols, vigil.events, vigil.config       (-> L0)
L2  llm.*, forge.*, sandbox.*, trace.*, security.normalize
L3  analyzers.* review.* verify.* act.* policy.* security.* monitor.bus reliability.*
L4  vigil.orchestrator, vigil.phases.*
L5  cli, trigger.*, monitor.server, eval.*
```
