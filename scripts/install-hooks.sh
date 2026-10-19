#!/usr/bin/env bash
cd "$(dirname "$0")/.." && chmod +x .githooks/* && git config core.hooksPath .githooks && echo "hooks installed: core.hooksPath=.githooks"
