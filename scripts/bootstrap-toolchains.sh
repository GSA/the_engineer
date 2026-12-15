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

mkdir -p .local/downloads .local/tools
gh_version=2.102.0
gh_binary=".local/tools/gh-$gh_version/bin/gh"
if [[ ! -x "$gh_binary" ]]; then
    archive=".local/downloads/gh_${gh_version}_linux_amd64.tar.gz"
    curl --fail --location --silent --show-error --max-time 180 \
        "https://github.com/cli/cli/releases/download/v$gh_version/gh_${gh_version}_linux_amd64.tar.gz" \
        -o "$archive"
    printf '%s\n' \
        "bb766f710eef8ede859c18578c72c327597cd4c8a85b06001b1f3843c6019386  $archive" \
        | sha256sum --check
    mkdir -p ".local/tools/gh-$gh_version"
    tar -xzf "$archive" -C ".local/tools/gh-$gh_version" --strip-components=1
fi
if [[ "$("$gh_binary" --version)" != "gh version $gh_version "* ]]; then
    echo "GitHub CLI version mismatch in $gh_binary." >&2
    exit 1
fi

jq_version=1.7.1
jq_binary=".local/tools/jq-$jq_version/bin/jq"
if [[ ! -x "$jq_binary" ]]; then
    archive=".local/downloads/jq_${jq_version}_linux_amd64"
    curl --fail --location --silent --show-error --max-time 180 \
        "https://github.com/jqlang/jq/releases/download/jq-$jq_version/jq-linux-amd64" \
        -o "$archive"
    printf '%s\n' \
        "5942c9b0934e510ee61eb3e30273f1b3fe2590df93933a93d7c58b81d19c8ff5  $archive" \
        | sha256sum --check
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
rtk_version=1.3.0
rtk_binary=".local/tools/rtk-$rtk_version/bin/rtk"
if [[ ! -x "$rtk_binary" ]]; then
    archive=".local/downloads/rtk-oss-${rtk_version}-x86_64-unknown-linux-musl.tar.gz"
    curl --fail --location --silent --show-error --max-time 180 \
        "https://github.com/rtk-ai/rtk/releases/download/v$rtk_version/rtk-oss-x86_64-unknown-linux-musl.tar.gz" \
        -o "$archive"
    printf '%s\n' \
        "e24a74d05cc66fe7e4eaa31421198314bbb68ad434570141808c58ee2bf4035a  $archive" \
        | sha256sum --check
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
# fixed locally rather than discovered in a failed CI run. Keep the version in
# step with the repositories' `required-version`.
ruff_version=0.17.5
ruff_binary=".local/tools/ruff-$ruff_version/bin/ruff"
if [[ ! -x "$ruff_binary" ]]; then
    archive=".local/downloads/ruff-${ruff_version}-x86_64-unknown-linux-musl.tar.gz"
    curl --fail --location --silent --show-error --max-time 180 \
        "https://github.com/astral-sh/ruff/releases/download/$ruff_version/ruff-x86_64-unknown-linux-musl.tar.gz" \
        -o "$archive"
    printf '%s\n' \
        "dc94b7e225b8910fb6f55298ada32d00e356dbd195a5ffb647847f388cb54f84  $archive" \
        | sha256sum --check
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
mkdir -p .local/downloads .local/tools/go-1.27.4
if [[ ! -x .local/tools/go-1.27.4/bin/go ]]; then
    curl --fail --location --silent --show-error --max-time 180 \
        https://go.dev/dl/go1.27.4.linux-amd64.tar.gz \
        -o .local/downloads/go1.27.4.linux-amd64.tar.gz
    printf '%s\n' \
        '7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840  .local/downloads/go1.27.4.linux-amd64.tar.gz' \
        | sha256sum --check
    tar -xzf .local/downloads/go1.27.4.linux-amd64.tar.gz \
        -C .local/tools/go-1.27.4 --strip-components=1
fi
if [[ "$(.local/tools/go-1.27.4/bin/go version)" != "go version go1.27.4 linux/amd64" ]]; then
    echo "Go version mismatch in .local/tools/go-1.27.4." >&2
    exit 1
fi

for version in 1.3.14 1.4.4; do
    binary=".local/tools/bun-$version/node_modules/@oven/bun-linux-x64/bin/bun"
    if [[ ! -x "$binary" ]]; then
        npm install --prefix ".local/tools/bun-$version" --ignore-scripts \
            --no-audit --no-fund --save-exact "@oven/bun-linux-x64@$version"
    fi
    if [[ "$("$binary" --version)" != "$version" ]]; then
        echo "Bun version mismatch in $binary" >&2
        exit 1
    fi
done
