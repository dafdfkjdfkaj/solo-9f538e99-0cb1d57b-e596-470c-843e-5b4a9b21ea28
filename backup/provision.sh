#!/bin/sh
# 制备恢复验证（PITR 演练）所需的全部资产：
#   1. 对 PostgreSQL 16 集群做一次物理基础备份（pg_basebackup）；
#   2. 备份之后设置两个命名恢复点，两个点的部署计数不同；
#   3. 在第二个恢复点之后再提交一次更新（即“误写”）；
#   4. 切换 WAL 并等待归档覆盖到最后的 LSN，然后写出清单 manifest.json。
#
# 重复运行是幂等的：清单已存在就直接退出（重置请 docker compose down -v）。
set -eu

BACKUP_DIR=${BACKUP_DIR:-/backup}
ARCHIVE_DIR=${ARCHIVE_DIR:-/walarchive}
BASE_DIR="$BACKUP_DIR/base"
MANIFEST="$BACKUP_DIR/manifest.json"

POINT1=${POINT1_NAME:-before_miswrite_1}
POINT2=${POINT2_NAME:-before_miswrite_2}
COUNT1=${COUNT1:-100}
COUNT2=${COUNT2:-200}
COUNT_AFTER=${COUNT_AFTER:-999}

PGDATABASE=${PGDATABASE:-drill}
PGUSER=${PGUSER:-drill}

if [ -f "$MANIFEST" ]; then
    echo "provision: $MANIFEST 已存在，跳过制备"
    exit 0
fi

echo "provision: 等待数据库就绪..."
until pg_isready -q; do sleep 1; done

echo "provision: 生成物理基础备份 -> $BASE_DIR"
rm -rf "$BASE_DIR"
mkdir -p "$BASE_DIR"
pg_basebackup -D "$BASE_DIR" -Fp -X stream -c fast

echo "provision: 写入部署计数并设置两个命名恢复点"
psql -v ON_ERROR_STOP=1 <<SQL
CREATE TABLE IF NOT EXISTS deploy_count (
    id integer PRIMARY KEY,
    value integer NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO deploy_count (id, value) VALUES (1, 0) ON CONFLICT (id) DO NOTHING;
UPDATE deploy_count SET value = $COUNT1, updated_at = now() WHERE id = 1;
SQL

RP1_LSN=$(psql -Atqc "SELECT pg_create_restore_point('$POINT1')")
echo "provision: 恢复点 $POINT1 @ $RP1_LSN（计数 $COUNT1）"

psql -v ON_ERROR_STOP=1 -c "UPDATE deploy_count SET value = $COUNT2, updated_at = now() WHERE id = 1" >/dev/null
RP2_LSN=$(psql -Atqc "SELECT pg_create_restore_point('$POINT2')")
echo "provision: 恢复点 $POINT2 @ $RP2_LSN（计数 $COUNT2）"

# 第二个恢复点之后再提交一次更新（误写），线上停留在这个值。
psql -v ON_ERROR_STOP=1 -c "UPDATE deploy_count SET value = $COUNT_AFTER, updated_at = now() WHERE id = 1" >/dev/null
echo "provision: 第二个恢复点之后已再提交一次更新（误写，计数 $COUNT_AFTER）"

FINAL_LSN=$(psql -Atqc "SELECT pg_current_wal_lsn()")
FINAL_SEG=$(psql -Atqc "SELECT pg_walfile_name('$FINAL_LSN')")
SEG_SIZE=$(psql -Atqc "SELECT setting FROM pg_settings WHERE name = 'wal_segment_size'")
TIMELINE=$(printf '%d' "0x$(echo "$FINAL_SEG" | cut -c1-8)")
psql -v ON_ERROR_STOP=1 -c "SELECT pg_switch_wal()" >/dev/null

echo "provision: 等待 WAL 归档覆盖到 $FINAL_SEG"
i=0
while [ ! -f "$ARCHIVE_DIR/$FINAL_SEG" ]; do
    i=$((i + 1))
    if [ "$i" -gt 90 ]; then
        echo "provision: 等待归档段 $FINAL_SEG 超时" >&2
        exit 1
    fi
    sleep 1
done

cat > "$MANIFEST" <<JSON
{
  "version": 1,
  "created_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "base_backup": "base",
  "wal_archive": "$ARCHIVE_DIR",
  "wal_segment_size": $SEG_SIZE,
  "timeline": $TIMELINE,
  "database": "$PGDATABASE",
  "user": "$PGUSER",
  "restore_points": [
    {"name": "$POINT1", "lsn": "$RP1_LSN", "expected_count": $COUNT1},
    {"name": "$POINT2", "lsn": "$RP2_LSN", "expected_count": $COUNT2}
  ],
  "post_point_count": $COUNT_AFTER,
  "final_lsn": "$FINAL_LSN",
  "final_segment": "$FINAL_SEG"
}
JSON

# 让 web 容器（非 root）也能读取备份与清单。
chmod -R a+rX "$BACKUP_DIR"

echo "provision: 完成（恢复点 $POINT1=$COUNT1、$POINT2=$COUNT2，误写后线上=$COUNT_AFTER）"
