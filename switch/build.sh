#!/bin/sh
# Builds dragoman-switch for every processor a release carries, with SHA256SUMS. From switch/: ./build.sh <directory>
set -eu
out=${1:?usage: ./build.sh <directory>}
mkdir -p "$out"

build() { # <release name> <GOARCH>
	CGO_ENABLED=0 GOOS=linux GOARCH="$2" GOMIPS=softfloat GOARM=7 \
		go build -trimpath -ldflags="-s -w" -o "$out/dragoman-switch-linux-$1" ./cmd/dragoman-switch
}

build mips-softfloat mips # every Realtek switch OpenWrt supports
build mipsle-softfloat mipsle
build armv7 arm
build arm64 arm64
cd "$out"
sha256sum dragoman-switch-linux-* > SHA256SUMS
ls -l
