#!/usr/bin/env bash
# Provision only into a new owned directory. No sudo, service, system trust or guest setup.
set -euo pipefail

fail() {
  printf 'failed   setup-protected.sh\n  %s\n' "$1" >&2
  exit 2
}

if (($# < 1 || $# > 2)); then
  fail 'usage: setup-protected.sh NEW_TOOL_DIRECTORY [APT_SOURCE_LIST]'
fi
sources=${2:-/etc/apt/sources.list.d/ubuntu.sources}
if [[ ! "$sources" =~ ^/[a-zA-Z0-9_./-]+$ ]] || [[ ! -r "$sources" ]]; then
  fail 'Supply a readable absolute distribution APT source-list file.'
fi
mkdir "$1"
cd "$1"
tools=$PWD

# Refresh signed distribution indexes in this owned root. Runner-image indexes can name
# superseded packages. APT_CONFIG loads first, excluding host update hooks before parsing.
# Keep distribution source/key declarations, but never alter host lists, caches or packages.
mkdir -p apt/lists/partial apt/cache/archives/partial apt/empty
printf '%s\n' \
  "Dir::Etc::Parts \"$tools/apt/empty\";" \
  'Dir::Etc::main "/dev/null";' \
  "Dir::Etc::sourcelist \"$sources\";" \
  "Dir::Etc::sourceparts \"$tools/apt/empty\";" \
  "Dir::State::lists \"$tools/apt/lists\";" \
  "Dir::Cache \"$tools/apt/cache\";" \
  'APT::Update::Error-Mode "any";' > apt.conf
export APT_CONFIG="$tools/apt.conf"
apt-get update

# Extract authenticated packages without installing them or running maintainer/service scripts.
mkdir packages root
cd packages
apt-get download apache2-utils libapr1t64 libaprutil1t64 libcrypt1 \
  libpcre2-dev libpcre2-8-0 zlib1g-dev zlib1g
for package in ./*.deb; do
  dpkg-deb --extract "$package" ../root
done
cd ..
export LD_LIBRARY_PATH="$tools/root/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

curl --fail --location --silent --show-error --max-time 120 \
  https://nginx.org/download/nginx-1.26.3.tar.gz -o nginx.tar.gz
printf '%s  nginx.tar.gz\n' \
  69ee2b237744036e61d24b836668aad3040dda461fe6f570f1787eab570c75aa | sha256sum --check
tar -xzf nginx.tar.gz
cd nginx-1.26.3
# The hosted Ubuntu image supplies the compiler and OpenSSL 3 development inputs.
# PCRE2/zlib headers and libraries come from the authenticated packages above.
# Missing inputs are failures, never skipped qualification or implicit OS installation.
./configure --prefix="$tools/nginx" --with-http_ssl_module --with-http_auth_request_module \
  --with-cc-opt="-I$tools/root/usr/include" \
  --with-ld-opt="-L$tools/root/usr/lib/x86_64-linux-gnu -Wl,-rpath,$tools/root/usr/lib/x86_64-linux-gnu"
make -j2
make install
cd ..

export NGINX_BINARY="$tools/nginx/sbin/nginx"
export HTPASSWD_BINARY="$tools/root/usr/bin/htpasswd"
export OPENSSL_BINARY=/usr/bin/openssl
test "$("$NGINX_BINARY" -v 2>&1)" = 'nginx version: nginx/1.26.3'
[[ "$("$OPENSSL_BINARY" version)" == 'OpenSSL 3.'* ]]
# Verify Apache's extracted tool and its library closure without logging a fixture password.
printf 'provisioning-control\n' | "$HTPASSWD_BINARY" -niB -C 12 control > /dev/null
printf '%s\n' \
  "NGINX_BINARY=$NGINX_BINARY" \
  "HTPASSWD_BINARY=$HTPASSWD_BINARY" \
  "OPENSSL_BINARY=$OPENSSL_BINARY" \
  "LD_LIBRARY_PATH=$LD_LIBRARY_PATH" > tools.env
sha256sum "$NGINX_BINARY" "$HTPASSWD_BINARY" "$OPENSSL_BINARY" > tools-sha256.txt
"$OPENSSL_BINARY" version > openssl-version.txt
