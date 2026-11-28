"""The `vigil` command line.

`main` is re-exported here because the console script declared in `pyproject.toml` points at
`vigil.cli:main`. Without this, that attribute resolves to the `vigil.cli.main` MODULE and calling
it raises `TypeError: 'module' object is not callable` -- which is what happens if you only ever
test through `python -m vigil.cli`, since that path imports the module directly.
"""

from vigil.cli.main import app, main

__all__ = ["app", "main"]
