#!/bin/sh
# Publishes the version in VERSION on GitHub. For the owner of the project only. Run the tests first.
# Usage: ./release.sh            check, and pack the code. Nothing leaves this computer.
#        ./release.sh --beta     put it on GitHub as a pre-release. Only a home with IPTV Me's switch
#                                Get beta versions on, or UPDATE_BETA=on in .env, is told. Push the commit to the branch beta first, not to master: people get master.
#        ./release.sh --official make the beta of this version official: everybody is told about the same file.
#                                Push the commit to master first.
#        ./release.sh --publish  make it official at once.
set -eu
cd "$(dirname "$0")"

case "${1:-}" in
    "") publish= ;;
    --beta) publish=beta ;;
    --publish) publish=master ;;
    --official) publish=official ;;
    *) echo "Usage: ./release.sh [--beta | --official | --publish]" >&2; exit 2 ;;
esac

version=$(cat VERSION)

if [ "$publish" = official ]; then
    [ "$(gh release view "$version" --json isPrerelease --jq .isPrerelease)" = true ] || { echo "$version is not a beta." >&2; exit 1; }
    git fetch -q origin master "refs/tags/$version:refs/tags/$version"
    git merge-base --is-ancestor "$version" origin/master || { echo "Push $version to master first." >&2; exit 1; }
    gh release edit "$version" --prerelease=false --latest
    exit
fi

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

# What changed: the newest entry of the changelog, without its heading.
awk '/^## / { if (++n == 2) exit; next } n == 1' CHANGELOG.md | sed '/./,$!d' > "$out/notes.md"
[ "$(sed -n 's/^## //p' CHANGELOG.md | head -1)" = "$version" ] || { echo "CHANGELOG.md doesn't start with $version." >&2; exit 1; }
[ -s "$out/notes.md" ] || { echo "CHANGELOG.md has no notes for $version." >&2; exit 1; }

# The code, for one-install/install.sh. GitHub counts downloads of a release's own files.
git archive --format=tar.gz --prefix=iptv-manager/ -o "$out/iptv-manager.tar.gz" HEAD

if [ -z "$publish" ]; then
    echo "Version $version is ready. Not published. What changed:"
    cat "$out/notes.md"
    exit
fi

[ -z "$(git status --porcelain)" ] || { echo "Commit your changes first." >&2; exit 1; }
git fetch -q origin "$publish"
[ "$(git rev-parse HEAD)" = "$(git rev-parse FETCH_HEAD)" ] || { echo "Push to $publish first." >&2; exit 1; }
if gh release view "$version" >/dev/null 2>&1; then echo "$version is already published." >&2; exit 1; fi
if [ "$publish" = beta ]; then kind=--prerelease; else kind=--latest; fi
gh release create "$version" "$out/iptv-manager.tar.gz" "$kind" --target "$(git rev-parse HEAD)" --title "IPTV Manager $version" --notes-file "$out/notes.md"
