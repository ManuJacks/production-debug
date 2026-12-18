#!/bin/sh
# Build the bundled Go tools from source, for the image's Dockerfile.
#
# Their upstream release binaries were built with old Go toolchains and old
# dependencies: v0.5.2's image had 22 critical and 569 high fixed
# vulnerabilities, nearly all in these tools (trivy 0.68.1, 2026-12-18). The
# latest releases still carried them. Building each tagged source with the
# current Go and the patched dependency versions below removes them.
#
# Each tag is checked against its expected commit, so a moved tag fails the
# build. Go module downloads are checked against sum.golang.org as usual.
#
# kubectl is built from its published modules (k8s.io/kubectl and friends at
# the matching v0.x tag) with upstream's own main package, copied below: the
# kubernetes repository is too large to clone for one binary.
#
# Runs on the build platform and cross-compiles for TARGETARCH (no QEMU).
set -eu

: "${TARGETARCH:?TARGETARCH is not set}"
OUT=/opt/bins
mkdir -p "$OUT"
export CGO_ENABLED=0 GOOS=linux GOARCH="$TARGETARCH" GOFLAGS=-trimpath

# Fixed versions of dependencies the tools' own go.mod files pin with known
# vulnerabilities. Raised only in tools that use the module.
PATCHED="
golang.org/x/net@v0.65.0
golang.org/x/text@v0.45.0
golang.org/x/crypto@v0.62.0
golang.org/x/oauth2@v0.38.0
golang.org/x/mod@v0.44.0
google.golang.org/grpc@v1.86.0
github.com/go-jose/go-jose/v4@v4.1.9
github.com/sirupsen/logrus@v1.10.2
github.com/golang-jwt/jwt/v4@v4.5.2
"

# fetch <github repo> <tag> <expected commit>
fetch() {
    src="/tmp/src/$(basename "$1")"
    rm -rf "$src"
    git -c advice.detachedHead=false clone -q --depth 1 --branch "$2" "https://github.com/$1" "$src"
    commit="$(git -C "$src" rev-parse HEAD)"
    [ "$commit" = "$3" ] || { echo "$1 $2 is $commit, expected $3" >&2; exit 1; }
    cd "$src"
}

patch_deps() {
    for mod in $PATCHED; do
        if go list -m "${mod%@*}" >/dev/null 2>&1; then
            go get "$mod"
        fi
    done
    go mod tidy
}

# build <binary> <package> [ldflags]
build() {
    go build -ldflags "-s -w ${3:-}" -o "$OUT/$1" "$2"
    echo "built $1 for $GOARCH"
}

# kubectl: cmd/kubectl/kubectl.go from kubernetes v1.37.4 (Apache-2.0).
src=/tmp/src/kubectl
rm -rf "$src"; mkdir -p "$src"; cd "$src"
cat > main.go <<'GO'
package main

import (
	"os"

	"k8s.io/component-base/cli"
	"k8s.io/component-base/logs"
	"k8s.io/kubectl/pkg/cmd"
	"k8s.io/kubectl/pkg/cmd/util"

	// Import to initialize client auth plugins.
	_ "k8s.io/client-go/plugin/pkg/client/auth"
)

func main() {
	logs.GlogSetter(cmd.GetLogVerbosity(os.Args)) // nolint:errcheck
	command := cmd.NewDefaultKubectlCommand()
	if err := cli.RunNoErrOutput(command); err != nil {
		util.CheckErr(err)
	}
}
GO
go mod init production-debug/kubectl >/dev/null 2>&1
staging="v0.${KUBECTL_VER#v1.}"
go get "k8s.io/kubectl@$staging" "k8s.io/component-base@$staging" "k8s.io/client-go@$staging"
patch_deps
minor="${KUBECTL_VER#v1.}"; minor="${minor%%.*}"
vflags=""
for pkg in k8s.io/client-go/pkg/version k8s.io/component-base/version; do
    vflags="$vflags -X $pkg.gitVersion=$KUBECTL_VER -X $pkg.gitMajor=1 -X $pkg.gitMinor=$minor -X $pkg.gitTreeState=clean"
done
build kubectl . "$vflags"

fetch helm/helm "$HELM_VER" 408a02119ceab973b89c93f17bd2b00400dc9ae5
patch_deps
build helm ./cmd/helm "-X helm.sh/helm/v3/internal/version.version=$HELM_VER"

fetch derailed/k9s "$K9S_VER" 04f008ac9822ce10cac1483a45e372ae75a6208d
patch_deps
build k9s . "-X github.com/derailed/k9s/cmd.version=$K9S_VER"

fetch stern/stern "$STERN_VER" 37fcd4cfc29f61dcd1cdfdb68de8a75e8b33c5fe
patch_deps
build stern . "-X github.com/stern/stern/cmd.version=${STERN_VER#v}"

fetch ahmetb/kubectx "$KUBECTX_VER" 7605ca50c42eab0937bd3d4de825e0bcd120ba1f
patch_deps
build kubectx ./cmd/kubectx
build kubens ./cmd/kubens

# kubectl-neat pins every k8s.io module to 1.30.2 with replace directives;
# 1.30.14 is the last patch of that line and fixes its two findings.
fetch itaysk/kubectl-neat "$NEAT_VER" b6e10595aa3f3e3f9ebd762253bbe8840612f938
sed -i 's/ v0\.30\.2$/ v0.30.14/; s/ v1\.30\.2$/ v1.30.14/' go.mod
patch_deps
build kubectl-neat .

fetch ahmetb/kubectl-tree "$TREE_VER" 07c5f1241c0af99171cd3d3ff5ec0f109f37058f
patch_deps
build kubectl-tree ./cmd/kubectl-tree

fetch fullstorydev/grpcurl "$GRPCURL_VER" cf21d4aca5e9b69c06ecfa42d78e9fb942b980e8
patch_deps
build grpcurl ./cmd/grpcurl "-X main.version=$GRPCURL_VER"

fetch rs/curlie "$CURLIE_VER" 56211bad5a53e7cbd64217ef87951de4c6e8b570
patch_deps
build curlie .
