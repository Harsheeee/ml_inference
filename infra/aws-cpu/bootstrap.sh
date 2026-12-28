#!/bin/bash
set -eu
trap 'systemctl poweroff' EXIT
systemd-run --on-active=9m /usr/bin/systemctl poweroff
export DEBIAN_FRONTEND=noninteractive
apt-get -qq update
apt-get -qq install -y --no-install-recommends python3-venv
install -d -o ubuntu -g ubuntu -m 700 /opt/inference
cd /opt/inference
runuser -u ubuntu -- python3 -m venv venv
echo '__ARCHIVE__' | base64 -d > bundle.zip
runuser -u ubuntu -- venv/bin/python -m zipfile -e bundle.zip .
runuser -u ubuntu -- venv/bin/python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
printf '%s\n' '__TICKET__' | runuser -u ubuntu -- env CONTROL_URL=__ORIGIN__ venv/bin/python -m worker.enroll
