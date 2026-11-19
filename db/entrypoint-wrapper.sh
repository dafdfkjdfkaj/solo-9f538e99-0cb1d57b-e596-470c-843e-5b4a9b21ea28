#!/bin/sh
# db 服务入口包装：以 root 先把 WAL 归档目录交给 postgres 用户，
# 再交给官方 docker-entrypoint.sh（它会再降权为 postgres 运行）。
set -e

mkdir -p /walarchive
chown postgres:postgres /walarchive

exec docker-entrypoint.sh "$@"
