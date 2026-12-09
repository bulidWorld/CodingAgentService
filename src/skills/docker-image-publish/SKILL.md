---
name: docker-image-publish
description: Build a project's Docker image and push it to lingxi.image.io using root build_meta.json metadata. Use when asked to package or publish a project image.
---

# Docker Image Publish

Build and publish the current project's Docker image using the `build_meta.json` in the project root.

## Workflow

1. Locate the project root and read its `build_meta.json`. Require non-empty string fields `path` and `name`; do not guess missing values.
2. Construct the image reference as `lingxi.image.io/{path}/{name}:snapshot-0.0.1-{timestamp}`. Preserve the metadata values as written, except trim surrounding whitespace. Do not add a second slash if `path` already ends with one. Generate `{timestamp}` once per build in `YYYYMMDDHHmmss` format using the current local time, and use that exact value for both build and push.
3. Build from the project root, using its Dockerfile: `docker build -t <image-reference> .`.
4. If the build succeeds, push the exact same reference with `docker push <image-reference>`.
5. Report the final reference and whether the push succeeded. If Docker reports that registry authentication is missing, stop and report that login is required; do not ask for or handle passwords in chat.

For the current project, the image reference has the form `lingxi.image.io/KunPeng/auto-test/auto-test-service:snapshot-0.0.1-{timestamp}`.
