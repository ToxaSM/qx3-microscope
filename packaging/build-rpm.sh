#!/usr/bin/env bash
set -euo pipefail

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
spec="$project_dir/packaging/qx3-microscope.spec"
version=$(awk '$1 == "Version:" { print $2 }' "$spec")
source_name="qx3-microscope-$version"
build_dir=$(mktemp -d)
trap 'find "$build_dir" -depth -delete' EXIT
mkdir -p "$build_dir"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}
tar -C "$project_dir" --transform="s,^,$source_name/," \
    -czf "$build_dir/SOURCES/$source_name.tar.gz" README.md qx3_camera.py qx3-icon.png packaging
rpmbuild -bb --define "_topdir $build_dir" "$spec"
mkdir -p "$project_dir/dist"
cp -- "$build_dir"/RPMS/noarch/*.rpm "$project_dir/dist/"
