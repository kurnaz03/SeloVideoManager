# Release versions

Stable releases use `major.minor.patch`. Increase the patch by one for each release in the current series. The 1.10 series starts at 1.10.1 because 1.9.1 is already an existing release tag.

After committing the changes and running tests, run `python scripts/next_version.py` to increment VERSION. For a new series, use `python scripts/next_version.py --series 1.11`. Commit and push VERSION last to trigger the release workflow. Never reuse an existing release tag.
