#!/bin/sh
# Installs IPTV Manager and IPTV Me together on a Linux computer, or updates them.
#
#   curl -fsSL https://raw.githubusercontent.com/dreed47/iptv-manager/master/one-install/install.sh | sh
#
# Everything goes in one folder, ~/iptv. To update later: sh ~/iptv/update.sh
# An update replaces the apps' code. It never touches data/ (logins, channels, favorites) or .env.
# If the new version can't be built or doesn't answer, the old one comes back.
#
# Update now on IPTV Me's page runs this same file with --button, without a person at the keyboard.
# See "The button" below.

set -eu

DIR=${IPTV_DIR:-$HOME/iptv}
MANAGER=https://github.com/dreed47/iptv-manager
ME=https://github.com/dreed47/iptv-me
DOCKER=docker
SPACE_MB=4000
BUTTON=
[ "${1:-}" != --button ] || BUTTON=yes

say() { printf '%s\n' "$@"; }
stop() { finished; printf '\n%s\n' "$1" >&2; tell failed "$1"; exit 1; }

# working <what is happening> [build log]: says it, and keeps a short line moving below it until
# `finished`, so a long wait doesn't look stuck. Without a screen, such as in a log file, nothing moves.
SPINNER=
working() {
    finished
    say "$1"
    [ -t 1 ] || return 0
    spin "${2:-}" </dev/null 2>/dev/null &
    SPINNER=$!
}
finished() {
    [ -n "$SPINNER" ] || return 0
    kill "$SPINNER" 2>/dev/null || true
    wait "$SPINNER" 2>/dev/null || true
    SPINNER=
    printf '\r\033[K'
}
done_now() { finished; say "  Done."; }

spin() {
    trap 'exit 0' TERM
    began=$(date +%s)
    while :; do
        for mark in '|' '/' '-' '\'; do
            took=$(($(date +%s) - began))
            printf '\r\033[K  %s %s%d:%02d' "$mark" "$(bar "$1")" $((took / 60)) $((took % 60))
            sleep 1
        done
    done
}

# Docker's build log numbers each app's steps, as in "[iptv-me 3/8]". No numbers, no bar.
bar() {
    [ -s "$1" ] || return 0
    sed -n 's/^#[0-9]* \[\([^]]*[^0-9 ]\)  *\([0-9]*\)\/\([0-9]*\)\].*/\1 \2 \3/p' "$1" | awk '
        { all[$1] = $3; if ($2 > at[$1]) at[$1] = $2 }
        END {
            for (app in all) { total += all[app]; here += at[app] - 1 }
            if (!total) exit
            full = int(here * 20 / total)
            for (i = 1; i <= 20; i++) line = line (i <= full ? "#" : ".")
            printf "[%s] ", line
        }'
}

# Asks for the password before the moving line starts, which would hide the question.
ask_password() { [ "$(id -u)" = 0 ] || sudo true || stop "The password is needed to go on."; }

# The script itself can arrive on standard input, so answers come from the keyboard.
yes_to() {
    [ "${IPTV_YES:-}$BUTTON" = "" ] || return 0
    printf '%s [y/n] ' "$1"
    { read -r answer </dev/tty; } 2>/dev/null || stop "This needs a person at the keyboard to answer."
    case $answer in [Yy]*) return 0 ;; *) return 1 ;; esac
}

as_admin() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi; }
space_in() { df -Pm "$1" 2>/dev/null | awk 'NR == 2 { print $4 }'; }

get() { curl -fsSL --retry 3 --connect-timeout 15 "$@"; }

check_computer() {
    [ "$(uname -s)" = Linux ] || stop "This works on Linux only for now."
    case $(uname -m) in
        x86_64 | aarch64 | arm64) ;;
        *) stop "This computer's processor ($(uname -m)) is too old for the apps. Use a 64-bit computer." ;;
    esac
    for tool in curl tar; do
        command -v $tool >/dev/null || stop "This needs '$tool'. Install it with your computer's software app, and try again."
    done
    # Only this script writes UPDATE_COMMAND, so its .env marks a folder as ours.
    if [ -e "$DIR" ] && ! grep -qs '^UPDATE_COMMAND=' "$DIR/.env" && [ -n "$(ls -A "$DIR")" ]; then
        stop "The folder $DIR has other files in it. Rename that folder, and try again."
    fi
}

