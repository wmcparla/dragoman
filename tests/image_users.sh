#!/usr/bin/env bash
# The image as people start it, with a simulated EdgeSwitch: the setup command as three users, each followed by the compose.yaml it
# wrote, and the options of the Unraid template, with and without the web page. The unit tests run as a user with a name; these users have none in the image, and
# 0.26.0 could log in to no switch over SSH as one of them. CI runs this (.github/workflows/ci.yml). It needs Docker and sudo:
#
#     tests/image_users.sh dragoman:ci
set -euo pipefail
image=${1:?the image to test}
cd "$(dirname "$0")/.."
work=$(mktemp -d) net=dragoman-users-$$ switch=dragoman-users-switch-$$ unraid=dragoman-users-unraid-$$ web=dragoman-users-web-$$

clean() {
    docker rm -f "$switch" "$unraid" "$web" > /dev/null 2>&1 || true
    for d in "$work"/*/; do (cd "$d" && sudo docker compose down -t 1 > /dev/null 2>&1) || true; done
    docker network rm "$net" > /dev/null 2>&1 || true
    sudo rm -rf -- "${work:?}"
}
trap clean EXIT
fail() { echo "FAILED: $1"; exit 1; }

# read_by <what it is> <command that shows the log> <command that runs something in the container>
read_by() {
    for _ in $(seq 30); do
        if $2 2>&1 | grep -q "UniFi ports 1 to 16 are" && $3 python healthcheck.py > /dev/null 2>&1; then
            [ "$($3 id -u)" != 0 ] || fail "$1: it runs as root"
            echo "ok: $1 (runs as $($3 id -u):$($3 id -g))"
            return
        fi
        sleep 1
    done
    $2 2>&1 | tail -20
    fail "$1: the switch was not read"
}

docker network create "$net" > /dev/null
docker run -d --name "$switch" --network "$net" --sysctl net.ipv4.ip_unprivileged_port_start=0 -v "$PWD/tests:/sim/tests:ro" -w /sim \
    "$image" python -m tests.edgeswitch_sim --listen 0.0.0.0 --port 22 > /dev/null
address=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$switch")
for _ in $(seq 20); do docker logs "$switch" 2>&1 | grep -q "an ES-16-XG on" && break; sleep 1; done

kind=$(docker run --rm "$image" python -c 'import configure; print([s[1] for s in configure.SWITCHES].index("edgeswitch") + 1)')
# compose.yaml names the published image; here that name is the image under test.
docker run --rm "$image" python -c 'import configure, os; v = os.environ["DRAGOMAN_VERSION"]; print(configure.IMAGE + ":" + ("latest" if v == "dev" else v))' > "$work/name"
docker tag "$image" "$(cat "$work/name")"

# The image's own user, one of a Synology, and root, which hands the files to the image's user.
for user in 1000:1000 1026:100 0:0; do
    dir=$work/setup-${user%:*}
    mkdir "$dir"
    sudo chown "$user" "$dir"
    # Its number, address, user, password, no enable password, uplink; a controller that is not there, kept all the same; copy nothing.
    printf '%s\n' "$kind" "$address" reader secret "" 6 "$address" y n |
        docker run --rm -i --network "$net" --user "$user" -v "$dir:/out" "$image" python configure.py > "$work/said" 2>&1 ||
        { cat "$work/said"; fail "setup as $user"; }
    grep -q "^Done:" "$work/said" || { cat "$work/said"; fail "setup as $user did not finish"; }
    if grep -q secret "$work/said"; then fail "setup as $user shows the password"; fi
    # The switch is on this test's network, and compose would make one of its own.
    printf 'networks:\n  default:\n    name: %s\n    external: true\n' "$net" | sudo tee "$dir/compose.override.yaml" > /dev/null
    compose="sudo docker compose --project-directory $dir -f $dir/compose.yaml -f $dir/compose.override.yaml"
    $compose up -d --pull never > /dev/null 2>&1 || fail "compose.yaml of setup as $user does not start"
    read_by "setup as $user" "$compose logs" "$compose exec -T dragoman"
    $compose down -t 1 > /dev/null 2>&1
done

# As Unraid starts it: the template's own options, and its fields as variables, the empty ones too.
options=$(python3 -c 'import xml.etree.ElementTree as t; print(t.parse("unraid/dragoman.xml").findtext("ExtraParams"))')
mkdir "$work/unraid"
sudo chown 99:100 "$work/unraid"
# shellcheck disable=SC2086  # several options
docker run -d --name "$unraid" --network "$net" $options -v "$work/unraid:/state" -e INFORM_URL="http://$address:8080/inform" -e SWITCH_TYPE=edgeswitch \
    -e SWITCH_HOST="$address" -e SWITCH_USER=reader -e SWITCH_PASSWORD=secret -e SWITCH_UPLINK=6 -e DEVICE_MAC= "$image" > /dev/null
read_by "the Unraid template" "docker logs $unraid" "docker exec $unraid"

# The web page, in a container without any setting: it waits for setup, and is healthy.
mkdir "$work/web"
sudo chown 99:100 "$work/web"
# shellcheck disable=SC2086
docker run -d --name "$web" --network "$net" $options -v "$work/web:/state" -e WEB_PORT=8480 "$image" > /dev/null
ok=
for _ in $(seq 20); do
    if docker exec "$web" python healthcheck.py 2> /dev/null | grep -q "waiting for setup" &&
        docker exec "$web" python -c 'import urllib.request as u; assert b"dragoman" in u.urlopen("http://127.0.0.1:8480/").read(); assert b"setup" in u.urlopen("http://127.0.0.1:8480/api/state").read()' 2> /dev/null; then ok=1; break; fi
    sleep 1
done
[ -n "$ok" ] || { docker logs "$web"; fail "the web page"; }
docker stop -t 9 "$web" > /dev/null
[ "$(docker inspect -f '{{.State.ExitCode}}' "$web")" = 0 ] || fail "the web page does not stop when told"
echo "ok: the web page"

# The simulated switch prints every command that changes it.
[ "$(docker logs "$switch" 2>&1 | grep -vc "an ES-16-XG on")" = 0 ] || { docker logs "$switch"; fail "something was changed on the switch"; }
echo "all users can use the image"
