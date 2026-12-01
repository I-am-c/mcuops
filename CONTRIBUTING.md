# Contributing

Use Windows and Python 3.10 or later for development. The locked dependency set is sufficient for the routine tests.

```powershell
uv sync --locked
uv run --locked python -B -m unittest discover -s tests -v
uv build --no-sources
```

For Jim Tcl integration tests, set `MCUOPS_JIM_OPENOCD` to the absolute path to a trusted compatible OpenOCD. Those tests run a Tcl fixture with target-facing commands replaced. Routine CI leaves the seven Jim tests skipped and uses substitutes for the hardware operations. True Keil and board tests require their own fixtures, tools and operator approval.

When reporting a failure, include the command shape, platform and Python version, exit code, failed stage and sanitized diagnostic evidence. Keep user policy, receipts, hardware identifiers, personal paths, tool binaries, logs and build outputs outside contributions. Review any included third-party source for license and redistribution terms.

Changes to write authorization, device identity, address limits, or verification need a regression for both the permitted and rejected paths. Keep README examples and the Agent Skill aligned with the actual CLI.