install_docker() {
    [ -z "$BUTTON" ] || stop "Docker can't be found on the computer that hosts the apps."
    say "" "The apps run in Docker, a free program. It isn't on this computer yet."
    yes_to "Install Docker now? This can ask for this computer's password." || stop "Nothing was installed."
    get https://get.docker.com -o "$TMP/get-docker.sh" || stop "Docker's website can't be reached. Check the internet connection, and try again."
    ask_password
    working "Installing Docker. This takes a few minutes."
    as_admin sh "$TMP/get-docker.sh" >"$TMP/docker.log" 2>&1 || {
        finished
        tail -n 5 "$TMP/docker.log" >&2
        stop "Docker's installer doesn't work on this computer. See https://docs.docker.com/engine/install/ and then run this again."
    }
    done_now
}

check_docker() {
    command -v docker >/dev/null || install_docker
    if ! docker info >/dev/null 2>&1; then
        # Either this person may not use Docker without the password, or it isn't running.
        [ "$(id -u)" = 0 ] || DOCKER="sudo docker"
        if ! $DOCKER info >/dev/null 2>&1; then
            as_admin systemctl enable --now docker >/dev/null 2>&1 || true
            $DOCKER info >/dev/null || stop "Docker isn't running. Restart this computer, and try again."
        fi
    fi
    $DOCKER compose version >/dev/null 2>&1 ||
        stop "Docker is missing its Compose part. Install the package 'docker-compose-plugin' or 'docker-compose', and try again."
}

check_space() {
    root=$($DOCKER info -f '{{.DockerRootDir}}' 2>/dev/null) || return 0
    free=$(space_in "$root")
    [ -z "$free" ] || [ "$free" -ge $SPACE_MB ] || stop "The disk is almost full. The apps need $((SPACE_MB / 1000)) GB of free space."
}

# The newest official release's name, from the address that GitHub sends you to.
official() {
    tag=$(get -I -o /dev/null -w '%{url_effective}' "$1/releases/latest") || return 1
    case $tag in */releases/tag/?*) printf '%s\n' "${tag##*/}" ;; *) return 1 ;; esac
}

# The names of the last releases, beta versions too. Only plain version numbers count.
betas() {
    get "https://api.github.com/repos/${1#https://github.com/}/releases?per_page=10" 2>/dev/null |
        grep -o '"tag_name": *"v\{0,1\}[0-9][0-9.]*"' | cut -d '"' -f 4 || true
}

# Get beta versions is a switch on IPTV Me's settings page. No answer means no.
wants_betas() {
    [ -n "$(setting ME_PORT)" ] || return 1
    curl -fs --max-time 5 "http://127.0.0.1:$(setting ME_PORT)/api/settings" 2>/dev/null | grep -q '"beta": *true'
}

# newest <project> <its VERSION file here>: the version to install. Never one older than the version that is
# here, such as after beta versions are turned off: its settings may not fit older code.
newest() {
    found=$(official "$1") || return 1
    case $found in v*) mark=v ;; *) mark= ;; esac
    {
        say "$found"
        [ -z "$BETAS" ] || betas "$1"
        sed -n "s/^[0-9][0-9.]*\$/$mark&/p" "$2" 2>/dev/null || true
    } | sort -V | tail -n 1
}

# fetch <folder> <file that must be in it> <address> [address to try next]
fetch() {
    mkdir -p "$NEW/$1"
    { get "$3" -o "$TMP/$1.tar.gz" 2>/dev/null || get "${4:-$3}" -o "$TMP/$1.tar.gz"; } && tar -xzf "$TMP/$1.tar.gz" -C "$NEW/$1" --strip-components=1 --no-same-owner &&
        [ -f "$NEW/$1/$2" ] || stop "The download didn't work. Nothing has changed. Try again later."
}

# GitHub counts how often a release's own files are downloaded, and nothing about who did it. That number tells
# how many homes a release reaches. Without such a file, the same code comes from GitHub's copy of the project.
download() {
    rm -rf "$NEW"
    BETAS=
    ! wants_betas || BETAS=yes
    if [ -z "${IPTV_MANAGER_TAR:-}" ]; then
        tag=$(newest $MANAGER "$DIR/iptv-manager/VERSION") || stop "GitHub can't be reached. Nothing has changed. Try again later."
        IPTV_MANAGER_TAR=$MANAGER/releases/download/$tag/iptv-manager.tar.gz
        MANAGER_NEXT=$MANAGER/archive/refs/tags/$tag.tar.gz
    fi
    if [ -z "${IPTV_ME_TAR:-}" ]; then
        tag=$(newest $ME "$DIR/iptv-me/server/VERSION") || stop "GitHub can't be reached. Nothing has changed. Try again later."
        IPTV_ME_TAR=$ME/releases/download/$tag/iptv-me-server.tar.gz
        ME_NEXT=$ME/archive/refs/tags/$tag.tar.gz
    fi
    fetch iptv-manager one-install/compose.yml "$IPTV_MANAGER_TAR" "${MANAGER_NEXT:-}"
    fetch iptv-me server/Dockerfile "$IPTV_ME_TAR" "${ME_NEXT:-}"
}

