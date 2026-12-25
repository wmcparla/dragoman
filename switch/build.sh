#!/bin/sh
# Builds dragoman-switch for every processor a release carries, and the Guest Shell experiment, with SHA256SUMS. From switch/: ./build.sh <directory>
set -eu
out=${1:?usage: ./build.sh <directory>}
mkdir -p "$out"

build() { # <release name> <GOARCH> [GOARM] [command]
	CGO_ENABLED=0 GOOS=linux GOARCH="$2" GOMIPS=softfloat GOMIPS64=softfloat GOARM="${3:-7}" \
		go build -trimpath -ldflags="-s -w" -o "$out/${4:-dragoman-switch}-linux-$1" "./cmd/${4:-dragoman-switch}"
}

build mips-softfloat mips # every Realtek switch OpenWrt supports
build mipsle-softfloat mipsle
build armv7 arm
build armv7-softfloat arm 7,softfloat # no FPU, or a kernel without VFP (OpenWrt bcm53xx)
build arm64 arm64
build mips64-softfloat mips64 7 dragoman-guestshell # Catalyst 3650 and 3850 (docs/guestshell.md)
build mips-softfloat mips 7 dragoman-guestshell
cd "$out"
sha256sum dragoman-*-linux-* > SHA256SUMS
ls -l
