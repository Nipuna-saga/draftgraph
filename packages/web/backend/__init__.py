"""Backend for the draftgraph web app.

The article pipeline itself (agents, task scheduler, job registry) lives in
`packages/core` and is imported here as `arti_core.*`. This package only adds the HTTP layer on top of it.
"""