version() { cat "$1" 2>/dev/null || printf none; }

free_port() {
    port=$1
    while busy "$port"; do port=$((port + 1)); done
    printf '%s' "$port"
}
# curl says 7 when nothing answers at that address.
busy() {
    code=0
    curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$1/" || code=$?
    [ $code != 7 ]
}

setting() { sed -n "s/^$1=//p" "$DIR/.env" 2>/dev/null | tail -n 1; }

first_settings() {
    [ -f "$DIR/.env" ] && return 0
    zone=$(readlink -f /etc/localtime 2>/dev/null | sed -n 's#.*/zoneinfo/##p')
    (
        umask 077
        {
            say "# Settings for both apps. After a change, run: sh $DIR/update.sh"
            say "TZ=${zone:-UTC}"
            say "MANAGER_PORT=$(free_port 5005)"
            say "ME_PORT=$(free_port 5110)"
            say "UPDATE_COMMAND=sh $SHOWN/update.sh"
        } >"$DIR/.env"
    )
}

# VPN_DEVICE is written once, so somebody who sets it to /dev/null keeps the VPN off.
allow_vpn() {
    grep -q '^VPN_DEVICE=' "$DIR/.env" || [ ! -c /dev/net/tun ] || set_vpn_device /dev/net/tun
}
set_vpn_device() {
    # The file can lack its last line end after somebody's edit. Writing into it keeps its owner and rights.
    lines=$(grep -v '^VPN_DEVICE=' "$DIR/.env")
    printf '%s\n' "$lines" "VPN_DEVICE=$1" >"$DIR/.env"
}

start_apps() { compose up -d --no-build >"$TMP/up.log" 2>&1; }
# The VPN is an extra: where the computer refuses it, TV works without.
start() {
    start_apps && return 0
    [ "$(setting VPN_DEVICE)" = /dev/net/tun ] || return 1
    set_vpn_device /dev/null
    if start_apps; then
        finished
        say "This computer doesn't allow the built-in VPN, so it's off. Everything else works."
        return 0
    fi
    set_vpn_device /dev/net/tun
    return 1
}

compose() { (cd "$DIR" && $DOCKER compose "$@"); }

install_name() { setting INSTALL_NAME | grep . || say iptv; }

# image <from> <to>: gives both apps' images a second name. "before" is the version that ran until now.
image() {
    for app in iptv-manager iptv-me; do
        $DOCKER image tag "$(install_name)-$app:$1" "$(install_name)-$app:$2" >/dev/null 2>&1 || true
    done
}
forget_before() {
    rm -rf "$OLD"
    for app in iptv-manager iptv-me; do
        $DOCKER image rm "$(install_name)-$app:before" >/dev/null 2>&1 || true
    done
}

# Brings back the old code and images. The parts that are not in .old never moved.
put_back() {
    for part in $PARTS; do
        [ -e "$OLD/$part" ] || continue
        rm -rf "${DIR:?}/$part"
        mv "$OLD/$part" "$DIR/"
    done
    image before latest
    forget_before
}

# The new code goes in, and the old code comes back when it can't be built. The running copy stays up until then.
build() {
    forget_before
    image latest before
    mkdir "$OLD"
    for part in $PARTS; do
        [ ! -e "$DIR/$part" ] || mv "$DIR/$part" "$OLD/"
    done
    mv "$NEW/iptv-manager" "$NEW/iptv-me" "$DIR/"
    cp "$DIR/iptv-manager/one-install/compose.yml" "$DIR/compose.yml"
    cp "$DIR/iptv-manager/one-install/install.sh" "$DIR/update.sh"
    if ! compose build >"$DIR/build.log" 2>&1; then
        finished
        tail -n 5 "$DIR/build.log" >&2
        for part in $PARTS; do rm -rf "${DIR:?}/$part"; done
        put_back
        stop "The apps could not be built, so nothing has changed. The full report is in $DIR/build.log."
    fi
}

