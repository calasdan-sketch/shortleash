# Publish checklist for Dan (shortleash)

Nothing here has been run. Do it in this order.

**Version to release: 0.3.0.** PyPI has only 0.1.0, so this is a jump over
0.2.0 (which was never uploaded; its changes are inside 0.3.0). The version is
already set everywhere (`shortleash/__init__.py`, README, CHANGELOG). New
features were added since 0.1.0 and the exit codes and receipt fields grew;
see CHANGELOG. Treat it as a minor release (0.x), not a rewrite.

## Check first (about 10 minutes)

1. Push the branch to GitHub and open the "Actions" tab. The CI runs the tests
   on Windows, macOS and Linux. **Windows and macOS have never been run by me;
   wait for green there before publishing.** If red, send me the log.
2. Read `docs/ROUND4.md`, the "Not tested" part.
3. In `README.md`, section Install: after the upload works, delete the
   paragraph that says PyPI only has 0.1.0, and put `pip install shortleash`
   first.
4. Rename "unreleased" to the date in the top CHANGELOG heading.

## Build and upload (in a terminal, inside the project folder)

```bash
python3 -m venv /tmp/rel && /tmp/rel/bin/pip install build twine
rm -rf dist && /tmp/rel/bin/python -m build
/tmp/rel/bin/twine check --strict dist/*
# try it first on TestPyPI (free account needed):
/tmp/rel/bin/twine upload --repository testpypi dist/*
# then the real one (asks for your PyPI token):
/tmp/rel/bin/twine upload dist/*
git tag v0.3.0 && git push --tags
```

After upload, in a fresh folder: `pip install shortleash==0.3.0 && shortleash demo`.
Both commands should work; `demo` should end with "the leash killed the fake
agent".

Cost: PyPI and TestPyPI are free.
