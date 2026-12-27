#!/usr/bin/env bash
# Existing CI backend only. Never log in, publish an image or invoke a real batch.
set -euo pipefail

sha=$(git rev-parse HEAD)
test "$sha" = "${EXPECTED_HEAD_SHA:?missing CI revision}"
git diff --exit-code "$sha" -- scripts/gate_image_probe.py scripts/check_gate_images.sh
echo "Gate offline image checks for $sha"

build_image() {
    local recipe=$1 tag=$2
    shift 2
    git archive "$sha" | docker build --file "$recipe" --tag "$tag" "$@" -
}

probe_image() {
    local tag=$1 profile=$2 python=${3:-python}
    docker run --rm --interactive --network none --read-only --workdir /tmp \
        --tmpfs /tmp:rw,noexec,nosuid,size=32m --cap-drop ALL \
        --security-opt no-new-privileges --entrypoint "$python" "$tag" \
        -I -B - "$profile" < scripts/gate_image_probe.py
}

# These two tags are built immediately before this step in the same backend job.
probe_image gate:ci web
probe_image gate-contact-sync:ci contact
build_image Dockerfile.personal-s2 gate-personal-s2:ci
probe_image gate-personal-s2:ci personal-s2
for major in 17 18; do
    tag="gate-recovery-$major:ci"
    build_image ops/recovery/Dockerfile "$tag" --build-arg "PG_MAJOR=$major"
    probe_image "$tag" "recovery-$major" /opt/recovery/bin/python
done