wait_for_apps() {
    tries=0
    until curl -fs -o /dev/null --max-time 5 "http://127.0.0.1:$(setting MANAGER_PORT)/" &&
          curl -fs -o /dev/null --max-time 5 "http://127.0.0.1:$(setting ME_PORT)/health"; do
        tries=$((tries + 1))
        [ $tries -lt "${IPTV_TRIES:-60}" ] || return 1
        sleep 2
    done
}

# not_working <what to say when there is no old version to go back to>
not_working() {
    finished
    [ $first = no ] && [ "$before" != "$after" ] || stop "$1"
    say "The new version doesn't work on this computer."
    working "Going back to the version you had."
    put_back
    start && wait_for_apps ||
        stop "The new version doesn't work on this computer, and the old one doesn't answer. Restart the computer, and wait 2 minutes."
    stop "The new version doesn't work on this computer, so you have the old one again. Your settings are the same."
}

somebody_watches() {
    curl -fs --max-time 5 "http://127.0.0.1:$(setting MANAGER_PORT)/api/active_streams" 2>/dev/null | grep -q '"session_id"'
}

# --- The button ---
#
# IPTV Me's page can't update anything itself: it runs in a container without any rights on this computer.
# Its button makes an empty file, button/ask/now. systemd on this computer sees that file and runs this script.
# Nothing ever reads what is in the file, so the page can only ask for the newest published version.
# The answer goes in button/said/state, which the page can read but not change: one word, and a line for people.

ASK=$DIR/button/ask
SAID=$DIR/button/said

answer() { printf '%s\n' "$@" >"$SAID/.state" && mv "$SAID/.state" "$SAID/state"; }
tell() { [ -z "$BUTTON" ] || answer "$@" 2>/dev/null || true; }

pressed() {
    tell working                # first, so the page never sees a moment without either
    rm -rf "$ASK/now"
}

# Says when the script ends without an answer, such as at a restart of the computer.
unanswered() { [ "$(sed -n 1p "$SAID/state" 2>/dev/null)" != working ] || tell failed "The update stopped halfway."; }

button_units() {
    cat >"$TMP/$1.service" <<END
[Unit]
Description=Update IPTV Manager and IPTV Me

[Service]
Type=oneshot
$2
Environment=IPTV_DIR=$DIR
ExecStart=/bin/sh $DIR/update.sh --button
NoNewPrivileges=yes
TimeoutStartSec=3600
END
    cat >"$TMP/$1.path" <<END
[Unit]
Description=Wait for Update now on the page of IPTV Me

[Path]
PathExists=$ASK/now

[Install]
WantedBy=multi-user.target
END
}

same_units() {
    cmp -s "$TMP/$1.service" "$UNITS/$1.service" && cmp -s "$TMP/$1.path" "$UNITS/$1.path" &&
        systemctl is-active --quiet "$1.path"
}

# Without systemd, or with a folder name that its files can't hold, there is no button. The command still works.
add_button() {
    UNITS=/etc/systemd/system
    unit=$(install_name)-update
    person=$(id -un)
    if [ "$(setting UPDATE_BUTTON)" = off ]; then
        rm -f "$SAID/state" || true
        [ ! -e "$UNITS/$unit.path" ] || as_admin systemctl disable --now "$unit.path" >/dev/null 2>&1 || true
        return 0
    fi
    [ -d /run/systemd/system ] || return 0
    case $DIR$person in *[!A-Za-z0-9/._-]*) return 0 ;; esac
    rights="User=$person"
    if [ "$(id -u)" != 0 ]; then
        # Who may use Docker without the password. That group is given to the update only, not to the person.
        group=$(stat -Lc %G /var/run/docker.sock 2>/dev/null) || group=root
        if [ "$group" != root ]; then
            rights="$rights
