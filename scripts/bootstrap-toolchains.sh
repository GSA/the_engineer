#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if [[ "$(uname -s)/$(uname -m)" != Linux/x86_64 ]]; then
    echo "This initial toolchain bootstrap supports Linux x86_64 only." >&2
    exit 1
fi
for tool in curl tar sha256sum npm; do
    command -v "$tool" >/dev/null || {
        echo "Required prerequisite is missing: $tool" >&2
        exit 1
    }
done

# Every version and checksum comes from scripts/toolchain.env.
set -a
. scripts/toolchain.env
set +a

# fetch_verified URL SHA256 DEST: download, verify, then move into place; a bad download leaves nothing.
fetch_verified() {
    local url=$1 sha=$2 dest=$3
    curl --fail --location --silent --show-error --max-time 180 "$url" -o "$dest.part"
    if ! printf '%s  %s\n' "$sha" "$dest.part" | sha256sum --check --quiet; then
        rm -f "$dest.part"
        echo "Checksum mismatch for $url" >&2
        exit 1
    fi
    mv "$dest.part" "$dest"
}

mkdir -p .local/downloads .local/tools
gh_version=$GH_VERSION
gh_binary=".local/tools/gh-$gh_version/bin/gh"
if [[ ! -x "$gh_binary" ]]; then
    archive=".local/downloads/gh_${gh_version}_linux_amd64.tar.gz"
    fetch_verified "https://github.com/cli/cli/releases/download/v$gh_version/gh_${gh_version}_linux_amd64.tar.gz" \
        "$GH_SHA256" "$archive"
    mkdir -p ".local/tools/gh-$gh_version"
    tar -xzf "$archive" -C ".local/tools/gh-$gh_version" --strip-components=1
fi
if [[ "$("$gh_binary" --version)" != "gh version $gh_version "* ]]; then
    echo "GitHub CLI version mismatch in $gh_binary." >&2
    exit 1
fi

jq_version=$JQ_VERSION
jq_binary=".local/tools/jq-$jq_version/bin/jq"
if [[ ! -x "$jq_binary" ]]; then
    archive=".local/downloads/jq_${jq_version}_linux_amd64"
    fetch_verified "https://github.com/jqlang/jq/releases/download/jq-$jq_version/jq-linux-amd64" \
        "$JQ_SHA256" "$archive"
    mkdir -p ".local/tools/jq-$jq_version/bin"
    cp "$archive" "$jq_binary"
    chmod 755 "$jq_binary"
fi
if [[ "$("$jq_binary" --version)" != "jq-$jq_version" ]]; then
    echo "jq version mismatch in $jq_binary." >&2
    exit 1
fi

# RTK (Apache-2.0 "rtk-oss" edition, hook core and command filters only). Never
# bundle the mixed-license "rtk-<target>" or the "rtk-proxy-<target>" assets.
rtk_version=$RTK_VERSION
rtk_binary=".local/tools/rtk-$rtk_version/bin/rtk"
if [[ ! -x "$rtk_binary" ]]; then
    archive=".local/downloads/rtk-oss-${rtk_version}-x86_64-unknown-linux-musl.tar.gz"
    fetch_verified "https://github.com/rtk-ai/rtk/releases/download/v$rtk_version/rtk-oss-x86_64-unknown-linux-musl.tar.gz" \
        "$RTK_SHA256" "$archive"
    rtk_stage="$(mktemp -d ".local/tools/.rtk-stage.XXXXXX")"
    tar -xzf "$archive" -C "$rtk_stage" rtk LICENSE
    if ! grep -q "Apache License" "$rtk_stage/LICENSE"; then
        rm -rf "$rtk_stage"
        echo "rtk-oss archive does not carry the Apache-2.0 license." >&2
        exit 1
    fi
    mkdir -p ".local/tools/rtk-$rtk_version/bin"
    mv "$rtk_stage/LICENSE" ".local/tools/rtk-$rtk_version/LICENSE"
    mv "$rtk_stage/rtk" "$rtk_binary"
    rm -rf "$rtk_stage"
    chmod 755 "$rtk_binary"
fi
if [[ "$(RTK_TELEMETRY_DISABLED=1 "$rtk_binary" --version)" != "rtk $rtk_version" ]]; then
    echo "rtk version mismatch in $rtk_binary." >&2
    exit 1
fi

# ruff: repositories such as the_librarian gate CI on `ruff check`. Pi runs the
# same check before `git push` (forge-workspace/ruff-gate.ts), so a lint error is
# fixed locally rather than discovered in a failed CI run.
ruff_version=$RUFF_VERSION
ruff_binary=".local/tools/ruff-$ruff_version/bin/ruff"
if [[ ! -x "$ruff_binary" ]]; then
    archive=".local/downloads/ruff-${ruff_version}-x86_64-unknown-linux-musl.tar.gz"
    fetch_verified "https://github.com/astral-sh/ruff/releases/download/$ruff_version/ruff-x86_64-unknown-linux-musl.tar.gz" \
        "$RUFF_SHA256" "$archive"
    mkdir -p ".local/tools/ruff-$ruff_version/bin"
    tar -xzf "$archive" -C ".local/tools/ruff-$ruff_version/bin" --strip-components=1 \
        ruff-x86_64-unknown-linux-musl/ruff
    chmod 755 "$ruff_binary"
fi
if [[ "$("$ruff_binary" --version)" != "ruff $ruff_version" ]]; then
    echo "ruff version mismatch in $ruff_binary." >&2
    exit 1
fi

export npm_config_cache="$PWD/.local/cache/npm"
go_root=".local/tools/go-$GO_VERSION"
mkdir -p "$go_root"
if [[ ! -x "$go_root/bin/go" ]]; then
    archive=".local/downloads/go$GO_VERSION.linux-amd64.tar.gz"
    fetch_verified "https://go.dev/dl/go$GO_VERSION.linux-amd64.tar.gz" "$GO_SHA256" "$archive"
    tar -xzf "$archive" -C "$go_root" --strip-components=1
fi
if [[ "$("$go_root/bin/go" version)" != "go version go$GO_VERSION linux/amd64" ]]; then
    echo "Go version mismatch in $go_root." >&2
    exit 1
fi

for bun_version in "$BUN_VERSION" "$AGENTSVIEW_BUN_VERSION"; do
    binary=".local/tools/bun-$bun_version/node_modules/@oven/bun-linux-x64/bin/bun"
    if [[ ! -x "$binary" ]]; then
        npm install --prefix ".local/tools/bun-$bun_version" --ignore-scripts \
            --no-audit --no-fund --save-exact "@oven/bun-linux-x64@$bun_version"
    fi
    if [[ "$("$binary" --version)" != "$bun_version" ]]; then
        echo "Bun version mismatch in $binary" >&2
        exit 1
    fi
done
