# Releasing to PyPI

The package is published as **`oscilloscope-mcp`** (`pip install oscilloscope-mcp`); the import
package and the command are still `scopemcp`.

## One-time setup (owner only)

1. Create an account on <https://pypi.org> (with 2FA).
2. On PyPI, go to *Your projects > Publishing > Add a new pending publisher* (GitHub):
   - PyPI project name: `oscilloscope-mcp`
   - Owner: `beniSourceEngineers`, repository: `scope-mcp`
   - Workflow name: `release.yml`
   - Environment name: `pypi`
3. On GitHub, *Settings > Environments > New environment* `pypi`. Optionally add yourself as a
   required reviewer, so every upload waits for a click.

No API token is needed: the workflow authenticates with OIDC (trusted publishing).

## Every release

```powershell
uv version --bump patch        # or minor / major; updates pyproject.toml and uv.lock
uv run pytest
uv build                       # optional local check, output in dist/
git commit -am "Release v$(uv version --short)"
git tag "v$(uv version --short)"
git push origin main --tags
```

The tag starts `.github/workflows/release.yml`: it checks that the tag matches the version,
runs the tests, builds sdist and wheel, and publishes them to PyPI.

## Trying it on TestPyPI first (optional)

Register a second pending publisher on <https://test.pypi.org> with the same values, then
upload by hand from a local build:

```powershell
uv build
uv publish --publish-url https://test.pypi.org/legacy/ --trusted-publishing never
```

(`uv publish` asks for a TestPyPI API token in that case.)