SupplementaryGroups=$group"
        elif [ "$DOCKER" != docker ]; then
            return 0
        fi
    fi
    button_units "$unit" "$rights"
    if ! same_units "$unit" || [ ! -w "$ASK" ] || [ ! -w "$SAID" ]; then
        say "Adding the Update now button to IPTV Me's page. This can ask for this computer's password."
        as_admin sh -c 'set -e
            chown "$1" "$2" "$3"
            install -m 644 "$4.service" "$4.path" "$5"
            systemctl daemon-reload
            systemctl enable "$6.path"
            systemctl restart "$6.path"' sh "$(id -u):$(id -g)" "$ASK" "$SAID" "$TMP/$unit" "$UNITS" "$unit" >/dev/null 2>"$TMP/button.log" || {
            tail -n 3 "$TMP/button.log" >&2
            say "The button could not be added. To update, run: sh $SHOWN/update.sh"
            return 0
        }
        say "  Done."
    fi
    answer ready
}

home_address() {
    address=$(ip -4 route get 192.0.2.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')
    printf '%s' "${address:-localhost}"
}

main() {
    case $DIR in "$HOME"/*) SHOWN="~${DIR#"$HOME"}" ;; *) SHOWN=$DIR ;; esac
    NEW=$DIR/.new
    OLD=$DIR/.old
    PARTS="iptv-manager iptv-me compose.yml update.sh"
    [ -z "$BUTTON" ] || pressed
    check_computer
    TMP=$(mktemp -d)
    trap 'finished; unanswered; rm -rf "$TMP" ${NEW:+"$NEW"}' EXIT
    trap 'exit 1' INT TERM HUP
    mkdir -p "$DIR"
    if [ -z "${IPTV_HANDED:-}" ] && command -v flock >/dev/null; then
        exec 9>"$DIR/.lock"
        flock -n 9 || {
            NEW=                                    # the other run still needs its download
            stop "An update is running already. Wait until it's done."
        }
    fi
    first=yes
    [ ! -f "$DIR/compose.yml" ] && [ ! -f "$OLD/compose.yml" ] || first=no

    if [ $first = yes ]; then
        say "This installs IPTV Manager and IPTV Me in $DIR."
    fi
    check_docker
    check_space
    first_settings
    mkdir -p "$ASK" "$SAID" 2>/dev/null || true     # Docker makes missing ones too, but for the administrator
    if [ -z "${IPTV_HANDED:-}" ]; then
        [ ! -d "$OLD" ] || put_back                 # an update stopped halfway, such as at a power cut
        working "Getting the newest versions."
        download
        done_now
        # The new version knows best how to install itself. It finds its code in .new, and keeps the lock.
        if [ $first = no ]; then
            rm -rf "$TMP"
            IPTV_HANDED=1 exec sh "$NEW/iptv-manager/one-install/install.sh" "$@"
        fi
    fi
    allow_vpn
    before="$(version "$DIR/iptv-manager/VERSION") $(version "$DIR/iptv-me/server/VERSION")"
    after="$(version "$NEW/iptv-manager/VERSION") $(version "$NEW/iptv-me/server/VERSION")"
    if [ "$before" = "$after" ]; then
        doing="You already have the newest versions. Checking that they run."
    else
        doing="Building the apps. This can take 2 to 10 minutes."
    fi
    if [ $first = no ] && somebody_watches; then
        yes_to "Somebody is watching TV. This can stop the picture for about a minute. Go on?" || {
            stop "Nothing has changed. Run this again when nobody is watching."
        }
    fi
    # Also without a new version: this repairs an install that stopped halfway, and uses a changed .env.
    [ "$DOCKER" = docker ] || ask_password
    rm -f "$DIR/build.log"
    working "$doing" "$DIR/build.log"
    build
    done_now
    [ "$DOCKER" = docker ] || ask_password
    working "Starting the apps."
    start || {
        finished
        tail -n 5 "$TMP/up.log" >&2
        not_working "The apps could not start."
    }
    wait_for_apps ||
        not_working "The apps are installed but don't answer. Restart this computer, and wait 2 minutes. If they still don't answer, run this again."
    done_now
    forget_before
    # Old copies of these two apps only.
    $DOCKER image prune -f --filter "label=com.docker.compose.project=$(install_name)" >/dev/null 2>&1 || true
    if [ -n "$BUTTON" ]; then tell done; else add_button; fi

    say "" "Ready: IPTV Manager ${after% *} and IPTV Me ${after#* }."
    if [ $first = yes ]; then
        say "" "Now open this page in a web browser, on this computer, a phone or a tablet at home:" \
            "" "    http://$(home_address):$(setting MANAGER_PORT)" \
            "" "Leave this computer on. When it is off or asleep, there is no TV." \
            "To update later, run: sh $SHOWN/update.sh"
    fi
}

main "$@"
