#!/bin/sh
# Root-owned forced command for the dedicated GitHub deploy key. No arguments.
set -eu
/usr/bin/curl -q --config /etc/fiscal-dispatcher-deploy/trigger.curl
printf 'EasyPanel deployment requested for fiscal/fiscal-dispatcher\n'
