#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Run a command inside eldr-sandbox (provision or locked mode; port 2240 on the host loopback).
exec ssh -i "$HOME/.ssh/eldr_sandbox_ed25519" -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$HOME/.ssh/known_hosts_eldr_sandbox" -o ConnectTimeout=10 -o ServerAliveInterval=15 -p 2240 eldr@127.0.0.1 "$@"
