# Publishing a client build

Use the manual release workflow in the mod repository. Keep `preview` enabled
to build and check one loader and Minecraft version without uploading a file.
The run summary shows the exact filename, release channel and SHA-256.

For each repository, configure the `release` environment with required reviewers,
restrict it to `main`, and add the `CURSEFORGE_PROJECT_ID` variable and
`CURSEFORGE_TOKEN` secret. The upload token must belong to the project publisher.
Create the project on CurseForge before the first upload.

After testing a candidate, dispatch from `main` with preview disabled. Use the
same source commit and release notes for every target of a given mod version.
Review the candidate hash before approving the deployment. The release job
checks it again, publishes the JAR and its checksum under one GitHub tag, and
sends the same JAR to CurseForge for review.

## Recovering an interrupted upload

An existing GitHub asset with a different digest stops the run. Use a new mod
version for changed bytes. A verified CurseForge file ID in the checksum asset
label skips that upload on retries.

A pending label means the upload outcome is unknown. Check the CurseForge
author dashboard and compare the file and digest before retrying. If the file
exists, replace `pending` in the checksum asset label with `file <numeric ID>`.
Clear the label only after confirming no upload exists.

Run the offline tests from this repository with
`python3 -B -m unittest discover -s scripts`.
