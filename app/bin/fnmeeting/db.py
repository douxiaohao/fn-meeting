"""SQLite 连接与建表、KV 配置存取。"""

from __future__ import annotations

import sqlite3

from .config import DB_PATH
from .textutil import fix_mojibake


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meetings (
                id          TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                project     TEXT NOT NULL DEFAULT '',
                level       TEXT NOT NULL DEFAULT '',
                created_at  INTEGER NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                audio_file  TEXT NOT NULL DEFAULT '',
                transcript  TEXT DEFAULT '',
                report      TEXT DEFAULT '',
                error       TEXT DEFAULT '',
                owner_uid   TEXT NOT NULL DEFAULT '',
                owner_name  TEXT NOT NULL DEFAULT '',
                speaker_map TEXT NOT NULL DEFAULT '{}',
                live_text   TEXT NOT NULL DEFAULT '',
                duration    INTEGER NOT NULL DEFAULT 0,
                spk_auto    TEXT NOT NULL DEFAULT '{}',
                source      TEXT NOT NULL DEFAULT '',
                source_ref  TEXT NOT NULL DEFAULT '',
                todos       TEXT NOT NULL DEFAULT '[]',
                parties     TEXT NOT NULL DEFAULT ''
            )
        """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(meetings)")}
        for col, ddl in (
            ("owner_uid", "TEXT NOT NULL DEFAULT ''"),
            ("owner_name", "TEXT NOT NULL DEFAULT ''"),
            ("speaker_map", "TEXT NOT NULL DEFAULT '{}'"),
            ("live_text", "TEXT NOT NULL DEFAULT ''"),
            ("duration", "INTEGER NOT NULL DEFAULT 0"),
            ("spk_auto", "TEXT NOT NULL DEFAULT '{}'"),
            ("vp_debug", "TEXT NOT NULL DEFAULT ''"),
            # 1.6.0：腾讯会议同步进来的会议，report 是元宝纪要，待办单独存一份
            ("source", "TEXT NOT NULL DEFAULT ''"),
            ("source_ref", "TEXT NOT NULL DEFAULT ''"),
            ("todos", "TEXT NOT NULL DEFAULT '[]'"),
            ("parties", "TEXT NOT NULL DEFAULT ''"),
            # 1.10.0：人工校对留痕。纪要 / 逐字稿被改过之后打个时间戳，
            # 界面上标「已人工修改」，也能看出这份纪要不是 AI 原样产出的。
            ("report_edited_at", "INTEGER NOT NULL DEFAULT 0"),
            ("transcript_edited_at", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE meetings ADD COLUMN {col} {ddl}")
        # 1.7.0：来源标识落实体值。1.6.x 之前的录音记录 source 是空串，
        # 语义上就是「本系统录音」，一次性补上，前端就不用到处兼容空值。
        conn.execute("UPDATE meetings SET source='record' WHERE TRIM(source)=''")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS speakers (
                project    TEXT NOT NULL DEFAULT '',
                name       TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                enrolled_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (project, name)
            )
        """)
        scols = {r[1] for r in conn.execute("PRAGMA table_info(speakers)")}
        if "enrolled_at" not in scols:
            conn.execute("ALTER TABLE speakers ADD COLUMN enrolled_at INTEGER NOT NULL DEFAULT 0")
        if "voiceprint_id" not in scols:
            conn.execute("ALTER TABLE speakers ADD COLUMN voiceprint_id TEXT NOT NULL DEFAULT ''")
        # 声纹库按「登录用户」存；1.8.0 起一个人可以有多份模版（同名多行）：
        # 腾讯云的 SpeakerNick 允许重复，一个 group 最多 20 个说话人 ID，
        # 同名的多份模版会一起参与 1:N 检索，取最高分，所以多段不同场景的样本能提高召回。
        # speakers 表保留作 1.5.0 之前的迁移来源，不再写入。
        _vp_cols = {r[1] for r in conn.execute("PRAGMA table_info(voiceprints)")}
        if _vp_cols and "id" not in _vp_cols:
            # 旧库：主键是 (owner_uid, name)，一人只能一份。整表搬到新结构，数据原样保留。
            # 上次迁移如果中断过，先清掉残留的 voiceprints_v1，避免 RENAME 撞名。
            conn.execute("DROP TABLE IF EXISTS voiceprints_v1")
            conn.execute("ALTER TABLE voiceprints RENAME TO voiceprints_v1")
            conn.execute("""
                CREATE TABLE voiceprints (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_uid      TEXT NOT NULL DEFAULT '',
                    name           TEXT NOT NULL,
                    project        TEXT NOT NULL DEFAULT '',
                    group_id       TEXT NOT NULL DEFAULT '',
                    voiceprint_id  TEXT NOT NULL DEFAULT '',
                    meeting_id     TEXT NOT NULL DEFAULT '',
                    seconds        REAL NOT NULL DEFAULT 0,
                    updated_at     INTEGER NOT NULL DEFAULT 0,
                    enrolled_at    INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                INSERT INTO voiceprints
                    (owner_uid, name, project, group_id, voiceprint_id, meeting_id,
                     seconds, updated_at, enrolled_at)
                SELECT owner_uid, name, project, group_id, voiceprint_id, '',
                       0, updated_at, enrolled_at FROM voiceprints_v1
            """)
            n_old = conn.execute("SELECT COUNT(*) FROM voiceprints_v1").fetchone()[0]
            n_new = conn.execute("SELECT COUNT(*) FROM voiceprints").fetchone()[0]
            if n_new != n_old:
                raise RuntimeError("voiceprints 迁移行数不一致：%s -> %s" % (n_old, n_new))
            # 旧表不删，改名留作回滚点（想恢复就把它整表搬回来），只占几百字节
            conn.execute("ALTER TABLE voiceprints_v1 RENAME TO voiceprints_bak_17x")
            print(f"[db] voiceprints 升级为多模版结构（{n_new} 行）", flush=True)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS voiceprints (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_uid      TEXT NOT NULL DEFAULT '',
                name           TEXT NOT NULL,
                project        TEXT NOT NULL DEFAULT '',
                group_id       TEXT NOT NULL DEFAULT '',
                voiceprint_id  TEXT NOT NULL DEFAULT '',
                meeting_id     TEXT NOT NULL DEFAULT '',
                seconds        REAL NOT NULL DEFAULT 0,
                updated_at     INTEGER NOT NULL DEFAULT 0,
                enrolled_at    INTEGER NOT NULL DEFAULT 0,
                provider       TEXT NOT NULL DEFAULT 'tencent',
                embedding      BLOB,
                preset         INTEGER NOT NULL DEFAULT 0
            )
        """)
        # 1.11.5：声纹多一个「本地」来源。老库补 provider/embedding 两列，
        # 已有行默认算腾讯云；本地模版的向量（float32）存 embedding。
        # 1.16.0：preset=1 表示这是管理员「新增」的预设姓名（没有声纹模版，仅登记姓名），
        # 会议详情里选中它时会正式注册一份模版；与自动补的占位行区分开，删除最后一份模版时保留预设。
        _vp_cols2 = {r[1] for r in conn.execute("PRAGMA table_info(voiceprints)")}
        if "provider" not in _vp_cols2:
            conn.execute("ALTER TABLE voiceprints ADD COLUMN provider TEXT NOT NULL DEFAULT 'tencent'")
        if "embedding" not in _vp_cols2:
            conn.execute("ALTER TABLE voiceprints ADD COLUMN embedding BLOB")
        if "preset" not in _vp_cols2:
            conn.execute("ALTER TABLE voiceprints ADD COLUMN preset INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vp_name ON voiceprints(owner_uid, name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vp_meeting ON voiceprints(meeting_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_vp_vpid"
                     " ON voiceprints(owner_uid, voiceprint_id) WHERE voiceprint_id<>''")
        # 1.9.0：每次「自动认出」留一条痕迹（哪场会、哪个说话人、命中哪份模版、多少分）。
        # 声纹库的「最后会议」和「会议追溯」都靠它；只记自动命中，手动命名没有相似度可记。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vp_matches (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_uid      TEXT NOT NULL DEFAULT '',
                meeting_id     TEXT NOT NULL DEFAULT '',
                spk            TEXT NOT NULL DEFAULT '',
                name           TEXT NOT NULL DEFAULT '',
                voiceprint_id  TEXT NOT NULL DEFAULT '',
                score          REAL NOT NULL DEFAULT 0,
                ts             INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vpm_name"
                     " ON vp_matches(owner_uid, name, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vpm_vpid"
                     " ON vp_matches(voiceprint_id, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vpm_meeting ON vp_matches(meeting_id)")
        conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL DEFAULT '')")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_owner ON meetings(owner_uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_created ON meetings(created_at)")
        # AI 调用流水：录音识别 / 声纹 / 大模型纪要，每次真实调用一条
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_calls (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                ts         INTEGER NOT NULL,
                kind       TEXT NOT NULL DEFAULT '',
                action     TEXT NOT NULL DEFAULT '',
                provider   TEXT NOT NULL DEFAULT '',
                model      TEXT NOT NULL DEFAULT '',
                meeting_id TEXT NOT NULL DEFAULT '',
                title      TEXT NOT NULL DEFAULT '',
                owner_uid  TEXT NOT NULL DEFAULT '',
                ok         INTEGER NOT NULL DEFAULT 1,
                ms         INTEGER NOT NULL DEFAULT 0,
                amount     REAL NOT NULL DEFAULT 0,
                unit       TEXT NOT NULL DEFAULT '',
                in_tokens  INTEGER NOT NULL DEFAULT 0,
                out_tokens INTEGER NOT NULL DEFAULT 0,
                cost       REAL NOT NULL DEFAULT 0,
                credit     REAL NOT NULL DEFAULT 0,
                detail     TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_ts ON ai_calls(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_kind ON ai_calls(kind, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_meeting ON ai_calls(meeting_id)")
        # 1.18.0：WorkBuddy 云端返回的本次扣除积分（usage.credit），与人民币费用分列记录
        _ai_cols = {r[1] for r in conn.execute("PRAGMA table_info(ai_calls)")}
        if "credit" not in _ai_cols:
            conn.execute("ALTER TABLE ai_calls ADD COLUMN credit REAL NOT NULL DEFAULT 0")
        # 腾讯会议同步台账：以「纪要 ID + 会议号」为幂等键，避免重复入库；
        # 1.16.5 起按用户隔离（owner_uid），同一场会议不同用户各自入库互不影响。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tmeet_sync (
                sync_key     TEXT PRIMARY KEY,
                meeting_code TEXT NOT NULL DEFAULT '',
                minute_id    TEXT NOT NULL DEFAULT '',
                subject      TEXT NOT NULL DEFAULT '',
                start_ts     INTEGER NOT NULL DEFAULT 0,
                local_id     TEXT NOT NULL DEFAULT '',
                status       TEXT NOT NULL DEFAULT '',
                error        TEXT NOT NULL DEFAULT '',
                synced_at    INTEGER NOT NULL DEFAULT 0,
                owner_uid    TEXT NOT NULL DEFAULT ''
            )
        """)
        _ts_cols = {r[1] for r in conn.execute("PRAGMA table_info(tmeet_sync)")}
        if "owner_uid" not in _ts_cols:
            conn.execute("ALTER TABLE tmeet_sync ADD COLUMN owner_uid TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tmeet_start ON tmeet_sync(start_ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tmeet_owner ON tmeet_sync(owner_uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meeting_source ON meetings(source)")
        # 1.19.0：外部账号密码登录（账号管理）
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auth_accounts (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                username             TEXT NOT NULL COLLATE NOCASE UNIQUE,
                display_name         TEXT NOT NULL DEFAULT '',
                password_hash        TEXT NOT NULL DEFAULT '',
                is_admin             INTEGER NOT NULL DEFAULT 0,
                linked_uid           TEXT NOT NULL DEFAULT '',
                enabled              INTEGER NOT NULL DEFAULT 1,
                must_change_password INTEGER NOT NULL DEFAULT 0,
                failed_count         INTEGER NOT NULL DEFAULT 0,
                locked_until         INTEGER NOT NULL DEFAULT 0,
                created_at           INTEGER NOT NULL DEFAULT 0,
                updated_at           INTEGER NOT NULL DEFAULT 0,
                created_by           TEXT NOT NULL DEFAULT '',
                last_login_at        INTEGER NOT NULL DEFAULT 0,
                last_login_ip        TEXT NOT NULL DEFAULT ''
            )
        """)
        # 仅非空 linked_uid 参与唯一约束，保证本地账号与 NAS 账号 1:1
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_auth_username"
                     " ON auth_accounts(username COLLATE NOCASE)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_auth_linked_uid"
                     " ON auth_accounts(linked_uid) WHERE linked_uid <> ''")
        # 会话表只存令牌的 SHA-256，不保存明文令牌
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash     TEXT PRIMARY KEY,
                account_id     INTEGER NOT NULL,
                csrf_token     TEXT NOT NULL DEFAULT '',
                created_at     INTEGER NOT NULL DEFAULT 0,
                last_seen_at   INTEGER NOT NULL DEFAULT 0,
                expires_at     INTEGER NOT NULL DEFAULT 0,
                idle_expires_at INTEGER NOT NULL DEFAULT 0,
                ip             TEXT NOT NULL DEFAULT '',
                user_agent     TEXT NOT NULL DEFAULT '',
                revoked        INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_sess_acct"
                     " ON auth_sessions(account_id)")
        # 认证审计流水：绝不记录密码、哈希、会话令牌
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auth_audit (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                ts         INTEGER NOT NULL DEFAULT 0,
                account_id INTEGER NOT NULL DEFAULT 0,
                username   TEXT NOT NULL DEFAULT '',
                action     TEXT NOT NULL DEFAULT '',
                ok         INTEGER NOT NULL DEFAULT 1,
                ip         TEXT NOT NULL DEFAULT '',
                ua         TEXT NOT NULL DEFAULT '',
                detail     TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_audit_ts ON auth_audit(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_audit_acct"
                     " ON auth_audit(account_id, ts)")
        # 1.20.0：设备令牌（Apple Watch 快捷指令 / 脚本等非浏览器客户端）
        # 只存令牌的 SHA-256；明文仅在创建时返回一次，绝不入库、不入日志
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_tokens (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id   INTEGER NOT NULL,
                name         TEXT NOT NULL DEFAULT '',
                token_hash   TEXT NOT NULL UNIQUE,
                token_prefix TEXT NOT NULL DEFAULT '',
                scopes       TEXT NOT NULL DEFAULT '',
                created_at   INTEGER NOT NULL DEFAULT 0,
                last_used_at INTEGER NOT NULL DEFAULT 0,
                last_used_ip TEXT NOT NULL DEFAULT '',
                expires_at   INTEGER NOT NULL DEFAULT 0,
                revoked      INTEGER NOT NULL DEFAULT 0,
                created_by   TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_api_tokens_acct"
                     " ON api_tokens(account_id)")
        # 1.23.0：设备令牌增加来源字段（来源字典由后台维护，默认 Apple Watch / iPhone）
        tok_cols = {r[1] for r in conn.execute("PRAGMA table_info(api_tokens)")}
        if "source" not in tok_cols:
            conn.execute("ALTER TABLE api_tokens ADD COLUMN source TEXT NOT NULL DEFAULT ''")
        # 来源值统一：旧版 watch / iphone 归一为 Apple Watch / iPhone
        try:
            conn.execute("UPDATE meetings SET source='Apple Watch'"
                         " WHERE lower(source)='watch'")
            conn.execute("UPDATE meetings SET source='iPhone'"
                         " WHERE lower(source)='iphone'")
            for tid, nm in conn.execute(
                    "SELECT id, name FROM api_tokens WHERE source=''").fetchall():
                low = str(nm or "").lower()
                if "apple watch" in low or "watch" in low:
                    conn.execute("UPDATE api_tokens SET source='Apple Watch' WHERE id=?", (tid,))
                elif "iphone" in low:
                    conn.execute("UPDATE api_tokens SET source='iPhone' WHERE id=?", (tid,))
        except Exception:  # noqa: BLE001
            pass
        # 1.20.1：旧版 multipart 解析把中文文件名按 latin-1 解码，导致手表/中文名
        # 上传的会议标题乱码（如「å½•éŸ³ 2026-…」）；启动时自愈修正一次
        try:
            rows = conn.execute(
                "SELECT id, title FROM meetings WHERE title GLOB '*[^ -~]*'").fetchall()
            for mid, title in rows:
                new_title = fix_mojibake(title)
                if new_title and new_title != title:
                    conn.execute("UPDATE meetings SET title=? WHERE id=?",
                                 (new_title, mid))
        except Exception:  # noqa: BLE001
            pass
        # 1.21.0：会议纪要版本记录。每次纪要正文变化存一份快照（版本号从 1 递增），
        # 支持查看历史版本、与当前版本对比差异，以及按版本回退（回退本身也记一个新版本）。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS report_versions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                meeting_id  TEXT NOT NULL,
                version     INTEGER NOT NULL,
                report      TEXT NOT NULL DEFAULT '',
                preview     TEXT NOT NULL DEFAULT '',
                chars       INTEGER NOT NULL DEFAULT 0,
                source      TEXT NOT NULL DEFAULT '',
                note        TEXT NOT NULL DEFAULT '',
                actor_uid   TEXT NOT NULL DEFAULT '',
                actor_name  TEXT NOT NULL DEFAULT '',
                edited      INTEGER NOT NULL DEFAULT 0,
                created_at  INTEGER NOT NULL DEFAULT 0,
                UNIQUE(meeting_id, version)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rv_meeting"
                     " ON report_versions(meeting_id, version DESC)")
        # 老库升级：已有纪要先补一个 v1（「历史版本」），之后的修改才会从 v2 开始递增
        try:
            from .report_versions import backfill_report_versions
            backfill_report_versions(conn)
        except Exception as e:  # noqa: BLE001
            print(f"[db] report_versions backfill failed: {e}", flush=True)
        conn.commit()

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn

def kv_get(key: str, default: str = "") -> str:
    try:
        with db_connect() as conn:
            row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return str(row["v"]) if row else default
    except Exception:  # noqa: BLE001
        return default

def kv_set(key: str, value: str) -> None:
    try:
        with db_connect() as conn:
            conn.execute("INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                         (key, str(value)))
    except Exception as e:  # noqa: BLE001
        print(f"[kv] set {key} failed: {e}", flush=True)
