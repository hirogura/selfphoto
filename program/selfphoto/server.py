"""selfphoto Web サーバ（標準ライブラリのみ / docker 不要）。

  python3 -m selfphoto.server

tailscale serve 前提なので 127.0.0.1 のみで待ち受ける。
"""
from __future__ import annotations

import base64
import html
import json
import mimetypes
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, unquote, quote

from . import common

mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/avif", ".avif")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/quicktime", ".mov")
mimetypes.add_type("image/png", ".png")
mimetypes.add_type("image/x-icon", ".ico")

# アイコン類（プログラム領域の icon/ に置いたものをそのまま配信する）
ICON_DIR = Path(os.environ.get("SELFPHPHOTO_ICON_DIR", str(common.PROGRAM_DIR.parent / "icon")))
ICON_FILES = {
    "/apple-touch-icon.png": (ICON_DIR / "apple-touch-icon.png", "image/png"),
    "/favicon.ico": (ICON_DIR / "selfphotofav.png", "image/png"),
    "/icon/selfphotofav.png": (ICON_DIR / "selfphotofav.png", "image/png"),
}

SAFE_REL = re.compile(r"^[\w][\w\-./ ]*$")


# ------------------------------------------------------------------
# import: サーバ上のフォルダからの取り込み（ingest.import_source の Web UI）
# scan: 既存の selfphoto-data からの取り込み（ingest.scan_data_dir の Web UI）
# ------------------------------------------------------------------
_IMPORT_LOCK = threading.Lock()
_IMPORT_STATE: dict = {"running": False, "last": None, "progress": None}
_SCAN_LOCK = threading.Lock()
_SCAN_STATE: dict = {"running": False, "last": None, "progress": None}


# ------------------------------------------------------------------
# 縮小設定: 縮小編集・縮小ダウンロードで使う基準（長辺／横／縦）とサイズ。
# 縦横比は常に維持し、指定より小さい画像は拡大しない。
# ------------------------------------------------------------------
SHRINK_CFG_FILE = common.DATA_DIR / "shrink_config.json"
SHRINK_MODES = ("long", "width", "height")
SHRINK_SIZES = (2048, 1024, 800, 320)
DEFAULT_SHRINK_CONFIG = {"mode": "long", "size": 1024}


def load_shrink_config() -> dict:
    cfg = dict(DEFAULT_SHRINK_CONFIG)
    try:
        data = json.loads(SHRINK_CFG_FILE.read_text())
        if isinstance(data, dict):
            if data.get("mode") in SHRINK_MODES:
                cfg["mode"] = data["mode"]
            if isinstance(data.get("size"), int) and data["size"] in SHRINK_SIZES:
                cfg["size"] = data["size"]
    except Exception:
        pass
    return cfg


def save_shrink_config(cfg: dict) -> None:
    SHRINK_CFG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SHRINK_CFG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    os.replace(tmp, SHRINK_CFG_FILE)


# ------------------------------------------------------------------
# 登録フィルター: 編集画面の「調整」から登録したカスタムフィルター。
# 名前と調整値（明るさ等の -100〜+100）の一覧をサーバ側に保存する。
# ------------------------------------------------------------------
CUSTOM_FILTERS_FILE = common.DATA_DIR / "custom_filters.json"
CUSTOM_FILTER_KEYS = ("brightness", "contrast", "highlight", "shadow", "whites",
                      "blacks", "clarity", "dehaze", "colortemp", "tint",
                      "colorcast", "vibrance", "saturation", "vignette",
                      "grain", "noise", "sharpness", "softness")


def load_custom_filters() -> list:
    try:
        data = json.loads(CUSTOM_FILTERS_FILE.read_text())
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:50]
        if not name:
            continue
        values = {}
        for k in CUSTOM_FILTER_KEYS:
            try:
                values[k] = max(-100, min(100, int(item.get(k, 0))))
            except (TypeError, ValueError):
                values[k] = 0
        out.append({"name": name, **values})
    return out


def save_custom_filters(filters: list) -> None:
    CUSTOM_FILTERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CUSTOM_FILTERS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(filters, indent=2, ensure_ascii=False))
    os.replace(tmp, CUSTOM_FILTERS_FILE)


# ------------------------------------------------------------------
# sync: 別PCの selfphoto と1日1回・片方向で同期する（予備機用途・同期先は1箇所のみ）。
# 写真ライブラリは大容量のため、増分同期のみ行う。データの流れは常に
# 同期元→同期先の pull（同期先が取得しにいく）で、push は行わない。
# 同期対象: photos テーブル行 + PHOTO_DIR 原本 + edit-photo/ 原本。
# サムネイル・プレビューは同期せず、受信側で再生成する（thumb_done=0）。
# ------------------------------------------------------------------
SYNC_CFG_FILE = common.DATA_DIR / "sync_config.json"
SYNC_ROLE_SOURCE = "source"
SYNC_ROLE_DEST = "destination"
SYNC_CHUNK_LEN = 32 * 1024 * 1024
SYNC_MAX_CHUNKS = 16
SYNC_MAX_BATCH = 256 * 1024 * 1024
SYNC_MAX_BODY = 4 * 1024 * 1024
# pull 側が1リクエストで要求する最大チャンク数。受信側のメモリ使用量を
# このバッチ分 (最大で SYNC_PULL_CHUNKS_PER_REQ × SYNC_CHUNK_LEN) に抑える。
SYNC_PULL_CHUNKS_PER_REQ = 4
# 自動同期の失敗バックオフ（秒）。last_sync が更新されない失敗が続いても
# 30秒ごとに巨大な同期を再試行してメモリ・帯域を食い潰さないようにする。
SYNC_FAIL_BACKOFF_SEC = 600
_SYNC_LAST_FAIL_TS = 0.0
SYNC_PHOTO_COLS = ["path", "filename", "captured_at", "captured_local", "year",
                   "month", "is_video", "width", "height", "camera", "size",
                   "mtime", "hash", "thumb_path", "thumb_done"]
DEFAULT_SYNC_CONFIG = {
    "role": SYNC_ROLE_SOURCE, "peer": "", "peer_name": "",
    "sync_time": "03:00", "last_sync": "", "last_result": "",
    "last_result_at": "",
}
_SYNC_RUN_LOCK = threading.Lock()


def load_sync_config() -> dict:
    cfg = dict(DEFAULT_SYNC_CONFIG)
    try:
        data = json.loads(SYNC_CFG_FILE.read_text())
        if isinstance(data, dict):
            for k in DEFAULT_SYNC_CONFIG:
                if isinstance(data.get(k), str):
                    cfg[k] = data[k]
    except Exception:
        pass
    if cfg.get("role") not in (SYNC_ROLE_SOURCE, SYNC_ROLE_DEST):
        cfg["role"] = SYNC_ROLE_SOURCE
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", cfg.get("sync_time") or ""):
        cfg["sync_time"] = DEFAULT_SYNC_CONFIG["sync_time"]
    return cfg


def save_sync_config(cfg: dict) -> None:
    tmp = SYNC_CFG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    os.replace(tmp, SYNC_CFG_FILE)


def valid_sync_time(s) -> bool:
    return isinstance(s, str) and re.match(r"^([01]\d|2[0-3]):[0-5]\d$", s) is not None


def is_valid_peer_url(u) -> bool:
    if not isinstance(u, str) or not u or len(u) > 500:
        return False
    try:
        from urllib.parse import urlsplit
        p = urlsplit(u)
        return p.scheme in ("http", "https") and bool(p.hostname)
    except Exception:
        return False


def tailscale_status():
    try:
        r = subprocess.run(["tailscale", "status", "--json"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return None
        d = json.loads(r.stdout or "{}")
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def get_self_base_url() -> str:
    d = tailscale_status()
    try:
        if d:
            dns = ((d.get("Self") or {}).get("DNSName") or "").rstrip(".")
            if dns:
                return f"https://{dns}:{common.PORT}"
    except Exception:
        pass
    return ""


def get_self_host_name() -> str:
    d = tailscale_status()
    try:
        if d:
            return ((d.get("Self") or {}).get("HostName") or "")
    except Exception:
        pass
    return ""


def get_sync_peer_list() -> list:
    d = tailscale_status()
    if not d:
        return []
    peers = d.get("Peer") or {}
    self_dns = (((d.get("Self") or {}).get("DNSName")) or "").rstrip(".")
    out = []
    for p in peers.values():
        if not isinstance(p, dict):
            continue
        dns = (p.get("DNSName") or "").rstrip(".")
        if not dns or dns == self_dns:
            continue
        name = p.get("HostName") or dns
        ips = p.get("TailscaleIPs") or []
        out.append({"name": name, "dns": dns, "url": f"https://{dns}:{common.PORT}",
                    "ip": ips[0] if ips else "", "os": p.get("OS") or "",
                    "online": bool(p.get("Online"))})
    # 稼働中を先頭に
    out.sort(key=lambda x: (not x["online"], x["name"].lower()))
    return out


def _http_get_json(url: str, timeout: int = 60):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, headers={"User-Agent": "selfphoto-sync"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, payload, timeout: int = 300):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"User-Agent": "selfphoto-sync",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        text = resp.read().decode("utf-8") or "{}"
        try:
            return json.loads(text)
        except ValueError:
            return {}


def build_sync_manifest() -> dict:
    conn = common.get_db()
    photos = []
    for r in conn.execute(
            f"SELECT {','.join(SYNC_PHOTO_COLS)} FROM photos ORDER BY path"):
        photos.append(dict(r))
    edits = []
    try:
        base = common.EDIT_PHOTO_DIR
        if base.is_dir():
            for p in sorted(base.iterdir()):
                if p.is_file() and p.suffix.lower() in common.PHOTO_EXTS:
                    try:
                        st = p.stat()
                        edits.append({"rel": p.name, "size": st.st_size,
                                      "mtime": st.st_mtime})
                    except OSError:
                        continue
    except OSError:
        pass
    return {"version": 1,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "photos": photos, "edits": edits}


def read_sync_chunk(rel: str, offset: int, length: int) -> dict:
    """rel は "photo/<path>" または "edit/<name>"。チャンクを base64 で返す。"""
    if rel.startswith("photo/"):
        p = safe_join(common.PHOTO_DIR, rel[len("photo/"):])
    elif rel.startswith("edit/"):
        name = rel[len("edit/"):]
        if not name or "/" in name:
            raise ValueError("bad rel")
        p = safe_join(common.EDIT_PHOTO_DIR, name)
    else:
        raise ValueError("bad rel")
    if p is None or not p.is_file():
        raise FileNotFoundError(rel)
    size = p.stat().st_size
    offset = max(0, int(offset or 0))
    length = max(0, min(int(length or 0), SYNC_CHUNK_LEN))
    if offset >= size:
        data = b""
    else:
        with p.open("rb") as f:
            f.seek(offset)
            data = f.read(length)
    return {"rel": rel, "offset": offset,
            "content": base64.b64encode(data).decode("ascii"),
            "mtime": p.stat().st_mtime, "size": size}


def _sync_thumb_path(rel: str):
    return common.THUMB_DIR / (Path(rel).with_suffix("").as_posix() + "_thumb.webp")


def _sync_view_path(rel: str):
    from . import ingest
    return common.VIEW_DIR / ingest.view_rel_path(rel)


def mark_sync_result(ok: bool, message) -> None:
    try:
        cfg = load_sync_config()
        now = datetime.now().isoformat(timespec="seconds")
        if ok:
            cfg["last_sync"] = now
        cfg["last_result"] = str(message or "")[:300]
        cfg["last_result_at"] = now
        save_sync_config(cfg)
    except Exception:
        pass


def set_sync_notice(cfg: dict, message: str, reset_sync: bool = False) -> None:
    """同期結果以外の通知（停止・時刻変更等）を時刻付きで記録する。"""
    now = datetime.now().isoformat(timespec="seconds")
    if reset_sync:
        cfg["last_sync"] = ""
    cfg["last_result"] = str(message or "")[:300]
    cfg["last_result_at"] = now


def run_sync_pull(peer_url: str) -> str:
    """同期先が同期元から増分取得する。"""
    if not is_valid_peer_url(peer_url):
        raise ValueError("同期元が未設定です")
    peer = peer_url.rstrip("/")
    try:
        manifest = _http_get_json(peer + "/api/sync/manifest", timeout=60)
    except Exception as e:
        raise RuntimeError(f"取得に失敗しました: {e}")
    if (not isinstance(manifest, dict)
            or not isinstance(manifest.get("photos"), list)
            or not isinstance(manifest.get("edits"), list)):
        raise ValueError("相手の応答が不正です")
    exported_at = manifest.get("exported_at", "") if isinstance(
        manifest.get("exported_at"), str) else ""

    conn = common.get_db()
    local_rows = {}
    for r in conn.execute(f"SELECT {','.join(SYNC_PHOTO_COLS)} FROM photos"):
        local_rows[r["path"]] = dict(r)
    src_rows = {}
    for r in manifest["photos"]:
        if not isinstance(r, dict):
            continue
        p = r.get("path")
        if (not isinstance(p, str) or not p or ".." in p.split("/")
                or not SAFE_REL.match("a/" + p)):
            continue
        if not isinstance(r.get("hash"), str):
            continue
        src_rows[p] = r

    need = {}  # "photo/<path>" or "edit/<name>" -> manifest側情報
    upserts = []  # (row, reset_thumb)
    for p, s in src_rows.items():
        loc = local_rows.get(p)
        if loc is None:
            need["photo/" + p] = s
            upserts.append((s, True))
        elif (loc.get("hash") or "") != (s.get("hash") or ""):
            need["photo/" + p] = s
            upserts.append((s, True))
        else:
            upserts.append((s, False))

    local_edits = {}
    try:
        base = common.EDIT_PHOTO_DIR
        if base.is_dir():
            for e in base.iterdir():
                if e.is_file() and e.suffix.lower() in common.PHOTO_EXTS:
                    try:
                        st = e.stat()
                        local_edits[e.name] = (st.st_size, st.st_mtime)
                    except OSError:
                        continue
    except OSError:
        pass
    src_edits = {}
    for e in manifest["edits"]:
        if (isinstance(e, dict) and isinstance(e.get("rel"), str) and e["rel"]
                and "/" not in e["rel"]):
            src_edits[e["rel"]] = e
    for name, e in src_edits.items():
        try:
            cur = local_edits.get(name)
            same = (cur is not None and cur[0] == int(e.get("size", -1))
                    and abs(cur[1] - float(e.get("mtime", 0))) <= 1.0)
        except (TypeError, ValueError):
            same = False
        if not same:
            need["edit/" + name] = e

    del_paths = [p for p in local_rows if p not in src_rows]
    del_edits = [n for n in local_edits if n not in src_edits]

    # --- ファイル取得（1ファイルずつ逐次取得・検証・書き込み） ---
    # 注意: 全ファイルを received dict に溜めてから書き込む方式は、
    # 初回同期など大容量時にヒープがライブラリ全体分に膨張して OOM する
    # (v1.9.0 のメモリリーク報告)。1ファイルごとに一時ファイルへ追記→
    # ハッシュ検証→ rename することでメモリ使用量を1バッチ分に抑える。
    # 取得済みファイルは残るため、中断後の再実行は差分のみ取得する。
    items = list(need.items())
    for rel, meta in items:
        try:
            size = int(meta.get("size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        if size < 0:
            raise ValueError(f"ファイルサイズが不正です: {rel}")
        if rel.startswith("photo/"):
            dst = safe_join(common.PHOTO_DIR, rel[len("photo/"):])
            want_hash = meta.get("hash") or ""
            check_hash = True
        elif rel.startswith("edit/"):
            dst = safe_join(common.EDIT_PHOTO_DIR, rel[len("edit/"):])
            want_hash = ""
            check_hash = False
        else:
            raise ValueError(f"不正なパス: {rel}")
        if dst is None:
            raise ValueError(f"不正なパス: {rel}")
        import hashlib
        hasher = hashlib.blake2b(digest_size=16) if check_hash else None
        mtime_val = None
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise RuntimeError(f"ファイル反映に失敗しました: {rel}: 書き込み失敗 ({e})")
        tmp = dst.with_name(dst.name + ".sync-tmp")
        try:
            with tmp.open("wb") as out:
                off = 0
                first = True
                while off < size or (size == 0 and first):
                    first = False
                    chunks = []
                    while ((off < size or (size == 0 and not chunks))
                            and len(chunks) < SYNC_PULL_CHUNKS_PER_REQ):
                        ln = min(SYNC_CHUNK_LEN, size - off) if size else 0
                        chunks.append({"rel": rel, "offset": off, "length": ln})
                        off += ln if ln else 1
                    try:
                        resp = _http_post_json(peer + "/api/sync/files",
                                              {"chunks": chunks}, timeout=300)
                    except Exception as e:
                        raise RuntimeError(f"ファイル取得に失敗しました: {e}")
                    files = resp.get("files") if isinstance(resp, dict) else None
                    if not isinstance(files, list) or len(files) != len(chunks):
                        raise ValueError("相手の応答が不正です")
                    for c, f in zip(chunks, files):
                        if (not isinstance(f, dict) or f.get("rel") != rel
                                or int(f.get("offset") or 0) != c["offset"]):
                            raise ValueError(f"ファイルデータが不正です: {rel}")
                        try:
                            part = base64.b64decode(f.get("content") or "",
                                                    validate=True)
                        except Exception:
                            raise ValueError(f"ファイルデータが不正です: {rel}")
                        if len(part) != c["length"]:
                            raise ValueError(f"ファイルデータが不正です: {rel}")
                        out.write(part)
                        if hasher is not None:
                            hasher.update(part)
                        if isinstance(f.get("mtime"), (int, float)):
                            mtime_val = f["mtime"]
                        del part
                    del files, resp, chunks
        except Exception:
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass
            raise
        if hasher is not None and hasher.hexdigest() != want_hash:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise RuntimeError(f"ファイル反映に失敗しました: {rel}: ハッシュ不一致")
        try:
            os.replace(tmp, dst)
            if isinstance(mtime_val, (int, float)) and mtime_val > 0:
                os.utime(dst, (time.time(), mtime_val))
        except OSError as e:
            raise RuntimeError(f"ファイル反映に失敗しました: {rel}: 書き込み失敗 ({e})")

    # --- DB 反映 ---
    try:
        for s, reset_thumb in upserts:
            if reset_thumb:
                thumb_path, thumb_done = None, 0
            else:
                loc = local_rows.get(s["path"], {})
                thumb_path, thumb_done = loc.get("thumb_path"), loc.get("thumb_done", 0)
            conn.execute(
                """INSERT INTO photos (path, filename, captured_at, captured_local,
                                      year, month, is_video, width, height, camera,
                                      size, mtime, hash, thumb_path, thumb_done)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET
                     filename=excluded.filename, captured_at=excluded.captured_at,
                     captured_local=excluded.captured_local, year=excluded.year,
                     month=excluded.month, is_video=excluded.is_video,
                     width=excluded.width, height=excluded.height,
                     camera=excluded.camera, size=excluded.size,
                     mtime=excluded.mtime, hash=excluded.hash,
                     thumb_path=excluded.thumb_path, thumb_done=excluded.thumb_done""",
                (s.get("path"), s.get("filename"), s.get("captured_at"),
                 s.get("captured_local"), s.get("year"), s.get("month"),
                 s.get("is_video", 0), s.get("width"), s.get("height"),
                 s.get("camera"), s.get("size", 0), s.get("mtime", 0),
                 s.get("hash"), thumb_path, thumb_done))
        # 取得・更新した行の旧サムネイル/プレビューは無効なので消す
        for s, reset_thumb in upserts:
            if not reset_thumb:
                continue
            for cand in (_sync_thumb_path(s["path"]),):
                try:
                    if cand.is_file():
                        cand.unlink()
                except OSError:
                    pass
            try:
                v = _sync_view_path(s["path"])
                if v.is_file():
                    v.unlink()
            except OSError:
                pass
        # 同期元に無い行・ファイルを削除（片方向ミラー）
        for p in del_paths:
            conn.execute("DELETE FROM photos WHERE path=?", (p,))
            for cand in (safe_join(common.PHOTO_DIR, p), _sync_thumb_path(p)):
                try:
                    if cand is not None and cand.is_file():
                        cand.unlink()
                except OSError:
                    pass
            try:
                v = _sync_view_path(p)
                if v.is_file():
                    v.unlink()
            except OSError:
                pass
        for name in del_edits:
            for cand in (safe_join(common.EDIT_PHOTO_DIR, name),
                         common.THUMB_DIR / "edit" / (Path(name).stem + "_thumb.webp"),
                         common.VIEW_DIR / (Path(name).with_suffix("").as_posix() + "_view.webp")):
                try:
                    if cand is not None and cand.is_file():
                        cand.unlink()
                except OSError:
                    pass
        # thumb_done=1 なのに実ファイルが無い行は再生成対象に戻す
        for r in conn.execute("SELECT id, path FROM photos WHERE thumb_done=1"):
            try:
                if not _sync_thumb_path(r["path"]).is_file():
                    conn.execute("UPDATE photos SET thumb_done=0 WHERE id=?",
                                 (r["id"],))
            except OSError:
                pass
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    # 空になった日付フォルダを掃除
    try:
        for _ in range(4):
            removed = False
            for d in sorted(common.PHOTO_DIR.rglob("*"), reverse=True):
                if d.is_dir() and d != common.PHOTO_DIR:
                    try:
                        d.rmdir()
                        removed = True
                    except OSError:
                        pass
            if not removed:
                break
    except OSError:
        pass
    mark_sync_result(True, f"同期しました（受信・{exported_at}）")
    _notify_sync_source(peer, exported_at, True, "")
    return exported_at


def _notify_sync_source(source_url: str, exported_at: str = "",
                        ok: bool = True, message: str = "") -> None:
    """同期先から同期元へ結果を通知し、同期元の表示を更新する。

    pull 型同期のため、同期が成功しても同期元の sync_config.json は
    更新されない（＝同期元の表示に反映されない）。成功・失敗いずれも
    同期元に通知し、同期元側で last_sync / last_result を更新する。
    通知に失敗しても同期自体は成功扱いにする（相手がオフライン等）。
    """
    try:
        if not is_valid_peer_url(source_url):
            return
        _http_post_json(source_url.rstrip("/") + "/api/sync/done",
                        {"exported_at": exported_at or "",
                         "ok": bool(ok),
                         "message": str(message or "")[:300],
                         "peer_url": get_self_base_url()}, timeout=15)
    except Exception:
        pass


def trigger_remote_pull(peer_url: str) -> None:
    if not is_valid_peer_url(peer_url):
        raise ValueError("同期先が未設定です")
    try:
        _http_post_json(peer_url.rstrip("/") + "/api/sync/trigger",
                        {"peer_url": get_self_base_url()}, timeout=15)
    except Exception as e:
        raise RuntimeError(f"相手側への同期開始指示に失敗しました: {e}")


def _bg_sync_pull(peer_url: str) -> None:
    try:
        run_sync_pull(peer_url)
    except Exception as e:
        mark_sync_result(False, f"同期に失敗しました: {e}")
        _notify_sync_source(peer_url, "", False, str(e))


def sync_scheduler_tick(now=None) -> bool:
    # 自動同期は同期先のみが実行する（常に同期元→同期先の pull）。
    cfg = load_sync_config()
    if cfg.get("role") != SYNC_ROLE_DEST:
        return False
    peer = (cfg.get("peer") or "").strip()
    if not peer or not is_valid_peer_url(peer):
        return False
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", cfg.get("sync_time") or ""):
        return False
    now = now or datetime.now()
    if now.strftime("%H:%M") < cfg["sync_time"]:
        return False
    last = cfg.get("last_sync") or ""
    if len(last) >= 10 and last[:10] == now.date().isoformat():
        return False
    global _SYNC_LAST_FAIL_TS
    if time.monotonic() - _SYNC_LAST_FAIL_TS < SYNC_FAIL_BACKOFF_SEC:
        return False
    if not _SYNC_RUN_LOCK.acquire(blocking=False):
        return False
    try:
        run_sync_pull(peer)
        return True
    except Exception as e:
        _SYNC_LAST_FAIL_TS = time.monotonic()
        mark_sync_result(False, f"自動同期に失敗しました: {e}")
        _notify_sync_source(peer, "", False, str(e))
        return False
    finally:
        try:
            _SYNC_RUN_LOCK.release()
        except RuntimeError:
            pass


def sync_scheduler_loop() -> None:
    while True:
        try:
            time.sleep(30)
            sync_scheduler_tick()
        except Exception:
            continue


def _run_import_job(src: str) -> None:
    """バックグラウンドで import を実行し、結果を _IMPORT_STATE に記録する。

    処理中の進捗（何枚目/全何枚・現在のファイル名）も _IMPORT_STATE["progress"]
    に随時記録する（/api/import-status で返す。ハング検知用）。
    """
    global _IMPORT_STATE

    def _cb(done: int, total: int, name: str) -> None:
        with _IMPORT_LOCK:
            _IMPORT_STATE["progress"] = {
                "done": done, "total": total, "current": name,
                "updatedAt": time.time(),
            }

    try:
        from . import ingest
        r = ingest.import_source(src, progress=_cb)
        with _IMPORT_LOCK:
            _IMPORT_STATE["last"] = {
                "ok": True, "src": src,
                "total": r.get("total", 0),
                "copied": r.get("copied", 0),
                "skipped": r.get("skipped", 0),
                "finishedAt": time.time(),
            }
        if r.get("copied"):
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        with _IMPORT_LOCK:
            _IMPORT_STATE["last"] = {
                "ok": False, "src": src, "error": str(e),
                "finishedAt": time.time(),
            }
    finally:
        with _IMPORT_LOCK:
            _IMPORT_STATE["running"] = False


def _run_scan_job() -> None:
    """バックグラウンドで scan を実行し、結果を _SCAN_STATE に記録する。

    処理中の進捗も _SCAN_STATE["progress"] に随時記録する
    （/api/scan-status で返す。ハング検知用）。
    """
    global _SCAN_STATE

    def _cb(done: int, total: int, name: str) -> None:
        with _SCAN_LOCK:
            _SCAN_STATE["progress"] = {
                "done": done, "total": total, "current": name,
                "updatedAt": time.time(),
            }

    try:
        from . import ingest
        r = ingest.scan_data_dir(progress=_cb)
        with _SCAN_LOCK:
            _SCAN_STATE["last"] = {
                "ok": True,
                "total": r.get("total", 0),
                "added": r.get("added", 0),
                "removed": r.get("removed", 0),
                "finishedAt": time.time(),
            }
        if r.get("added") or r.get("removed"):
            # 削除分もミラーリング時はターゲットへ反映させるため dirty を立てる
            #（無効時は無駄な1走査のみ）。
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        with _SCAN_LOCK:
            _SCAN_STATE["last"] = {
                "ok": False, "error": str(e),
                "finishedAt": time.time(),
            }
    finally:
        with _SCAN_LOCK:
            _SCAN_STATE["running"] = False


def safe_join(base: Path, rel: str) -> Path | None:
    """base の外へ出ない相対パスだけ許可する。"""
    if not rel or ".." in rel.split("/") or "\x00" in rel:
        return None
    p = (base / rel).resolve()
    try:
        p.relative_to(base.resolve())
    except ValueError:
        return None
    return p


# ------------------------------------------------------------------
# ぼかしサービス連携 (faceblur / bgblur)
# ------------------------------------------------------------------
# 同じ LXD コンテナ内で動く「顔ぼかし」「背景ぼかし」サービス
# (https://github.com/hirogura/faceblur.git / bgblur.git) を
# 編集画面から使えるようにする。
#   - 待ち受けは両サービスとも 127.0.0.1（localhost のみ。ブラウザから直接
#     到達できない）。selfphoto サーバーが /blur/{svc}/... をプロキシする。
#   - iframe は selfphoto と同一路元になるため、画面は postMessage で
#     画像を受け取り、保存ボタンで結果を selfphoto に返す。
#   - 未インストールなら編集画面の確認から /api/blur-install で
#     git clone + scripts/install.sh を実行する（api_update と同じく
#     ProtectSystem=strict の制限を受けない一時ユニットで実行）。
BLUR_SERVICES = {
    "faceblur": {"port": 3370,
                 "repo": "https://github.com/hirogura/faceblur.git"},
    "bgblur": {"port": 3371,
               "repo": "https://github.com/hirogura/bgblur.git"},
}
_BLUR_LOCK = threading.Lock()
# {svc: {"state": idle/running/done/error, "log": [...], "started": ts}}
_BLUR_INSTALL: dict[str, dict] = {}


def blur_dir(svc: str) -> Path:
    """サービスの clone 先（README の手順と同じ /opt/{svc}）。"""
    return Path("/opt") / svc


def blur_installed(svc: str) -> bool:
    d = blur_dir(svc)
    return ((d / "scripts" / "install.sh").is_file()
            or Path(f"/etc/systemd/system/{svc}.service").is_file())


def blur_running(svc: str, timeout: float = 2.0) -> bool:
    """/api/health が応答するかで起動中を判定する。"""
    port = BLUR_SERVICES[svc]["port"]
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/health", timeout=timeout):
            return True
    except Exception:  # noqa: BLE001
        return False


def _blur_log(svc: str, line: str) -> None:
    with _BLUR_LOCK:
        st = _BLUR_INSTALL.get(svc)
        if st is not None:
            st["log"].append(line)
            if len(st["log"]) > 400:
                del st["log"][:-400]


def _blur_install_worker(svc: str) -> None:
    info = BLUR_SERVICES[svc]
    try:
        script = "\n".join([
            "set -e",
            f"if [ ! -f /opt/{svc}/scripts/install.sh ]; then",
            f"  git clone --depth 1 {info['repo']} /opt/{svc}",
            "fi",
            f"cd /opt/{svc}",
            "bash ./scripts/install.sh",
        ])
        # ProtectSystem=strict のユニット内では /opt・/etc が書けないため、
        # api_update と同じく制限なしの一時ユニットで実行する。
        if shutil.which("systemd-run") is not None:
            cmd = ["systemd-run", "--pipe", "--wait", "--collect",
                   "-p", "ProtectSystem=no", "bash", "-c", script]
        else:
            cmd = ["bash", "-c", script]
        _blur_log(svc, f"==> {svc} をインストールしています…")
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.rstrip()
            if line:
                _blur_log(svc, line)
        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"install.sh が失敗しました (exit {proc.returncode})")
        # install.sh は systemctl restart 後すぐ返るので、起動確認を待つ
        for _ in range(30):
            if blur_running(svc, timeout=1.0):
                break
            time.sleep(1.0)
        if not blur_running(svc):
            raise RuntimeError(
                f"サービスが起動しませんでした（journalctl -u {svc} を確認してください）")
        _blur_log(svc, f"==> インストール完了: {svc} が起動しました")
        with _BLUR_LOCK:
            st = _BLUR_INSTALL.get(svc)
            if st is not None:
                st["state"] = "done"
    except Exception as e:  # noqa: BLE001
        _blur_log(svc, f"==> エラー: {e}")
        with _BLUR_LOCK:
            st = _BLUR_INSTALL.get(svc)
            if st is not None:
                st["state"] = "error"


def blur_install_start(svc: str) -> dict:
    with _BLUR_LOCK:
        st = _BLUR_INSTALL.setdefault(
            svc, {"state": "idle", "log": [], "started": 0.0})
        if st["state"] == "running":
            return {"ok": True, "already": True}
        st["state"] = "running"
        st["log"] = []
        st["started"] = time.time()
    threading.Thread(target=_blur_install_worker, args=(svc,), daemon=True).start()
    return {"ok": True}


def blur_state(svc: str) -> dict:
    with _BLUR_LOCK:
        st = _BLUR_INSTALL.get(svc)
        if st is not None:
            return {"state": st["state"], "log": list(st["log"]),
                    "started": st["started"]}
    return {"state": "idle", "log": [], "started": 0.0}


class _BodyReader:
    """Content-Length で区切られたボディを読む軽量リーダー（unshift 対応）。"""

    def __init__(self, rfile, length: int):
        self.rfile = rfile
        self.remaining = length
        self.buf = b""

    def read(self, n: int = -1) -> bytes:
        if n == -1:
            n = self.remaining + len(self.buf)
        if n <= 0:
            return b""
        if n <= len(self.buf):
            out, self.buf = self.buf[:n], self.buf[n:]
            return out
        out = self.buf
        self.buf = b""
        while len(out) < n and self.remaining > 0:
            chunk = self.rfile.read(min(262144, self.remaining))
            if not chunk:
                break
            self.remaining -= len(chunk)
            need = n - len(out)
            out += chunk[:need]
            rest = chunk[need:]
            if rest:
                self.buf = rest
                break
        return out

    def readline(self) -> bytes:
        while True:
            i = self.buf.find(b"\n")
            if i >= 0:
                line = self.buf[:i + 1]
                self.buf = self.buf[i + 1:]
                return line
            if self.remaining <= 0:
                line, self.buf = self.buf, b""
                return line
            chunk = self.rfile.read(min(8192, self.remaining))
            if not chunk:
                line, self.buf = self.buf, b""
                return line
            self.remaining -= len(chunk)
            self.buf += chunk

    def unshift(self, data: bytes) -> None:
        self.buf = data + self.buf


def stream_multipart(reader: "_BodyReader", boundary: bytes):
    """multipart/form-data をストリーム解析する。

    (name, filename, payload) を返すジェネレータ。
    filename=None の通常フィールドは payload が str、
    ファイル部分は payload が SpooledTemporaryFile（大きい場合はディスク退避）。
    """
    delim = b"--" + boundary
    # 最初の boundary までスキップ（preamble 無視）
    while True:
        line = reader.readline()
        if not line:
            return
        if line.strip() == delim:
            break
    while True:
        headers = {}
        while True:
            line = reader.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            k, _, v = line.decode("utf-8", "replace").partition(":")
            headers[k.strip().lower()] = v.strip()
        disp = headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]*)"', disp)
        file_m = re.search(r'filename="([^"]*)"', disp)
        if name_m is None:
            return
        name = name_m.group(1)
        filename = file_m.group(1) if file_m else None
        end = b"\r\n" + delim
        tail = b""
        if filename is None:
            value = b""
            while True:
                chunk = reader.read(65536)
                if not chunk:
                    value += tail
                    break
                tail += chunk
                i = tail.find(end)
                if i >= 0:
                    value += tail[:i]
                    reader.unshift(tail[i + len(end):])
                    break
                keep = len(end) - 1
                if len(tail) > keep:
                    value += tail[:-keep]
                    tail = tail[-keep:]
            yield name, None, value.decode("utf-8", "replace")
        else:
            fh = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
            while True:
                chunk = reader.read(262144)
                if not chunk:
                    fh.write(tail)
                    break
                tail += chunk
                i = tail.find(end)
                if i >= 0:
                    fh.write(tail[:i])
                    reader.unshift(tail[i + len(end):])
                    break
                keep = len(end) - 1
                if len(tail) > keep:
                    fh.write(tail[:-keep])
                    tail = tail[-keep:]
            fh.seek(0)
            yield name, filename, fh
        # デリミタ直後: \r\n(次パート) か --(終端)
        after = reader.readline()
        if not after or after.startswith(b"--"):
            return


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "selfphoto/3.0.2"

    # ------------------------------------------------------------------
    def log_message(self, fmt, *args):  # 静かにする
        if os.environ.get("SELFPHPHOTO_VERBOSE"):
            super().log_message(fmt, *args)

    def send_json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, download_name: str | None = None,
                  ctype: str | None = None, cache_days: int | None = None) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            self.send_error(404)
            return
        if ctype is None:
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if cache_days is not None:
            self.send_header("Cache-Control", f"private, max-age={cache_days * 86400}")
        else:
            self.send_header("Cache-Control", "private, max-age=86400")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download_name:
            self.send_header(
                "Content-Disposition",
                f"attachment; filename*=UTF-8''{quote(download_name)}",
            )
        self.end_headers()
        if self.command == "HEAD":
            return
        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    # ------------------------------------------------------------------
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self.send_json({"error": str(e)}, 500)
            except Exception:
                pass

    def do_POST(self) -> None:
        # CSRF対策: ブラウザ経由のクロスサイトPOSTを拒否する。
        # Origin/Sec-Fetch-Site はブラウザが付けるため外部サイトからは偽装できない。
        # ヘッダが無い非ブラウザ（同期のサーバ間通信・curl等）は従来通り許可する。
        origin = self.headers.get("Origin", "")
        if origin and urlparse(origin).netloc != self.headers.get("Host", ""):
            self.send_json({"error": "クロスサイトからの操作は許可されていません"}, 403)
            return
        if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
            self.send_json({"error": "クロスサイトからの操作は許可されていません"}, 403)
            return
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path == "/api/upload":
                self.api_upload()
            elif path == "/api/restart":
                self.api_restart()
            elif path == "/api/update":
                self.api_update()
            elif path == "/api/delete":
                self.api_delete()
            elif path == "/api/edit-save":
                self.api_edit_save()
            elif path == "/api/edit-overwrite":
                self.api_edit_overwrite()
            elif path == "/api/edit-saveas":
                self.api_edit_saveas()
            elif path == "/api/rename":
                self.api_rename()
            elif path == "/api/rotate":
                self.api_rotate()
            elif path == "/api/backup-run":
                self.api_backup_run()
            elif path == "/api/backup-watch":
                self.api_backup_watch()
            elif path == "/api/backup-config":
                self.api_backup_save()
            elif path == "/api/backup-ssh-test":
                self.api_backup_ssh_test()
            elif path == "/api/backup-sshpass-install":
                self.api_backup_sshpass_install()
            elif path == "/api/backup-ssh-hostkey-fix":
                self.api_backup_ssh_hostkey_fix()
            elif path == "/api/backup-target-check":
                self.api_backup_target_check()
            elif path == "/api/import":
                self.api_import()
            elif path == "/api/scan":
                self.api_scan()
            elif path == "/api/sync/config":
                self.api_sync_config_save()
            elif path == "/api/shrink-config":
                self.api_shrink_config_save()
            elif path == "/api/custom-filters":
                self.api_custom_filter_save()
            elif path == "/api/custom-filters/delete":
                self.api_custom_filter_delete()
            elif path == "/api/sync/role":
                self.api_sync_role()
            elif path == "/api/sync/files":
                self.api_sync_files()
            elif path == "/api/sync/run":
                self.api_sync_run()
            elif path == "/api/sync/trigger":
                self.api_sync_trigger()
            elif path == "/api/sync/done":
                self.api_sync_done()
            elif path == "/api/sync/stop":
                self.api_sync_stop()
            elif path == "/api/sync/unlink":
                self.api_sync_unlink()
            elif path == "/api/blur-install":
                self.api_blur_install()
            elif path.startswith("/blur/"):
                self.api_blur_proxy(path, parsed.query)
            else:
                self.send_json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self.send_json({"error": str(e)}, 500)
            except Exception:
                pass

    def api_upload(self) -> None:
        from . import ingest
        from . import common as C

        if (self.headers.get("Content-Type") or "").lower().startswith("application/x-www-form-urlencoded"):
            self.send_json({"error": "multipart/form-data required"}, 400)
            return
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r'boundary=([^;]+)', ctype)
        if "multipart/form-data" not in ctype.lower() or not m:
            self.send_json({"error": "multipart/form-data required"}, 400)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self.send_json({"error": "empty body"}, 400)
            return
        if length > C.MAX_UPLOAD:
            self.send_json({"error": "payload too large"}, 413)
            return
        boundary = m.group(1).strip().strip('"').encode()
        reader = _BodyReader(self.rfile, length)
        results, errors = [], []
        conn = C.get_db()
        try:
            # 1 周目: パートを収集（manifest フィールドで各ファイルの lastModified を受け取る）
            parts, manifest = [], {}
            for field_name, filename, payload in stream_multipart(reader, boundary):
                if filename is None:
                    if field_name == "manifest":
                        try:
                            manifest = json.loads(payload)
                        except Exception:
                            manifest = {}
                    continue
                if not filename:
                    continue
                parts.append((filename, payload))
            for filename, payload in parts:
                if payload.seek(0, 2) > C.MAX_UPLOAD:
                    payload.close()
                    errors.append({"name": filename, "error": "too large"})
                    continue
                payload.seek(0)
                # Exif が無い場合のフォールバック: ブラウザが送るファイル更新日 (ms)
                fallback_ts = None
                lm = manifest.get(filename)
                if lm is None:
                    lm = self.headers.get("X-File-Last-Modified")
                if lm is not None:
                    try:
                        fallback_ts = float(lm) / 1000.0
                    except (TypeError, ValueError):
                        fallback_ts = None
                try:
                    dest, duplicate = ingest.save_upload(filename, payload, fallback_ts=fallback_ts)
                    pid = ingest.finalize_upload(dest, fallback_ts=fallback_ts)
                    results.append({"name": filename, "path": dest.resolve().relative_to(C.PHOTO_DIR.resolve()).as_posix(), "id": pid, "duplicate": bool(duplicate)})
                except Exception as e:  # noqa: BLE001
                    errors.append({"name": filename, "error": str(e)})
                finally:
                    payload.close()
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": f"upload failed: {e}", "results": results, "errors": errors}, 500)
            return
        if results:
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
        self.send_json({"ok": True, "count": len(results),
                        "duplicates": sum(1 for r in results if r.get("duplicate")),
                        "results": results, "errors": errors})

    def route(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/" or path.startswith("/index"):
            self.send_html()
        elif path in ICON_FILES:
            p, ctype = ICON_FILES[path]
            if p.is_file():
                self.send_file(p, ctype=ctype, cache_days=7)
            else:
                self.send_json({"error": "icon not found"}, 404)
        elif path == "/api/photos":
            self.api_photos(parsed.query)
        elif path == "/api/edits":
            self.api_edits()
        elif path == "/api/backup-config":
            self.api_backup_config()
        elif path == "/api/shrink-config":
            self.send_json(load_shrink_config())
        elif path == "/api/custom-filters":
            self.send_json({"filters": load_custom_filters()})
        elif path == "/api/backup-status":
            self.api_backup_status()
        elif path == "/api/import-status":
            self.api_import_status()
        elif path == "/api/scan-status":
            self.api_scan_status()
        elif path == "/api/months":
            self.api_months()
        elif path == "/api/search":
            self.api_search(parsed.query)
        elif path == "/api/sync/config":
            cfg = load_sync_config()
            cfg["self_url"] = get_self_base_url()
            cfg["self_name"] = get_self_host_name()
            cfg["running"] = _SYNC_RUN_LOCK.locked()
            self.send_json(cfg)
        elif path == "/api/sync/peers":
            self.send_json({"peers": get_sync_peer_list(),
                            "self_url": get_self_base_url(),
                            "self_name": get_self_host_name()})
        elif path == "/api/sync/manifest":
            try:
                self.send_json(build_sync_manifest())
            except Exception as e:  # noqa: BLE001
                self.send_json({"error": str(e)}, 500)
        elif path.startswith("/thumb/"):
            self.serve_thumb(path[len("/thumb/"):])
        elif path.startswith("/view/"):
            self.serve_view(path[len("/view/"):])
        elif path.startswith("/editthumb/"):
            self.serve_editthumb(path[len("/editthumb/"):])
        elif path.startswith("/editphoto/"):
            self.serve_editphoto(path[len("/editphoto/"):])
        elif path.startswith("/photo/"):
            self.serve_photo(path[len("/photo/"):])
        elif path == "/api/zip":
            self.api_zip(parsed.query)
        elif path == "/api/download-resized":
            self.api_download_resized(parsed.query)
        elif path == "/api/restart":
            self.api_restart()
        elif path == "/api/blur-service":
            self.api_blur_service(parsed.query)
        elif path == "/api/blur-install-status":
            self.api_blur_install_status(parsed.query)
        elif path.startswith("/blur/"):
            self.api_blur_proxy(path, parsed.query)
        elif path == "/healthz":
            self.send_json({"status": "ok", "time": time.time()})
        else:
            self.send_json({"error": "not found"}, 404)

    def api_restart(self) -> None:
        """selfphoto-server.service を再起動する（systemd 環境のみ）。

        レスポンスを返してから systemctl restart を発行する。
        """
        unit = os.environ.get("SELFPHPHOTO_RESTART_UNIT", "selfphoto-server.service")
        if not (os.path.isdir("/run/systemd/system") and shutil.which("systemctl")):
            self.send_json({"ok": False, "error": "systemd not available"}, 400)
            return
        self.send_json({"ok": True, "restarting": unit})
        # レスポンス送信を確実に完了させてから再起動する
        try:
            self.wfile.flush()
        except OSError:
            pass
        subprocess.Popen(
            ["systemctl", "restart", unit],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def api_update(self) -> None:
        """GitHub から最新版を取得して install.sh で更新する。

        clone から install.sh 実行まで丸ごと一時ユニット内で行う。
        理由: サーバ本体は ProtectSystem=strict + PrivateTmp で動いており、
        (1) 子プロセスのままでは /opt/selfphoto 等が read-only で書けない、
        (2) サーバ側の /tmp はプライベート名前空間のため一時ユニットと
        共有できない。制限なしの一時ユニット内で完結させれば両方回避できる。
        （プログラム一式の上書き・systemd ユニット再登録。写真・DB は保持）。
        systemd 環境ではレスポンス後に selfphoto-server.service を再起動して
        新しいコードを読み込ませる。
        """
        import shlex

        repo = os.environ.get(
            "SELFPHPHOTO_UPDATE_REPO", "https://github.com/hirogura/selfphoto.git")
        home = os.environ.get("SELFPHPHOTO_HOME", str(common.PROGRAM_DIR.parent))
        use_unit = (os.path.isdir("/run/systemd/system")
                    and shutil.which("systemctl")
                    and shutil.which("systemd-run")
                    and shutil.which("git"))
        try:
            if use_unit:
                # 一時ユニット内で clone → install.sh を実行する。
                # 終了コード・出力は --pipe/--wait で回収する。
                script = (
                    "set -e\n"
                    'TMP=$(mktemp -d /tmp/selfphoto-update-XXXXXX)\n'
                    'trap \'rm -rf "$TMP"\' EXIT\n'
                    f"git clone --depth 1 {shlex.quote(repo)} \"$TMP/repo\"\n"
                    'cd "$TMP/repo"\n'
                    "test -f install.sh\n"
                    f"SELFPHPHOTO_HOME={shlex.quote(home)} bash ./install.sh\n"
                )
                inst = subprocess.run(
                    ["systemd-run", "--pipe", "--wait", "--collect",
                     "-p", "ProtectSystem=no",
                     "bash", "-c", script],
                    capture_output=True, text=True, timeout=900,
                )
                if inst.returncode != 0:
                    tail = (inst.stdout.strip() + "\n" + inst.stderr.strip()).strip()[-2000:]
                    self.send_json({"ok": False,
                                    "error": f"install.sh failed: {tail}"}, 500)
                    return
            else:
                import tempfile

                if not shutil.which("git"):
                    self.send_json({"ok": False, "error": "git not found"}, 500)
                    return
                with tempfile.TemporaryDirectory(prefix="selfphoto-update-") as tmp:
                    clone = subprocess.run(
                        ["git", "clone", "--depth", "1", repo, "repo"],
                        cwd=tmp, capture_output=True, text=True, timeout=300,
                    )
                    if clone.returncode != 0:
                        self.send_json({"ok": False,
                                        "error": f"git clone failed: {clone.stderr.strip()}"}, 500)
                        return
                    repo_dir = Path(tmp) / "repo"
                    if not (repo_dir / "install.sh").is_file():
                        self.send_json({"ok": False, "error": "install.sh not found in repo"}, 500)
                        return
                    env = dict(os.environ, SELFPHPHOTO_HOME=home)
                    inst = subprocess.run(
                        ["bash", "install.sh"], cwd=repo_dir,
                        capture_output=True, text=True, timeout=600, env=env,
                    )
                    if inst.returncode != 0:
                        tail = (inst.stderr.strip() or inst.stdout.strip())[-2000:]
                        self.send_json({"ok": False,
                                        "error": f"install.sh failed: {tail}"}, 500)
                        return
        except subprocess.TimeoutExpired:
            self.send_json({"ok": False, "error": "update timed out"}, 504)
            return
        except Exception as e:  # noqa: BLE001
            self.send_json({"ok": False, "error": str(e)}, 500)
            return
        unit = os.environ.get("SELFPHPHOTO_RESTART_UNIT", "selfphoto-server.service")
        if not (os.path.isdir("/run/systemd/system") and shutil.which("systemctl")):
            self.send_json({"ok": True, "restarting": None,
                            "note": "updated; restart manually (systemd not available)"})
            return
        self.send_json({"ok": True, "restarting": unit})
        try:
            self.wfile.flush()
        except OSError:
            pass
        subprocess.Popen(
            ["systemctl", "restart", unit],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    # ------------------------------------------------------------------
    # ぼかしサービス連携 (faceblur / bgblur)
    # ------------------------------------------------------------------
    def api_blur_service(self, query: str) -> None:
        """GET /api/blur-service?name=faceblur|bgblur — 使える状態を返す。"""
        from urllib.parse import parse_qs

        name = (parse_qs(query).get("name") or [""])[0]
        if name not in BLUR_SERVICES:
            self.send_json({"error": "unknown service"}, 400)
            return
        self.send_json({
            "ok": True,
            "name": name,
            "port": BLUR_SERVICES[name]["port"],
            "repo": BLUR_SERVICES[name]["repo"],
            "installed": blur_installed(name),
            "running": blur_running(name),
            "install": blur_state(name),
        })

    def api_blur_install_status(self, query: str) -> None:
        """GET /api/blur-install-status?name=faceblur|bgblur — 導入の進行状況。"""
        from urllib.parse import parse_qs

        name = (parse_qs(query).get("name") or [""])[0]
        if name not in BLUR_SERVICES:
            self.send_json({"error": "unknown service"}, 400)
            return
        st = blur_state(name)
        self.send_json({"ok": True, "name": name, **st,
                        "installed": blur_installed(name),
                        "running": blur_running(name)})

    def api_blur_install(self) -> None:
        """POST /api/blur-install {"name": "faceblur"|"bgblur"} — 導入を開始。

        git clone（なければ）+ scripts/install.sh をバックグラウンドで実行し、
        進行状況は /api/blur-install-status で返す。既に動いていれば何もしない。
        """
        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        name = body.get("name") if isinstance(body.get("name"), str) else ""
        if name not in BLUR_SERVICES:
            self.send_json({"error": "unknown service"}, 400)
            return
        if blur_running(name):
            self.send_json({"ok": True, "already": True})
            return
        res = blur_install_start(name)
        self.send_json(res)

    def api_blur_proxy(self, path: str, query: str) -> None:
        """GET/POST /blur/{svc}/... — ぼかしサービスのプロキシ。

        待ち受け 127.0.0.1 のサービスを同じ路元の /blur/{svc}/ で見せる。
        HTML は /static/ の絶対参照を /blur/{svc}/static/ に書き換える。
        """
        import http.client

        m = re.match(r"^/blur/(faceblur|bgblur)(/.*)?$", path)
        if m is None:
            self.send_json({"error": "not found"}, 404)
            return
        svc = m.group(1)
        rest = m.group(2) or ""
        conf = BLUR_SERVICES[svc]
        url = "/" + rest.lstrip("/")
        if not rest:
            url = "/"
        if query:
            url += "?" + query
        headers = {}
        for key in ("Content-Type", "Accept"):
            if self.headers.get(key):
                headers[key] = self.headers[key]
        for key in self.headers.keys():
            if key.lower().startswith("x-") and key not in headers:
                headers[key] = self.headers[key]
        body = b""
        if self.command == "POST":
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > 0:
                body = self.rfile.read(length)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", conf["port"], timeout=180)
            conn.request(self.command, url, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            code = resp.status
            ctype = resp.getheader("Content-Type") or "application/octet-stream"
            conn.close()
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": f"ぼかしサービス({svc})に接続できません: {e}"}, 502)
            return
        if "text/html" in ctype:
            text = data.decode("utf-8", "replace")
            text = text.replace('"/static/', f'"/blur/{svc}/static/')
            text = text.replace("'/static/", f"'/blur/{svc}/static/")
            data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # ------------------------------------------------------------------
    # APIs
    # ------------------------------------------------------------------
    def api_photos(self, query: str) -> None:
        from urllib.parse import parse_qs

        from . import ingest

        q = parse_qs(query)
        limit = min(int(q.get("limit", ["500"])[0]), 2000)
        offset = max(int(q.get("offset", ["0"])[0]), 0)
        month = q.get("month", [None])[0]
        conn = common.get_db()
        sql = ("SELECT id, path, filename, captured_at, captured_local, is_video,"
               " width, height, camera, size, mtime, thumb_done FROM photos")
        params: list = []
        if month and re.match(r"^\d{6}$", month):
            sql += " WHERE month=?"
            params.append(month)
        sql += " ORDER BY captured_local DESC, id DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        rows = conn.execute(sql, params).fetchall()
        photos = []
        base_url = os.environ.get("SELFPHPHOTO_PUBLIC_URL", "").rstrip("/")
        for r in rows:
            rel = r["path"]
            # mtime をクエリに付けてキャッシュバスティングする。
            # 上書き保存後は同じURLだとブラウザのキャッシュ(86400秒)が
            # 古い画像を出し続けるため。
            v = int(r["mtime"] or 0)
            thumb = f"/thumb/{Path(rel).with_suffix('').as_posix()}_thumb.webp?v={v}" if r["thumb_done"] == 1 else None
            if base_url:
                thumb = base_url + thumb if thumb else None
            # ビューア用プレビュー（長辺1280px）。動画は対象外。
            # ファイルが無くても serve 時に遅延生成されるため URL は付与する。
            view = f"/view/{ingest.view_rel_path(rel)}?v={v}" if not r["is_video"] else None
            photos.append({
                "id": r["id"],
                "path": rel,
                "filename": r["filename"],
                "capturedAt": r["captured_at"],
                "capturedLocal": r["captured_local"],
                "isVideo": bool(r["is_video"]),
                "width": r["width"],
                "height": r["height"],
                "camera": r["camera"],
                "size": r["size"],
                "thumb": thumb,
                "view": view,
                "original": f"/photo/{rel}?v={v}",
            })
        self.send_json({"photos": photos, "count": len(photos)})

    def api_search(self, query: str) -> None:
        from urllib.parse import parse_qs

        from . import ingest

        q = parse_qs(query)
        term = (q.get("q", [""])[0] or "").strip()
        limit = min(int(q.get("limit", ["500"])[0]), 2000)
        offset = max(int(q.get("offset", ["0"])[0]), 0)
        if not term:
            self.send_json({"photos": [], "count": 0})
            return
        like = f"%{term}%"
        conn = common.get_db()
        rows = conn.execute(
            "SELECT id, path, filename, captured_at, captured_local, is_video,"
            " width, height, camera, size, mtime, thumb_done FROM photos"
            " WHERE filename LIKE ? OR camera LIKE ? OR path LIKE ?"
            " ORDER BY captured_local DESC, id DESC LIMIT ? OFFSET ?",
            (like, like, like, limit, offset),
        ).fetchall()
        photos = []
        for r in rows:
            rel = r["path"]
            v = int(r["mtime"] or 0)
            thumb = f"/thumb/{Path(rel).with_suffix('').as_posix()}_thumb.webp?v={v}" if r["thumb_done"] == 1 else None
            view = f"/view/{ingest.view_rel_path(rel)}?v={v}" if not r["is_video"] else None
            photos.append({
                "id": r["id"], "path": rel, "filename": r["filename"],
                "capturedAt": r["captured_at"], "capturedLocal": r["captured_local"],
                "isVideo": bool(r["is_video"]), "width": r["width"], "height": r["height"],
                "camera": r["camera"], "size": r["size"], "thumb": thumb,
                "view": view,
                "original": f"/photo/{rel}?v={v}",
            })
        self.send_json({"photos": photos, "count": len(photos)})

    def api_months(self) -> None:
        conn = common.get_db()
        rows = conn.execute(
            "SELECT year, month, COUNT(*) AS n FROM photos GROUP BY month ORDER BY month DESC"
        ).fetchall()
        months = [{"year": r["year"], "month": r["month"], "count": r["n"]} for r in rows]
        total = conn.execute("SELECT COUNT(*) AS n FROM photos").fetchone()["n"]
        # 編集写真フォルダの件数（/api/edits と同じ数え方）
        edits = 0
        try:
            base = common.EDIT_PHOTO_DIR
            if base.is_dir():
                edits = sum(1 for p in base.iterdir()
                            if p.is_file() and p.suffix.lower() in common.PHOTO_EXTS)
        except OSError:
            edits = 0
        self.send_json({"months": months, "total": total, "edits": edits})

    # ------------------------------------------------------------------
    # files
    # ------------------------------------------------------------------
    def serve_thumb(self, rel: str) -> None:
        p = safe_join(common.THUMB_DIR, rel)
        if p is None or not p.is_file():
            self.send_json({"error": "thumb not found"}, 404)
            return
        self.send_file(p)

    def serve_photo(self, rel: str) -> None:
        p = safe_join(common.PHOTO_DIR, rel)
        if p is None or not p.is_file():
            self.send_json({"error": "photo not found"}, 404)
            return
        self.send_file(p)

    def _ensure_view(self, rel: str):
        """ビューア用プレビュー画像を用意する（VIEW_DIR 配下にキャッシュ）。

        rel はプレビュー側の相対パス（…_view.webp）。末尾を剥がして
        元画像（… + 写真拡張子）を探し、無い・または元画像より古い場合は
        その場で生成する。
        動画・生成失敗時は None（呼び出し側はオリジナルにフォールバック）。
        """
        from . import ingest

        stem = rel
        suffix = "_view" + common.VIEW_EXT
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
        if not stem or ".." in stem.split("/") or "\x00" in stem:
            return None
        # 実ファイルの拡張子は大文字（.JPG等）の場合があるため、
        # 親フォルダを走査して大文字小文字を無視して探す。
        if "/" in stem:
            dir_rel, base = stem.rsplit("/", 1)
            parent = safe_join(common.PHOTO_DIR, dir_rel)
        else:
            dir_rel, base = "", stem
            parent = common.PHOTO_DIR
        if parent is None or not parent.is_dir():
            return None
        want = {base.lower() + ext for ext in common.PHOTO_EXTS}
        src = None
        try:
            for p in parent.iterdir():
                if p.is_file() and p.name.lower() in want:
                    src = p
                    break
        except OSError:
            return None
        if src is None:
            return None
        orig_rel = f"{dir_rel}/{src.name}" if dir_rel else src.name
        if src.suffix.lower() in common.VIDEO_EXTS:
            return None
        dst_rel = ingest.view_rel_path(orig_rel)
        dst = safe_join(common.VIEW_DIR, dst_rel)
        if dst is None:
            return None
        try:
            if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
                return dst
        except OSError:
            pass
        if ingest.make_view_image(src, dst):
            return dst
        return None

    def serve_view(self, rel: str) -> None:
        p = self._ensure_view(unquote(rel))
        if p is None:
            self.send_json({"error": "view not found"}, 404)
            return
        self.send_file(p)

    def api_zip(self, query: str) -> None:
        """photo/ 配下のフォルダを zip でダウンロードさせる（選択ダウンロード用）。

        GET /api/zip?prefix=2026/202609/20260911_&name=20260911_
        prefix は PHOTO_DIR からの相対フォルダ。name はダウンロード時の zip 名。
        """
        from urllib.parse import parse_qs

        q = parse_qs(query)
        prefix = (q.get("prefix", [""])[0] or "").strip("/")
        base = safe_join(common.PHOTO_DIR, prefix) if prefix else common.PHOTO_DIR
        if base is None or not base.is_dir():
            self.send_json({"error": "folder not found"}, 404)
            return
        name = q.get("name", [""])[0] or base.name or "photos"
        zip_name = f"{re.sub(r'[\\\\/:*?\"<>|]', '_', name)}.zip"
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         f"attachment; filename*=UTF-8''{quote(zip_name)}")
        # ストリーミングするため長さは不明（chunked）
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            for chunk in self._zip_chunks(base, prefix):
                self._write_chunk(chunk)
            self._write_chunk(b"")  # 終端
        except (BrokenPipeError, ConnectionResetError):
            pass

    def api_download_resized(self, query: str) -> None:
        """元画像を縮小してダウンロード／編集用に返す（縦横比は維持）。

        GET /api/download-resized?src=/photo/2026/202609/IMG_0001.jpg&mode=long&size=1024
        mode は long（長辺）/ width（横）/ height（縦）。旧形式の max=<px> も
        長辺指定として受け付ける。src は /photo/<相対パス> または
        /editphoto/<名前>。拡大はせず、指定値より小さい画像は元ファイルを返す。
        """
        from urllib.parse import parse_qs
        import io

        q = parse_qs(query)
        src = (q.get("src", [""])[0] or "").strip()
        mode = (q.get("mode", ["long"])[0] or "long")
        if mode not in SHRINK_MODES:
            mode = "long"
        try:
            size = int(q.get("size", q.get("max", ["1024"]))[0])
        except (TypeError, ValueError):
            size = 1024
        size = max(16, min(8192, size))
        orig = None
        if src.startswith("/editphoto/"):
            name = unquote(src[len("/editphoto/"):]).split("?")[0]
            # 編集フォルダはフラット配置のみ扱う（serve_editphoto と同じ規則）
            orig = safe_join(common.EDIT_PHOTO_DIR, name) if "/" not in name else None
        elif src.startswith("/photo/"):
            orig = safe_join(common.PHOTO_DIR, unquote(src[len("/photo/"):]).split("?")[0])
        if orig is None or not orig.is_file():
            self.send_json({"error": "file not found"}, 404)
            return
        try:
            from PIL import Image, ImageOps
        except ImportError:
            # Pillow 無しでは縮小できない。元画像をそのまま返す。
            self.send_file(orig, download_name=orig.name)
            return
        try:
            with Image.open(orig) as im:
                # WebP アニメ対策で先頭フレームのみ
                try:
                    im.seek(0)
                except Exception:
                    pass
                # Exif Orientation を反映（縮小後の向きが表示どおりになる）
                try:
                    disp = ImageOps.exif_transpose(im)
                except Exception:
                    disp = im
                if disp is None:
                    disp = im
                w, h = disp.size
                if not w or not h:
                    self.send_file(orig, download_name=orig.name)
                    return
                base = max(w, h) if mode == "long" else (w if mode == "width" else h)
                scale = size / base
                if scale >= 1:
                    # 拡大はしない（指定より小さい画像は元のまま）
                    self.send_file(orig, download_name=orig.name)
                    return
                onw, onh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
                # 縮小は表示向きの実ピクセルに対してかける
                resized = disp.resize((onw, onh), Image.LANCZOS)
                suffix = orig.suffix.lower()
                dl_name = orig.name
                if suffix in (".png",):
                    converted = resized.convert("RGBA")
                    fmt, ctype, kwargs = "PNG", "image/png", {"optimize": True}
                elif suffix in (".webp",):
                    converted = resized.convert("RGB")
                    fmt, ctype, kwargs = "WEBP", "image/webp", {"quality": 90, "method": 4}
                else:
                    # jpg/jpeg 以外（heic / tif / bmp / gif 等）は JPEG に変換し、
                    # 名前も実体に合わせて .jpg に替える
                    converted = resized.convert("RGB")
                    fmt, ctype, kwargs = "JPEG", "image/jpeg", {"quality": 90}
                    if suffix not in (".jpg", ".jpeg"):
                        dl_name = str(Path(dl_name).with_suffix(".jpg"))
                buf = io.BytesIO()
                converted.save(buf, fmt, **kwargs)
                data = buf.getvalue()
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": f"resize failed: {e}"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition",
                         f"attachment; filename*=UTF-8''{quote(dl_name)}")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def api_delete(self) -> None:
        """選択した写真を削除する（ファイル実体・サムネイル・DB 行）。

        POST /api/delete {"paths": ["2026/202609/20260911_/IMG_0001.jpg", ...]}
        paths は PHOTO_DIR からの相対パス。"edit/<名>" は編集フォルダ内を
        削除する（DB 行なし・サムネイルキャッシュ削除）。空になった
        日付フォルダは掃除する。
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 1024 * 1024:
            self.send_json({"error": "bad body"}, 400)
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self.send_json({"error": "bad json"}, 400)
            return
        rels = body.get("paths") if isinstance(body, dict) else None
        if not isinstance(rels, list) or not rels or len(rels) > 5000:
            self.send_json({"error": "paths required (1-5000)"}, 400)
            return
        conn = common.get_db()
        deleted, errors = [], []
        touched_dirs = set()
        for rel in rels:
            if not isinstance(rel, str):
                errors.append({"path": str(rel), "error": "bad path"})
                continue
            if rel.startswith("edit/"):
                # 編集フォルダ内のファイル（フラット配置のみ許可）
                name = rel[len("edit/"):]
                dst = safe_join(common.EDIT_PHOTO_DIR, name)
                if dst is None or "/" in name:
                    errors.append({"path": rel, "error": "bad path"})
                    continue
                try:
                    if dst.is_file():
                        dst.unlink()
                    cache = common.THUMB_DIR / "edit" / (Path(name).stem + "_thumb.webp")
                    if cache.is_file():
                        cache.unlink()
                    deleted.append(rel)
                except Exception as e:  # noqa: BLE001
                    errors.append({"path": rel, "error": str(e)})
                continue
            src = safe_join(common.PHOTO_DIR, rel)
            if src is None:
                errors.append({"path": rel, "error": "bad path"})
                continue
            # サムネイル（api_photos と同じ命名則: 元拡張子を除去 + _thumb.webp）
            thumb_rel = Path(rel).with_suffix("").as_posix() + "_thumb.webp"
            thumb = safe_join(common.THUMB_DIR, thumb_rel)
            # ビューア用プレビュー（ingest.view_rel_path と同じ命名則）
            view_rel = Path(rel).with_suffix("").as_posix() + "_view.webp"
            view = safe_join(common.VIEW_DIR, view_rel)
            try:
                if src.is_file():
                    touched_dirs.add(src.parent)
                    src.unlink()
                if thumb is not None and thumb.is_file():
                    touched_dirs.add(thumb.parent)
                    thumb.unlink()
                if view is not None and view.is_file():
                    touched_dirs.add(view.parent)
                    view.unlink()
                conn.execute("DELETE FROM photos WHERE path = ?", (rel,))
                deleted.append(rel)
            except Exception as e:  # noqa: BLE001
                errors.append({"path": rel, "error": str(e)})
        conn.commit()
        # 空になったフォルダを親方向へ掃除する（写真・サムネイル・プレビュー各側、データルート直下まで）
        for root in (common.PHOTO_DIR.resolve(), common.THUMB_DIR.resolve(),
                     common.VIEW_DIR.resolve()):
            for d in sorted(touched_dirs, key=lambda p: len(p.parts), reverse=True):
                try:
                    dp = d.resolve()
                except OSError:
                    continue
                while dp != root and root in dp.parents and dp.is_dir():
                    try:
                        if any(dp.iterdir()):
                            break
                        dp.rmdir()
                    except OSError:
                        break
                    dp = dp.parent
        if deleted:
            # ミラーリング有効時は削除分もターゲットへ反映させるため
            # dirty を立てて監視コピーの対象にする（無効時は無駄な1走査のみ）。
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
        self.send_json({"ok": True, "deleted": deleted, "errors": errors})

    # ------------------------------------------------------------------
    # edit-photo: 編集画像フォルダ（DATA_DIR/edit-photo）
    # ------------------------------------------------------------------
    def api_edits(self) -> None:
        """編集画像フォルダの一覧を写真ライクな形式で返す。

        path は "edit/<ファイル名>" 仮想prefix。一覧・viewer・選択UIで
        そのまま使える（削除は /api/delete が edit/ を受け付ける）。
        """
        from . import exif as exif_mod

        base = common.EDIT_PHOTO_DIR
        photos = []
        if base.is_dir():
            # 「写真」と同じく新しいものが上になるよう更新日時の降順で返す
            def _edit_mtime(p: Path) -> float:
                try:
                    return p.stat().st_mtime
                except OSError:
                    return 0.0
            targets = sorted(
                (p for p in base.iterdir()
                 if p.is_file() and p.suffix.lower() in common.PHOTO_EXTS),
                key=_edit_mtime, reverse=True,
            )
            for p in targets:
                try:
                    st = p.stat()
                    local = datetime.fromtimestamp(st.st_mtime).astimezone()
                except OSError:
                    continue
                try:
                    size = exif_mod.image_size(p)
                except Exception:
                    size = None
                photos.append({
                    "id": f"edit:{p.name}", "path": f"edit/{p.name}",
                    "filename": p.name,
                    "capturedAt": local.isoformat(), "capturedLocal": local.isoformat(),
                    "isVideo": False,
                    "width": size[0] if size else None,
                    "height": size[1] if size else None,
                    "camera": None, "size": st.st_size,
                    "thumb": f"/editthumb/{p.name}?v={int(st.st_mtime)}",
                    "original": f"/editphoto/{p.name}?v={int(st.st_mtime)}",
                })
        self.send_json({"photos": photos, "count": len(photos)})

    def serve_editphoto(self, rel: str) -> None:
        p = safe_join(common.EDIT_PHOTO_DIR, rel)
        if p is None or not p.is_file() or "/" in rel:
            self.send_json({"error": "edit photo not found"}, 404)
            return
        self.send_file(p)

    def _ensure_edit_thumb(self, name: str):
        """編集画像のサムネイルを用意する（THUMB_DIR/edit 配下にキャッシュ）。"""
        src = safe_join(common.EDIT_PHOTO_DIR, name)
        if src is None or not src.is_file() or "/" in name:
            return None
        dst = common.THUMB_DIR / "edit" / (Path(name).stem + "_thumb.webp")
        try:
            if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
                return dst
        except OSError:
            pass
        try:
            from PIL import Image, ImageOps
        except ImportError:
            return None
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(src) as im:
                im.draft("RGB", (common.THUMB_SIZE * 2, common.THUMB_SIZE * 2))
                try:
                    im.seek(0)
                except Exception:
                    pass
                # Exif Orientation を反映（縦写真は縦向きのサムネイルになる）
                try:
                    im = ImageOps.exif_transpose(im)
                except Exception:
                    pass
                if im is None:
                    return None
                im = im.convert("RGB")
                im.thumbnail((common.THUMB_SIZE, common.THUMB_SIZE), Image.LANCZOS)
                im.save(dst, "WEBP", quality=82, method=4)
            return dst
        except Exception:
            return None

    def serve_editthumb(self, rel: str) -> None:
        p = self._ensure_edit_thumb(unquote(rel))
        if p is None:
            # Pillow 無し等の場合はオリジナルをそのまま返す
            orig = safe_join(common.EDIT_PHOTO_DIR, unquote(rel))
            if orig is None or not orig.is_file() or "/" in unquote(rel):
                self.send_json({"error": "thumb not found"}, 404)
                return
            self.send_file(orig)
            return
        self.send_file(p)

    def _read_multipart_file(self):
        """multipart から (fields, filename, payload) を取り出す。"""
        from . import common as C

        if (self.headers.get("Content-Type") or "").lower().startswith("application/x-www-form-urlencoded"):
            return None, "multipart/form-data required"
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r'boundary=([^;]+)', ctype)
        if "multipart/form-data" not in ctype.lower() or not m:
            return None, "multipart/form-data required"
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return None, "empty body"
        if length > C.MAX_UPLOAD:
            return None, "payload too large"
        boundary = m.group(1).strip().strip('"').encode()
        reader = _BodyReader(self.rfile, length)
        fields, filename, payload = {}, None, None
        for field_name, fname, part in stream_multipart(reader, boundary):
            if fname is None:
                if isinstance(part, str):
                    fields[field_name] = part
                continue
            if filename is None and fname:
                filename, payload = fname, part
            elif hasattr(part, "close"):
                part.close()
        if payload is None:
            return None, "file required"
        try:
            if payload.seek(0, 2) > C.MAX_UPLOAD:
                return None, "too large"
            payload.seek(0)
        except Exception:
            return None, "bad file"
        return (fields, filename, payload), None

    def api_edit_save(self) -> None:
        """編集結果を編集画像フォルダへ保存する（multipart file [+ name] [+ src]）。

        src（編集元の path）が分かれば、JPEG の場合のみ元画像の EXIF
        （撮影日時・メーカー・モデル）を引き継ぐ。
        DB 登録はしない（一覧は /api/edits がディスク走査で返す）。
        """
        from . import exif as exif_mod
        from . import ingest

        got, err = self._read_multipart_file()
        if got is None:
            self.send_json({"error": err}, 400)
            return
        fields, filename, payload = got
        try:
            name = ingest.sanitize_filename(fields.get("name") or filename or "edit")
            if not Path(name).suffix:
                name += ".jpg"
            dest_dir = common.EDIT_PHOTO_DIR
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / name
            n = 1
            while dest.exists():
                dest = dest_dir / f"{Path(name).stem}_{n}{Path(name).suffix}"
                n += 1
            with dest.open("wb") as out:
                shutil.copyfileobj(payload, out, length=4 * 1024 * 1024)
            # 編集元の EXIF が分かれば引き継ぐ（JPEG のみ）
            src_rel = (fields.get("src") or "").strip()
            if src_rel:
                if src_rel.startswith("edit/"):
                    sname = src_rel[len("edit/"):]
                    src_file = safe_join(common.EDIT_PHOTO_DIR, sname)
                    if src_file is None or "/" in sname:
                        src_file = None
                else:
                    src_file = safe_join(common.PHOTO_DIR, src_rel)
                if src_file is not None and src_file.is_file():
                    tags = exif_mod.edit_source_tags(src_file)
                    try:
                        head = dest.read_bytes()[:2]
                    except OSError:
                        head = b""
                    if tags.get("datetime") and head == b"\xff\xd8":
                        exif_mod.inject_exif_into_jpeg(
                            dest, tags["datetime"], tags.get("make"), tags.get("model"))
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
            self.send_json({"ok": True, "name": dest.name, "path": f"edit/{dest.name}"})
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e)}, 500)
        finally:
            try:
                payload.close()
            except Exception:
                pass

    def api_edit_overwrite(self) -> None:
        """編集結果で上書き保存する（multipart: path フィールド + file）。

        path が edit/ で始まれば編集フォルダ内を上書き（DB なし・
        サムネイルキャッシュ削除）。通常写真は実体を置き換えて DB
        （サイズ・ hash・縦横・サムネイル）を更新する。
        """
        from . import exif as exif_mod
        from . import ingest

        got, err = self._read_multipart_file()
        if got is None:
            self.send_json({"error": err}, 400)
            return
        fields, _filename, payload = got
        try:
            rel = (fields.get("path") or "").strip()
            if not rel:
                self.send_json({"error": "path required"}, 400)
                return
            data = payload.read()
            if rel.startswith("edit/"):
                name = rel[len("edit/"):]
                dst = safe_join(common.EDIT_PHOTO_DIR, name)
                if dst is None or "/" in name:
                    self.send_json({"error": "bad path"}, 400)
                    return
                dst.parent.mkdir(parents=True, exist_ok=True)
                old_tags = exif_mod.edit_source_tags(dst) if dst.is_file() else None
                dst.write_bytes(data)
                if old_tags and old_tags.get("datetime") and data[:2] == b"\xff\xd8":
                    exif_mod.inject_exif_into_jpeg(
                        dst, old_tags["datetime"], old_tags.get("make"), old_tags.get("model"))
                cache = common.THUMB_DIR / "edit" / (Path(name).stem + "_thumb.webp")
                try:
                    if cache.is_file():
                        cache.unlink()
                except OSError:
                    pass
                try:
                    from . import backup
                    backup.mark_dirty()
                except Exception:
                    pass
                self.send_json({"ok": True, "path": rel})
                return
            dst = safe_join(common.PHOTO_DIR, rel)
            if dst is None or not dst.is_file():
                self.send_json({"error": "photo not found"}, 404)
                return
            # 置き換え前に元画像の EXIF（撮影日時・メーカー・モデル）を読む
            src_tags = exif_mod.edit_source_tags(dst)
            tmp = dst.with_name(dst.name + ".edit-tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dst)
            conn = common.get_db()
            # EXIF 注入は DB 更新より先に行う。注入で size/hash が変わるため、
            # 後に stat・file_hash_of で注入後の値を登録する（stale 防止）。
            # フォールバック日時の解決順は従来通り（src_tags → DB captured_local）。
            prow = conn.execute(
                "SELECT * FROM photos WHERE path=?", (rel,)).fetchone()
            try:
                head = dst.read_bytes()[:2]
            except OSError:
                head = b""
            if head == b"\xff\xd8":
                dt = src_tags.get("datetime")
                if not dt and prow and prow["captured_local"]:
                    dt = exif_mod.local_iso_to_exif(prow["captured_local"])
                if dt:
                    exif_mod.inject_exif_into_jpeg(
                        dst, dt, src_tags.get("make"), src_tags.get("model"))
            try:
                size = exif_mod.image_size(dst)
            except Exception:
                size = None
            st = dst.stat()
            conn.execute(
                """UPDATE photos SET size=?, mtime=?, hash=?,
                          width=?, height=?, thumb_done=0 WHERE path=?""",
                (st.st_size, st.st_mtime, ingest.file_hash_of(dst),
                 size[0] if size else None, size[1] if size else None, rel),
            )
            conn.commit()
            # 古いサムネイルを消して即時再生成する（一覧の表示をすぐ最新化）
            row = conn.execute("SELECT * FROM photos WHERE path=?", (rel,)).fetchone()
            if row and row["thumb_path"]:
                old = safe_join(common.THUMB_DIR, row["thumb_path"])
                try:
                    if old is not None and old.is_file():
                        old.unlink()
                except OSError:
                    pass
            if row:
                ingest.make_thumbnail(row)
            # 古いビューア用プレビューは消す（次回表示時に遅延生成される）
            stale_view = safe_join(
                common.VIEW_DIR, Path(rel).with_suffix("").as_posix() + "_view.webp")
            try:
                if stale_view is not None and stale_view.is_file():
                    stale_view.unlink()
            except OSError:
                pass
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
            self.send_json({"ok": True, "path": rel})
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e)}, 500)
        finally:
            try:
                payload.close()
            except Exception:
                pass

    def api_edit_saveas(self) -> None:
        """編集結果を元画像と同じフォルダに別名保存する
        （multipart: path + name + file）。

        写真が対象。同フォルダに name（重複時は連番）で保存し DB 登録する。
        JPEG なら元画像の EXIF（撮影日時・メーカー・モデル）を引き継ぐため、
        並び順は撮影日時のまま（一番上に来ない）。
        "edit/<名>" が対象なら編集フォルダに保存する（DB 登録なし）。
        """
        from . import exif as exif_mod
        from . import ingest

        got, err = self._read_multipart_file()
        if got is None:
            self.send_json({"error": err}, 400)
            return
        fields, _filename, payload = got
        try:
            src_rel = (fields.get("path") or "").strip()
            name = ingest.sanitize_filename(fields.get("name") or _filename or "edit")
            if not src_rel:
                self.send_json({"error": "path required"}, 400)
                return
            if "/" in name or not name:
                self.send_json({"error": "bad name"}, 400)
                return
            data = payload.read()
            if src_rel.startswith("edit/"):
                src_name = src_rel[len("edit/"):]
                src_file = safe_join(common.EDIT_PHOTO_DIR, src_name)
                if src_file is None or "/" in src_name:
                    self.send_json({"error": "bad path"}, 400)
                    return
                base_dir = common.EDIT_PHOTO_DIR
                in_edit = True
                fallback_dt = None
            else:
                src_file = safe_join(common.PHOTO_DIR, src_rel)
                if src_file is None or not src_file.is_file():
                    self.send_json({"error": "photo not found"}, 404)
                    return
                base_dir = src_file.parent
                in_edit = False
                fallback_dt = None
                conn = common.get_db()
                srow = conn.execute(
                    "SELECT captured_local FROM photos WHERE path=?", (src_rel,)).fetchone()
                if srow and srow["captured_local"]:
                    fallback_dt = exif_mod.local_iso_to_exif(srow["captured_local"])
            tags = (exif_mod.edit_source_tags(src_file)
                    if src_file is not None and src_file.is_file()
                    else {"datetime": None, "make": None, "model": None})
            base_dir.mkdir(parents=True, exist_ok=True)
            dest = base_dir / name
            n = 1
            while dest.exists():
                dest = base_dir / f"{Path(name).stem}_{n}{Path(name).suffix}"
                n += 1
            dest.write_bytes(data)
            dt = tags.get("datetime") or fallback_dt
            if dt and data[:2] == b"\xff\xd8":
                exif_mod.inject_exif_into_jpeg(
                    dest, dt, tags.get("make"), tags.get("model"))
            if in_edit:
                try:
                    from . import backup
                    backup.mark_dirty()
                except Exception:
                    pass
                self.send_json({"ok": True, "path": f"edit/{dest.name}",
                                "filename": dest.name})
                return
            pid = ingest.finalize_upload(dest)
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
            # dest は safe_join で解決済み（シンボリックリンク先）のパスなので、
            # PHOTO_DIR 側も解決してから相対化する（解決しないと ValueError）。
            self.send_json({"ok": True, "id": pid,
                            "path": dest.resolve().relative_to(
                                common.PHOTO_DIR.resolve()).as_posix(),
                            "filename": dest.name})
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e)}, 500)
        finally:
            try:
                payload.close()
            except Exception:
                pass

    def api_rename(self) -> None:
        """ファイル名を変更する（拡張子は維持・同一フォルダ内のみ）。

        POST /api/rename {"path": "2026/202609/20260911_/IMG_0001.jpg", "name": "新しい名前"}
        name は拡張子より前の部分。DB・サムネイルも追従する。
        "edit/<名>" は編集フォルダ内を対象にする。
        """
        from . import ingest

        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        rel = body.get("path") if isinstance(body.get("path"), str) else ""
        rel = rel.strip()
        name = body.get("name") if isinstance(body.get("name"), str) else ""
        if not rel or not name.strip():
            self.send_json({"error": "path and name required"}, 400)
            return
        # 拡張子より前の部分だけ使い、元の拡張子を維持する
        stem = Path(ingest.sanitize_filename(name.strip())).stem.strip(" .")
        if not stem or len(stem) > 120:
            self.send_json({"error": "bad name"}, 400)
            return
        if rel.startswith("edit/"):
            old_name = rel[len("edit/"):]
            if not old_name or "/" in old_name:
                self.send_json({"error": "bad path"}, 400)
                return
            src = safe_join(common.EDIT_PHOTO_DIR, old_name)
            if src is None or not src.is_file():
                self.send_json({"error": "photo not found"}, 404)
                return
            new_name = stem + src.suffix
            if new_name == old_name:
                self.send_json({"ok": True, "path": rel, "filename": old_name})
                return
            dst = safe_join(common.EDIT_PHOTO_DIR, new_name)
            if dst is None or "/" in new_name:
                self.send_json({"error": "bad name"}, 400)
                return
            if dst.exists():
                self.send_json({"error": "already exists"}, 409)
                return
            try:
                os.replace(src, dst)
                cache_old = common.THUMB_DIR / "edit" / (Path(old_name).stem + "_thumb.webp")
                cache_new = common.THUMB_DIR / "edit" / (Path(new_name).stem + "_thumb.webp")
                if cache_old.is_file() and not cache_new.exists():
                    os.replace(cache_old, cache_new)
            except OSError as e:
                self.send_json({"error": str(e)}, 500)
                return
            self.send_json({"ok": True, "path": f"edit/{new_name}", "filename": new_name})
            return
        src = safe_join(common.PHOTO_DIR, rel)
        if src is None or not src.is_file():
            self.send_json({"error": "photo not found"}, 404)
            return
        new_name = stem + src.suffix
        if new_name == src.name:
            self.send_json({"ok": True, "path": rel, "filename": src.name})
            return
        if "/" in new_name:
            self.send_json({"error": "bad name"}, 400)
            return
        dst = src.parent / new_name
        if dst.exists():
            self.send_json({"error": "already exists"}, 409)
            return
        conn = common.get_db()
        row = conn.execute("SELECT * FROM photos WHERE path=?", (rel,)).fetchone()
        if row is None:
            self.send_json({"error": "photo not found"}, 404)
            return
        new_rel = (Path(rel).parent / new_name).as_posix()
        new_thumb_rel = Path(new_rel).with_suffix("").as_posix() + "_thumb.webp"
        try:
            os.replace(src, dst)
            # サムネイルも追従（無ければ生成時に作り直される）
            if row["thumb_path"]:
                old_thumb = safe_join(common.THUMB_DIR, row["thumb_path"])
                new_thumb = safe_join(common.THUMB_DIR, new_thumb_rel)
                if (old_thumb is not None and new_thumb is not None
                        and old_thumb.is_file() and not new_thumb.exists()):
                    new_thumb.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(old_thumb, new_thumb)
            # ビューア用プレビューも追従（無ければ表示時に作り直される）
            old_view_rel = Path(rel).with_suffix("").as_posix() + "_view.webp"
            new_view_rel = Path(new_rel).with_suffix("").as_posix() + "_view.webp"
            old_view = safe_join(common.VIEW_DIR, old_view_rel)
            new_view = safe_join(common.VIEW_DIR, new_view_rel)
            if (old_view is not None and new_view is not None
                    and old_view.is_file() and not new_view.exists()):
                new_view.parent.mkdir(parents=True, exist_ok=True)
                os.replace(old_view, new_view)
            conn.execute("UPDATE photos SET path=?, filename=?, thumb_path=? WHERE path=?",
                         (new_rel, new_name, new_thumb_rel, rel))
            conn.commit()
        except OSError as e:
            self.send_json({"error": str(e)}, 500)
            return
        try:
            from . import backup
            backup.mark_dirty()
        except Exception:
            pass
        self.send_json({"ok": True, "path": new_rel, "filename": new_name})

    def api_rotate(self) -> None:
        """元画像を90度回転して上書き保存する（EXIF維持・サムネイル更新）。

        POST /api/rotate {"path": "2026/202609/20260911_/IMG_0001.jpg",
                          "dir": "left" | "right"}
        left=反時計回り90度、right=時計回り90度。
        "edit/<名>" は編集フォルダ内を対象にする（DB なし・サムネイルキャッシュ削除）。
        動画は対象外。
        """
        from . import exif as exif_mod
        from . import ingest

        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        rel = body.get("path") if isinstance(body.get("path"), str) else ""
        rel = (rel or "").strip()
        direction = body.get("dir") if isinstance(body.get("dir"), str) else ""
        direction = (direction or "").strip().lower()
        if direction not in ("left", "right"):
            self.send_json({"error": "dir must be left or right"}, 400)
            return
        if not rel:
            self.send_json({"error": "path required"}, 400)
            return
        try:
            from PIL import Image, ImageOps
        except ImportError:
            self.send_json({"error": "Pillow not available"}, 500)
            return

        def rotate_file(src: Path) -> tuple[int | None, int | None]:
            """src を90度回転して同形式で上書き保存する。EXIF は維持する。

            戻り値は (width, height)。失敗時は例外を投げる。
            """
            suffix = src.suffix.lower()
            # 回転前に元画像の EXIF（撮影日時・メーカー・モデル）を読む。
            # Pillow の EXIF 引き継ぎが落ちた場合のフォールバック用（JPEG のみ）。
            try:
                src_tags = exif_mod.edit_source_tags(src)
            except Exception:
                src_tags = {"datetime": None, "make": None, "model": None}
            try:
                icc = None
                try:
                    with Image.open(src) as _probe:
                        icc = _probe.info.get("icc_profile")
                except Exception:
                    icc = None
            except Exception:
                icc = None
            with Image.open(src) as im:
                orig_format = (im.format or "").upper()
                # Exif Orientation を正規化してから回転する
                try:
                    im = ImageOps.exif_transpose(im)
                except Exception:
                    pass
                if im is None:
                    raise ValueError("exif_transpose failed")
                op = Image.ROTATE_90 if direction == "left" else Image.ROTATE_270
                # アニメGIFは全フレームを回転する
                is_animated_gif = (
                    suffix == ".gif"
                    and getattr(im, "format", "") == "GIF"
                    and getattr(im, "n_frames", 1) > 1
                )
                if is_animated_gif:
                    frames = []
                    try:
                        n = im.n_frames
                    except Exception:
                        n = 1
                    for i in range(n):
                        try:
                            im.seek(i)
                        except Exception:
                            break
                        f = ImageOps.exif_transpose(im.copy())
                        frames.append(f.transpose(op))
                    if not frames:
                        raise ValueError("gif decode failed")
                    tmp = src.with_name(src.name + ".rotate-tmp")
                    first, rest = frames[0], frames[1:]
                    first.save(tmp, format="GIF", save_all=True,
                               append_images=rest, loop=0)
                    os.replace(tmp, src)
                    return frames[0].size
                im = im.transpose(op)
                # EXIF は Orientation=1（正位置）に正規化して引き継ぐ
                exif_bytes = None
                try:
                    ex = im.getexif()
                    if ex is not None and len(ex) > 0:
                        try:
                            ex[0x0112] = 1
                        except Exception:
                            pass
                        exif_bytes = ex.tobytes()
                except Exception:
                    exif_bytes = None
                if exif_bytes is None:
                    try:
                        exif_bytes = im.info.get("exif")
                    except Exception:
                        exif_bytes = None
                tmp = src.with_name(src.name + ".rotate-tmp")
                try:
                    if suffix in (".jpg", ".jpeg"):
                        if im.mode in ("RGBA", "LA", "PA", "P"):
                            im = im.convert("RGB")
                        kw: dict = {"format": "JPEG", "quality": 95,
                                    "subsampling": 1}
                        if exif_bytes:
                            kw["exif"] = exif_bytes
                        if icc:
                            kw["icc_profile"] = icc
                        im.save(tmp, **kw)
                    elif suffix == ".png":
                        kw = {"format": "PNG", "optimize": True}
                        if exif_bytes:
                            kw["exif"] = exif_bytes
                        if icc:
                            kw["icc_profile"] = icc
                        im.save(tmp, **kw)
                    elif suffix == ".webp":
                        kw = {"format": "WEBP", "quality": 92, "method": 4}
                        if exif_bytes:
                            kw["exif"] = exif_bytes
                        if icc:
                            kw["icc_profile"] = icc
                        im.save(tmp, **kw)
                    elif suffix in (".tif", ".tiff"):
                        kw = {"format": "TIFF"}
                        if exif_bytes:
                            kw["exif"] = exif_bytes
                        im.save(tmp, **kw)
                    elif suffix == ".bmp":
                        im.save(tmp, format="BMP")
                    elif suffix == ".gif":
                        im.save(tmp, format="GIF")
                    else:
                        # heic/heif/avif 等: 元フォーマットで保存を試みる
                        fmt = orig_format or suffix.lstrip(".").upper()
                        kw = {"format": fmt}
                        if exif_bytes and fmt in ("JPEG", "PNG", "WEBP", "TIFF"):
                            kw["exif"] = exif_bytes
                        if fmt == "JPEG":
                            if im.mode in ("RGBA", "LA", "PA", "P"):
                                im = im.convert("RGB")
                            kw.setdefault("quality", 95)
                        im.save(tmp, **kw)
                except Exception:
                    try:
                        if tmp.is_file():
                            tmp.unlink()
                    except OSError:
                        pass
                    raise
                os.replace(tmp, src)
                # JPEG は Pillow の EXIF 引き継ぎが落ちることがあるため、
                # 撮影日時が消えていたら日時・メーカー・モデルだけ補う
                if suffix in (".jpg", ".jpeg"):
                    try:
                        head = src.read_bytes()[:2]
                    except OSError:
                        head = b""
                    if head == b"\xff\xd8" and src_tags.get("datetime"):
                        try:
                            cur = exif_mod.edit_source_tags(src)
                        except Exception:
                            cur = {"datetime": None}
                        if not cur.get("datetime"):
                            exif_mod.inject_exif_into_jpeg(
                                src, src_tags["datetime"],
                                src_tags.get("make"), src_tags.get("model"))
                return im.size[0], im.size[1]

        if rel.startswith("edit/"):
            name = rel[len("edit/"):]
            dst = safe_join(common.EDIT_PHOTO_DIR, name)
            if dst is None or "/" in name or not dst.is_file():
                self.send_json({"error": "photo not found"}, 404)
                return
            if dst.suffix.lower() in common.VIDEO_EXTS:
                self.send_json({"error": "video not supported"}, 400)
                return
            try:
                rotate_file(dst)
            except Exception as e:  # noqa: BLE001
                self.send_json({"error": f"rotate failed: {e}"}, 500)
                return
            cache = common.THUMB_DIR / "edit" / (Path(name).stem + "_thumb.webp")
            try:
                if cache.is_file():
                    cache.unlink()
            except OSError:
                pass
            try:
                from . import backup
                backup.mark_dirty()
            except Exception:
                pass
            try:
                v = int(dst.stat().st_mtime)
            except OSError:
                v = int(time.time())
            self.send_json({
                "ok": True, "path": rel, "filename": dst.name,
                "thumb": f"/editthumb/{name}?v={v}",
                "original": f"/editphoto/{name}?v={v}",
            })
            return
        dst = safe_join(common.PHOTO_DIR, rel)
        if dst is None or not dst.is_file():
            self.send_json({"error": "photo not found"}, 404)
            return
        if dst.suffix.lower() in common.VIDEO_EXTS:
            self.send_json({"error": "video not supported"}, 400)
            return
        try:
            rotate_file(dst)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": f"rotate failed: {e}"}, 500)
            return
        conn = common.get_db()
        try:
            size = exif_mod.image_size(dst)
        except Exception:
            size = None
        try:
            st = dst.stat()
        except OSError as e:
            self.send_json({"error": str(e)}, 500)
            return
        conn.execute(
            """UPDATE photos SET size=?, mtime=?, hash=?,
                      width=?, height=?, thumb_done=0 WHERE path=?""",
            (st.st_size, st.st_mtime, ingest.file_hash_of(dst),
             size[0] if size else None, size[1] if size else None, rel),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM photos WHERE path=?", (rel,)).fetchone()
        if row and row["thumb_path"]:
            old = safe_join(common.THUMB_DIR, row["thumb_path"])
            try:
                if old is not None and old.is_file():
                    old.unlink()
            except OSError:
                pass
        if row:
            ingest.make_thumbnail(row)
        stale_view = safe_join(
            common.VIEW_DIR, Path(rel).with_suffix("").as_posix() + "_view.webp")
        try:
            if stale_view is not None and stale_view.is_file():
                stale_view.unlink()
        except OSError:
            pass
        try:
            from . import backup
            backup.mark_dirty()
        except Exception:
            pass
        v = int(st.st_mtime)
        self.send_json({
            "ok": True, "path": rel, "filename": dst.name,
            "width": size[0] if size else None,
            "height": size[1] if size else None,
            "size": st.st_size, "mtime": v,
            "thumb": f"/thumb/{Path(rel).with_suffix('').as_posix()}_thumb.webp?v={v}",
            "view": f"/view/{ingest.view_rel_path(rel)}?v={v}",
            "original": f"/photo/{rel}?v={v}",
        })

    def _read_json_body(self, max_len: int = 1024 * 1024):
        """JSON ボディを読む。失敗時は None。"""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > max_len:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return None

    def api_shrink_config_save(self) -> None:
        """縮小設定（基準とサイズ）を保存する。"""
        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        cfg = load_shrink_config()
        if "mode" in body:
            if body["mode"] not in SHRINK_MODES:
                self.send_json({"error": "invalid mode"}, 400)
                return
            cfg["mode"] = body["mode"]
        if "size" in body:
            try:
                size = int(body["size"])
            except (TypeError, ValueError):
                self.send_json({"error": "invalid size"}, 400)
                return
            if size not in SHRINK_SIZES:
                self.send_json({"error": "invalid size"}, 400)
                return
            cfg["size"] = size
        try:
            save_shrink_config(cfg)
        except OSError as e:
            self.send_json({"error": f"save failed: {e}"}, 500)
            return
        self.send_json({"ok": True, **cfg})

    def api_custom_filter_save(self) -> None:
        """調整値を新規フィルターとして登録する（同名は上書き）。"""
        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        name = str(body.get("name") or "").strip()[:50]
        if not name:
            self.send_json({"error": "name required"}, 400)
            return
        entry = {"name": name}
        for k in CUSTOM_FILTER_KEYS:
            try:
                entry[k] = max(-100, min(100, int(body.get(k, 0))))
            except (TypeError, ValueError):
                entry[k] = 0
        filters = [f for f in load_custom_filters() if f["name"] != name]
        filters.append(entry)
        try:
            save_custom_filters(filters)
        except OSError as e:
            self.send_json({"error": f"save failed: {e}"}, 500)
            return
        self.send_json({"ok": True, "filters": filters})

    def api_custom_filter_delete(self) -> None:
        """登録フィルターを名前で削除する。"""
        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        name = str(body.get("name") or "").strip()
        filters = [f for f in load_custom_filters() if f["name"] != name]
        try:
            save_custom_filters(filters)
        except OSError as e:
            self.send_json({"error": f"save failed: {e}"}, 500)
            return
        self.send_json({"ok": True, "filters": filters})

    def api_backup_config(self) -> None:
        """バックアップ設定を返す（パスワードはマスク）。"""
        from . import backup

        cfg = backup.load_config()
        ssh = dict(cfg.get("ssh") or {})
        ssh["password"] = "****" if ssh.get("password") else ""
        self.send_json({
            "source": cfg.get("source"), "target": cfg.get("target"),
            "mirror": bool(cfg.get("mirror", False)),
            "ssh": ssh, "watch": cfg.get("watch"),
            "fixedOptions": backup.FIXED_OPTS,
            "exclude": backup.EXCLUDE_UPLOAD_TMP,
            "intervals": backup.WATCH_INTERVALS,
            "rsyncAvailable": backup.rsync_available(),
            "watching": backup.is_watching(),
            "lastRun": cfg.get("lastRun"),
        })

    def api_backup_save(self) -> None:
        """バックアップ設定を保存する。"""
        from . import backup

        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        cfg = backup.load_config()
        for k in ("source", "target"):
            if k in body and isinstance(body[k], str):
                cfg[k] = body[k].strip()
        if "mirror" in body:
            cfg["mirror"] = bool(body["mirror"])
        if isinstance(body.get("ssh"), dict):
            for k in ("enabled", "host", "user", "port", "key", "password"):
                if k in body["ssh"]:
                    v = body["ssh"][k]
                    cfg["ssh"][k] = bool(v) if k == "enabled" else (str(v) if v is not None else "")
            # "****" のままなら既存パスワードを維持する
            if body["ssh"].get("password") in (None, "", "****"):
                cfg["ssh"]["password"] = backup.load_config()["ssh"].get("password", "")
        if isinstance(body.get("watch"), dict):
            if "enabled" in body["watch"]:
                cfg["watch"]["enabled"] = bool(body["watch"]["enabled"])
            if "mode" in body["watch"]:
                cfg["watch"]["mode"] = str(body["watch"]["mode"])
            if "intervalSec" in body["watch"]:
                try:
                    cfg["watch"]["intervalSec"] = int(body["watch"]["intervalSec"])
                except (TypeError, ValueError):
                    pass
            if "times" in body["watch"]:
                cfg["watch"]["times"] = body["watch"]["times"]
            if "days" in body["watch"]:
                cfg["watch"]["days"] = body["watch"]["days"]
            cfg["watch"] = backup.normalize_watch(cfg["watch"])
        err = backup.validate_config(cfg)
        if err:
            self.send_json({"error": err}, 400)
            return
        backup.save_config(cfg)
        backup.set_watch(bool(cfg["watch"].get("enabled")))
        self.send_json({"ok": True})

    def api_backup_run(self) -> None:
        """バックアップを今すぐ実行する（バックグラウンド）。"""
        from . import backup

        r = backup.run_async(detail="manual")
        if r.get("alreadyRunning"):
            self.send_json({"error": "already running"}, 409)
            return
        self.send_json({"ok": True, "started": True})

    def api_backup_status(self) -> None:
        """バックアップの状態・前回結果を返す。"""
        from . import backup

        st = backup.status()
        st["watching"] = backup.is_watching()
        self.send_json(st)

    def api_backup_watch(self) -> None:
        """監視の開始・停止。"""
        from . import backup

        body = self._read_json_body() or {}
        enabled = bool(body.get("enabled"))
        cfg = backup.load_config()
        cfg["watch"]["enabled"] = enabled
        backup.save_config(cfg)
        r = backup.set_watch(enabled)
        self.send_json({"ok": True, "watching": r.get("watching", False)})

    def _backup_ssh_from_body(self, body: dict) -> dict:
        """リクエストボディ→SSH設定dict。無ければ保存済み設定を使う。"""
        from . import backup

        if isinstance(body.get("ssh"), dict):
            ssh = dict(backup.load_config().get("ssh") or {})
            for k in ("enabled", "host", "user", "port", "key", "password"):
                if k in body["ssh"]:
                    v = body["ssh"][k]
                    ssh[k] = bool(v) if k == "enabled" else (str(v) if v is not None else "")
            if body["ssh"].get("password") in (None, "", "****"):
                ssh["password"] = backup.load_config()["ssh"].get("password", "")
            return ssh
        return dict(backup.load_config().get("ssh") or {})

    def api_backup_ssh_test(self) -> None:
        """SSH接続だけ確認する（保存不要。接続エラー切り分け用）。"""
        from . import backup

        body = self._read_json_body() or {}
        ssh = self._backup_ssh_from_body(body)
        r = backup.test_ssh_connection(ssh)
        if r.get("ok"):
            self.send_json({"ok": True, "message": r.get("message", "SSH接続OK"),
                            "diagnostics": r.get("diagnostics")})
        else:
            out: dict = {"ok": False, "error": r.get("error", "ssh failed"),
                         "diagnostics": r.get("diagnostics")}
            if r.get("hostKeyChanged"):
                out["hostKeyChanged"] = True
                out["hostKey"] = r.get("hostKey")
            self.send_json(out, 400)

    def api_backup_ssh_hostkey_fix(self) -> None:
        """ホスト鍵変更時の古い鍵削除＋新規登録（確認表示の承諾後のみ呼ぶ）。"""
        from . import backup

        body = self._read_json_body() or {}
        ssh = self._backup_ssh_from_body(body)
        host = (ssh.get("host") or "").strip()
        if not host and isinstance(body, dict):
            host = (str(body.get("host") or "")).strip()
        port = (ssh.get("port") or "22") if isinstance(ssh, dict) else "22"
        if not host:
            self.send_json({"ok": False, "error": "ssh host required"}, 400)
            return
        r = backup.fix_host_key(host, port)
        if r.get("ok"):
            self.send_json({"ok": True, "message": r.get("message", "updated"),
                            "fingerprints": r.get("fingerprints", []),
                            "knownHosts": r.get("knownHosts", ""),
                            "log": r.get("log", "")})
        else:
            self.send_json({"ok": False, "error": r.get("error", "fix failed"),
                            "log": r.get("log", "")}, 500)

    def api_backup_sshpass_install(self) -> None:
        """sshpass をサーバー側に自動導入する（未導入時の確認用）。"""
        from . import backup

        body = self._read_json_body() or {}
        skip_update = bool(body.get("skipUpdate", False)) if isinstance(body, dict) else False
        r = backup.install_sshpass(skip_update=skip_update)
        if r.get("ok"):
            self.send_json({"ok": True, "message": r.get("message", "installed"),
                            "already": bool(r.get("already", False)),
                            "aptUpdateFailed": bool(r.get("aptUpdateFailed", False)),
                            "log": r.get("log", "")})
        else:
            self.send_json({"ok": False, "error": r.get("error", "install failed"),
                            "hint": r.get("hint", ""),
                            "canRetryWithoutUpdate": bool(r.get("canRetryWithoutUpdate", False)),
                            "needsManual": bool(r.get("needsManual", False)),
                            "manualCommand": r.get("manualCommand", ""),
                            "log": r.get("log", "")}, 500)

    def api_backup_target_check(self) -> None:
        """ターゲットフォルダの確認。無い場合は作成する（mkdir -p）。"""
        from . import backup

        body = self._read_json_body() or {}
        target = body.get("target")
        if not isinstance(target, str) or not target:
            target = backup.load_config().get("target") or ""
        ssh = self._backup_ssh_from_body(body)
        r = backup.check_target(target, ssh, create=True)
        if r.get("ok"):
            self.send_json({"ok": True, "created": bool(r.get("created")),
                            "message": r.get("message", "OK")})
        else:
            self.send_json({"ok": False, "error": r.get("error", "target check failed")}, 400)

    def api_import(self) -> None:
        """サーバ上のフォルダから取り込む（バックグラウンド実行）。

        POST /api/import {"src": "/media/usb/DCIM"}
        `python3 -m selfphoto.ingest import SRC` と同じ処理。
        """
        body = self._read_json_body()
        if not isinstance(body, dict):
            self.send_json({"error": "bad json"}, 400)
            return
        src = body.get("src") if isinstance(body.get("src"), str) else ""
        src = (src or "").strip()
        if not src:
            self.send_json({"error": "src required"}, 400)
            return
        if not Path(src).is_dir():
            self.send_json({"error": f"not a directory: {src}"}, 400)
            return
        with _IMPORT_LOCK:
            if _IMPORT_STATE["running"]:
                self.send_json({"error": "already running"}, 409)
                return
            _IMPORT_STATE["running"] = True
            _IMPORT_STATE["last"] = None
            _IMPORT_STATE["progress"] = None
        t = threading.Thread(target=_run_import_job, args=(src,), daemon=True)
        t.start()
        self.send_json({"ok": True, "started": True, "src": src})

    def api_import_status(self) -> None:
        """取り込みの状態・前回結果を返す（実行中は進捗 {done,total,current} 付き）。"""
        with _IMPORT_LOCK:
            st = {"running": _IMPORT_STATE["running"],
                  "lastRun": _IMPORT_STATE["last"],
                  "progress": _IMPORT_STATE["progress"]}
        self.send_json(st)

    def api_scan(self) -> None:
        """既存の selfphoto-data から取り込む（バックグラウンド実行）。

        POST /api/scan（ボディ不要）
        `python3 -m selfphoto.ingest scan` と同じ処理。
        """
        with _SCAN_LOCK:
            if _SCAN_STATE["running"]:
                self.send_json({"error": "already running"}, 409)
                return
            _SCAN_STATE["running"] = True
            _SCAN_STATE["last"] = None
            _SCAN_STATE["progress"] = None
        t = threading.Thread(target=_run_scan_job, daemon=True)
        t.start()
        self.send_json({"ok": True, "started": True})

    def api_scan_status(self) -> None:
        """scan の状態・前回結果を返す（実行中は進捗 {done,total,current} 付き）。"""
        with _SCAN_LOCK:
            st = {"running": _SCAN_STATE["running"],
                  "lastRun": _SCAN_STATE["last"],
                  "progress": _SCAN_STATE["progress"]}
        self.send_json(st)

    # ------------------------------------------------------------------
    # sync: 別PCとの片方向同期（同期先が同期元から pull）
    # ------------------------------------------------------------------
    def api_sync_config_save(self) -> None:
        try:
            body = self._read_json_body()
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
            return
        if not isinstance(body, dict):
            self.send_json({"ok": False, "error": "bad request"}, 400)
            return
        role = body.get("role", "")
        peer = body.get("peer", "")
        peer = peer.strip() if isinstance(peer, str) else ""
        peer_name = body.get("peer_name", "")
        peer_name = peer_name.strip()[:100] if isinstance(peer_name, str) else ""
        sync_time = body.get("sync_time", "")
        sync_time = sync_time.strip() if isinstance(sync_time, str) else ""
        if role not in (SYNC_ROLE_SOURCE, SYNC_ROLE_DEST):
            self.send_json({"ok": False,
                            "error": "同期元・同期先のいずれかを指定してください"}, 400)
            return
        if peer and not is_valid_peer_url(peer):
            self.send_json({"ok": False, "error": "同期先のURLが不正です"}, 400)
            return
        if not valid_sync_time(sync_time):
            self.send_json({"ok": False,
                            "error": "同期時刻は HH:MM 形式で指定してください"}, 400)
            return
        cfg = load_sync_config()
        old_sync_time = cfg.get("sync_time", "")
        cfg["role"] = role
        cfg["peer"] = peer
        cfg["peer_name"] = peer_name
        cfg["sync_time"] = sync_time
        if sync_time != old_sync_time:
            # 同期時刻が変わったら当日の同期済みフラグをリセットし、
            # その日のうちに即時テストできるようにする。
            set_sync_notice(
                cfg, "同期時刻を変更したため、当日の同期済みフラグをリセットしました",
                reset_sync=True)
        save_sync_config(cfg)
        # 相手側の役割を反対にそろえる（相手が旧バージョン等で失敗しても保存自体は成功扱い）
        peer_notified, peer_message = False, ""
        if peer and body.get("notify_peer", True):
            opposite = SYNC_ROLE_DEST if role == SYNC_ROLE_SOURCE else SYNC_ROLE_SOURCE
            try:
                _http_post_json(peer.rstrip("/") + "/api/sync/role",
                                {"role": opposite, "peer_url": get_self_base_url(),
                                 "peer_name": get_self_host_name(),
                                 "sync_time": sync_time}, timeout=15)
                peer_notified = True
                peer_message = "相手側を「%s」に切り替え、同期時刻（%s）を共有しました" % (
                    "同期先" if opposite == SYNC_ROLE_DEST else "同期元", sync_time)
            except Exception as e:  # noqa: BLE001
                peer_message = ("相手側への通知に失敗しました"
                                "（相手のselfphotoを最新版に更新してください）: %s" % e)
        self.send_json({"ok": True, "peer_notified": peer_notified,
                        "peer_message": peer_message})

    def api_sync_role(self) -> None:
        """相手PCからの役割連動用。自分の役割を相手の反対に設定し、同期時刻も共有する。"""
        try:
            body = self._read_json_body()
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
            return
        if not isinstance(body, dict):
            self.send_json({"ok": False, "error": "bad request"}, 400)
            return
        role = body.get("role", "")
        peer_url = body.get("peer_url", "")
        peer_url = peer_url.strip() if isinstance(peer_url, str) else ""
        peer_name = body.get("peer_name", "")
        peer_name = peer_name.strip()[:100] if isinstance(peer_name, str) else ""
        if role not in (SYNC_ROLE_SOURCE, SYNC_ROLE_DEST):
            self.send_json({"ok": False, "error": "invalid role"}, 400)
            return
        if peer_url and not is_valid_peer_url(peer_url):
            self.send_json({"ok": False, "error": "invalid peer_url"}, 400)
            return
        cfg = load_sync_config()
        old_sync_time = cfg.get("sync_time", "")
        cfg["role"] = role
        if peer_url:
            cfg["peer"] = peer_url
            cfg["peer_name"] = peer_name
        # 同期時刻も共有する（旧バージョンからは送られてこないため任意扱い）。
        # 形式が正しい場合のみ反映し、不正な値では役割の更新を妨げない。
        sync_time = body.get("sync_time", "")
        sync_time = sync_time.strip() if isinstance(sync_time, str) else ""
        if valid_sync_time(sync_time):
            cfg["sync_time"] = sync_time
        if valid_sync_time(sync_time) and sync_time != old_sync_time:
            # 相手側で時刻が変わった場合も当日の同期済みフラグをリセットし、
            # その日のうちに即時テストできるようにする。
            set_sync_notice(
                cfg, "同期時刻を変更したため、当日の同期済みフラグをリセットしました",
                reset_sync=True)
        save_sync_config(cfg)
        self.send_json({"ok": True, "role": role, "sync_time": cfg.get("sync_time", "")})

    def api_sync_files(self) -> None:
        """同期元がファイルチャンクを返す。{"chunks": [{rel, offset, length}]}"""
        try:
            body = self._read_json_body(max_len=SYNC_MAX_BODY)
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
            return
        chunks = body.get("chunks") if isinstance(body, dict) else None
        # 受信側は SYNC_PULL_CHUNKS_PER_REQ チャンクずつ要求する。
        # 上限は SYNC_MAX_CHUNKS に抑え、巨大な一括要求で送信側の
        # ヒープが膨張しないようにする。
        if not isinstance(chunks, list) or not chunks or len(chunks) > SYNC_MAX_CHUNKS:
            self.send_json({"ok": False, "error": "chunks required (1-16)"}, 400)
            return
        total = 0
        for c in chunks:
            if not isinstance(c, dict):
                self.send_json({"ok": False, "error": "bad chunk"}, 400)
                return
            try:
                ln = int(c.get("length") or 0)
            except (TypeError, ValueError):
                self.send_json({"ok": False, "error": "bad chunk"}, 400)
                return
            if ln < 0 or ln > SYNC_CHUNK_LEN:
                self.send_json({"ok": False, "error": "bad chunk length"}, 400)
                return
            total += ln
            if total > SYNC_MAX_BATCH + SYNC_CHUNK_LEN:
                self.send_json({"ok": False, "error": "batch too large"}, 400)
                return
        files = []
        for c in chunks:
            rel = c.get("rel")
            if not isinstance(rel, str):
                self.send_json({"ok": False, "error": "bad rel"}, 400)
                return
            try:
                files.append(read_sync_chunk(rel, c.get("offset") or 0,
                                             c.get("length") or 0))
            except FileNotFoundError:
                self.send_json({"ok": False, "error": f"not found: {rel}"}, 404)
                return
            except ValueError:
                self.send_json({"ok": False, "error": f"bad rel: {rel}"}, 400)
                return
            except OSError as e:
                self.send_json({"ok": False, "error": f"read failed: {e}"}, 500)
                return
        self.send_json({"files": files})

    def api_sync_run(self) -> None:
        cfg = load_sync_config()
        peer = (cfg.get("peer") or "").strip()
        if not peer:
            self.send_json({"ok": False,
                            "error": "同期相手が未設定です。先に相手を選択して保存してください"},
                           400)
            return
        if not _SYNC_RUN_LOCK.acquire(blocking=False):
            self.send_json({"ok": False,
                            "error": "同期を実行中です。しばらく待ってください"}, 409)
            return
        try:
            if cfg.get("role") == SYNC_ROLE_DEST:
                try:
                    exported_at = run_sync_pull(peer)
                except (ValueError, RuntimeError) as e:
                    mark_sync_result(False, f"手動同期に失敗しました: {e}")
                    _notify_sync_source(peer, "", False, str(e))
                    self.send_json({"ok": False, "error": str(e)}, 500)
                    return
                self.send_json({"ok": True, "direction": "pull",
                                "message": f"同期元から取得しました（{exported_at}）"})
            elif cfg.get("role") == SYNC_ROLE_SOURCE:
                # 同期元側の「今すぐ同期」は相手（同期先）に pull 実行を指示する
                try:
                    trigger_remote_pull(peer)
                except (ValueError, RuntimeError) as e:
                    mark_sync_result(False, f"手動同期に失敗しました: {e}")
                    self.send_json({"ok": False, "error": str(e)}, 500)
                    return
                # 指示を送った時点で同期元の表示も更新する。
                # pull 完了・失敗時は同期先からの /api/sync/done 通知で
                # 「送信」結果に上書きされる。
                mark_sync_result(
                    True, "相手側で同期を開始しました。"
                          "完了後に送信結果に更新されます")
                self.send_json({"ok": True, "direction": "trigger",
                                "message": "相手側で同期を開始しました。"
                                           "完了は相手側の同期状態で確認してください"})
            else:
                self.send_json({"ok": False, "error": "役割が不正です"}, 400)
        finally:
            try:
                _SYNC_RUN_LOCK.release()
            except RuntimeError:
                pass

    def api_sync_trigger(self) -> None:
        """同期元からの指示で pull をバックグラウンド実行する。"""
        try:
            body = self._read_json_body()
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
            return
        if body is not None and not isinstance(body, dict):
            self.send_json({"ok": False, "error": "bad request"}, 400)
            return
        cfg = load_sync_config()
        peer = (cfg.get("peer") or "").strip()
        if not peer:
            self.send_json({"ok": False, "error": "同期相手が未設定です"}, 400)
            return
        if not _SYNC_RUN_LOCK.acquire(blocking=False):
            self.send_json({"ok": False, "error": "同期を実行中です"}, 409)
            return
        _SYNC_RUN_LOCK.release()
        threading.Thread(target=_bg_sync_pull, args=(peer,), daemon=True).start()
        self.send_json({"ok": True, "started": True})

    def api_sync_stop(self) -> None:
        try:
            body = self._read_json_body()
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
            return
        if body is not None and not isinstance(body, dict):
            self.send_json({"ok": False, "error": "bad request"}, 400)
            return
        cfg = load_sync_config()
        old_peer = (cfg.get("peer") or "").strip()
        cfg["peer"] = ""
        cfg["peer_name"] = ""
        set_sync_notice(
            cfg, f"同期を停止しました（{datetime.now().isoformat(timespec='seconds')}）")
        save_sync_config(cfg)
        peer_notified, peer_message = False, ""
        if old_peer and (body or {}).get("notify_peer", True):
            try:
                r = _http_post_json(old_peer.rstrip("/") + "/api/sync/unlink",
                                    {"peer_url": get_self_base_url()}, timeout=15)
                peer_notified = bool(isinstance(r, dict) and r.get("unlinked"))
                peer_message = ("相手側の同期設定も解除しました" if peer_notified
                                else "相手側への通知は届きましたが、"
                                     "相手の相手指定は既に外れていました")
            except Exception as e:  # noqa: BLE001
                peer_message = ("相手側への通知に失敗しました"
                                "（相手のselfphotoを最新版に更新するか、"
                                f"相手側でも停止してください）: {e}")
        self.send_json({"ok": True, "peer_notified": peer_notified,
                        "peer_message": peer_message})

    def api_sync_done(self) -> None:
        """同期先からの完了通知で同期元の表示を更新する。

        pull 型同期のため同期先だけで mark_sync_result すると同期元の
        sync_config.json が更新されず、同期元の表示に反映されない。
        同期先は run_sync_pull の成功・失敗後にここへ通知する。
        """
        try:
            body = self._read_json_body()
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
            return
        if not isinstance(body, dict):
            self.send_json({"ok": False, "error": "bad request"}, 400)
            return
        peer_url = body.get("peer_url", "")
        peer_url = peer_url.strip().rstrip("/") if isinstance(peer_url, str) else ""
        cfg = load_sync_config()
        expected = (cfg.get("peer") or "").strip().rstrip("/")
        if expected and peer_url and expected != peer_url:
            self.send_json({"ok": False, "error": "peer mismatch"}, 403)
            return
        exported_at = body.get("exported_at", "")
        exported_at = exported_at.strip() if isinstance(exported_at, str) else ""
        ok = bool(body.get("ok", True))
        message = body.get("message", "")
        message = str(message or "")[:300]
        if ok:
            mark_sync_result(
                True, f"同期しました（送信・{exported_at}）" if exported_at
                else "同期しました（送信）")
        else:
            mark_sync_result(
                False, f"同期（送信）に失敗しました: {message}" if message
                else "同期（送信）に失敗しました")
        self.send_json({"ok": True})

    def api_sync_unlink(self) -> None:
        """相手PCからの停止連動用。相手が同期を停止したら自分の相手指定も外す。"""
        try:
            body = self._read_json_body()
        except ValueError as e:
            self.send_json({"ok": False, "error": str(e)}, 400)
            return
        if not isinstance(body, dict):
            self.send_json({"ok": False, "error": "bad request"}, 400)
            return
        peer_url = body.get("peer_url", "")
        peer_url = peer_url.strip().rstrip("/") if isinstance(peer_url, str) else ""
        cfg = load_sync_config()
        unlinked = False
        if peer_url and (cfg.get("peer") or "").rstrip("/") == peer_url:
            cfg["peer"] = ""
            cfg["peer_name"] = ""
            set_sync_notice(cfg, "相手側で同期が停止されたため、相手指定を解除しました")
            save_sync_config(cfg)
            unlinked = True
        self.send_json({"ok": True, "unlinked": unlinked})

    def _write_chunk(self, data: bytes) -> None:
        if data:
            self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
        else:
            self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    @staticmethod
    def _zip_chunks(base: Path, prefix: str):
        """base 以下の対応拡張子ファイルを zip 形式で逐次 yield する。"""
        files = sorted(
            (p for p in base.rglob("*")
             if p.is_file() and p.suffix.lower() in common.SUPPORTED_EXTS),
            key=lambda p: str(p),
        )
        with tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024) as buf:
            # ZipFile はシーク可能な出力を要求するため、スプールに書いて
            # 順次読み出す方式でストリーミングする
            with zipfile.ZipFile(file=buf, mode="w", compression=zipfile.ZIP_STORED) as zf:
                last_flush = 0
                for p in files:
                    rel = p.relative_to(base).as_posix()
                    arcname = f"{prefix}/{rel}" if prefix else rel
                    with p.open("rb") as src, zf.open(arcname, "w") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
                    pos = buf.tell()
                    if pos - last_flush >= 512 * 1024:
                        buf.seek(last_flush)
                        yield buf.read(pos - last_flush)
                        last_flush = pos
                # 中央ディレクトリを書き込むため close が返るまで flush しない
            buf.seek(last_flush)
            rest = buf.read()
            if rest:
                yield rest

    # ------------------------------------------------------------------
    # HTML
    # ------------------------------------------------------------------
    def send_html(self) -> None:
        body = PAGE.replace("{__VERSION__}", common.VERSION).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


PAGE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<link rel="icon" type="image/png" href="/favicon.ico">
<link rel="icon" type="image/png" sizes="32x32" href="/icon/selfphotofav.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="selfphoto">
<title>selfphoto</title>
<style>
:root {
  --bg: #0e0f11; --fg: #e8eaed; --muted: #9aa0a6; --accent: #4c8dff;
  --card: #17181b; --chip: #26282d; --sidebar: #131417; --line: #232529;
}
* { box-sizing: border-box; }
html, body { margin: 0; height: 100%; }
body {
  background: var(--bg); color: var(--fg);
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans JP", sans-serif;
}
/* ビューア・編集画面は全画面オーバーレイのため、開いている間は背面の
   スクロールを止める（右端のネイティブスクロールバーも消える）。 */
body.modal-open { overflow: hidden; }
/* ---------------- sidebar ---------------- */
#sidebar {
  position: fixed; top: 0; bottom: 0; left: 0; width: 220px; z-index: 30;
  background: var(--sidebar); border-right: 1px solid var(--line);
  display: flex; flex-direction: column; padding: 14px 10px;
}
#sidebar .logo {
  display: flex; align-items: center; gap: 7px;
  font-weight: 700; font-size: 17px; padding: 6px 10px 14px; letter-spacing: .3px;
}
#sidebar .logo .logo-icon {
  width: 20px; height: 20px; border-radius: 5px; object-fit: cover;
  flex: none;
}
#sidebar .logo .ver {
  color: var(--muted); font-weight: 400; font-size: 11px; letter-spacing: 0;
}
#sidebar .foot #restart-btn, #sidebar .foot #update-btn {
  width: 100%; display: flex; align-items: center; justify-content: flex-start; gap: 6px;
  background: none; border: 1px solid var(--line); color: var(--muted);
  border-radius: 8px; padding: 7px 10px; font-size: 12px; cursor: pointer;
}
#sidebar .foot #restart-btn:hover, #sidebar .foot #update-btn:hover { color: var(--fg); border-color: #3a3d44; background: #1d1f24; }
#sidebar .foot #update-btn { margin-top: 6px; }
#restart-ov {
  position: fixed; inset: 0; z-index: 200; display: none;
  background: rgba(0,0,0,.72); align-items: center; justify-content: center;
}
#restart-ov.on { display: flex; }
#restart-ov .ro-inner {
  background: var(--card); border: 1px solid var(--line); color: var(--fg);
  padding: 16px 26px; border-radius: 12px; font-size: 14px; font-weight: 600;
}
/* ---------------- sync modal ---------------- */
#sync-ov {
  position: fixed; inset: 0; z-index: 200; display: none;
  background: rgba(0,0,0,.72); align-items: center; justify-content: center;
}
#sync-ov.on { display: flex; }
#sync-ov .sync-box {
  background: var(--card); border: 1px solid var(--line); color: var(--fg);
  padding: 20px 22px; border-radius: 12px; width: min(520px, calc(100vw - 40px));
  max-height: calc(100vh - 60px); overflow-y: auto;
}
#sync-ov .sync-box h3 { margin: 0 0 4px; font-size: 15px; }
#sync-ov .sync-desc { font-size: 12px; color: var(--muted); margin-bottom: 12px; }
.sync-row { display: flex; gap: 8px; align-items: center; margin-bottom: 12px; flex-wrap: wrap; }
.sync-row label { font-size: 13px; font-weight: 700; min-width: 70px; }
.sync-role { display: flex; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; }
.sync-role button { border: 0; background: none; color: var(--muted); padding: 8px 16px; font-size: 13px; font-weight: 600; cursor: pointer; }
.sync-role button.active { background: var(--accent); color: #fff; }
.sync-row select, .sync-row input[type=time] {
  flex: 1; min-width: 200px; padding: 8px 10px; font-size: 13px;
  background: var(--bg); color: var(--fg); border: 1px solid var(--line); border-radius: 8px; outline: none;
}
.sync-row select:focus, .sync-row input[type=time]:focus { border-color: var(--accent); }
.sync-hint { font-size: 12px; color: var(--muted); }
#sync-status {
  font-size: 12px; color: var(--muted); background: var(--bg);
  border: 1px solid var(--line); border-radius: 8px;
  padding: 10px 12px; margin-bottom: 12px; white-space: pre-wrap;
}
.sync-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.sync-actions button {
  padding: 8px 16px; font-size: 13px; font-weight: 600; cursor: pointer;
  background: var(--chip); color: var(--fg); border: 1px solid var(--line); border-radius: 8px;
}
.sync-actions button:hover { border-color: var(--accent); }
.sync-actions button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.sync-actions button:disabled { opacity: .5; cursor: wait; }
/* ---------------- settings modal ---------------- */
#settings-ov {
  position: fixed; inset: 0; z-index: 210; display: none;
  background: rgba(0,0,0,.72); align-items: center; justify-content: center;
}
#settings-ov.on { display: flex; }
#settings-ov .set-box {
  background: var(--card); border: 1px solid var(--line); color: var(--fg);
  padding: 20px 22px; border-radius: 12px; width: min(520px, calc(100vw - 40px));
  max-height: calc(100vh - 60px); overflow-y: auto;
}
#settings-ov h3 { margin: 0 0 4px; font-size: 15px; }
.set-hint { font-size: 12px; color: var(--muted); margin-bottom: 14px; line-height: 1.6; }
.set-row { display: flex; gap: 8px; align-items: center; margin-bottom: 12px; flex-wrap: wrap; }
.set-row label { font-size: 13px; font-weight: 700; min-width: 70px; }
.set-row select {
  flex: 1; min-width: 160px; padding: 8px 10px; font-size: 13px;
  background: var(--bg); color: var(--fg); border: 1px solid var(--line); border-radius: 8px; outline: none;
}
.set-row select:focus { border-color: var(--accent); }
#set-status {
  font-size: 12px; color: var(--muted); min-height: 18px; margin-bottom: 12px;
}
.set-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.set-actions button {
  padding: 8px 16px; font-size: 13px; font-weight: 600; cursor: pointer;
  background: var(--chip); color: var(--fg); border: 1px solid var(--line); border-radius: 8px;
}
.set-actions button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.set-actions button:disabled { opacity: .5; cursor: wait; }
#sidebar nav { display: flex; flex-direction: column; gap: 2px; }
#sidebar nav button {
  display: flex; align-items: center; gap: 10px;
  background: none; border: 0; color: var(--fg);
  font-size: 14px; text-align: left; padding: 10px 12px;
  border-radius: 10px; cursor: pointer;
}
#sidebar nav button:hover { background: #1d1f24; }
#sidebar nav button.active { background: #232833; color: #fff; }
#sidebar nav .ico {
  width: 20px; display: flex; justify-content: center; align-items: center; opacity: .9;
}
#sidebar nav .ico svg { display: block; }
#sidebar .foot {
  margin-top: auto; padding: 10px 12px; color: var(--muted); font-size: 11px;
}
#side-backup, #side-sync {
  display: flex; flex-direction: column; gap: 2px;
  padding: 0 2px 8px; font-size: 11px; color: var(--muted); line-height: 1.5;
  cursor: pointer;
}
#side-backup .sb-row, #side-sync .sb-row {
  display: flex; align-items: center; gap: 5px;
  white-space: nowrap; overflow: hidden;
}
#side-backup .dot, #side-sync .dot { width: 7px; height: 7px; border-radius: 50%; background: #555; flex: none; }
#side-backup .dot.on, #side-sync .dot.on { background: #7ee2a8; }
#side-backup .dot.run, #side-sync .dot.run { background: var(--accent); }
#side-backup .dot.ok, #side-sync .dot.ok { background: #7ee2a8; }
#side-backup .dot.ng, #side-sync .dot.ng { background: #ff9a9a; }

/* ---------------- main (header-less timeline) ---------------- */
main { padding: 0 8px 80px 228px; }
/* ---------------- sidebar extras ---------------- */
#sidebar nav .nav-count {
  margin-left: auto; color: var(--muted); font-size: 11px; font-weight: 400; flex: none;
}
#sidebar nav button.on .nav-count { color: #fff; }
#search-box {
  display: none; margin: 2px 6px; width: calc(100% - 12px);
  background: var(--chip); border: 1px solid #33363c; border-radius: 8px;
  padding: 7px 10px; color: var(--fg); font-size: 13px; outline: none;
}
#search-box:focus { border-color: var(--accent); }
/* ---------------- backup ---------------- */
#backup-form { max-width: 640px; padding: 8px 4px 40px; display: flex; flex-direction: column; gap: 10px; }
#backup-form h2 { font-size: 17px; margin: 8px 0 0; }
#backup-form h3 { font-size: 14px; margin: 12px 0 0; }
#backup-form .bk-desc { color: var(--muted); font-size: 12px; margin: 0; }
#backup-form code { background: var(--chip); padding: 1px 6px; border-radius: 5px; font-size: 12px; }
#backup-form label { display: flex; align-items: center; gap: 8px; font-size: 13px; }
#backup-form input[type="text"], #backup-form input[type="password"], #backup-form select {
  flex: 1; background: var(--chip); border: 1px solid #33363c; border-radius: 8px;
  padding: 7px 10px; color: var(--fg); font-size: 13px; outline: none; min-width: 0;
}
#backup-form fieldset { border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; }
#backup-form legend { font-size: 13px; padding: 0 6px; }
#backup-form .bk-check { font-size: 13px; }
#bk-ssh-fields { display: flex; flex-direction: column; gap: 8px; }
#backup-form .bk-row { display: flex; gap: 8px; align-items: center; font-size: 13px; flex-wrap: wrap; }
#backup-form .bk-row button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 8px;
  padding: 8px 16px; font-size: 13px; cursor: pointer;
}
#backup-form .bk-row button:hover { background: #33363c; }
#backup-form .bk-msg { font-size: 12px; }
#backup-form .bk-msg.ok { color: #7ee2a8; }
#backup-form .bk-msg.ng { color: #ff9a9a; }
#bk-status { font-size: 13px; color: var(--fg); background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 8px 12px; }
#backup-form input[type="time"] {
  background: var(--chip); border: 1px solid #33363c; border-radius: 8px;
  padding: 6px 8px; color: var(--fg); font-size: 13px; outline: none;
}
#bk-days { display: flex; gap: 6px; flex-wrap: wrap; }
#bk-days .day-btn {
  min-width: 34px; text-align: center; padding: 6px 8px; font-size: 13px;
  border: 1px solid #33363c; border-radius: 8px; cursor: pointer;
  background: var(--chip); color: var(--muted); user-select: none;
}
#bk-days .day-btn.on { background: var(--accent); border-color: var(--accent); color: #fff; }
#bk-times { display: flex; flex-direction: column; gap: 6px; }
#bk-times .bk-time-row { display: flex; gap: 6px; align-items: center; }
#bk-times .bk-time-row button {
  padding: 6px 10px; font-size: 12px;
}
#bk-log {
  background: #0a0b0d; border: 1px solid var(--line); border-radius: 8px;
  padding: 10px 12px; font-size: 11px; color: var(--muted);
  max-height: 320px; overflow: auto; white-space: pre-wrap; margin: 0;
}

/* ---------------- timeline ---------------- */
.month-head {
  position: sticky; top: 0; z-index: 9;
  padding: 14px 10px 6px; font-weight: 700; font-size: 15px;
  background: linear-gradient(var(--bg), rgba(14,15,17,.85));
}
.grid {
  display: flex; flex-wrap: wrap; gap: 3px;
}
.cell {
  position: relative; height: 180px; flex: 0 0 auto; overflow: hidden;
  background: var(--card); border-radius: 4px; cursor: pointer;
}
@media (max-width: 640px) { .cell { height: 110px; } }
.cell img {
  width: 100%; height: 100%; object-fit: cover; display: block;
  opacity: 0; transition: opacity .25s;
  /* ドラッグ範囲選択のため画像のネイティブドラッグ・テキスト選択を止める */
  -webkit-user-drag: none; user-select: none;
}
.cell img.loaded { opacity: 1; }
.cell .badge {
  position: absolute; right: 5px; bottom: 5px;
  background: rgba(0,0,0,.55); border-radius: 4px; padding: 1px 5px;
  font-size: 10px; color: #fff; pointer-events: none;
}

/* ---------------- year/month scrubber (right edge) ---------------- */
#scrubber {
  position: fixed; top: 60px; bottom: 40px; right: 2px; width: 46px; z-index: 20;
  display: flex; flex-direction: column; justify-content: space-between;
  align-items: flex-end; padding: 4px 2px;
}
#scrubber .yr {
  color: var(--muted); font-size: 11px; font-weight: 600;
  background: rgba(14,15,17,.5); padding: 2px 6px; border-radius: 6px 0 0 6px;
  cursor: pointer; user-select: none;
}
#scrubber .yr.now { color: #fff; background: var(--accent); }
#scrubber .mo {
  display: flex; align-items: center; gap: 6px; cursor: pointer;
  color: var(--muted); font-size: 10px;
}
#scrubber .mo .bar { width: 22px; height: 3px; border-radius: 2px; background: #3a3d44; }
#scrubber .mo:hover .bar { background: var(--accent); }
#scrubber .mo.hasyear .bar { width: 34px; background: #565b64; }
#scrubber .mo span.lbl {
  display: none; background: var(--chip); color: var(--fg);
  padding: 2px 7px; border-radius: 6px; white-space: nowrap;
}
#scrubber .mo:hover span.lbl { display: inline; }
#now-viewing {
  position: fixed; right: 56px; top: 50%; transform: translateY(-50%);
  z-index: 21; background: rgba(23,24,27,.95); border: 1px solid var(--line);
  color: var(--fg); padding: 10px 14px; border-radius: 10px;
  font-size: 13px; font-weight: 600; display: none; pointer-events: none;
  box-shadow: 0 4px 18px rgba(0,0,0,.5);
}
#now-viewing .nv-sub { color: var(--muted); font-weight: 400; font-size: 11px; }
#lightbox {
  position: fixed; inset: 0; z-index: 50; display: none;
  background: rgba(0,0,0,.96);
  align-items: center; justify-content: center;
}
#lightbox.open { display: flex; }
#lb-content {
  position: absolute; top: 0; right: 0; bottom: 0; left: 96px; padding-top: 44px;
  display: flex; overflow: auto;
}
#lb-content img, #lb-content video { margin: auto; flex: none; }
#lightbox img.fit, #lightbox video {
  max-width: calc(100vw - 96px - 16px); max-height: calc(100vh - 52px);
  object-fit: contain;
}
#lightbox img.zoomed { max-width: none; max-height: none; cursor: grab; }
#lightbox img.zoomed.dragging { cursor: grabbing; }
#lightbox img { user-select: none; -webkit-user-select: none; }
/* ---------------- viewer left rail ---------------- */
#lb-rail {
  position: fixed; left: 0; top: 0; bottom: 0; z-index: 6;
  width: 96px; display: flex; flex-direction: column; gap: 6px;
  padding: 12px 8px; background: rgba(10,10,12,.88); border-right: 1px solid #222;
}
#lb-rail .rail-spacer { flex: 1; }
#lb-titlebar {
  position: fixed; top: 0; left: 96px; right: 0; z-index: 5;
  padding: 10px 14px; color: #ddd; font-size: 13px; pointer-events: none;
  background: linear-gradient(rgba(0,0,0,.6), transparent);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
#lightbox button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 8px;
  padding: 8px 12px; font-size: 14px; cursor: pointer;
}
#lb-rail button { width: 100%; padding: 10px 4px; font-size: 13px; flex: none; }
#lb-rail button:hover { background: #33363c; }
#lightbox button:disabled { opacity: .4; cursor: default; }
#lb-zoom-label { color: var(--muted); font-size: 12px; text-align: center; }
#lb-del { background: #5a2326; }
#lb-del:hover { background: #752e33; }
#lightbox .nav {
  position: fixed; top: 50%; transform: translateY(-50%); z-index: 5;
  font-size: 26px; padding: 14px 16px; opacity: .75;
}
#prev { left: 104px; } #next { right: 8px; }
#loading { text-align: center; color: var(--muted); padding: 24px; }
/* ---------------- editor ---------------- */
#editor {
  position: fixed; inset: 0; z-index: 60; display: none;
  background: rgba(0,0,0,.97); flex-direction: column;
}
#editor.open { display: flex; }
#editor .ed-head { padding: 10px 14px; color: #ddd; font-size: 13px; flex: none; }
#editor .ed-main { flex: 1; display: flex; gap: 10px; padding: 0 14px; min-height: 0; }
#editor .ed-canvas-wrap {
  flex: 1; position: relative; display: flex; align-items: center; justify-content: center;
  background: #000; overflow: auto; min-width: 0;
}
/* 表示ズーム時（fit以外）はブロック配置に切り替える。
   flex の中央寄せのままだとはみ出し分の上・左へスクロールできないため。 */
#editor .ed-canvas-wrap.zoomed { display: block; }
#editor .ed-canvas-wrap.zoomed #ed-canvas { display: block; margin: 0 auto; max-width: none; max-height: none; }
#ed-canvas { max-width: 100%; max-height: 100%; touch-action: none; cursor: crosshair; }
/* 元画像比較（チェック中は編集キャンバスの代わりに元画像を重ねて表示） */
#ed-original { display: none; max-width: 100%; max-height: 100%; }
#editor.comparing #ed-canvas { display: none !important; }
#editor.comparing #ed-original { display: block; }
#editor.comparing #ed-cropbox { visibility: hidden; }
#editor .ed-canvas-wrap.zoomed #ed-original { display: none; max-width: none; max-height: none; }
#editor.comparing .ed-canvas-wrap.zoomed #ed-original { display: block; margin: 0 auto; }
/* グリッド線（三分割）。キャンバスの表示範囲に重ねる */
#ed-grid {
  position: absolute; display: none; z-index: 1; pointer-events: none;
  background-image:
    linear-gradient(to right, transparent calc(33.333% - 0.5px), rgba(255,255,255,.55) calc(33.333% - 0.5px), rgba(255,255,255,.55) calc(33.333% + 0.5px), transparent calc(33.333% + 0.5px)),
    linear-gradient(to right, transparent calc(66.667% - 0.5px), rgba(255,255,255,.55) calc(66.667% - 0.5px), rgba(255,255,255,.55) calc(66.667% + 0.5px), transparent calc(66.667% + 0.5px)),
    linear-gradient(to bottom, transparent calc(33.333% - 0.5px), rgba(255,255,255,.55) calc(33.333% - 0.5px), rgba(255,255,255,.55) calc(33.333% + 0.5px), transparent calc(33.333% + 0.5px)),
    linear-gradient(to bottom, transparent calc(66.667% - 0.5px), rgba(255,255,255,.55) calc(66.667% - 0.5px), rgba(255,255,255,.55) calc(66.667% + 0.5px), transparent calc(66.667% + 0.5px));
}
#editor.comparing #ed-grid { visibility: hidden; }
#ed-cropbox {
  position: absolute; display: none; z-index: 2; pointer-events: none;
  border: 2px dashed var(--accent); background: rgba(76,141,255,.12);
}
/* トリミング枠のサイズ変更つまみ（表示のみ。操作は canvas の pointer イベントで受ける） */
#ed-cropbox .cb-h {
  position: absolute; width: 10px; height: 10px; background: #fff;
  border: 2px solid var(--accent); border-radius: 2px; box-sizing: border-box;
}
#ed-cropbox .cb-h.nw { left: -7px; top: -7px; }
#ed-cropbox .cb-h.ne { right: -7px; top: -7px; }
#ed-cropbox .cb-h.sw { left: -7px; bottom: -7px; }
#ed-cropbox .cb-h.se { right: -7px; bottom: -7px; }
#ed-cropbox .cb-h.n { left: 50%; top: -7px; margin-left: -5px; }
#ed-cropbox .cb-h.s { left: 50%; bottom: -7px; margin-left: -5px; }
#ed-cropbox .cb-h.w { left: -7px; top: 50%; margin-top: -5px; }
#ed-cropbox .cb-h.e { right: -7px; top: 50%; margin-top: -5px; }
#editor .ed-side {
  width: 190px; flex: none; display: flex; flex-direction: column; gap: 6px; overflow-y: auto;
  order: -1;
}
#editor .ed-side > button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 8px;
  padding: 12px 8px; font-size: 14px; cursor: pointer;
}
#editor .ed-side > button.on { background: var(--accent); color: #fff; }
#editor .ed-side > button:disabled { opacity: .4; cursor: default; }
#ed-undo { margin-top: auto; }
#editor .ed-panel {
  display: none; background: var(--card); border: 1px solid var(--line);
  border-radius: 8px; padding: 10px; font-size: 12px; color: var(--fg);
  flex-direction: column; gap: 8px;
}
#editor .ed-panel.on { display: flex; }
#editor .ed-panel label { display: flex; align-items: center; gap: 6px; }
#editor .ed-panel input[type="number"] {
  width: 90px; background: #0e0f11; color: var(--fg);
  border: 1px solid var(--line); border-radius: 6px; padding: 5px 6px; font-size: 13px;
}
#editor .ed-panel input[type="range"] { flex: 1; }
#editor .ed-row { display: flex; gap: 6px; flex-wrap: wrap; }
#editor .ed-row button, #editor .ed-panel > button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 6px;
  padding: 6px 10px; font-size: 12px; cursor: pointer;
}
#editor .ed-row button:hover { background: #33363c; }
#editor .ed-row button.ed-apply { background: var(--accent); color: #fff; font-weight: bold; }
#editor .ed-row button.ed-apply:hover { background: #6ba1ff; }
#editor .ed-filter-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
#editor .ed-filter-grid button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 6px;
  padding: 8px 4px; font-size: 12px; cursor: pointer;
}
#editor .ed-filter-grid button.on { background: var(--accent); color: #fff; }
#editor .ed-adjust-item { display: flex; flex-direction: column; gap: 2px; }
#editor .ed-adjust-head { display: flex; justify-content: space-between; font-size: 12px; }
#editor .ed-adjust-head span:last-child { color: var(--muted); }
#editor .ed-adjust-item input[type="range"] { width: 100%; }
#editor .ed-hint { color: var(--muted); font-size: 11px; }
#editor .ed-savebar {
  flex: none; display: flex; gap: 8px; justify-content: center; padding: 12px;
}
#editor .ed-savebar button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 8px;
  padding: 9px 16px; font-size: 13px; cursor: pointer;
}
#editor .ed-savebar button:hover { background: #33363c; }
#editor .ed-savebar label {
  display: flex; align-items: center; gap: 5px; color: var(--fg);
  font-size: 13px; cursor: pointer; user-select: none; white-space: nowrap;
}
#editor .ed-savebar label input { accent-color: var(--accent); cursor: pointer; }
#ed-overwrite { background: #1d3a24 !important; }
#ed-tolibrary { background: #1d2f4a !important; }
/* ---------------- blur service overlay (faceblur / bgblur) ---------------- */
#blur-ov {
  position: fixed; inset: 0; z-index: 70; display: none;
  background: rgba(0,0,0,.97); flex-direction: column;
}
#blur-ov.on { display: flex; }
#blur-ov .blur-bar {
  flex: none; display: flex; align-items: center; justify-content: space-between;
  gap: 10px; padding: 10px 14px; color: #ddd; font-size: 13px;
}
#blur-ov .blur-bar button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 8px;
  padding: 8px 14px; font-size: 13px; cursor: pointer;
}
#blur-ov .blur-bar button:hover { background: #33363c; }
#blur-msg {
  display: none; flex: none; margin: 0 14px 10px; max-height: 40vh; overflow-y: auto;
  background: #0e0f11; border: 1px solid var(--line); border-radius: 8px;
  padding: 10px 12px; font-size: 12px; color: var(--muted);
  white-space: pre-wrap; font-family: monospace;
}
#blur-msg.on { display: block; }
#blur-frame {
  flex: 1; width: 100%; border: 0; background: #0e0f11;
}
/* ---------------- sidebar selection buttons ---------------- */
#sidebar nav button.on { background: var(--accent); color: #fff; }
#nav-download, #nav-share, #nav-delete { display: none; }
#nav-delete .ico { color: #ff9a9a; }
/* ---------------- sidebar import ---------------- */
#import-box {
  display: none; margin: 2px 6px; width: calc(100% - 12px);
  flex-direction: column; gap: 6px;
  background: var(--card); border: 1px solid var(--line); border-radius: 10px;
  padding: 10px;
}
#import-box.on { display: flex; }
#import-box .imp-desc { font-size: 11px; color: var(--muted); line-height: 1.5; }
#import-src {
  width: 100%;
  background: var(--chip); border: 1px solid #33363c; border-radius: 8px;
  padding: 7px 10px; color: var(--fg); font-size: 13px; outline: none;
}
#import-src:focus { border-color: var(--accent); }
#import-run, #scan-run {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 8px;
  padding: 8px 12px; font-size: 13px; cursor: pointer;
}
#import-run:hover, #scan-run:hover { background: #33363c; }
#import-run:disabled, #scan-run:disabled { opacity: .4; cursor: default; }
#import-box .imp-sep { border-top: 1px solid var(--line); margin: 2px 0; }
#import-msg { font-size: 11px; color: var(--muted); line-height: 1.5; word-break: break-all; }
#import-msg.ok { color: #7ee2a8; }
#import-msg.ng { color: #ff9a9a; }
#import-prog { width: 100%; height: 14px; accent-color: var(--accent); }
/* ---------------- selection mode ---------------- */
.cell { position: relative; }
.cell .sel-box {
  position: absolute; top: 5px; left: 5px; z-index: 5;
  display: none; align-items: center; justify-content: center;
  width: 22px; height: 22px; border-radius: 6px;
  background: rgba(0,0,0,.55); color: #fff; font-size: 15px; line-height: 1;
  border: 1.5px solid rgba(255,255,255,.75); cursor: pointer; user-select: none;
}
body.selecting .cell .sel-box { display: flex; }
.cell.selected .sel-box { background: var(--accent); border-color: var(--accent); }
.cell.selected img { outline: 2px solid var(--accent); outline-offset: -2px; }
/* ドラッグ範囲選択の枠 */
#drag-select {
  position: fixed; z-index: 25; display: none; pointer-events: none;
  border: 1px solid var(--accent); background: rgba(76,141,255,.15);
}
.month-head .sel-box, .day-head .sel-box {
  position: absolute; top: 50%; left: 10px; transform: translateY(-50%);
  margin-left: 0; margin-top: 0;
  display: none; align-items: center; justify-content: center;
  width: 20px; height: 20px; border-radius: 6px;
  background: rgba(0,0,0,.45); color: #fff; font-size: 13px; line-height: 1;
  border: 1.5px solid rgba(255,255,255,.7); cursor: pointer; user-select: none;
}
body.selecting .month-head .sel-box, body.selecting .day-head .sel-box { display: flex; }
.month-head .sel-box { position: static; transform: none; margin-right: 8px; }
.day-head { position: relative; }
.month-head.on, .day-head.on { color: var(--accent); }
/* ---------------- thumbnail context menu ---------------- */
#ctx-menu {
  position: fixed; z-index: 120; display: none; min-width: 160px;
  background: var(--card); border: 1px solid var(--line); border-radius: 10px;
  box-shadow: 0 8px 30px rgba(0,0,0,.55); padding: 4px; overflow: hidden;
}
#ctx-menu.on { display: block; }
#ctx-menu button {
  display: flex; width: 100%; align-items: center; gap: 8px;
  background: none; border: 0; color: var(--fg);
  font-size: 13px; text-align: left; padding: 9px 12px;
  border-radius: 7px; cursor: pointer; white-space: nowrap;
}
#ctx-menu button:hover { background: #232833; }
#ctx-menu button.disabled { opacity: .4; cursor: default; }
#ctx-menu button.disabled:hover { background: none; }
#dropzone {
  position: fixed; inset: 0; z-index: 90; display: none;
  background: rgba(20,120,255,.18); backdrop-filter: blur(2px);
  border: 3px dashed var(--accent);
  align-items: center; justify-content: center;
}
#dropzone.on { display: flex; }
#dropzone .dz-inner {
  font-size: 22px; font-weight: 700; color: #fff;
  background: rgba(0,0,0,.6); padding: 18px 28px; border-radius: 12px;
}
#up-bar {
  position: fixed; left: 220px; right: 0; bottom: 0; z-index: 95;
  display: none; padding: 10px 16px 14px;
  background: rgba(14,15,17,.95); border-top: 1px solid #222;
}
#up-bar.on { display: block; }
#up-label { font-size: 12px; color: var(--muted); margin-bottom: 6px; }
#up-track { height: 6px; background: #26282d; border-radius: 3px; overflow: hidden; }
#up-fill { height: 100%; width: 0; background: var(--accent); transition: width .2s; }
/* ---------------- upload manager (Immich 風の逐次表示) ---------------- */
#up-manager {
  position: fixed; right: 12px; bottom: 12px; z-index: 96;
  width: 380px; max-width: calc(100vw - 24px);
  background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  box-shadow: 0 8px 30px rgba(0,0,0,.55);
  display: none; overflow: hidden;
}
#up-manager.on { display: block; }
#up-manager .upm-head {
  display: flex; align-items: center; gap: 8px;
  padding: 10px 12px; font-size: 13px; font-weight: 700;
  border-bottom: 1px solid var(--line); cursor: pointer; user-select: none;
}
#up-manager .upm-head .upm-count { color: var(--muted); font-weight: 400; font-size: 12px; }
#up-manager .upm-head-btns { margin-left: auto; display: flex; gap: 4px; }
#up-manager .upm-head-btns button {
  background: none; border: 0; color: var(--muted); font-size: 15px;
  cursor: pointer; padding: 2px 8px; border-radius: 6px; line-height: 1.2;
}
#up-manager .upm-head-btns button:hover { background: var(--chip); color: var(--fg); }
#up-manager .upm-overall { padding: 10px 12px 6px; }
#up-manager .upm-track { height: 6px; background: #26282d; border-radius: 3px; overflow: hidden; }
#up-manager .upm-track > div { height: 100%; width: 0; background: var(--accent); transition: width .2s; }
#up-manager .upm-track.err > div { background: #e06868; }
#up-manager .upm-track.done > div { background: #7ee2a8; }
#upm-summary { font-size: 12px; color: var(--muted); margin-top: 6px; line-height: 1.5; }
#upm-list { max-height: 42vh; overflow-y: auto; padding: 2px 0 4px; }
#up-manager.min #upm-list, #up-manager.min .upm-foot { display: none; }
.upm-item { display: flex; gap: 10px; align-items: center; padding: 7px 12px; font-size: 12px; }
.upm-item + .upm-item { border-top: 1px solid var(--line); }
.upm-item img.th {
  width: 40px; height: 40px; object-fit: cover; border-radius: 6px;
  background: #26282d; flex: none;
}
.upm-item .upm-info { flex: 1; min-width: 0; }
.upm-item .upm-name {
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  font-size: 12px; color: var(--fg);
}
.upm-item .upm-sub { color: var(--muted); font-size: 11px; margin-top: 2px; }
.upm-item .upm-bar { height: 4px; background: #26282d; border-radius: 2px; overflow: hidden; margin-top: 4px; }
.upm-item .upm-bar > div { height: 100%; width: 0; background: var(--accent); transition: width .15s; }
.upm-item[data-st="done"] .upm-bar > div { background: #7ee2a8; }
.upm-item[data-st="skipped"] .upm-bar > div { background: #9aa0a6; }
.upm-item[data-st="error"] .upm-bar > div, .upm-item[data-st="cancelled"] .upm-bar > div { background: #e06868; }
.upm-item .upm-st { flex: none; font-size: 11px; color: var(--muted); min-width: 64px; text-align: right; }
.upm-item[data-st="done"] .upm-st { color: #7ee2a8; }
.upm-item[data-st="skipped"] .upm-st { color: #9aa0a6; }
.upm-item[data-st="error"] .upm-st { color: #ff9a9a; }
.upm-item[data-st="uploading"] .upm-st, .upm-item[data-st="processing"] .upm-st { color: var(--fg); }
#up-manager .upm-foot {
  display: flex; gap: 8px; justify-content: flex-end;
  padding: 8px 12px 12px;
}
#up-manager .upm-foot button {
  background: var(--chip); color: var(--fg); border: 0; border-radius: 8px;
  padding: 7px 14px; font-size: 12px; cursor: pointer;
}
#up-manager .upm-foot button:hover { background: #33363c; }
#up-manager .upm-foot button:disabled { opacity: .4; cursor: default; }
#top-actions {
  position: fixed; top: 14px; right: 16px; z-index: 40;
  display: flex; gap: 10px;
}
#upload-btn, #camera-btn {
  display: flex; align-items: center; gap: 6px;
  color: #fff; border: 0; border-radius: 999px;
  min-height: 48px; padding: 12px 18px; font-size: 15px; cursor: pointer;
  box-shadow: 0 2px 10px rgba(0,0,0,.45);
  -webkit-tap-highlight-color: transparent; touch-action: manipulation;
}
#upload-btn { background: #16a34a; }
#camera-btn { background: var(--accent); }
#upload-btn:hover, #camera-btn:hover { filter: brightness(1.1); }
#upload-btn:active, #camera-btn:active { filter: brightness(.95); }
@media (max-width: 760px) {
  #sidebar { width: 60px; padding: 14px 6px; }
  #sidebar .logo span.txt, #sidebar nav button span.lbl, #sidebar nav .nav-count, #sidebar .foot { display: none; }
  #sidebar nav button { justify-content: center; padding: 12px 0; }
  #sidebar #search-box { margin: 2px 4px; width: calc(100% - 8px); padding: 7px 4px; font-size: 16px; }
  #sidebar #import-box { margin: 2px 4px; width: calc(100% - 8px); padding: 6px; }
  #sidebar #import-box .imp-desc, #sidebar #import-msg { display: none; }
  #sidebar #import-src { padding: 7px 4px; font-size: 16px; }
  #sidebar #import-run, #sidebar #scan-run { padding: 8px 4px; font-size: 12px; }
  #lb-rail { width: 72px; padding: 10px 6px; }
  #lb-rail button { font-size: 12px; padding: 9px 2px; }
  #lb-titlebar { left: 72px; }
  #lb-content { left: 72px; }
  #lightbox img.fit, #lightbox video { max-width: calc(100vw - 72px - 8px); }
  #prev { left: 80px; }
  main { padding-left: 66px; }
  #up-bar { left: 60px; }
  #scrubber { display: none; }
}
</style>
</head>
<body>
<aside id="sidebar">
  <div class="logo"><img class="logo-icon" src="/icon/selfphotofav.png" alt=""><span class="txt">selfphoto</span><span class="ver">v.{__VERSION__}</span></div>
  <nav>
    <button id="nav-photos" class="active"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2.5"/><circle cx="8.5" cy="9.5" r="1.7"/><path d="M21 16l-5-5-9 9"/></svg></span><span class="lbl">写真</span><span class="nav-count" id="nav-photos-count"></span></button>
    <button id="nav-edits"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4L20 8l-4-4L4 16v4z"/><path d="M13.5 6.5l4 4"/></svg></span><span class="lbl">編集写真</span><span class="nav-count" id="nav-edits-count"></span></button>
    <button id="nav-search"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/></svg></span><span class="lbl">検索</span></button>
    <button id="nav-sync"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0114.85-3.36L23 10"/><path d="M1 14l4.64 4.36A9 9 0 0020.49 15"/></svg></span><span class="lbl">同期</span></button>
    <input id="search-box" type="search" placeholder="ファイル名・カメラで検索…" autocomplete="off">
    <button id="nav-backup"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><path d="M6.5 10.5L12 16l5.5-5.5"/><path d="M4 16v3a2 2 0 002 2h12a2 2 0 002-2v-3"/></svg></span><span class="lbl">バックアップ</span></button>
    <button id="nav-import"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4"/><path d="M6.5 9.5L12 4l5.5 5.5"/><path d="M4 16v3a2 2 0 002 2h12a2 2 0 002-2v-3"/></svg></span><span class="lbl">インポート</span></button>
    <div id="import-box">
      <div class="imp-desc">既存のselfphoto-dataから取り込みます</div>
      <button id="scan-run" type="button">取込</button>
      <div class="imp-sep"></div>
      <div class="imp-desc">サーバ上のフォルダから取り込みます</div>
      <input id="import-src" type="text" placeholder="例: /media/usb/DCIM" autocomplete="off" spellcheck="false">
      <button id="import-run" type="button">取込</button>
      <div id="import-msg"></div>
      <progress id="import-prog" max="100" value="0" style="display:none"></progress>
    </div>
    <button id="nav-select"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8.5 12.5l2.5 2.5 5-5.5"/></svg></span><span class="lbl">複数選択</span></button>
    <button id="nav-settings"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 00.34 1.87l.06.06a2 2 0 11-2.83 2.83l-.06-.06a1.7 1.7 0 00-1.87-.34 1.7 1.7 0 00-1 1.56V21a2 2 0 11-4 0v-.08a1.7 1.7 0 00-1.1-1.55 1.7 1.7 0 00-1.87.34l-.06.06a2 2 0 11-2.83-2.83l.06-.06A1.7 1.7 0 004.6 15a1.7 1.7 0 00-1.56-1H3a2 2 0 110-4h.08A1.7 1.7 0 004.6 9a1.7 1.7 0 00-.34-1.87l-.06-.06a2 2 0 112.83-2.83l.06.06A1.7 1.7 0 009 4.6a1.7 1.7 0 001-1.56V3a2 2 0 114 0v.08a1.7 1.7 0 001 1.55 1.7 1.7 0 001.87-.34l.06-.06a2 2 0 112.83 2.83l-.06.06A1.7 1.7 0 0019.4 9v.01a1.7 1.7 0 001.56 1H21a2 2 0 110 4h-.08a1.7 1.7 0 00-1.52 1z"/></svg></span><span class="lbl">設定</span></button>
    <button id="nav-download"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11"/><path d="M6.5 10.5L12 16l5.5-5.5"/><path d="M4 20h16"/></svg></span><span class="lbl">ダウンロード</span></button>
    <button id="nav-share"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 15V4"/><path d="M7.5 8.5L12 4l4.5 4.5"/><path d="M5 13v6a1 1 0 001 1h12a1 1 0 001-1v-6"/></svg></span><span class="lbl">共有</span></button>
    <button id="nav-delete"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16"/><path d="M9 7V5a1 1 0 011-1h4a1 1 0 011 1v2"/><path d="M6 7l1 13a1 1 0 001 1h8a1 1 0 001-1l1-13"/></svg></span><span class="lbl">削除</span></button>
    <button id="nav-upload"><span class="ico"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4"/><path d="M6.5 9.5L12 4l5.5 5.5"/><path d="M4 20h16"/></svg></span><span class="lbl">アップロード</span></button>
  </nav>
  <div class="foot">
    <div id="side-sync" title="同期の状態（クリックで同期設定へ）">
      <div class="sb-row"><span class="dot" id="side-sync-dot"></span><span id="side-sync-state">同期: -</span></div>
      <div class="sb-row"><span id="side-sync-last">前回: -</span></div>
    </div>
    <div id="side-backup" title="バックアップの状態（クリックでバックアップ画面へ）">
      <div class="sb-row"><span class="dot" id="side-bk-dot"></span><span id="side-bk-watch">監視: -</span></div>
      <div class="sb-row"><span id="side-bk-last">前回: -</span></div>
    </div>
    <button id="restart-btn"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.34-5.66"/><path d="M20 3v4h-4"/></svg><span>再起動</span></button>
    <button id="update-btn"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11"/><path d="M6.5 10.5L12 16l5.5-5.5"/><path d="M4 20h16"/></svg><span>アップデート</span></button>
  </div>
</aside>
<div id="restart-ov"><div class="ro-inner" id="ro-text">再起動中…</div></div>
<main>
  <div id="timeline"></div>
  <div id="loading">読み込み中…</div>
</main>
<div id="scrubber"></div>
<div id="now-viewing"></div>
<div id="drag-select"></div>
<input type="file" id="file-input" multiple accept="image/*,video/*" style="display:none">
<div id="top-actions"><button id="upload-btn" title="写真・動画をアップロード"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4"/><path d="M6.5 9.5L12 4l5.5 5.5"/><path d="M4 20h16"/></svg><span>アップロード</span></button><button id="camera-btn" title="カメラで撮影して追加"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 8h3l2-3h6l2 3h3a1 1 0 011 1v10a1 1 0 01-1 1H4a1 1 0 01-1-1V9a1 1 0 011-1z"/><circle cx="12" cy="14" r="3.5"/></svg><span>撮影</span></button></div>
<input type="file" id="camera-input" accept="image/*" capture="environment" style="display:none">
<div id="dropzone"><div class="dz-inner">ドロップでアップロード</div></div>
<div id="up-bar"><div id="up-label"></div><div id="up-track"><div id="up-fill"></div></div></div>
<div id="up-manager">
  <div class="upm-head" id="upm-head"><span id="upm-title">アップロード</span><span class="upm-count" id="upm-count"></span><span class="upm-head-btns"><button id="upm-min" title="最小化/展開">–</button><button id="upm-cancel" title="キャンセル">✕</button></span></div>
  <div class="upm-overall"><div class="upm-track" id="upm-track"><div id="upm-fill"></div></div><div id="upm-summary"></div></div>
  <div id="upm-list"></div>
  <div class="upm-foot"><button id="upm-retry" style="display:none">失敗分を再試行</button><button id="upm-close">閉じる</button></div>
</div>
<div id="ctx-menu">
  <button data-act="rot-l">左回転</button>
  <button data-act="rot-r">右回転</button>
  <button data-act="copy">コピー</button>
  <button data-act="copy-s">縮小コピー</button>
  <button data-act="edit">編集</button>
  <button data-act="edit-s">縮小編集</button>
  <button data-act="dl">ダウンロード</button>
  <button data-act="dls">縮小ダウンロード</button>
  <button data-act="del">削除</button>
</div>
<div id="lightbox">
  <div id="lb-rail">
    <button id="lb-zoom-in">拡大</button>
    <button id="lb-zoom-label" title="クリックで画面に合わせる">100%</button>
    <button id="lb-zoom-out">縮小</button>
    <button id="lb-copy">コピー</button>
    <button id="lb-copy-s">縮コピ</button>
    <button id="lb-edit">編集</button>
    <button id="lb-edit-s">縮編</button>
    <button id="lb-del">削除</button>
    <button id="lb-newtab">新タブ</button>
    <button id="lb-dl">DL</button>
    <button id="lb-dl-s">縮DL</button>
    <button id="lb-share">共有</button>
    <button id="lb-prev">←</button>
    <button id="lb-next">→</button>
    <div class="rail-spacer"></div>
    <button id="lb-close">閉じる</button>
  </div>
  <div id="lb-titlebar"><span id="lb-title"></span></div>
  <button class="nav" id="prev">‹</button>
  <button class="nav" id="next">›</button>
  <div id="lb-content"></div>
</div>
<div id="editor">
  <div class="ed-head"><span id="ed-title"></span></div>
  <div class="ed-main">
    <div class="ed-canvas-wrap" id="ed-wrap"><canvas id="ed-canvas"></canvas><div id="ed-grid"></div><img id="ed-original" alt=""><div id="ed-cropbox"><span class="cb-h nw"></span><span class="cb-h ne"></span><span class="cb-h sw"></span><span class="cb-h se"></span><span class="cb-h n"></span><span class="cb-h s"></span><span class="cb-h w"></span><span class="cb-h e"></span></div></div>
    <div class="ed-side">
      <button data-tool="hand">手のひら</button>
      <div class="ed-panel" id="ed-panel-hand">
        <div class="ed-hint">ドラッグで表示位置を移動（拡大時の見たい場所へ）</div>
      </div>
      <button id="ed-zoom-in">拡大</button>
      <button id="ed-zoom-label" title="クリックで画面に合わせる">100%</button>
      <button id="ed-zoom-out">縮小</button>
      <button id="ed-rot-l">左回転</button>
      <button id="ed-rot-r">右回転</button>
      <button data-tool="tilt">傾き補正</button>
      <div class="ed-panel" id="ed-panel-tilt">
        <div class="ed-hint">水平の傾きを補正（余白が出ないよう自動でズーム）</div>
        <label>角度 <input type="range" id="ed-tilt-angle" min="-15" max="15" step="0.1" value="0"><span id="ed-tilt-angle-v">0.0°</span></label>
        <div class="ed-row"><button id="ed-tilt-minus">-0.1°</button><button id="ed-tilt-plus">+0.1°</button><button id="ed-tilt-reset">リセット</button></div>
      </div>
      <button data-tool="filter">フィルター</button>
      <div class="ed-panel" id="ed-panel-filter">
        <div class="ed-hint">フィルム調のフィルターを選ぶ（ナチュラルで元に戻る）。登録フィルターは右クリックで削除</div>
        <div class="ed-filter-grid" id="ed-filter-grid">
          <button data-filter="natural" class="on">ナチュラル</button>
          <button data-filter="provia">プロビア調</button>
          <button data-filter="velvia">ベルビア調</button>
          <button data-filter="astia">アスティア調</button>
          <button data-filter="classic-chrome">クラシッククローム調</button>
          <button data-filter="classic-neg">クラシックネガ調</button>
          <button data-filter="eterna">エテルナ調</button>
          <button data-filter="acros">アクロス調</button>
          <button data-filter="sepia">セピア調</button>
        </div>
      </div>
      <button data-tool="adjust">調整</button>
      <div class="ed-panel" id="ed-panel-adjust">
        <div class="ed-hint">明るさ・色味をまとめて調整（各項目 -100〜+100、中央 0）</div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>明るさ</span><span id="ed-adj-brightness-v">0</span></div><input type="range" id="ed-adj-brightness" data-adjust="brightness" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>コントラスト</span><span id="ed-adj-contrast-v">0</span></div><input type="range" id="ed-adj-contrast" data-adjust="contrast" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>ハイライト</span><span id="ed-adj-highlight-v">0</span></div><input type="range" id="ed-adj-highlight" data-adjust="highlight" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>シャドウ</span><span id="ed-adj-shadow-v">0</span></div><input type="range" id="ed-adj-shadow" data-adjust="shadow" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>白レベル</span><span id="ed-adj-whites-v">0</span></div><input type="range" id="ed-adj-whites" data-adjust="whites" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>黒レベル</span><span id="ed-adj-blacks-v">0</span></div><input type="range" id="ed-adj-blacks" data-adjust="blacks" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>明瞭度</span><span id="ed-adj-clarity-v">0</span></div><input type="range" id="ed-adj-clarity" data-adjust="clarity" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>かすみの除去</span><span id="ed-adj-dehaze-v">0</span></div><input type="range" id="ed-adj-dehaze" data-adjust="dehaze" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>色温度</span><span id="ed-adj-colortemp-v">0</span></div><input type="range" id="ed-adj-colortemp" data-adjust="colortemp" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>色合い</span><span id="ed-adj-tint-v">0</span></div><input type="range" id="ed-adj-tint" data-adjust="tint" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>色かぶり補正</span><span id="ed-adj-colorcast-v">0</span></div><input type="range" id="ed-adj-colorcast" data-adjust="colorcast" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>自然な彩度</span><span id="ed-adj-vibrance-v">0</span></div><input type="range" id="ed-adj-vibrance" data-adjust="vibrance" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>彩度</span><span id="ed-adj-saturation-v">0</span></div><input type="range" id="ed-adj-saturation" data-adjust="saturation" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>周辺減光</span><span id="ed-adj-vignette-v">0</span></div><input type="range" id="ed-adj-vignette" data-adjust="vignette" min="-100" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>グレイン</span><span id="ed-adj-grain-v">0</span></div><input type="range" id="ed-adj-grain" data-adjust="grain" min="0" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>ノイズ除去</span><span id="ed-adj-noise-v">0</span></div><input type="range" id="ed-adj-noise" data-adjust="noise" min="0" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>シャープネス</span><span id="ed-adj-sharpness-v">0</span></div><input type="range" id="ed-adj-sharpness" data-adjust="sharpness" min="0" max="100" step="1" value="0"></div>
        <div class="ed-adjust-item"><div class="ed-adjust-head"><span>ソフトネス</span><span id="ed-adj-softness-v">0</span></div><input type="range" id="ed-adj-softness" data-adjust="softness" min="0" max="100" step="1" value="0"></div>
        <div class="ed-row"><button id="ed-adjust-reset">リセット</button><button id="ed-adjust-register">登録</button></div>
      </div>
      <button data-tool="rect">赤枠挿入</button>
      <div class="ed-panel" id="ed-panel-rect">
        <div class="ed-hint">ドラッグした範囲に角丸の赤枠</div>
        <label>太さ <input type="range" id="ed-rect-width" min="1" max="5" step="1" value="3"><span id="ed-rect-width-v">3</span></label>
      </div>
      <button data-tool="arrow">矢印挿入</button>
      <div class="ed-panel" id="ed-panel-arrow">
        <div class="ed-hint">ドラッグした方向・長さで赤矢印</div>
        <label>太さ <input type="range" id="ed-arrow-width" min="1" max="5" step="1" value="3"><span id="ed-arrow-width-v">3</span></label>
      </div>
      <button data-tool="pen">自由線</button>
      <div class="ed-panel" id="ed-panel-pen">
        <div class="ed-hint">ドラッグした軌跡に赤色の自由線</div>
        <label>太さ <input type="range" id="ed-pen-width" min="1" max="5" step="1" value="3"><span id="ed-pen-width-v">3</span></label>
      </div>
      <button data-tool="crop">トリミング</button>
      <div class="ed-panel" id="ed-panel-crop">
        <label><input type="radio" name="ed-ratio" value="keep" checked> 比率維持</label>
        <label><input type="radio" name="ed-ratio" value="free"> 自由選択</label>
        <label><input type="radio" name="ed-ratio" value="4:3"> 4:3</label>
        <label><input type="radio" name="ed-ratio" value="3:2"> 3:2</label>
        <label><input type="radio" name="ed-ratio" value="16:9"> 16:9</label>
        <div class="ed-row"><button id="ed-crop-apply" class="ed-apply">適用</button><button id="ed-crop-clear">クリア</button></div>
        <div class="ed-hint">ドラッグで範囲選択・枠内ドラッグで移動・枠辺ドラッグでサイズ変更</div>
      </div>
      <button data-tool="mosaic">モザイク</button>
      <div class="ed-panel" id="ed-panel-mosaic">
        <div class="ed-hint">塗った場所にモザイク</div>
        <label>強度 <input type="range" id="ed-mosaic-strength" min="1" max="5" step="1" value="3"><span id="ed-mosaic-strength-v">3</span></label>
        <label>太さ <input type="range" id="ed-mosaic-size" min="1" max="5" step="1" value="3"><span id="ed-mosaic-size-v">3</span></label>
      </div>
      <button data-tool="blur">ぼかし</button>
      <div class="ed-panel" id="ed-panel-blur">
        <div class="ed-hint">塗った場所をぼかし</div>
        <label>強度 <input type="range" id="ed-blur-strength" min="1" max="5" step="1" value="3"><span id="ed-blur-strength-v">3</span></label>
        <label>太さ <input type="range" id="ed-blur-size" min="1" max="5" step="1" value="3"><span id="ed-blur-size-v">3</span></label>
      </div>
      <button id="ed-faceblur">顔ぼかし</button>
      <button id="ed-bgblur">背景ぼかし</button>
      <button data-tool="resize">リサイズ</button>
      <div class="ed-panel" id="ed-panel-resize">
        <div class="ed-hint">いずれか1つを入力（縦横比は維持）</div>
        <label>長辺 <input type="number" id="ed-rs-long" min="1" max="8192" placeholder="px"></label>
        <label>横幅 <input type="number" id="ed-rs-w" min="1" max="8192" placeholder="px"></label>
        <div class="ed-row" style="justify-content:flex-end"><button id="ed-rs-swap" title="横幅と縦幅を入れ替え">⇄</button></div>
        <label>縦幅 <input type="number" id="ed-rs-h" min="1" max="8192" placeholder="px"></label>
        <div class="ed-hint">横幅プリセット</div>
        <div class="ed-row">
          <button data-w="2048">2048</button><button data-w="1980">1980</button><button data-w="1280">1280</button><button data-w="1024">1024</button><button data-w="320">320</button>
        </div>
        <div class="ed-row"><button id="ed-rs-apply" class="ed-apply">適用</button></div>
        <div class="ed-hint" id="ed-rs-cur"></div>
      </div>
      <button id="ed-rename">リネーム</button>
      <button id="ed-undo">1つ戻す</button>
    </div>
  </div>
  <div class="ed-savebar">
    <label id="ed-compare-label"><input type="checkbox" id="ed-compare">元画像と比較する</label>
    <label id="ed-grid-label"><input type="checkbox" id="ed-grid-check">グリッド線</label>
    <button id="ed-undo2">1つ戻す</button>
    <button id="ed-overwrite">上書き保存</button>
    <button id="ed-saveas">別名保存</button>
    <button id="ed-tolibrary">編集フォルダに保存</button>
    <button id="ed-close">閉じる</button>
  </div>
</div>
<div id="blur-ov">
  <div class="blur-bar">
    <span id="blur-title"></span>
    <button id="blur-back">← 編集に戻る</button>
  </div>
  <div id="blur-msg"></div>
  <iframe id="blur-frame" title="ぼかしサービス"></iframe>
</div>
<div id="sync-ov">
  <div class="sync-box">
    <h3>🔄 selfphoto 同期</h3>
    <div class="sync-desc">別PCの selfphoto と1日1回・片方向で同期します（予備機用途・同期先は1箇所のみ）。写真原本の増分同期で、サムネイルは受信側で再生成します。相手PCも最新版の selfphoto に更新してください。</div>
    <div class="sync-row">
      <label>役割</label>
      <div class="sync-role">
        <button id="sync-role-source">同期元（送る側）</button>
        <button id="sync-role-dest">同期先（受ける側）</button>
      </div>
    </div>
    <div class="sync-desc" id="sync-role-desc"></div>
    <div class="sync-row">
      <label>同期相手</label>
      <select id="sync-peer"><option value="">-- 選択してください --</option></select>
    </div>
    <div class="sync-row">
      <label>同期時刻</label>
      <input type="time" id="sync-time" value="03:00">
      <span class="sync-hint">1日1回この時刻以降に自動同期</span>
    </div>
    <div id="sync-status">読み込み中…</div>
    <div class="sync-actions">
      <button id="btn-sync-save" class="primary">保存</button>
      <button id="btn-sync-now" class="primary">⚡ 今すぐ同期</button>
      <button id="btn-sync-close">閉じる</button>
      <button id="btn-sync-stop">同期を停止</button>
    </div>
  </div>
</div>
<div id="settings-ov">
  <div class="set-box">
    <h3>⚙️ 設定</h3>
    <div class="set-hint">縮小設定: 縮小編集・縮小ダウンロードで使うサイズです。縦横比は維持し、指定より小さい画像は拡大しません。</div>
    <div class="set-row">
      <label for="set-shrink-mode">基準</label>
      <select id="set-shrink-mode">
        <option value="long">長辺</option>
        <option value="width">横</option>
        <option value="height">縦</option>
      </select>
    </div>
    <div class="set-row">
      <label for="set-shrink-size">サイズ</label>
      <select id="set-shrink-size">
        <option value="2048">2048</option>
        <option value="1024">1024</option>
        <option value="800">800</option>
        <option value="320">320</option>
      </select>
    </div>
    <div id="set-status"></div>
    <div class="set-actions">
      <button id="btn-set-save" class="primary">保存</button>
      <button id="btn-set-close">閉じる</button>
    </div>
  </div>
</div>
<script>
const state = { view: 'photos', month: null, term: '', offset: 0, limit: 500, done: false, photos: [], selecting: false, selected: new Set(),
  // loadPhotos の多重起動防止フラグと、view 切替時の旧 fetch 破棄用世代番号
  loading: false, gen: 0,
  // 明示的にチェックされた見出し（フォルダ・月）。ファイル個別チェックでは付けない。
  // フォルダ見出しキー = 日付フォルダ（年/年月/年月日_）、月見出しキー = prefix（年/年月/）。
  folderSel: new Set(), monthSel: new Set() };
const fmt = d => {
  const t = new Date(d);
  return `${t.getFullYear()}年${t.getMonth()+1}月`;
};
const fday = d => {
  const t = new Date(d);
  return `${t.getFullYear()}年${t.getMonth()+1}月${t.getDate()}日`;
};

// ---------------- sidebar navigation ----------------
const searchBox = document.getElementById('search-box');
const VIEW_TITLES = { photos: '写真', edits: '編集写真', search: '検索', backup: 'バックアップ' };
let searchTimer = null;
let backupTimer = null;

document.getElementById('nav-photos').onclick = () => setView('photos');
document.getElementById('nav-edits').onclick = () => setView('edits');
document.getElementById('nav-search').onclick = () => { setView('search'); searchBox.focus(); };
document.getElementById('nav-backup').onclick = () => setView('backup');
document.getElementById('nav-upload').onclick = () => fileInput.click();
document.getElementById('side-backup').onclick = () => setView('backup');

function setView(v) {
  state.view = v;
  window.scrollTo(0, 0); // 画面切替は先頭から表示する
  if (backupTimer) { clearInterval(backupTimer); backupTimer = null; }
  document.querySelectorAll('#sidebar nav button').forEach(b => b.classList.remove('active'));
  document.getElementById('nav-' + v).classList.add('active');
  document.title = 'selfphoto - ' + (VIEW_TITLES[v] || v);
  searchBox.style.display = v === 'search' ? 'block' : 'none';
  if (v === 'search') {
    if (!state.term) state.term = '';
    reload();
  } else if (v === 'backup') {
    reloadBackup();
  } else {
    state.term = '';
    searchBox.value = '';
    reload();
  }
  if (v !== 'backup') loadMonths();
}

searchBox.addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.term = searchBox.value.trim();
    if (state.view !== 'search') setView('search');
    else reload();
  }, 250);
});

async function loadMonths() {
  const r = await fetch('/api/months');
  const j = await r.json();
  const pc = document.getElementById('nav-photos-count');
  if (pc) pc.textContent = (j.total ?? '') === '' ? '' : `${j.total}`;
  const ec = document.getElementById('nav-edits-count');
  if (ec) ec.textContent = (j.edits ?? '') === '' ? '' : `${j.edits}`;
}

// ---------------- backup settings ----------------
const WATCH_LABELS = { 60: '1分ごと', 300: '5分ごと', 900: '15分ごと', 1800: '30分ごと', 3600: '1時間ごと' };
function reloadBackup() {
  state.gen++; // 旧 fetch の結果は破棄される
  state.loading = false;
  state.photos = []; state.offset = 0; state.done = true;
  state.selected.clear(); state.folderSel.clear(); state.monthSel.clear();
  // 写真一覧用の年月スクラバーはバックアップ画面では不要なので隠す
  // （render→buildScrubber で他ビュー表示時に復帰する）。
  // 参照リストも空にしないと、切り離し済み見出しの座標が 0 扱いになり
  // スクロール時に古い年月表示（#now-viewing）が出てしまう。
  scrubberItems = [];
  document.getElementById('scrubber').style.display = 'none';
  renderBackup();
  refreshBackupStatus();
  if (backupTimer) clearInterval(backupTimer);
  backupTimer = setInterval(() => { if (state.view === 'backup') refreshBackupStatus(); }, 3000);
}
function renderBackup() {
  const tl = document.getElementById('timeline');
  tl.innerHTML = '';
  document.getElementById('loading').textContent = '';
  const wrap = document.createElement('div');
  wrap.id = 'backup-form';
  wrap.innerHTML = `
    <h2>バックアップ設定</h2>
    <p class="bk-desc">rsync で写真フォルダをコピーします（オプション固定: <code>-r -t -u -v --progress</code>＋ミラーリング時のみ <code>--delete</code>）。</p>
    <label>ソースフォルダ<input id="bk-source" type="text"></label>
    <label>ターゲットフォルダ<input id="bk-target" type="text" placeholder="/mnt/backup/selfphoto または SSH時はリモートパス"></label>
    <div class="bk-row"><button id="bk-target-check" type="button">フォルダ確認</button><span id="bk-target-msg" class="bk-msg"></span></div>
    <div class="bk-desc">無い場合は自動で作成します（ローカルは <code>mkdir -p</code>、SSH先はリモートで <code>mkdir -p</code>）。</div>
    <div class="bk-row">除外: <code>.upload-tmp/</code>（固定）</div>
    <label class="bk-check"><input id="bk-mirror" type="checkbox"> ソースに無いファイルを削除する（ミラーリング: <code>--delete</code>）</label>
    <div class="bk-desc">チェックを入れると実行時に <code>--delete</code> を付けてターゲット側だけのファイルを削除します（通常はOff推奨）。</div>
    <fieldset><legend>SSHリモート接続</legend>
      <label class="bk-check"><input id="bk-ssh-on" type="checkbox"> SSH経由で転送する</label>
      <div id="bk-ssh-fields">
        <label>ホスト<input id="bk-ssh-host" type="text" placeholder="例: 192.0.2.10"></label>
        <label>ユーザー<input id="bk-ssh-user" type="text"></label>
        <label>ポート<input id="bk-ssh-port" type="text" placeholder="22"></label>
        <label>鍵ファイル<input id="bk-ssh-key" type="text" placeholder="例: /root/.ssh/id_rsa（任意）"></label>
        <label>パスワード<input id="bk-ssh-pw" type="password" placeholder="変更しない場合は空欄"></label>
      </div>
      <div class="bk-row"><button id="bk-ssh-test" type="button">接続確認</button><button id="bk-ssh-save" type="button">設定保存</button><span id="bk-ssh-msg" class="bk-msg"></span></div>
      <div class="bk-desc" id="bk-ssh-diag"></div>
      <div class="bk-desc">接続エラーとコピーエラーの切り分け用。先に「接続確認」でSSH疎通を確かめられます。</div>
    </fieldset>
    <fieldset><legend>監視（自動実行）</legend>
      <div class="bk-desc">保存・取込で写真が増えたら自動コピーします。間隔実行か、夜間などの指定時刻実行かを選べます（rsyncgui と同じ形）。</div>
      <label>方式<select id="bk-mode"><option value="interval">間隔で実行</option><option value="time">指定時刻に実行</option></select></label>
      <div id="bk-interval-row"><label>間隔<select id="bk-interval"></select></label></div>
      <div id="bk-time-row" style="display:flex;flex-direction:column;gap:8px">
        <div class="bk-row">時刻 <span id="bk-times"></span><button id="bk-time-add" type="button">+ 時刻追加</button></div>
        <div class="bk-row">曜日 <span id="bk-days"></span></div>
        <div class="bk-desc">指定した曜日・時刻になったときに未コピー分があれば実行します（無ければ何もしません）。</div>
      </div>
    </fieldset>
    <div class="bk-row">
      <button id="bk-save">設定を保存</button>
      <button id="bk-run">コピー実行</button>
      <button id="bk-watch">監視開始</button>
    </div>
    <div id="bk-status"></div>
    <h3>実行ログ（最新）</h3>
    <pre id="bk-log"></pre>`;
  tl.appendChild(wrap);
  document.getElementById('bk-save').onclick = saveBackupConfig;
  document.getElementById('bk-ssh-save').onclick = saveBackupConfig;
  document.getElementById('bk-ssh-test').onclick = testSshConnection;
  document.getElementById('bk-target-check').onclick = checkTargetFolder;
  document.getElementById('bk-run').onclick = runBackupNow;
  document.getElementById('bk-watch').onclick = toggleBackupWatch;
  document.getElementById('bk-time-add').onclick = () => { bkAddTime('12:00'); };
  document.getElementById('bk-mode').onchange = bkUpdateModeVisibility;
  fetch('/api/backup-config').then(r => r.json()).then(j => {
    if (state.view !== 'backup') return;
    document.getElementById('bk-source').value = j.source || '';
    document.getElementById('bk-target').value = j.target || '';
    document.getElementById('bk-mirror').checked = !!j.mirror;
    const ssh = j.ssh || {};
    document.getElementById('bk-ssh-on').checked = !!ssh.enabled;
    document.getElementById('bk-ssh-host').value = ssh.host || '';
    document.getElementById('bk-ssh-user').value = ssh.user || '';
    document.getElementById('bk-ssh-port').value = ssh.port || '22';
    document.getElementById('bk-ssh-key').value = ssh.key || '';
    const sel = document.getElementById('bk-interval');
    sel.innerHTML = '';
    (j.intervals || [300]).forEach(iv => {
      const o = document.createElement('option');
      o.value = iv; o.textContent = WATCH_LABELS[iv] || `${iv}秒ごと`;
      sel.appendChild(o);
    });
    const w = j.watch || {};
    sel.value = String(w.intervalSec || 300);
    document.getElementById('bk-mode').value = (w.mode === 'time') ? 'time' : 'interval';
    bkRenderTimes(Array.isArray(w.times) && w.times.length ? w.times : ['02:00']);
    bkRenderDays(Array.isArray(w.days) ? w.days : [0,1,2,3,4,5,6]);
    bkUpdateModeVisibility();
    refreshBackupStatus();
  }).catch(() => {
    document.getElementById('bk-status').textContent = '設定を取得できませんでした';
  });
}
const BK_DAY_NAMES = ['日','月','火','水','木','金','土'];
function bkUpdateModeVisibility() {
  const modeEl = document.getElementById('bk-mode');
  const mode = modeEl ? modeEl.value : 'interval';
  const ivRow = document.getElementById('bk-interval-row');
  const tmRow = document.getElementById('bk-time-row');
  if (ivRow) ivRow.style.display = (mode === 'time') ? 'none' : '';
  if (tmRow) tmRow.style.display = (mode === 'time') ? '' : 'none';
}
function bkRenderTimes(times) {
  const box = document.getElementById('bk-times');
  if (!box) return;
  box.innerHTML = '';
  const list = (Array.isArray(times) && times.length ? times : ['02:00']).slice(0, 10);
  list.forEach((t, i) => {
    const row = document.createElement('span');
    row.className = 'bk-time-row';
    row.style.cssText = 'display:inline-flex;gap:4px;align-items:center;margin-right:6px;margin-bottom:4px';
    const inp = document.createElement('input');
    inp.type = 'time'; inp.value = t; inp.dataset.idx = String(i);
    inp.onchange = () => {};
    row.appendChild(inp);
    if (list.length > 1) {
      const del = document.createElement('button');
      del.type = 'button'; del.textContent = '✕';
      del.onclick = () => { row.remove(); };
      row.appendChild(del);
    }
    box.appendChild(row);
  });
}
function bkAddTime(v) {
  const box = document.getElementById('bk-times');
  if (!box) return;
  const cur = bkCollectTimes();
  if (cur.length >= 10) return;
  cur.push(v || '12:00');
  bkRenderTimes(cur);
}
function bkCollectTimes() {
  const box = document.getElementById('bk-times');
  if (!box) return ['02:00'];
  const vals = [...box.querySelectorAll('input[type="time"]')].map(el => el.value).filter(Boolean);
  return vals.length ? vals : ['02:00'];
}
function bkRenderDays(days) {
  const box = document.getElementById('bk-days');
  if (!box) return;
  const set = new Set((Array.isArray(days) ? days : []).map(Number));
  box.innerHTML = '';
  BK_DAY_NAMES.forEach((name, i) => {
    const b = document.createElement('span');
    b.className = 'day-btn' + (set.has(i) ? ' on' : '');
    b.textContent = name;
    b.dataset.day = String(i);
    b.onclick = () => { b.classList.toggle('on'); };
    box.appendChild(b);
  });
}
function bkCollectDays() {
  const box = document.getElementById('bk-days');
  if (!box) return [0,1,2,3,4,5,6];
  const vals = [...box.querySelectorAll('.day-btn.on')].map(el => parseInt(el.dataset.day, 10));
  return vals.length ? vals.sort() : [0,1,2,3,4,5,6];
}
function bkWatchSummary(w) {
  if (!w) return '';
  if (w.mode === 'time') {
    const times = (w.times || ['02:00']).join(' / ');
    const days = (w.days || []).map(d => BK_DAY_NAMES[d] || '').join('・');
    return `指定時刻 ${days} ${times}`;
  }
  const iv = w.intervalSec || 300;
  return WATCH_LABELS[iv] || `${iv}秒ごと`;
}
function backupFormValues() {
  return {
    source: document.getElementById('bk-source').value,
    target: document.getElementById('bk-target').value,
    mirror: document.getElementById('bk-mirror').checked,
    ssh: {
      enabled: document.getElementById('bk-ssh-on').checked,
      host: document.getElementById('bk-ssh-host').value,
      user: document.getElementById('bk-ssh-user').value,
      port: document.getElementById('bk-ssh-port').value || '22',
      key: document.getElementById('bk-ssh-key').value,
      password: document.getElementById('bk-ssh-pw').value,
    },
    watch: {
      mode: document.getElementById('bk-mode').value === 'time' ? 'time' : 'interval',
      intervalSec: parseInt(document.getElementById('bk-interval').value, 10) || 300,
      times: bkCollectTimes(),
      days: bkCollectDays(),
    },
  };
}
async function postBackupConfig() {
  const body = backupFormValues();
  // パスワード空欄は「変更なし」の意味。**** は送らない。
  const r = await fetch('/api/backup-config', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return await r.json();
}
async function saveBackupConfig() {
  const j = await postBackupConfig();
  if (!j.ok) { alert('保存に失敗しました: ' + (j.error || 'unknown')); return; }
  document.getElementById('bk-ssh-pw').value = '';
  const sm = document.getElementById('bk-ssh-msg');
  if (sm) { sm.textContent = '保存しました'; sm.className = 'bk-msg ok'; }
  alert('保存しました');
  refreshBackupStatus();
}
function setBkMsg(id, ok, text) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = 'bk-msg ' + (ok ? 'ok' : 'ng');
}
async function testSshConnection() {
  const body = backupFormValues();
  setBkMsg('bk-ssh-msg', true, '確認中…');
  const diagEl = document.getElementById('bk-ssh-diag');
  if (diagEl) diagEl.textContent = '';
  const showDiag = (d) => {
    if (d && diagEl) {
      const keyTxt = (d.key && d.key.specified)
        ? `鍵ファイル: ${d.key.path} (${d.key.exists ? (d.key.readable ? 'あり・読める' : 'あり・読めない') : 'なし'})`
        : `鍵ファイル: 未指定 (サーバー既定の鍵: ${(d.defaultKeys || []).join(', ') || 'なし'})`;
      diagEl.textContent =
        `診断: 実行ユーザー=${d.runUser} / sshpass=${d.sshpassAvailable ? 'あり' : 'なし'} / ${keyTxt}`;
    }
  };
  try {
    const r = await fetch('/api/backup-ssh-test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ssh: body.ssh }),
    });
    const j = await r.json();
    showDiag(j.diagnostics);
    const d = j.diagnostics;
    const retestSsh = async () => {
      try {
        const r2 = await fetch('/api/backup-ssh-test', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ssh: body.ssh }),
        });
        const j2 = await r2.json();
        showDiag(j2.diagnostics);
        if (j2.ok) setBkMsg('bk-ssh-msg', true, 'OK: ' + (j2.message || 'SSH接続OK'));
        else setBkMsg('bk-ssh-msg', false, 'NG(接続エラー): ' + (j2.error || 'unknown'));
      } catch (err) {
        setBkMsg('bk-ssh-msg', false, 'NG(接続エラー): ' + err);
      }
    };
    // ホスト鍵が変わっている場合は指紋の確認表示で更新できるようにする。
    // 指紋は転送先の実物と照合してから承諾すること（中間者攻撃の排除用）。
    if (j.hostKeyChanged && j.hostKey) {
      const hk = j.hostKey;
      const fp = hk.fingerprint || '(指紋不明)';
      const msg = '転送先のホスト鍵が変わっています。\n\n'
        + `ホスト: ${hk.host || ''}\n新しい指紋: ${fp}\n\n`
        + '転送先で `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` の指紋と\n'
        + '一致することを確認してからOKを押してください。\n'
        + 'OKで古い鍵を削除し、新しい鍵を登録します。';
      if (!confirm(msg)) {
        setBkMsg('bk-ssh-msg', false, 'NG(接続エラー): ' + (j.error || 'unknown'));
        return;
      }
      setBkMsg('bk-ssh-msg', true, 'ホスト鍵を更新中…');
      let fx = null;
      try {
        const fr = await fetch('/api/backup-ssh-hostkey-fix', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ssh: body.ssh }),
        });
        fx = await fr.json();
      } catch (err) {
        setBkMsg('bk-ssh-msg', false, 'NG(ホスト鍵更新失敗): ' + err);
        return;
      }
      if (!fx || !fx.ok) {
        setBkMsg('bk-ssh-msg', false, 'NG(ホスト鍵更新失敗): ' + ((fx && fx.error) || 'unknown'));
        return;
      }
      const fps = (fx.fingerprints && fx.fingerprints.length)
        ? fx.fingerprints.join('\n') : '(指紋不明)';
      alert('ホスト鍵を更新しました。\n\n登録された指紋:\n' + fps
        + '\n\n転送先の指紋と一致することを確認してください。再確認します。');
      setBkMsg('bk-ssh-msg', true, '更新しました。再確認中…');
      await retestSsh();
      return;
    }
    // sshpass が無い場合はインストール確認をして導入し、成功したら再確認する。
    // パスワード認証に必要な場合（パスワード入力あり・エラー文言に sshpass を含む）が対象。
    const needsSshpass = d && !d.sshpassAvailable
      && ((body.ssh && body.ssh.password) || ((j.error || '').includes('sshpass')));
    if (needsSshpass) {
      if (!confirm('sshpass がインストールされていません。インストールしますか？')) {
        if (!j.ok) setBkMsg('bk-ssh-msg', false, 'NG(接続エラー): ' + (j.error || 'unknown'));
        else setBkMsg('bk-ssh-msg', true, 'OK: ' + (j.message || 'SSH接続OK'));
        return;
      }
      setBkMsg('bk-ssh-msg', true, 'sshpass をインストール中…');
      const installSshpass = async (skipUpdate) => {
        const ir = await fetch('/api/backup-sshpass-install', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ skipUpdate: !!skipUpdate }),
        });
        return await ir.json();
      };
      let ins = null;
      try {
        ins = await installSshpass(false);
      } catch (err) {
        setBkMsg('bk-ssh-msg', false, 'NG(インストール失敗): ' + err);
        return;
      }
      if (!ins || !ins.ok) {
        // apt update 失敗時は確認表示で update スキップ再試行できるようにする。
        // （Read-only な /var/lib/apt/lists 等で update が exit 100 になる環境向け）
        if (ins && ins.canRetryWithoutUpdate) {
          const msg = 'sshpass のインストールに失敗しました。\n\n'
            + (ins.error || 'unknown') + '\n\n'
            + (ins.hint ? ('対処: ' + ins.hint + '\n\n') : '')
            + 'apt update をスキップして再試行しますか？';
          if (confirm(msg)) {
            setBkMsg('bk-ssh-msg', true, 'apt update をスキップして再試行中…');
            try {
              ins = await installSshpass(true);
            } catch (err) {
              setBkMsg('bk-ssh-msg', false, 'NG(インストール失敗): ' + err);
              return;
            }
          }
        }
        if (!ins || !ins.ok) {
          const detail = 'NG(インストール失敗): ' + ((ins && ins.error) || 'unknown')
            + (ins && ins.hint ? ('\n対処: ' + ins.hint) : '')
            + (ins && ins.manualCommand ? ('\n端末で実行: ' + ins.manualCommand) : '');
          setBkMsg('bk-ssh-msg', false, detail);
          // ログ・対処ヒントを確認表示で見られるようにする（鍵認証への切替も促す）。
          // サンドボックス時は手動コマンドの確認表示にする。
          const more = (ins && ins.needsManual && ins.manualCommand)
            ? 'サーバーの制限により自動導入できません。端末で次のコマンドを実行してください:\n\n'
              + ins.manualCommand
              + '\n\n（鍵認証に切り替えれば sshpass は不要です）\n\n詳細と対処法を表示しますか？\n\n'
              + detail
            : 'インストールに失敗しました。詳細と対処法を表示しますか？\n\n'
              + detail
              + '\n\n（鍵認証なら sshpass は不要です。OKで詳細表示）';
          if (confirm(more)) {
            alert(detail + ((ins && ins.log) ? ('\n\n--- ログ ---\n' + ins.log) : ''));
          }
          return;
        }
      }
      setBkMsg('bk-ssh-msg', true, 'インストールしました。再確認中…');
      await retestSsh();
      return;
    }
    if (j.ok) setBkMsg('bk-ssh-msg', true, 'OK: ' + (j.message || 'SSH接続OK'));
    else setBkMsg('bk-ssh-msg', false, 'NG(接続エラー): ' + (j.error || 'unknown'));
  } catch (err) {
    setBkMsg('bk-ssh-msg', false, 'NG(接続エラー): ' + err);
  }
}
async function checkTargetFolder() {
  const body = backupFormValues();
  setBkMsg('bk-target-msg', true, '確認中…');
  try {
    const r = await fetch('/api/backup-target-check', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target: body.target, ssh: body.ssh }),
    });
    const j = await r.json();
    if (j.ok) setBkMsg('bk-target-msg', true, 'OK: ' + (j.message || 'フォルダOK'));
    else setBkMsg('bk-target-msg', false, 'NG: ' + (j.error || 'unknown'));
  } catch (err) {
    setBkMsg('bk-target-msg', false, 'NG: ' + err);
  }
}
async function runBackupNow() {
  // 画面の入力を先に保存してから実行する。
  // フォルダ確認は未保存の入力で動くため、保存忘れのまま実行すると
  // 保存済み設定（target 未設定など）で invalid config になる。
  // 監視開始（toggleBackupWatch）と同じ方式。
  const sj = await postBackupConfig();
  if (!sj.ok) { alert('設定の保存に失敗しました: ' + (sj.error || 'unknown')); return; }
  document.getElementById('bk-ssh-pw').value = '';
  const r = await fetch('/api/backup-run', { method: 'POST' });
  const j = await r.json();
  if (!j.ok && !j.started) { alert('実行できませんでした: ' + (j.error || 'unknown')); return; }
  refreshBackupStatus();
}
async function toggleBackupWatch() {
  const st = await (await fetch('/api/backup-status')).json();
  const enabling = !st.watching;
  if (enabling) {
    // 画面の時刻・間隔を先に保存してから開始する。
    // 保存忘れのまま開始すると旧設定で動き、変更した時刻に実行されないため。
    const sj = await postBackupConfig();
    if (!sj.ok) { alert('設定の保存に失敗しました: ' + (sj.error || 'unknown')); return; }
    document.getElementById('bk-ssh-pw').value = '';
  }
  const r = await fetch('/api/backup-watch', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled: enabling }),
  });
  const j = await r.json();
  if (!j.ok) { alert('切替に失敗しました'); return; }
  refreshBackupStatus();
}
async function refreshBackupStatus() {
  if (state.view !== 'backup') return;
  const stEl = document.getElementById('bk-status');
  const logEl = document.getElementById('bk-log');
  const watchBtn = document.getElementById('bk-watch');
  if (!stEl) return;
  let st;
  try {
    st = await (await fetch('/api/backup-status')).json();
  } catch (err) {
    stEl.textContent = '状態を取得できませんでした';
    return;
  }
  if (!st.rsyncAvailable) {
    stEl.innerHTML = '警告: rsync が見つかりません（<code>apt install rsync</code> 等で導入してください）';
  } else {
    const last = st.lastRun;
    const lastTxt = last
      ? `前回: ${last.ok ? '成功' : '失敗'}（${new Date(last.finishedAt * 1000).toLocaleString()}）`
      : '前回: まだ実行していません';
    const wsum = bkWatchSummary(st.watch);
    stEl.textContent = `監視: ${st.watching ? 'ON(' + wsum + ')' : 'OFF(' + wsum + ')'} / 状態: ${st.running ? '実行中…' : (st.dirty ? '未コピーあり' : '待機中')} / ${lastTxt}`;
  }
  if (watchBtn) watchBtn.textContent = st.watching ? '監視停止' : '監視開始';
  if (logEl) logEl.textContent = (st.lastRun && st.lastRun.logTail) || '(ログなし)';
  updateSidebarBackup(st);
}

// ---------------- sidebar backup status ----------------
function updateSidebarBackup(st) {
  const wEl = document.getElementById('side-bk-watch');
  const lEl = document.getElementById('side-bk-last');
  const dot = document.getElementById('side-bk-dot');
  if (!wEl || !lEl || !st) return;
  wEl.textContent = `監視: ${st.watching ? 'ON(' + bkWatchSummary(st.watch) + ')' : 'OFF'}`;
  const last = st.lastRun;
  lEl.textContent = last
    ? `前回: ${last.ok ? '成功' : '失敗'} ${new Date(last.finishedAt * 1000).toLocaleString('ja-JP', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })}`
    : '前回: 未実行';
  if (dot) dot.className = 'dot ' + (st.running ? 'run' : (last ? (last.ok ? 'ok' : 'ng') : (st.watching ? 'on' : '')));
}
async function refreshSidebarBackup() {
  let st;
  try {
    st = await (await fetch('/api/backup-status')).json();
  } catch (err) {
    return;
  }
  updateSidebarBackup(st);
}

// ---------------- sidebar sync status ----------------
function updateSidebarSync(cfg) {
  const sEl = document.getElementById('side-sync-state');
  const lEl = document.getElementById('side-sync-last');
  const dot = document.getElementById('side-sync-dot');
  if (!sEl || !lEl || !cfg) return;
  const on = !!((cfg.peer || '').trim());
  const running = !!cfg.running;
  sEl.textContent = '同期: ' + (running ? '同期中' : (on ? 'ON' : 'OFF'));
  const res = cfg.last_result || '';
  const ts = cfg.last_result_at || cfg.last_sync || '';
  let dateTxt = '';
  if (ts) {
    const d = new Date(ts);
    if (!isNaN(d)) dateTxt = ' ' + d.toLocaleString('ja-JP', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  }
  let label;
  if (!res) label = '前回: 未実行';
  else if (/失敗/.test(res)) label = '前回: 失敗' + dateTxt;
  else if (/同期しました/.test(res)) label = '前回: 成功' + dateTxt;
  else if (/開始しました/.test(res)) label = '前回: 開始' + dateTxt;
  else label = '前回: ' + res.slice(0, 18) + dateTxt;
  lEl.textContent = label;
  if (dot) dot.className = 'dot ' + (running ? 'run' : (/失敗/.test(res) ? 'ng' : (/同期しました/.test(res) ? 'ok' : (on ? 'on' : ''))));
}
async function refreshSidebarSync() {
  let cfg;
  try {
    cfg = await (await fetch('/api/sync/config')).json();
  } catch (err) {
    return;
  }
  if (cfg && !cfg.error) updateSidebarSync(cfg);
}

async function loadPhotos() {
  if (state.view === 'backup' || state.done || state.loading) return;
  const gen = state.gen;
  state.loading = true;
  document.getElementById('loading').textContent = '読み込み中…';
  try {
    if (state.view === 'edits') {
      // 編集画像フォルダは全件一括（件数は少ない想定）
      const r = await fetch('/api/edits');
      if (gen !== state.gen) return; // view 切替後の旧 fetch は破棄
      const j = await r.json();
      if (gen !== state.gen) return;
      state.photos.push(...(j.photos || []));
      state.done = true;
      render();
      document.getElementById('loading').textContent = '';
      return;
    }
    const q = new URLSearchParams({ limit: state.limit, offset: state.offset });
    if (state.view === 'search') {
      q.set('q', state.term);
    }
    const url = state.view === 'search' ? '/api/search' : '/api/photos';
    const r = await fetch(url + '?' + q);
    if (gen !== state.gen) return; // view 切替後の旧 fetch は破棄
    const j = await r.json();
    if (gen !== state.gen) return;
    if (j.photos.length < state.limit) state.done = true;
    state.offset += j.photos.length;
    state.photos.push(...j.photos);
    render(true);
    document.getElementById('loading').textContent = state.done ? '' : 'もっと読み込む…';
  } finally {
    // 新しい世代の読み込み中はフラグを落とさない
    if (gen === state.gen) state.loading = false;
  }
}

const timelineState = { count: 0, month: '', day: '', grid: null };

function render(append = false) {
  const tl = document.getElementById('timeline');
  if (!append) {
    lazyObserver.disconnect();
    tl.innerHTML = '';
    Object.assign(timelineState, { count: 0, month: '', day: '', grid: null });
  }
  let { month: curMonth, day: curDay, grid } = timelineState;
  for (const p of state.photos.slice(timelineState.count)) {
    const d = new Date(p.capturedLocal);
    const ym = `${d.getFullYear()}年${String(d.getMonth()+1).padStart(2,'0')}月`;
    if (ym !== curMonth) {
      curMonth = ym; curDay = '';
      const h = document.createElement('div');
      h.className = 'month-head'; h.dataset.ym = `${d.getFullYear()}${String(d.getMonth()+1).padStart(2,'0')}`;
      const mhBox = makeHeadBox('month', `${d.getFullYear()}/${String(d.getMonth()+1).padStart(2,'0')}`);
      if (mhBox) h.appendChild(mhBox);
      h.appendChild(Object.assign(document.createElement('span'), { textContent: ym }));
      tl.appendChild(h);
      grid = null;
    }
    const day = fday(p.capturedLocal);
    if (day !== curDay) {
      curDay = day;
      const dh = document.createElement('div');
      dh.className = 'day-head';
      dh.style.cssText = 'padding:6px 10px 4px;color:var(--muted);font-size:12px';
      // 日付見出しに対応するフォルダ（年/年月/年月日_）を求める
      const fd = folderOfDay(p);
      if (fd) {
        dh.dataset.folder = fd.folder;
        const dhBox = makeHeadBox('day', fd.folder);
        if (dhBox) dh.appendChild(dhBox);
      }
      dh.appendChild(Object.assign(document.createElement('span'), { textContent: day }));
      tl.appendChild(dh);
      grid = document.createElement('div');
      grid.className = 'grid';
      tl.appendChild(grid);
    }
    grid.appendChild(makeCell(p));
  }
  Object.assign(timelineState, { count: state.photos.length, month: curMonth, day: curDay, grid });
  buildScrubber();
  refreshSelectionUi();
}

// ---------------- selection mode ----------------
function folderOfDay(p) {
  // path の 先頭3セグメント（年/年月/年月日_）を日付フォルダとみなす
  const seg = p.path.split('/');
  if (seg.length < 3) return null;
  const folder = seg.slice(0, 3).join('/');
  return { folder };
}

function makeHeadBox(kind, key) {
  // 常に生成する（表示は body.selecting の CSS で切り替える）。
  // 選択モード突入時に DOM を作り直さなくても済むようにするため。
  const box = document.createElement('div');
  box.className = 'sel-box';
  box.textContent = '';
  if (kind === 'month') {
    // key = "YYYY/MM" → フォルダ prefix "YYYY/YYYYMM/"
    const y = key.slice(0, 4);
    const m = key.slice(5);
    const prefix = `${y}/${y}${m}/`;
    box.addEventListener('click', e => {
      e.stopPropagation();
      const inMonth = state.photos.filter(p => p.path.startsWith(prefix));
      if (state.monthSel.has(prefix)) {
        // 明示チェック解除：月・配下フォルダの明示を外し、ファイル選択も外す
        state.monthSel.delete(prefix);
        inMonth.forEach(p => {
          state.selected.delete(p.path);
          state.folderSel.delete(p.path.split('/').slice(0, 3).join('/'));
        });
      } else {
        // 明示チェック：月・配下フォルダを明示扱いにし、ファイルを全選択
        state.monthSel.add(prefix);
        inMonth.forEach(p => {
          state.selected.add(p.path);
          state.folderSel.add(p.path.split('/').slice(0, 3).join('/'));
        });
      }
      refreshSelectionUi();
    });
  } else {
    box.addEventListener('click', e => {
      e.stopPropagation();
      const paths = state.photos.filter(p => p.path.startsWith(key + '/')).map(p => p.path);
      if (state.folderSel.has(key)) {
        // 明示チェック解除：フォルダの明示を外し、ファイル選択も外す
        state.folderSel.delete(key);
        paths.forEach(p => state.selected.delete(p));
      } else {
        // 明示チェック：フォルダを明示扱いにし、ファイルを全選択
        state.folderSel.add(key);
        paths.forEach(p => state.selected.add(p));
      }
      refreshSelectionUi();
    });
  }
  return box;
}

function refreshSelectionUi() {
  document.body.classList.toggle('selecting', state.selecting);
  const selLbl = document.querySelector('#nav-select .lbl');
  if (selLbl) selLbl.textContent = state.selecting ? '解除' : '複数選択';
  document.getElementById('nav-select').classList.toggle('on', state.selecting);
  document.getElementById('nav-download').style.display = state.selecting ? 'flex' : 'none';
  document.getElementById('nav-share').style.display = state.selecting ? 'flex' : 'none';
  document.getElementById('nav-delete').style.display = state.selecting ? 'flex' : 'none';
  // セルの表示更新
  document.querySelectorAll('.cell').forEach(c => {
    c.classList.toggle('selected', state.selected.has(c.dataset.path));
  });
  // 見出しのチェック表示更新
  // ✓ は見出しを明示チェックした場合のみ。ファイル個別チェックだけでは付けない
  // （フォルダ丸ごとの zip ダウンロードと区別するため）。件数表示は従来通り。
  document.querySelectorAll('.day-head').forEach(dh => {
    const folder = dh.dataset.folder;
    if (!folder) return;
    const inFolder = state.photos.filter(p => p.path.startsWith(folder + '/')).map(p => p.path);
    const n = inFolder.filter(p => state.selected.has(p)).length;
    const box = dh.querySelector('.sel-box');
    if (box) {
      box.textContent = state.folderSel.has(folder) ? '✓' : (n === 0 ? '' : String(n));
      dh.classList.toggle('on', n > 0);
    }
  });
  document.querySelectorAll('.month-head').forEach(mh => {
    const ym = mh.dataset.ym;
    const folderPrefix = `${ym.slice(0,4)}/${ym}/`;
    const inMonth = state.photos.filter(p => p.path.startsWith(folderPrefix)).map(p => p.path);
    const n = inMonth.filter(p => state.selected.has(p)).length;
    const box = mh.querySelector('.sel-box');
    if (box) {
      box.textContent = state.monthSel.has(folderPrefix) ? '✓' : (n === 0 ? '' : String(n));
      mh.classList.toggle('on', n > 0);
    }
  });
}

function makeCell(p) {
  const c = document.createElement('div');
  c.className = 'cell';
  c.dataset.path = p.path;
  // DBの縦横比でセルの形を決める（横長は横長・縦長は縦長）。高さはCSSで統一。
  // 極端なパノラマ・細長画像は崩れ防止に 0.5〜3.0 に丸める。
  let ratio = 1;
  if (p.width && p.height) ratio = p.width / p.height;
  ratio = Math.min(3, Math.max(0.5, ratio));
  c.style.aspectRatio = ratio;
  const img = document.createElement('img');
  img.loading = 'lazy';
  img.draggable = false; // ドラッグ範囲選択が画像のネイティブドラッグに邪魔されないように
  img.dataset.src = p.thumb || p.original;
  img.alt = p.filename;
  img.addEventListener('click', () => {
    if (state.selecting) { toggleSel(p); return; }
    openLb(p);
  });
  c.addEventListener('contextmenu', e => {
    e.preventDefault();
    e.stopPropagation();
    showCtxMenu(e.clientX, e.clientY, p);
  });
  const box = document.createElement('div');
  box.className = 'sel-box';
  box.textContent = '';
  box.addEventListener('click', e => { e.stopPropagation(); toggleSel(p); });
  c.appendChild(img);
  c.appendChild(box);
  if (p.isVideo) {
    const b = document.createElement('div');
    b.className = 'badge'; b.textContent = '▶';
    c.appendChild(b);
  }
  lazyObserver.observe(img);
  return c;
}

// ファイル個別操作では見出しの明示チェックを付けない。逆に外れた場合は
// 所属フォルダ・月の明示を解除する（全選択状態が崩れるため）。
function clearHeadSelFor(path) {
  const seg = path.split('/');
  if (seg.length >= 3) state.folderSel.delete(seg.slice(0, 3).join('/'));
  if (seg.length >= 2) state.monthSel.delete(seg.slice(0, 2).join('/') + '/');
}

function selectPaths(paths) {
  let changed = false;
  paths.forEach(path => {
    if (state.selected.has(path)) return;
    state.selected.add(path);
    clearHeadSelFor(path);
    changed = true;
  });
  return changed;
}

function toggleSel(p) {
  if (state.selected.has(p.path)) state.selected.delete(p.path);
  else state.selected.add(p.path);
  clearHeadSelFor(p.path);
  refreshSelectionUi();
}

// ---------------- drag range selection ----------------
// 選択モード中に一覧をドラッグすると、矩形に触れた写真をまとめて選択する。
// 選択内容は「複数選択」モードの個別チェックと同じ state.selected に入るため、
// ダウンロード・削除・右クリックの一括操作もそのまま使える。
const dragSel = { active: false, moved: false, x0: 0, y0: 0, x: 0, y: 0, raf: 0, suppressClick: false };
const dragBox = document.getElementById('drag-select');

function dragRect() {
  return {
    left: Math.min(dragSel.x0, dragSel.x), right: Math.max(dragSel.x0, dragSel.x),
    top: Math.min(dragSel.y0, dragSel.y), bottom: Math.max(dragSel.y0, dragSel.y)
  };
}

function drawDragBox() {
  const r = dragRect();
  dragBox.style.left = r.left + 'px';
  dragBox.style.top = r.top + 'px';
  dragBox.style.width = (r.right - r.left) + 'px';
  dragBox.style.height = (r.bottom - r.top) + 'px';
  dragBox.style.display = 'block';
}

function applyDragSel() {
  const r = dragRect();
  const hits = [];
  document.querySelectorAll('#timeline .cell').forEach(c => {
    const cr = c.getBoundingClientRect();
    if (cr.right < r.left || cr.left > r.right || cr.bottom < r.top || cr.top > r.bottom) return;
    hits.push(c.dataset.path);
  });
  if (selectPaths(hits)) refreshSelectionUi();
}

function scheduleDragApply() {
  if (dragSel.raf) return;
  dragSel.raf = requestAnimationFrame(() => {
    dragSel.raf = 0;
    drawDragBox();
    applyDragSel();
  });
}

document.getElementById('timeline').addEventListener('mousedown', e => {
  if (e.button !== 0) return;
  // チェックボックス自体のクリックは従来のトグル処理に任せる
  if (e.target.closest('.sel-box')) return;
  dragSel.active = true;
  dragSel.moved = false;
  dragSel.x0 = dragSel.x = e.clientX;
  dragSel.y0 = dragSel.y = e.clientY;
  // ここで preventDefault すると通常モードのクリック（ビューア起動）が
  // 止まるブラウザがあるため、画像ドラッグ止めは CSS 側で行う。
});

window.addEventListener('mousemove', e => {
  if (!dragSel.active) return;
  dragSel.x = e.clientX;
  dragSel.y = e.clientY;
  // 小さな揺れはクリック扱いにする
  if (!dragSel.moved) {
    if (Math.abs(dragSel.x - dragSel.x0) < 5 && Math.abs(dragSel.y - dragSel.y0) < 5) return;
    dragSel.moved = true;
    // 通常モードからのドラッグも、ここで選択モードに切り替えて範囲選択する。
    // クリックだけならビューアが開くよう、判定はドラッグ確定後に行う。
    if (!state.selecting) {
      state.selecting = true;
      refreshSelectionUi();
    }
  }
  scheduleDragApply();
});

window.addEventListener('mouseup', () => {
  if (!dragSel.active) return;
  dragSel.active = false;
  if (dragSel.raf) { cancelAnimationFrame(dragSel.raf); dragSel.raf = 0; }
  dragBox.style.display = 'none';
  if (dragSel.moved) {
    drawDragBox();
    applyDragSel();
    dragBox.style.display = 'none';
    // ドラッグ直後の click で写真がトグルされないように 1 回だけ抑止する。
    // click が来なかった場合に次クリックを潰さないよう、念のため解除も予約する。
    dragSel.suppressClick = true;
    setTimeout(() => { dragSel.suppressClick = false; }, 0);
    dragSel.moved = false;
  }
});

window.addEventListener('click', e => {
  if (!dragSel.suppressClick) return;
  dragSel.suppressClick = false;
  e.preventDefault();
  e.stopPropagation();
}, true);

// ウィンドウ外でボタンを離した場合もドラッグ状態をリセットする
window.addEventListener('blur', () => {
  dragSel.active = false;
  dragSel.moved = false;
  if (dragSel.raf) { cancelAnimationFrame(dragSel.raf); dragSel.raf = 0; }
  dragBox.style.display = 'none';
});

// ---------------- sidebar selection ----------------
document.getElementById('nav-select').addEventListener('click', () => {
  state.selecting = !state.selecting;
  if (!state.selecting) {
    state.selected.clear(); state.folderSel.clear(); state.monthSel.clear();
    dragSel.active = false;
    dragBox.style.display = 'none';
  }
  refreshSelectionUi();
});

// ---------------- sidebar import ----------------
// 取り込み（「インポート」ボタンで下の入力欄の表示を切り替え）。
// 上段: 既存の selfphoto-data から取り込む（python3 -m selfphoto.ingest scan と同じ処理）。
// 下段: サーバ上のフォルダを指定して取り込む（python3 -m selfphoto.ingest import SRC と同じ処理）。
document.getElementById('nav-import').addEventListener('click', () => {
  const box = document.getElementById('import-box');
  const btn = document.getElementById('nav-import');
  const on = box.classList.toggle('on');
  btn.classList.toggle('on', on);
  if (on) document.getElementById('import-src').focus();
});
let importPollTimer = null;
function setImportMsg(ok, text) {
  const el = document.getElementById('import-msg');
  if (!el) return;
  el.textContent = text;
  el.className = ok === true ? 'ok' : (ok === false ? 'ng' : '');
  el.id = 'import-msg';
}
// 取込中の進捗バー表示（total 不明時は不定表示でハングでないことを示す）
function showImportProg(done, total) {
  const bar = document.getElementById('import-prog');
  if (!bar) return;
  bar.style.display = 'block';
  if (typeof done === 'number' && typeof total === 'number' && total > 0) {
    bar.max = total; bar.value = Math.min(done, total);
  } else {
    bar.removeAttribute('value');
  }
}
function hideImportProg() {
  const bar = document.getElementById('import-prog');
  if (!bar) return;
  bar.style.display = 'none';
  bar.max = 100; bar.value = 0;
}
// 実行中の進捗文言（◯枚目/全△枚＋現在のファイル名。total 不明時は不定文言）
function importRunningText(pg, prefix) {
  if (pg && typeof pg.total === 'number' && pg.total > 0) {
    const cur = pg.current ? `（${pg.current}）` : '';
    return `${prefix}… ${pg.done}/${pg.total}枚${cur}`;
  }
  return prefix + '…';
}
async function pollImportStatus() {
  let st;
  try {
    st = await (await fetch('/api/import-status', { cache: 'no-store' })).json();
  } catch (err) {
    return;
  }
  const runBtn = document.getElementById('import-run');
  const scanBtn = document.getElementById('scan-run');
  if (st.running) {
    setImportMsg(null, importRunningText(st.progress, '取込中'));
    const pg = st.progress;
    if (pg && pg.total > 0) showImportProg(pg.done, pg.total);
    else showImportProg();
    if (runBtn) runBtn.disabled = true;
    if (scanBtn) scanBtn.disabled = true;
    return;
  }
  hideImportProg();
  if (importPollTimer) { clearInterval(importPollTimer); importPollTimer = null; }
  if (runBtn) runBtn.disabled = false;
  if (scanBtn) scanBtn.disabled = false;
  const last = st.lastRun;
  if (!last) { setImportMsg(null, ''); return; }
  if (last.ok) {
    setImportMsg(true, `完了: ${last.copied}件取込・${last.skipped}件スキップ（重複）`);
    reload();
    loadMonths();
  } else {
    setImportMsg(false, '失敗: ' + (last.error || 'unknown error'));
  }
}
document.getElementById('import-run').addEventListener('click', async () => {
  const srcEl = document.getElementById('import-src');
  const src = (srcEl.value || '').trim();
  if (!src) { setImportMsg(false, 'サーバ上のフォルダを指定してください'); return; }
  const runBtn = document.getElementById('import-run');
  const scanBtn0 = document.getElementById('scan-run');
  runBtn.disabled = true;
  if (scanBtn0) scanBtn0.disabled = true;
  setImportMsg(null, '取込中…');
  showImportProg();
  let j = null;
  try {
    const r = await fetch('/api/import', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ src }),
    });
    j = await r.json();
  } catch (err) {
    setImportMsg(false, '取込に失敗しました（通信エラー）');
    hideImportProg();
    runBtn.disabled = false;
    if (scanBtn0) scanBtn0.disabled = false;
    return;
  }
  if (!j || !j.ok) {
    setImportMsg(false, '取込に失敗しました: ' + ((j && j.error) || 'unknown error'));
    hideImportProg();
    runBtn.disabled = false;
    if (scanBtn0) scanBtn0.disabled = false;
    return;
  }
  if (importPollTimer) clearInterval(importPollTimer);
  importPollTimer = setInterval(pollImportStatus, 2000);
});
let scanPollTimer = null;
async function pollScanStatus() {
  let st;
  try {
    st = await (await fetch('/api/scan-status', { cache: 'no-store' })).json();
  } catch (err) {
    return;
  }
  const runBtn = document.getElementById('import-run');
  const scanBtn = document.getElementById('scan-run');
  if (st.running) {
    setImportMsg(null, importRunningText(st.progress, 'スキャン中'));
    const pg = st.progress;
    if (pg && pg.total > 0) showImportProg(pg.done, pg.total);
    else showImportProg();
    if (runBtn) runBtn.disabled = true;
    if (scanBtn) scanBtn.disabled = true;
    return;
  }
  hideImportProg();
  if (scanPollTimer) { clearInterval(scanPollTimer); scanPollTimer = null; }
  if (runBtn) runBtn.disabled = false;
  if (scanBtn) scanBtn.disabled = false;
  const last = st.lastRun;
  if (!last) { setImportMsg(null, ''); return; }
  if (last.ok) {
    setImportMsg(true, `完了: ${last.added}件登録・${last.removed}件削除（全${last.total}件）`);
    reload();
    loadMonths();
  } else {
    setImportMsg(false, '失敗: ' + (last.error || 'unknown error'));
  }
}
document.getElementById('scan-run').addEventListener('click', async () => {
  const scanBtn = document.getElementById('scan-run');
  const runBtn = document.getElementById('import-run');
  scanBtn.disabled = true;
  if (runBtn) runBtn.disabled = true;
  setImportMsg(null, 'スキャン中…');
  showImportProg();
  let j = null;
  try {
    const r = await fetch('/api/scan', { method: 'POST' });
    j = await r.json();
  } catch (err) {
    setImportMsg(false, '取込に失敗しました（通信エラー）');
    hideImportProg();
    scanBtn.disabled = false;
    if (runBtn) runBtn.disabled = false;
    return;
  }
  if (!j || !j.ok) {
    setImportMsg(false, '取込に失敗しました: ' + ((j && j.error) || 'unknown error'));
    hideImportProg();
    scanBtn.disabled = false;
    if (runBtn) runBtn.disabled = false;
    return;
  }
  if (scanPollTimer) clearInterval(scanPollTimer);
  scanPollTimer = setInterval(pollScanStatus, 2000);
});

// ---------------- restart (sidebar) ----------------
document.getElementById('restart-btn').addEventListener('click', async () => {
  if (!confirm('selfphoto サービスを再起動しますか？')) return;
  const ov = document.getElementById('restart-ov');
  document.getElementById('ro-text').textContent = '再起動中…';
  ov.classList.add('on');
  try {
    const r = await fetch('/api/restart', { method: 'POST' });
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      alert('再起動に失敗しました: ' + (j.error || r.status));
      ov.classList.remove('on');
      return;
    }
  } catch (err) {
    // 再起動が先に走って接続が切れることはある。その場合は続行。
  }
  // サーバが上がってくるまでポーリング（最大 30 秒）
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    await new Promise(res => setTimeout(res, 1000));
    try {
      const r = await fetch('/healthz', { cache: 'no-store' });
      if (r.ok) { location.reload(); return; }
    } catch (err) { /* まだ上がっていない */ }
  }
  ov.classList.remove('on');
  alert('サーバの復帰を確認できませんでした。時間をおいて再読み込みしてください。');
});

// ---------------- update (sidebar) ----------------
document.getElementById('update-btn').addEventListener('click', async () => {
  if (!confirm('GitHub から最新版を取得してアップデートしますか？')) return;
  const ov = document.getElementById('restart-ov');
  const roText = document.getElementById('ro-text');
  roText.textContent = '更新中…';
  ov.classList.add('on');
  try {
    const r = await fetch('/api/update', { method: 'POST' });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) {
      alert('アップデートに失敗しました: ' + (j.error || r.status));
      ov.classList.remove('on');
      return;
    }
    if (!j.restarting) {
      alert('更新しました。サーバを手動で再起動してください。');
      ov.classList.remove('on');
      return;
    }
  } catch (err) {
    // 再起動が先に走って接続が切れることはある。その場合は続行。
  }
  // サーバが上がってくるまでポーリング（更新は時間がかかるため最大 5 分）
  roText.textContent = '再起動中…';
  const deadline = Date.now() + 300000;
  while (Date.now() < deadline) {
    await new Promise(res => setTimeout(res, 2000));
    try {
      const r = await fetch('/healthz', { cache: 'no-store' });
      if (r.ok) { location.reload(); return; }
    } catch (err) { /* まだ上がっていない */ }
  }
  ov.classList.remove('on');
  alert('サーバの復帰を確認できませんでした。時間をおいて再読み込みしてください。');
});

document.getElementById('nav-delete').addEventListener('click', () =>
  deletePhotos(state.photos.filter(p => state.selected.has(p.path))));

// 写真（複数可）をまとめて削除する。サイドバーの削除と右クリックの削除で共通。
async function deletePhotos(sel) {
  if (!sel.length) { alert('削除する写真を選択してください'); return; }
  const title = sel.length === 1 ? `「${sel[0].filename}」` : `${sel.length}件`;
  if (!confirm(`${title}を削除しますか？\n（一覧・ファイル実体・サムネイルから削除されます。元に戻せません）`)) return;
  const paths = sel.map(p => p.path);
  let j = null;
  try {
    const r = await fetch('/api/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paths }),
    });
    j = await r.json();
  } catch (err) {
    alert('削除に失敗しました（通信エラー）');
    return;
  }
  const gone = new Set((j && j.deleted) || []);
  if (!gone.size) {
    const detail = (j && (j.error || (j.errors && j.errors[0] && j.errors[0].error))) || 'unknown error';
    alert('削除に失敗しました: ' + detail);
    return;
  }
  state.photos = state.photos.filter(p => !gone.has(p.path));
  state.selected = new Set([...state.selected].filter(p => !gone.has(p)));
  // 写真が残っていないフォルダ・月の明示チェックは外す
  state.folderSel = new Set([...state.folderSel].filter(f =>
    state.photos.some(p => p.path.startsWith(f + '/'))));
  state.monthSel = new Set([...state.monthSel].filter(m =>
    state.photos.some(p => p.path.startsWith(m))));
  render();
  loadMonths();
  if (j.errors && j.errors.length) {
    alert(`${gone.size}件を削除しました。${j.errors.length}件は失敗しました`);
  }
}

document.getElementById('nav-download').addEventListener('click', () =>
  downloadPhotos(state.photos.filter(p => state.selected.has(p.path))));

// 複数選択中の「共有」: 選択した写真をまとめて OS の共有メニューへ渡す
// （ファイル名などのテキストは付けない。動画は対象外）。
document.getElementById('nav-share').addEventListener('click', async () => {
  const sel = state.photos.filter(p => state.selected.has(p.path) && !p.isVideo);
  if (!sel.length) { alert('共有する写真を選択してください'); return; }
  if (!navigator.share) {
    alert('このブラウザでは共有メニューを開けません（iPhone の Safari 等で使えます）');
    return;
  }
  const btn = document.getElementById('nav-share');
  btn.disabled = true;
  try {
    const files = await Promise.all(sel.map(async p => {
      const r = await fetch(p.original);
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const blob = await r.blob();
      return new File([blob], p.filename,
        { type: blob.type || 'image/jpeg', lastModified: Date.now() });
    }));
    if (navigator.canShare && !navigator.canShare({ files })) {
      alert('この形式のファイルは共有できません');
      return;
    }
    await navigator.share({ files });
  } catch (err) {
    if (err && err.name !== 'AbortError') alert('共有に失敗しました: ' + err.message);
  } finally {
    btn.disabled = false;
  }
});

// 写真（複数可）をまとめてダウンロードする。サイドバーのダウンロードと右クリックのダウンロードで共通。
async function downloadPhotos(sel) {
  if (!sel.length) { alert('ダウンロードする写真を選択してください'); return; }
  // 日付フォルダごとにグループ化（フォルダ見出しを明示チェックした場合のみ zip、
  // ファイル個別チェックだけの場合は全ファイルでも 1 枚ずつ）
  const byFolder = new Map();
  for (const p of sel) {
    const seg = p.path.split('/');
    const folder = seg.length >= 3 ? seg.slice(0, 3).join('/') : '';
    if (!byFolder.has(folder)) byFolder.set(folder, []);
    byFolder.get(folder).push(p);
  }
  for (const [folder, items] of byFolder) {
    // フォルダ見出し・月見出しの明示チェックがある場合のみ zip 1 つで
    const fseg = folder ? folder.split('/') : [];
    const monthPrefix = fseg.length >= 2 ? fseg.slice(0, 2).join('/') + '/' : '';
    const folderChecked = folder && (state.folderSel.has(folder) || (monthPrefix && state.monthSel.has(monthPrefix)));
    if (folderChecked) {
      const fname = folder.split('/').pop() || 'photos';
      await downloadUrl(`/api/zip?prefix=${encodeURIComponent(folder)}&name=${encodeURIComponent(fname)}`);
    } else {
      for (const p of items) {
        await downloadUrl(p.original, p.filename);
      }
    }
  }
}

async function downloadUrl(url, filename) {
  const r = await fetch(url);
  if (!r.ok) { console.error('download failed', url, r.status); return; }
  const blob = await r.blob();
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  if (filename) a.download = filename;
  else {
    const cd = r.headers.get('Content-Disposition') || '';
    const m = cd.match(/filename\*=UTF-8''([^;]+)/);
    if (m) a.download = decodeURIComponent(m[1]);
  }
  document.body.appendChild(a);
  a.click();
  a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 30000);
}

// ---------------- 縮小設定 ----------------
// 縮小編集・縮小ダウンロード共通の基準（長辺／横／縦）とサイズ。
// サーバ側の shrink_config.json に保存し、起動時に読み込む。
let shrinkCfg = { mode: 'long', size: 1024 };
function shrinkQuery() {
  return `mode=${encodeURIComponent(shrinkCfg.mode)}&size=${shrinkCfg.size}`;
}
function applyShrinkForm() {
  document.getElementById('set-shrink-mode').value = shrinkCfg.mode;
  document.getElementById('set-shrink-size').value = String(shrinkCfg.size);
}
async function loadShrinkConfig() {
  try {
    const c = await (await fetch('/api/shrink-config')).json();
    if (c && !c.error && ['long', 'width', 'height'].includes(c.mode)
        && [2048, 1024, 800, 320].includes(c.size)) {
      shrinkCfg = { mode: c.mode, size: c.size };
    }
  } catch (e) {}
  applyShrinkForm();
}
function openSettingsModal() {
  document.getElementById('settings-ov').classList.add('on');
  document.getElementById('set-status').textContent = '';
  loadShrinkConfig();
}
function closeSettingsModal() {
  document.getElementById('settings-ov').classList.remove('on');
}
document.getElementById('nav-settings').onclick = openSettingsModal;
document.getElementById('btn-set-close').onclick = closeSettingsModal;
document.getElementById('settings-ov').addEventListener('click', e => {
  if (e.target === e.currentTarget) closeSettingsModal();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') closeSettingsModal();
});
document.getElementById('btn-set-save').onclick = async () => {
  const btn = document.getElementById('btn-set-save');
  const mode = document.getElementById('set-shrink-mode').value;
  const size = parseInt(document.getElementById('set-shrink-size').value, 10);
  if (!['long', 'width', 'height'].includes(mode) || ![2048, 1024, 800, 320].includes(size)) {
    document.getElementById('set-status').textContent = '設定値が不正です';
    return;
  }
  btn.disabled = true;
  try {
    const res = await fetch('/api/shrink-config', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({mode, size})
    });
    const d = await res.json();
    if (!res.ok || !d.ok) {
      document.getElementById('set-status').textContent = d.error || '保存に失敗しました';
      return;
    }
    shrinkCfg = { mode: d.mode, size: d.size };
    document.getElementById('set-status').textContent = '保存しました';
  } catch (e) {
    document.getElementById('set-status').textContent = '保存に失敗しました（通信エラー）';
  } finally {
    btn.disabled = false;
  }
};

// 縮小ダウンロード（右クリックメニュー／ビューアの「縮DL」用）。設定された基準・サイズで
// サーバ側から縮小した画像をダウンロードする。もともと小さい画像は元ファイルがそのまま返る。
// 動画や元 URL が想定外の形の場合は通常ダウンロードにフォールバックする。
async function downloadResized(p) {
  const src = (p.original || '').split('?')[0];
  if (p.isVideo || !(src.startsWith('/photo/') || src.startsWith('/editphoto/'))) {
    await downloadUrl(p.original, p.filename);
    return;
  }
  await downloadUrl(`/api/download-resized?src=${encodeURIComponent(src)}&${shrinkQuery()}`);
}

// ---------------- thumbnail context menu ----------------
// サムネイル一覧の右クリックメニュー（左回転・右回転・コピー・編集・縮小編集・ダウンロード・縮小ダウンロード・削除）。
// 回転はサーバ側で元画像を90度回転し、EXIF維持で上書き保存する。
// コピーは元画像をクリップボードへ書き込む（拡大画面の「コピー」と同じ処理）。
// 複数選択モードで右クリックした写真が選択中なら、回転・ダウンロード・削除は
// 選択中の写真すべてを対象にする（コピー・編集・縮小編集は従来どおり 1 枚のみ）。
let ctxPhoto = null;
const ctxMenu = document.getElementById('ctx-menu');
function hideCtxMenu() {
  if (ctxMenu) ctxMenu.classList.remove('on');
  ctxPhoto = null;
}
// 右クリックメニューの対象写真を返す（複数選択中は選択中の写真すべて）。
function ctxTargets(p) {
  if (!p) return [];
  if (state.selecting && state.selected.has(p.path)) {
    const sel = state.photos.filter(x => state.selected.has(x.path));
    if (sel.length) return sel;
  }
  return [p];
}
function showCtxMenu(x, y, p) {
  if (!ctxMenu) return;
  ctxPhoto = p;
  const isVideo = !!p.isVideo;
  ctxMenu.querySelectorAll('button').forEach(b => {
    const act = b.dataset.act;
    const disabled = isVideo && (act !== 'dl' && act !== 'del');
    b.classList.toggle('disabled', disabled);
  });
  ctxMenu.classList.add('on');
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.min(x, window.innerWidth - r.width - 8) + 'px';
  ctxMenu.style.top = Math.min(y, window.innerHeight - r.height - 8) + 'px';
}
if (ctxMenu) {
  ctxMenu.querySelectorAll('button').forEach(b => {
    b.addEventListener('click', async e => {
      e.stopPropagation();
      const p = ctxPhoto;
      const act = b.dataset.act;
      if (!p) { hideCtxMenu(); return; }
      if (b.classList.contains('disabled')) {
        alert('動画には対応していません');
        hideCtxMenu();
        return;
      }
      hideCtxMenu();
      const targets = ctxTargets(p);
      if (act === 'rot-l' || act === 'rot-r') {
        await rotateThumbPhotos(targets, act === 'rot-l' ? 'left' : 'right');
        // ビューアで表示中の写真を回した場合は表示を最新化する
        if (lb.classList.contains('open')) {
          const cur = state.photos[lbIndex];
          if (cur && targets.some(t => t.path === cur.path)) showLb();
        }
      }
      else if (act === 'copy') await copyCtxPhoto(p);
      else if (act === 'copy-s') {
        if (await copyPhotoToClipboardShrunk(p)) alert('縮小コピーしました');
      }
      else if (act === 'edit') openEditorForPhoto(p);
      else if (act === 'edit-s') openEditorForPhoto(p, true);
      else if (act === 'dl') {
        // 1 枚だけなら従来どおりその写真のみ、複数選択時はサイドバーと同じ一括ダウンロード
        if (targets.length > 1) await downloadPhotos(targets);
        else await downloadUrl(p.original, p.filename);
      }
      else if (act === 'dls') {
        // 縮小ダウンロード（長辺 1024px。それより小さい画像は元のまま）。
        // 動画は対象外（メニュー側で無効化される）。
        for (const t of targets) await downloadResized(t);
      }
      else if (act === 'del') {
        // ビューア表示中なら削除後に表示を整える（ビューアの削除ボタンと同じ挙動）
        const lbOpen = lb.classList.contains('open');
        const curPath = lbOpen && state.photos[lbIndex] ? state.photos[lbIndex].path : null;
        await deletePhotos(targets);
        if (lbOpen) {
          if (curPath && state.photos.some(x => x.path === curPath)) {
            lbIndex = state.photos.findIndex(x => x.path === curPath);
            showLb();
          } else if (!state.photos.length) {
            document.getElementById('lb-close').click();
          } else {
            if (lbIndex >= state.photos.length) lbIndex = state.photos.length - 1;
            if (lbIndex < 0) lbIndex = 0;
            showLb();
          }
        }
      }
    });
  });
}
document.addEventListener('click', e => {
  if (ctxMenu && ctxMenu.classList.contains('on') && !ctxMenu.contains(e.target)) hideCtxMenu();
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') hideCtxMenu(); });
window.addEventListener('scroll', () => hideCtxMenu(), { passive: true });
async function rotateThumbPhotos(list, dir) {
  const photos = list.filter(p => !p.isVideo);
  const skipped = list.length - photos.length;
  if (!photos.length) { alert('動画の回転には対応していません'); return; }
  const failed = [];
  for (const p of photos) {
    let j = null;
    try {
      const r = await fetch('/api/rotate', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: p.path, dir }),
      });
      j = await r.json();
    } catch (err) {
      failed.push(p.filename);
      continue;
    }
    if (!j || !j.ok) { failed.push(p.filename); continue; }
    // 一覧の表示を最新化する（サムネイル・縦横比・キャッシュバスター）
    if (j.width && j.height) { p.width = j.width; p.height = j.height; }
    if (j.size) p.size = j.size;
    if (j.thumb) p.thumb = j.thumb;
    if (j.view) p.view = j.view;
    if (j.original) p.original = j.original;
    if (j.filename) p.filename = j.filename;
  }
  render();
  const notes = [];
  if (skipped) notes.push(`動画 ${skipped} 件は回転の対象外です`);
  if (failed.length) notes.push(`回転に失敗しました（${failed.length} 件）: ${failed.join(', ')}`);
  if (notes.length) alert(notes.join('\n'));
}
function openEditorForPhoto(p, shrink) {
  if (p.isVideo) { alert('動画の編集には対応していません'); return; }
  const idx = state.photos.findIndex(x => x.path === p.path);
  if (idx < 0) return;
  lbIndex = idx;
  showLb();
  openEditor(shrink);
}

const nowViewing = document.getElementById('now-viewing');
let nvTimer = null;

let scrubberItems = [];  // {ym, label, el}

function buildScrubber() {
  const sc = document.getElementById('scrubber');
  sc.innerHTML = '';
  scrubberItems = [];
  const seen = new Set();
  const heads = [...document.querySelectorAll('.month-head')];
  if (!heads.length) { sc.style.display = 'none'; return; }
  sc.style.display = 'flex';
  for (const h of heads) {
    const ym = h.dataset.ym;
    const year = ym.slice(0, 4);
    const mon = parseInt(ym.slice(4, 6), 10);
    const isFirstOfYear = !seen.has(year);
    seen.add(year);
    const row = document.createElement('div');
    row.className = 'mo' + (isFirstOfYear ? ' hasyear' : '');
    const lbl = document.createElement('span');
    lbl.className = 'lbl';
    lbl.textContent = `${year}/${String(mon).padStart(2, '0')}`;
    const bar = document.createElement('div');
    bar.className = 'bar';
    row.appendChild(lbl); row.appendChild(bar);
    row.addEventListener('click', () => h.scrollIntoView({ behavior: 'smooth', block: 'start' }));
    sc.appendChild(row);
    scrubberItems.push({ ym, year, el: row, head: h });
  }
}

// ---------------- year/month scrubber (right edge) ----------------

window.addEventListener('scroll', () => {
  // 現在位置の月を scrubber に反映
  let current = null;
  for (const it of scrubberItems) {
    const r = it.head.getBoundingClientRect();
    if (r.top <= 120) current = it;
    else break;
  }
  scrubberItems.forEach(it => it.el.classList.toggle('now', it === current));
  if (current) {
    const d = new Date(`${current.ym.slice(0,4)}-${current.ym.slice(4,6)}-01T00:00:00`);
    nowViewing.innerHTML =
      `${d.getFullYear()}年${d.getMonth()+1}月<br><span class="nv-sub">photo/${d.getFullYear()}/${current.ym}/</span>`;
    nowViewing.style.display = 'block';
    clearTimeout(nvTimer);
    nvTimer = setTimeout(() => { nowViewing.style.display = 'none'; }, 1600);
  }
  if (window.innerHeight + window.scrollY >= document.body.offsetHeight - 800) loadPhotos();
}, { passive: true });

const lazyObserver = new IntersectionObserver((entries, obs) => {
  for (const e of entries) {
    if (e.isIntersecting) {
      const img = e.target;
      img.src = img.dataset.src;
      img.onload = () => img.classList.add('loaded');
      obs.unobserve(img);
    }
  }
}, { rootMargin: '600px' });

function reload() {
  state.gen++; // 旧 fetch の結果は破棄される
  state.loading = false;
  state.photos = []; state.offset = 0; state.done = false;
  render(); loadPhotos();
}

// ---------------- lightbox ----------------
let lbIndex = -1;
const lb = document.getElementById('lightbox');
const lbContent = document.getElementById('lb-content');
// ビューア・編集画面のどちらかが開いている間は背面スクロールを止める。
// （編集画面はビューアの上に重ねて開くため、両方見て判定する）
function syncBodyScroll() {
  const modal = lb.classList.contains('open')
    || document.getElementById('editor').classList.contains('open');
  document.body.classList.toggle('modal-open', modal);
}
function openLb(p) {
  lbIndex = state.photos.findIndex(x => x.path === p.path);
  showLb();
}
function showLb() {
  const p = state.photos[lbIndex];
  if (!p) return;
  // 写真を替えたら右クリックメニューは閉じる
  hideCtxMenu();
  lb.classList.add('open');
  syncBodyScroll();
  lbContent.innerHTML = '';
  lbZoomIdx = LB_ZOOM_FIT; lbBaseW = 0;
  applyLbZoomButtons();
  let el;
  if (p.isVideo) {
    el = document.createElement('video');
    el.controls = true; el.autoplay = true;
    el.src = p.original;
  } else {
    el = document.createElement('img');
    el.className = 'fit';
    el.draggable = false;
    // まず軽量プレビュー（長辺1280px）を表示する。拡大操作でオリジナルに切替。
    // 編集・コピー・ダウンロードは従来どおり p.original を使う。
    el.dataset.preview = p.view || '';
    el.dataset.full = p.original;
    el.dataset.isFull = (p.view && p.view !== p.original) ? '0' : '1';
    el.onload = () => applyLbZoom();
    el.onerror = () => {
      // プレビュー生成失敗時（HEIC等）はオリジナルにフォールバック
      if (el.dataset.isFull === '0') {
        el.dataset.isFull = '1';
        el.src = el.dataset.full;
      }
    };
    el.ondblclick = () => document.getElementById('lb-close').click();
    el.src = el.dataset.isFull === '0' ? el.dataset.preview : el.dataset.full;
  }
  lbContent.appendChild(el);
  document.getElementById('lb-title').textContent =
    `${p.filename}　${p.camera || ''} ${p.width||''}×${p.height||''}`;
  document.getElementById('lb-edit').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-edit-s').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-copy').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-copy-s').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-zoom-in').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-zoom-out').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-zoom-label').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-dl-s').style.display = p.isVideo ? 'none' : 'block';
  document.getElementById('lb-share').style.display = p.isVideo ? 'none' : 'block';
  lbSharePrefetch(p);
  history.replaceState(null, '', '#p=' + encodeURIComponent(p.path));
}
// ---------------- viewer zoom ----------------
// デフォルトは画面内に収まる縮小表示(fit)。拡大・縮小ボタンで段階ズームし、
// はみ出した分はスクロールで見られる。写真を替えると fit に戻る。
const LB_ZOOM_STEPS = [0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4];
const LB_ZOOM_FIT = 3;
let lbZoomIdx = LB_ZOOM_FIT, lbBaseW = 0;
function applyLbZoomButtons() {
  const zin = document.getElementById('lb-zoom-in');
  const zout = document.getElementById('lb-zoom-out');
  const zlab = document.getElementById('lb-zoom-label');
  if (zin) zin.disabled = lbZoomIdx >= LB_ZOOM_STEPS.length - 1;
  if (zout) zout.disabled = lbZoomIdx <= 0;
  if (zlab) zlab.textContent = Math.round(LB_ZOOM_STEPS[lbZoomIdx] * 100) + '%';
}
function applyLbZoom() {
  const img = lbContent.querySelector('img');
  if (!img || !img.naturalWidth) { applyLbZoomButtons(); return; }
  const f = LB_ZOOM_STEPS[lbZoomIdx];
  if (f === 1) {
    img.classList.add('fit'); img.classList.remove('zoomed');
    img.style.width = ''; img.style.height = '';
  } else {
    if (!lbBaseW) lbBaseW = img.clientWidth || img.naturalWidth;
    img.classList.remove('fit'); img.classList.add('zoomed');
    img.style.width = Math.max(1, Math.round(lbBaseW * f)) + 'px';
    img.style.height = 'auto';
  }
  applyLbZoomButtons();
}
function stepLbZoom(dir) {
  if (!lbContent.querySelector('img')) return;
  const next = Math.min(LB_ZOOM_STEPS.length - 1, Math.max(0, lbZoomIdx + dir));
  if (next === lbZoomIdx) return;
  lbZoomIdx = next;
  applyLbZoom();
}
// プレビュー表示中ならオリジナル画像に切り替える（拡大時の高画質化）。
// lbBaseW（ズーム基準幅）は維持する。切り替え後の onload → applyLbZoom で
// 同じ基準幅から再計算されるため、表示サイズが跳ねない。
function upgradeLbToOriginal() {
  const img = lbContent.querySelector('img');
  if (!img || img.dataset.isFull === '1') return false;
  img.dataset.isFull = '1';
  flashLbTitle('高画質読み込み中…');
  img.src = img.dataset.full;
  return true;
}
document.getElementById('lb-zoom-in').onclick = (e) => { e.stopPropagation(); stepLbZoom(1); upgradeLbToOriginal(); };
document.getElementById('lb-zoom-out').onclick = (e) => { e.stopPropagation(); stepLbZoom(-1); };
document.getElementById('lb-zoom-label').onclick = (e) => {
  e.stopPropagation();
  if (!lbContent.querySelector('img')) return;
  lbZoomIdx = LB_ZOOM_FIT; lbBaseW = 0;
  applyLbZoom();
};
// ---------------- viewer drag pan ----------------
// 拡大表示中（zoomed）は画像のドラッグで表示位置を移動できる。
// マウスのみ対象（タッチ・ペンはブラウザのネイティブスクロールに任せる）。
// preventDefault しないためクリック・ダブルクリック（一覧に戻る）はそのまま動く。
let lbPan = null;
lbContent.addEventListener('pointerdown', e => {
  if (e.pointerType !== 'mouse' || e.button !== 0) return;
  const img = lbContent.querySelector('img.zoomed');
  if (!img || e.target !== img) return;
  lbPan = { x: e.clientX, y: e.clientY,
            sl: lbContent.scrollLeft, st: lbContent.scrollTop, id: e.pointerId };
});
window.addEventListener('pointermove', e => {
  if (!lbPan || e.pointerId !== lbPan.id) return;
  const dx = e.clientX - lbPan.x, dy = e.clientY - lbPan.y;
  if (Math.hypot(dx, dy) < 3) return;
  const img = lbContent.querySelector('img.zoomed');
  if (!img) return;
  img.classList.add('dragging');
  lbContent.scrollLeft = lbPan.sl - dx;
  lbContent.scrollTop = lbPan.st - dy;
}, { passive: true });
const endLbPan = e => {
  if (!lbPan || (e && e.pointerId !== lbPan.id)) return;
  lbPan = null;
  const img = lbContent.querySelector('img.dragging');
  if (img) img.classList.remove('dragging');
};
window.addEventListener('pointerup', endLbPan);
window.addEventListener('pointercancel', endLbPan);
function moveLb(delta) {
  if (lbIndex < 0) return;
  lbIndex = (lbIndex + delta + state.photos.length) % state.photos.length;
  showLb();
}
document.getElementById('lb-close').onclick = () => { hideCtxMenu(); lb.classList.remove('open'); lbContent.innerHTML = ''; syncBodyScroll(); };
document.getElementById('lb-dl').onclick = async () => {
  const p = state.photos[lbIndex];
  if (!p) return;
  await downloadUrl(p.original, p.filename);
};
// 縮DLは右クリックメニューの「縮小ダウンロード」と同じく長辺 1024px でダウンロード
document.getElementById('lb-dl-s').onclick = async () => {
  const p = state.photos[lbIndex];
  if (!p) return;
  await downloadResized(p);
};
// 共有: 写真ファイルを添付して OS の共有メニュー（iPhone の共有シート）を開く。
// iOS Safari はタップ直後でないと共有を開けない場合があるため、共有が使える
// 環境ではビューア表示時に元ファイルを先読みしておく（lbShareCache）。
let lbShareCache = { path: null, file: null, promise: null };
function lbSharePrefetch(p) {
  if (!p || p.isVideo || !navigator.canShare) return;
  if (lbShareCache.path === p.path) return;
  const cache = { path: p.path, file: null, promise: null };
  cache.promise = fetch(p.original)
    .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.blob(); })
    .then(blob => {
      cache.file = new File([blob], p.filename,
        { type: blob.type || 'image/jpeg', lastModified: Date.now() });
      return cache.file;
    })
    .catch(() => null);
  lbShareCache = cache;
}
document.getElementById('lb-share').onclick = async () => {
  const p = state.photos[lbIndex];
  if (!p) return;
  if (!navigator.share) {
    alert('このブラウザでは共有メニューを開けません（iPhone の Safari 等で使えます）');
    return;
  }
  let file = (lbShareCache.path === p.path) ? lbShareCache.file : null;
  if (!file) {
    lbSharePrefetch(p);
    file = lbShareCache.promise ? await lbShareCache.promise : null;
  }
  if (!file) { alert('写真の読み込みに失敗しました'); return; }
  if (navigator.canShare && !navigator.canShare({ files: [file] })) {
    alert('この形式のファイルは共有できません');
    return;
  }
  try {
    await navigator.share({ files: [file] });
  } catch (err) {
    // ユーザーが共有シートを閉じた場合（AbortError）は何もしない
    if (err && err.name !== 'AbortError') alert('共有に失敗しました: ' + err.message);
  }
};
document.getElementById('lb-newtab').onclick = (e) => {
  e.stopPropagation();
  const p = state.photos[lbIndex];
  if (!p) return;
  window.open(p.original, '_blank', 'noopener');
};
document.getElementById('lb-del').onclick = async () => {
  const p = state.photos[lbIndex];
  if (!p) return;
  if (!confirm(`「${p.filename}」を削除しますか？\n（一覧・ファイル実体・サムネイルから削除されます。元に戻せません）`)) return;
  let j = null;
  try {
    const r = await fetch('/api/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paths: [p.path] }),
    });
    j = await r.json();
  } catch (err) {
    alert('削除に失敗しました（通信エラー）');
    return;
  }
  if (!j || !j.ok || !(j.deleted || []).includes(p.path)) {
    alert('削除に失敗しました: ' + ((j && j.error) || 'unknown error'));
    return;
  }
  state.photos.splice(lbIndex, 1);
  state.selected.delete(p.path);
  // 写真が残っていないフォルダ・月の明示チェックは外す
  const seg = p.path.split('/');
  const folder = seg.length >= 3 ? seg.slice(0, 3).join('/') : '';
  const monthPrefix = seg.length >= 2 ? seg.slice(0, 2).join('/') + '/' : '';
  if (folder && !state.photos.some(x => x.path.startsWith(folder + '/'))) state.folderSel.delete(folder);
  if (monthPrefix && !state.photos.some(x => x.path.startsWith(monthPrefix))) state.monthSel.delete(monthPrefix);
  if (!state.photos.length) {
    document.getElementById('lb-close').click();
  } else {
    if (lbIndex >= state.photos.length) lbIndex = state.photos.length - 1;
    showLb();
  }
  render();
  loadMonths();
};
document.getElementById('prev').onclick = () => moveLb(-1);
document.getElementById('next').onclick = () => moveLb(1);
document.getElementById('lb-prev').onclick = (e) => { e.stopPropagation(); moveLb(-1); };
document.getElementById('lb-next').onclick = (e) => { e.stopPropagation(); moveLb(1); };
document.addEventListener('keydown', e => {
  if (!lb.classList.contains('open')) return;
  // 右クリックメニュー表示中はメニュー側の Escape 処理（メニューを閉じる）に任せる
  if (ctxMenu && ctxMenu.classList.contains('on')) return;
  if (e.key === 'Escape') document.getElementById('lb-close').click();
  if (e.key === 'ArrowLeft') moveLb(-1);
  if (e.key === 'ArrowRight') moveLb(1);
  if (e.key === '+' || e.key === '=') stepLbZoom(1);
  if (e.key === '-') stepLbZoom(-1);
});
lb.addEventListener('click', e => { if (e.target === lb) document.getElementById('lb-close').click(); });
// ビューア表示中の写真でも一覧と同じ右クリックメニューを出す。
// 対象は表示中の写真 1 枚（複数選択モードで選択中なら一覧と同じく選択全体が対象）。
lbContent.addEventListener('contextmenu', e => {
  const p = state.photos[lbIndex];
  if (!p) return;
  e.preventDefault();
  e.stopPropagation();
  showCtxMenu(e.clientX, e.clientY, p);
});

// ---------------- editor ----------------
// 画像編集（トリミング / モザイク / ぼかし / リサイズ）。Canvas で加工し、
// 上書き・別名・編集フォルダのいずれかで保存する。動画は対象外。
const edCanvas = document.getElementById('ed-canvas');
const edCtx = edCanvas.getContext('2d', { willReadFrequently: true });
const edWrap = document.getElementById('ed-wrap');
const edCropBox = document.getElementById('ed-cropbox');
const ed = { tool: null, path: '', filename: '', dirty: false, cropRect: null, cropDrag: null,
  cropMove: null, cropResize: null, pan: null,
  painting: false, lastPt: null, shapeDrag: null, dragSnap: null,
  brushSizes: [12, 24, 48, 96, 192],
  mosaicBlocks: [4, 8, 16, 32, 64],
  blurRadii: [2, 5, 10, 20, 40],
  lineWidths: [4, 8, 16, 32, 64],
  adjust: null, adjustBaseData: null, tiltBase: null, filterBaseData: null };

// ---------------- 元画像比較 ----------------
// 「上書き保存」の左のチェックボックス。チェック中は編集キャンバスの代わりに
// 編集開始時の元画像（オーバーレイの <img>）を表示する。
const edCompareChk = document.getElementById('ed-compare');
const edOriginal = document.getElementById('ed-original');
edCompareChk.onchange = () => {
  const on = edCompareChk.checked;
  // ズーム中の基準幅が未計算なら、チェック時点（キャンバス表示中）に取っておく
  if (on && !edBaseW) edBaseW = Math.round(edCanvas.clientWidth || edCanvas.width);
  document.getElementById('editor').classList.toggle('comparing', on);
};

function openEditor(shrink) {
  const p = state.photos[lbIndex];
  if (!p) return;
  if (p.isVideo) { alert('動画の編集には対応していません'); return; }
  ed.path = p.path; ed.filename = p.filename;
  ed.tool = null; ed.dirty = false; ed.cropRect = null; ed.cropDrag = null; ed.cropMove = null; ed.cropResize = null; ed.pan = null;
  ed.shapeDrag = null; ed.dragSnap = null;
  ed.history = []; updateUndoButton();
  edAdjustReset(true);
  document.querySelectorAll('#editor .ed-side > button[data-tool]').forEach(x => x.classList.remove('on'));
  document.querySelectorAll('#editor .ed-panel').forEach(x => x.classList.remove('on'));
  edCropBox.style.display = 'none';
  // 元画像比較をリセット（前の写真の元画像が残らないようにする）
  edCompareChk.checked = false;
  document.getElementById('editor').classList.remove('comparing');
  edOriginal.removeAttribute('src');
  document.getElementById('ed-title').textContent = '編集中: ' + p.filename;
  const img = new Image();
  img.onload = () => {
    edCanvas.width = img.naturalWidth; edCanvas.height = img.naturalHeight;
    edCtx.drawImage(img, 0, 0);
    edOriginal.src = img.src;
    updateResizeInfo();
    document.getElementById('editor').classList.add('open');
    syncBodyScroll();
  };
  img.onerror = () => alert('画像を読み込めませんでした');
  // 縮小編集（右クリックの「縮小編集」／ビューア左レールの「縮編」）: 設定された
  // 基準・サイズで縮小した画像を編集対象にする。縦横比は維持し、指定より小さい
  // 画像はサーバ側で元画像がそのまま返る。
  // 保存は ed.path（元写真）に対して行われるため、上書き保存で縮小結果が残る。
  let loadSrc = p.original;
  if (shrink) {
    const base = loadSrc.split('?')[0];
    if (base.startsWith('/photo/') || base.startsWith('/editphoto/')) {
      loadSrc = `/api/download-resized?src=${encodeURIComponent(base)}&${shrinkQuery()}`;
    }
  }
  img.src = loadSrc + (loadSrc.includes('?') ? '&' : '?') + 't=' + Date.now();
}
function closeEditor(force) {
  if (!force && ed.dirty && !confirm('編集内容を破棄して閉じますか？')) return;
  document.getElementById('editor').classList.remove('open');
  syncBodyScroll();
  ed.tool = null; ed.dirty = false; ed.cropRect = null; ed.cropMove = null; ed.cropResize = null; ed.pan = null;
  ed.adjustBaseData = null;
  ed.previewPending = null;
  ed.adjustProxy = null; ed.filterProxy = null; ed.tiltProxy = null;
}
document.getElementById('lb-edit').onclick = () => openEditor();
// 縮編は右クリックメニューの「縮小編集」と同じく、設定された基準・サイズで縮小して編集画面を開く
document.getElementById('lb-edit-s').onclick = () => openEditor(true);
// Blob → PNG 変換（maxSide > 0 で長辺を指定pxに縮小。iPhone の巨大画像対策）。
const toPng = (blob, maxSide) => new Promise((res, rej) => {
  const img = new Image();
  img.onload = () => {
    try {
      let w = img.naturalWidth, h = img.naturalHeight;
      const m = Math.max(w, h);
      if (maxSide > 0 && m > maxSide) {
        const s = maxSide / m;
        w = Math.round(w * s); h = Math.round(h * s);
      }
      const c = document.createElement('canvas');
      c.width = w; c.height = h;
      c.getContext('2d').drawImage(img, 0, 0, w, h);
      c.toBlob(b => b ? res(b) : rej(new Error('encode failed')), 'image/png');
    } catch (e) { rej(e); }
  };
  img.onerror = rej;
  img.src = URL.createObjectURL(blob);
});

// 元画像をクリップボードへコピーする共通処理（拡大画面の「コピー」と右クリック「コピー」で共用）。
// 成功時は true、失敗時は alert 表示して false を返す。
async function copyPhotoToClipboard(p) {
  if (!p || p.isVideo) { alert('動画のコピーには対応していません'); return false; }
  if (typeof ClipboardItem === 'undefined' || !navigator.clipboard?.write) {
    alert('このブラウザは画像のコピーに対応していません');
    return false;
  }
  const writeBlob = (blob) => navigator.clipboard.write(
    [new ClipboardItem({ [blob.type || 'image/png']: blob })]);
  // iOS Safari は PNG のみ対応のため最初から PNG 化する（長辺2048に縮小）。
  // gesture 内で write を呼ぶ Safari 対策として Promise を直接渡す。
  if (/iPad|iPhone|iPod/.test(navigator.userAgent || '')) {
    const pngP = (async () => {
      const r = await fetch(p.original, { cache: 'force-cache' });
      return toPng(await r.blob(), 2048);
    })();
    try {
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': pngP })]);
      return true;
    } catch (err) {
      alert('コピーに失敗しました');
      return false;
    }
  }
  try {
    const r = await fetch(p.original, { cache: 'force-cache' });
    const blob = await r.blob();
    try {
      await writeBlob(blob);
    } catch (err) {
      // 元形式が非対応の場合は PNG に変換して再試行
      await writeBlob(await toPng(blob, 0));
    }
    return true;
  } catch (err) {
    alert('コピーに失敗しました');
    return false;
  }
}
// 縮小コピー（右クリックメニューの「縮小コピー」／ビューアの「縮コピ」用）。
// サーバ側縮小（設定の基準・サイズ。縮小ダウンロードと同じ経路）した画像をクリップボードへ書き込む。
// 成功時は true、失敗時は alert 表示して false を返す。
async function copyPhotoToClipboardShrunk(p) {
  if (!p || p.isVideo) { alert('動画の縮小コピーには対応していません'); return false; }
  if (typeof ClipboardItem === 'undefined' || !navigator.clipboard?.write) {
    alert('このブラウザは画像のコピーに対応していません');
    return false;
  }
  const src = (p.original || '').split('?')[0];
  if (!src.startsWith('/photo/') && !src.startsWith('/editphoto/')) {
    alert('縮小コピーには対応していません');
    return false;
  }
  // サーバ側で設定の基準・サイズに縮小した画像を、クリップボードで確実に扱える
  // image/png へ再エンコードして書き込む。Chrome は image/jpeg / image/webp の
  // 書き込みに対応せず、iOS Safari は PNG のみ対応のため。
  // Promise を渡すのは iOS Safari でユーザージェスチャを維持するため（他ブラウザでも可）。
  const pngP = (async () => {
    const r = await fetch(`/api/download-resized?src=${encodeURIComponent(src)}&${shrinkQuery()}`);
    if (!r.ok) throw new Error(`resize failed: ${r.status}`);
    // 縮小済みなので maxSide=0（再縮小なし）で PNG に変換するだけ。
    return toPng(await r.blob(), 0);
  })();
  try {
    await navigator.clipboard.write([new ClipboardItem({ 'image/png': pngP })]);
    return true;
  } catch (err) {
    console.error('縮小コピーに失敗しました:', err);
    alert('縮小コピーに失敗しました');
    return false;
  }
}
document.getElementById('lb-copy').onclick = async () => {
  const p = state.photos[lbIndex];
  if (!p || p.isVideo) return;
  if (await copyPhotoToClipboard(p)) flashLbTitle('コピーしました');
};
document.getElementById('lb-copy-s').onclick = async () => {
  const p = state.photos[lbIndex];
  if (!p || p.isVideo) return;
  if (await copyPhotoToClipboardShrunk(p)) flashLbTitle('縮小コピーしました');
};
// 右クリックメニューからのコピー（メイン画面用。成功時はアラートで通知）。
async function copyCtxPhoto(p) {
  if (!p || p.isVideo) { alert('動画のコピーには対応していません'); return; }
  if (await copyPhotoToClipboard(p)) alert('コピーしました');
}
function flashLbTitle(msg) {
  const t = document.getElementById('lb-title');
  const orig = t.textContent;
  t.textContent = msg;
  setTimeout(() => { t.textContent = orig; }, 1500);
}
document.getElementById('ed-close').onclick = () => closeEditor(false);

// ---------------- rotate ----------------
// 押すたびにキャンバスごと90度回転する（左回転=反時計回り、右回転=時計回り）。
// 保存（上書き・別名・編集フォルダ）には回転後の内容が使われる。
function rotateEdCanvas(dir) {
  const w = edCanvas.width, h = edCanvas.height;
  if (!w || !h) return;
  edPushHistory();
  const c = document.createElement('canvas');
  c.width = h; c.height = w;
  const ctx = c.getContext('2d');
  ctx.translate(c.width / 2, c.height / 2);
  ctx.rotate(dir * Math.PI / 2);
  ctx.drawImage(edCanvas, -w / 2, -h / 2);
  edCanvas.width = h; edCanvas.height = w;
  edCtx.drawImage(c, 0, 0);
  ed.cropRect = null; ed.cropMove = null; ed.cropResize = null; ed.pan = null; edCropBox.style.display = 'none';
  edCanvas.style.cursor = '';
  cancelShape(false);
  edAdjustReset();
  ed.dirty = true; updateResizeInfo();
}
document.getElementById('ed-rot-l').onclick = () => rotateEdCanvas(-1);
document.getElementById('ed-rot-r').onclick = () => rotateEdCanvas(1);

// ---------------- 低解像度プレビュー（高解像度写真の高速化） ----------------
// 調整・フィルター・傾き補正は、操作中は長辺 ED_PROXY_MAX px の
// 低解像度コピーに適用して表示し、スライダーを離したとき・ツール切替・
// 保存・履歴記録の直前に元解像度へ適用し直す（flushEdPreview）。
// 表示は低解像度を拡大したものになるが、保存される画像は元解像度のまま。
const ED_PROXY_MAX = 1600;
function edProxySize(w, h) {
  const m = Math.max(w, h);
  if (m <= ED_PROXY_MAX) return null;
  const s = ED_PROXY_MAX / m;
  return { w: Math.max(1, Math.round(w * s)), h: Math.max(1, Math.round(h * s)) };
}
function edMakeProxyCanvas(srcCanvas) {
  const size = edProxySize(srcCanvas.width, srcCanvas.height);
  if (!size) return null;
  const c = document.createElement('canvas');
  c.width = size.w; c.height = size.h;
  const g = c.getContext('2d');
  g.imageSmoothingQuality = 'high';
  g.drawImage(srcCanvas, 0, 0, size.w, size.h);
  return c;
}
function edMakeProxyFromImageData(base) {
  const size = edProxySize(base.width, base.height);
  if (!size) return null;
  const full = document.createElement('canvas');
  full.width = base.width; full.height = base.height;
  full.getContext('2d').putImageData(
    new ImageData(new Uint8ClampedArray(base.data), base.width, base.height), 0, 0);
  const canvas = edMakeProxyCanvas(full);
  if (!canvas) return null;
  return { canvas, data: canvas.getContext('2d').getImageData(0, 0, size.w, size.h) };
}
function edDrawProxy(proxyCanvas) {
  edCtx.save();
  edCtx.imageSmoothingQuality = 'high';
  edCtx.drawImage(proxyCanvas, 0, 0, edCanvas.width, edCanvas.height);
  edCtx.restore();
}
// プレビュー表示中の内容を元解像度で適用し直す。未適用がなければ何もしない。
function flushEdPreview() {
  const pending = ed.previewPending;
  if (!pending) return;
  ed.previewPending = null;
  if (pending.kind === 'adjust') applyAdjustmentsFull();
  else if (pending.kind === 'filter') applyEdFilterFull(pending.name);
  else if (pending.kind === 'tilt') applyTiltFull();
}

// ---------------- tilt（傾き補正） ----------------
// スライダー（-15〜+15度、0.1度刻み）で水平の傾きを補正する。
// 調整前のキャンバスを基準スナップショットに保持し、そこから回転し直して
// リアルタイムに反映する。回転で四隅に余白が出ないよう、角度と縦横比から
// 必要な倍率を求めて自動でズームする（キャンバスの大きさは変えない）。
// 回転・切抜き・リサイズ・1つ戻す・ツール切替で基準は破棄され、
// スライダーは 0 に戻る（表示中の補正結果はそのまま残る）。
function edTiltReset() {
  ed.tiltBase = null;
  ed.tiltProxy = null;
  const el = document.getElementById('ed-tilt-angle');
  if (el) el.value = 0;
  const v = document.getElementById('ed-tilt-angle-v');
  if (v) v.textContent = '0.0°';
}
function ensureTiltBase() {
  if (ed.tiltBase || !edCanvas.width || !edCanvas.height) return;
  edPushHistory();
  const c = document.createElement('canvas');
  c.width = edCanvas.width; c.height = edCanvas.height;
  c.getContext('2d').drawImage(edCanvas, 0, 0);
  ed.tiltBase = c;
}
// 余白を埋めるのに必要な倍率。枠の四隅が回転後の画像に収まる条件から求める。
function edTiltZoom(w, h, rad) {
  const cos = Math.abs(Math.cos(rad)), sin = Math.abs(Math.sin(rad));
  return cos + Math.max(w / h, h / w) * sin;
}
let tiltQueued = false;
function queueTiltApply() {
  if (tiltQueued) return;
  tiltQueued = true;
  requestAnimationFrame(() => { tiltQueued = false; applyTiltPreview(); });
}
function drawTilted(ctx, src, w, h, deg) {
  const rad = deg * Math.PI / 180;
  const zoom = edTiltZoom(w, h, rad);
  ctx.save();
  ctx.clearRect(0, 0, w, h);
  ctx.translate(w / 2, h / 2);
  ctx.rotate(rad);
  ctx.scale(zoom, zoom);
  ctx.drawImage(src, -w / 2, -h / 2);
  ctx.restore();
}
function applyTiltPreview() {
  const base = ed.tiltBase;
  if (!base || base.width !== edCanvas.width || base.height !== edCanvas.height) return;
  const deg = parseFloat(document.getElementById('ed-tilt-angle').value) || 0;
  document.getElementById('ed-tilt-angle-v').textContent = deg.toFixed(1) + '°';
  if (!ed.tiltProxy) ed.tiltProxy = edMakeProxyCanvas(base);
  if (ed.tiltProxy) {
    const pc = document.createElement('canvas');
    pc.width = ed.tiltProxy.width; pc.height = ed.tiltProxy.height;
    drawTilted(pc.getContext('2d'), ed.tiltProxy, pc.width, pc.height, deg);
    edDrawProxy(pc);
    ed.previewPending = { kind: 'tilt' };
  } else {
    drawTilted(edCtx, base, edCanvas.width, edCanvas.height, deg);
    ed.previewPending = null;
  }
  ed.dirty = true;
}
function applyTiltFull() {
  const base = ed.tiltBase;
  if (!base || base.width !== edCanvas.width || base.height !== edCanvas.height) return;
  const deg = parseFloat(document.getElementById('ed-tilt-angle').value) || 0;
  document.getElementById('ed-tilt-angle-v').textContent = deg.toFixed(1) + '°';
  drawTilted(edCtx, base, edCanvas.width, edCanvas.height, deg);
  ed.dirty = true;
}
function setTiltAngle(deg) {
  const el = document.getElementById('ed-tilt-angle');
  el.value = Math.max(-15, Math.min(15, Math.round(deg * 10) / 10));
  ensureTiltBase();
  applyTiltPreview();
  flushEdPreview();
}
document.getElementById('ed-tilt-angle').addEventListener('input', e => {
  ensureTiltBase();
  queueTiltApply();
});
document.getElementById('ed-tilt-angle').addEventListener('change', () => flushEdPreview());
document.getElementById('ed-tilt-minus').onclick = () =>
  setTiltAngle((parseFloat(document.getElementById('ed-tilt-angle').value) || 0) - 0.1);
document.getElementById('ed-tilt-plus').onclick = () =>
  setTiltAngle((parseFloat(document.getElementById('ed-tilt-angle').value) || 0) + 0.1);
document.getElementById('ed-tilt-reset').onclick = () => setTiltAngle(0);

// ---------------- filter（フィルム調フィルター） ----------------
// スペースアプリ「カメラ・写真編集」と同じフィルム調プリセット。
// 適用前のキャンバスを基準スナップショットに保持し、そこから選んだ
// フィルターをかけ直す（重ね掛けにならない）。ナチュラルで基準に戻る。
// 回転・切抜き・リサイズ・1つ戻す・ツール切替で基準は破棄され、
// 選択はナチュラルに戻る（表示中の結果はそのまま残る）。
// 値はトーン調整（明るさ/シャドウ/ハイライト/コントラスト/彩度/色温度/色合い）
// の -100〜+100 と同じ尺度。mono はモノクロ化、sepia はセピア化の後処理。
const ED_FILTERS = {
  'natural': {},
  'provia': { contrast: 15, saturation: 20, shadow: -5, highlight: -5 },
  'velvia': { contrast: 25, saturation: 45, shadow: -10, highlight: -10, colortemp: 5 },
  'astia': { brightness: 5, contrast: 5, saturation: 10, shadow: 10, highlight: -10 },
  'classic-chrome': { contrast: 20, saturation: -35, shadow: -10, colortemp: -5, tint: -5 },
  'classic-neg': { contrast: 30, saturation: -15, shadow: -15, highlight: 10, colortemp: 10, tint: 10 },
  'eterna': { contrast: -15, saturation: -25, shadow: 15, highlight: -15 },
  'acros': { contrast: 25, mono: true },
  'sepia': { contrast: 10, sepia: true },
};
function edFilterReset() {
  ed.filterBaseData = null;
  ed.filterProxy = null;
  document.querySelectorAll('#ed-panel-filter [data-filter]').forEach(b =>
    b.classList.toggle('on', b.dataset.filter === 'natural'));
}
function ensureFilterBase() {
  if (ed.filterBaseData || !edCanvas.width || !edCanvas.height) return;
  edPushHistory();
  try {
    ed.filterBaseData = edCtx.getImageData(0, 0, edCanvas.width, edCanvas.height);
  } catch (err) {
    ed.filterBaseData = null;
    alert('画像が大きすぎるためフィルターを適用できません');
  }
}
function applyMonoSepia(out, preset) {
  if (!preset || (!preset.mono && !preset.sepia)) return;
  const d = out.data;
  for (let i = 0; i < d.length; i += 4) {
    const y = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
    if (preset.sepia) {
      d[i] = y * 1.07; d[i + 1] = y * 0.91; d[i + 2] = y * 0.71;
    } else {
      d[i] = d[i + 1] = d[i + 2] = y;
    }
  }
}
function applyFilterTo(base, preset) {
  const out = new ImageData(new Uint8ClampedArray(base.data), base.width, base.height);
  applyAdjustPixels(out.data, preset, base.width, base.height);
  applyMonoSepia(out, preset);
  return out;
}
// フィルター選択時は調整スライダーもその値の位置に合わせる。
// 基準スナップショットはフィルターと調整で共有するので、そのまま
// スライダーを動かして微調整しても重ね掛けにならない。
function syncAdjustSliders(values) {
  if (!ed.adjust) ed.adjust = {};
  for (const k of ED_ADJUST_TOOLS) {
    ed.adjust[k] = Math.round(values[k] || 0);
  }
  document.querySelectorAll('#editor input[type="range"][data-adjust]').forEach(el => {
    const v = ed.adjust[el.dataset.adjust] || 0;
    el.value = v;
    const lbl = document.getElementById(el.id + '-v');
    if (lbl) lbl.textContent = String(parseInt(el.value, 10) || 0);
  });
}
function applyEdFilter(name) {
  ensureFilterBase();
  const base = ed.filterBaseData;
  if (!base || base.width !== edCanvas.width || base.height !== edCanvas.height) return;
  const preset = ED_FILTERS[name] || ED_CUSTOM_FILTERS[name] || {};
  if (!ed.filterProxy) ed.filterProxy = edMakeProxyFromImageData(base);
  if (ed.filterProxy) {
    // まず低解像度で即表示し、元解像度への適用は確定時（flush）に回す
    const out = applyFilterTo(ed.filterProxy.data, preset);
    ed.filterProxy.canvas.getContext('2d').putImageData(out, 0, 0);
    edDrawProxy(ed.filterProxy.canvas);
    ed.previewPending = { kind: 'filter', name };
  } else {
    edCtx.putImageData(applyFilterTo(base, preset), 0, 0);
    ed.previewPending = null;
  }
  document.querySelectorAll('#ed-panel-filter [data-filter]').forEach(b =>
    b.classList.toggle('on', b.dataset.filter === name));
  // 調整スライダーをフィルターの値に合わせ、基準を共有して微調整できるようにする
  ed.activeFilterName = name;
  ed.adjustBaseData = base;
  ed.adjustProxy = ed.filterProxy;
  syncAdjustSliders(preset);
  ed.dirty = true;
}
function applyEdFilterFull(name) {
  const base = ed.filterBaseData;
  if (!base || base.width !== edCanvas.width || base.height !== edCanvas.height) return;
  const preset = ED_FILTERS[name] || ED_CUSTOM_FILTERS[name] || {};
  edCtx.putImageData(applyFilterTo(base, preset), 0, 0);
  ed.dirty = true;
}
document.querySelectorAll('#ed-panel-filter [data-filter]').forEach(b => {
  b.onclick = () => applyEdFilter(b.dataset.filter);
});

// 登録フィルター（「調整」の登録ボタンで保存したカスタムフィルター）。
// サーバ側 custom_filters.json に保存され、フィルターパネルの末尾に並ぶ。
const ED_CUSTOM_FILTERS = {};
function renderCustomFilters(list) {
  for (const k of Object.keys(ED_CUSTOM_FILTERS)) delete ED_CUSTOM_FILTERS[k];
  document.querySelectorAll('#ed-filter-grid [data-custom]').forEach(b => b.remove());
  const grid = document.getElementById('ed-filter-grid');
  for (const f of (list || [])) {
    const key = 'custom:' + f.name;
    ED_CUSTOM_FILTERS[key] = f;
    const b = document.createElement('button');
    b.dataset.filter = key;
    b.dataset.custom = f.name;
    b.textContent = f.name;
    b.title = '右クリックで削除';
    b.onclick = () => applyEdFilter(key);
    b.oncontextmenu = async (e) => {
      e.preventDefault();
      if (!confirm(`登録フィルター「${f.name}」を削除しますか？`)) return;
      try {
        const r = await fetch('/api/custom-filters/delete', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: f.name }),
        });
        const j = await r.json();
        if (j && j.ok) renderCustomFilters(j.filters);
        else alert('削除に失敗しました');
      } catch (err) { alert('削除に失敗しました（通信エラー）'); }
    };
    grid.appendChild(b);
  }
}
async function loadCustomFilters() {
  try {
    const r = await fetch('/api/custom-filters');
    const j = await r.json();
    renderCustomFilters(j.filters || []);
  } catch (err) { /* 読めなければ標準フィルターのみで続行 */ }
}
loadCustomFilters();
// 「調整」の登録ボタン。今の調整値を名前付きで新規フィルターとして登録する
// （同名は上書き）。登録後はフィルターパネルから選べるようになる。
document.getElementById('ed-adjust-register').onclick = async () => {
  const values = {};
  let any = false;
  for (const k of ED_ADJUST_TOOLS) {
    values[k] = (ed.adjust && ed.adjust[k]) || 0;
    if (values[k] !== 0) any = true;
  }
  if (!any && !confirm('全項目が 0 です。このまま登録しますか？')) return;
  const name = prompt('フィルター名を入力してください');
  if (name === null || !name.trim()) return;
  try {
    const r = await fetch('/api/custom-filters', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name.trim(), ...values }),
    });
    const j = await r.json();
    if (j && j.ok) {
      renderCustomFilters(j.filters);
      alert(`フィルター「${name.trim()}」を登録しました`);
    } else {
      alert('登録に失敗しました');
    }
  } catch (err) { alert('登録に失敗しました（通信エラー）'); }
};

// ---------------- editor zoom（表示のみ。画像データは変えない） ----------------
// デフォルトは画面内に収まる縮小表示(fit)。拡大・縮小ボタンで段階ズームし、
// はみ出した分はスクロールで見られる。回転・切抜き・リサイズ・1つ戻す・
// 開き直しで fit に戻る。座標換算は表示倍率で行うため編集操作に影響しない。
const ED_ZOOM_STEPS = [0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4];
const ED_ZOOM_FIT = 3;
let edZoomIdx = ED_ZOOM_FIT, edBaseW = 0, edLastFitW = 0;
function applyEdZoomButtons() {
  const zin = document.getElementById('ed-zoom-in');
  const zout = document.getElementById('ed-zoom-out');
  const zlab = document.getElementById('ed-zoom-label');
  if (zin) zin.disabled = edZoomIdx >= ED_ZOOM_STEPS.length - 1;
  if (zout) zout.disabled = edZoomIdx <= 0;
  if (zlab) zlab.textContent = Math.round(ED_ZOOM_STEPS[edZoomIdx] * 100) + '%';
}
function applyEdZoom() {
  const f = ED_ZOOM_STEPS[edZoomIdx];
  if (f === 1) {
    edCanvas.style.width = ''; edCanvas.style.height = '';
    edOriginal.style.width = ''; edOriginal.style.height = '';
    edWrap.classList.remove('zoomed');
    // 比較表示で隠れる前に fit 時の表示幅を覚えておく（ズーム基準の再計測用）
    if (!document.getElementById('editor').classList.contains('comparing')) {
      edLastFitW = edCanvas.clientWidth;
    }
  } else {
    if (!edBaseW) edBaseW = edLastFitW || edCanvas.clientWidth || edCanvas.width;
    const w = Math.max(1, Math.round(edBaseW * f)) + 'px';
    edCanvas.style.width = w;
    edCanvas.style.height = 'auto';
    // 元画像比較中でも同じ大きさで表示できるよう同期する
    edOriginal.style.width = w;
    edOriginal.style.height = 'auto';
    edWrap.classList.add('zoomed');
  }
  // 選択中のトリミング枠があれば新しい表示倍率で置き直す
  if (ed.cropRect && edCropBox.style.display === 'block') placeCropBox(ed.cropRect);
  updateBrushCursor();
  applyEdZoomButtons();
}
function stepEdZoom(dir) {
  const next = Math.min(ED_ZOOM_STEPS.length - 1, Math.max(0, edZoomIdx + dir));
  if (next === edZoomIdx) return;
  edZoomIdx = next;
  applyEdZoom();
}
function resetEdZoom() {
  edZoomIdx = ED_ZOOM_FIT; edBaseW = 0;
  edCanvas.style.width = ''; edCanvas.style.height = '';
  edOriginal.style.width = ''; edOriginal.style.height = '';
  edWrap.classList.remove('zoomed');
  applyEdZoomButtons();
}
document.getElementById('ed-zoom-in').onclick = (e) => { e.stopPropagation(); stepEdZoom(1); };
document.getElementById('ed-zoom-out').onclick = (e) => { e.stopPropagation(); stepEdZoom(-1); };
document.getElementById('ed-zoom-label').onclick = (e) => {
  e.stopPropagation();
  edZoomIdx = ED_ZOOM_FIT; edBaseW = 0;
  applyEdZoom();
};

// ---------------- undo（1つ戻す） ----------------
// 破壊的操作の直前にキャンバス全体をスナップショットとして保持する
// （保存時と同じ形式・品質。JPEG/WebP は 0.92、PNG はロスレス。
// モザイク等の筆操作は1ストローク=1履歴）。
const ED_HISTORY_MAX = 20;
function edPushHistory() {
  // 履歴に残すのはプレビュー表示ではなく元解像度で確定した内容
  flushEdPreview();
  try {
    ed.history.push(edHistoryURL());
    while (ed.history.length > ED_HISTORY_MAX) ed.history.shift();
  } catch (err) { /* 巨大画像等で取れなければ履歴なしで続行 */ }
  updateUndoButton();
}
function edHistoryURL() {
  // PNG 保存時は透過情報を落とさないよう PNG で保持する
  if (edSaveFormat().mime === 'image/png') return edCanvas.toDataURL('image/png');
  return edCanvas.toDataURL('image/jpeg', 0.92);
}
function updateUndoButton() {
  const disabled = !(ed.history && ed.history.length);
  for (const id of ['ed-undo', 'ed-undo2']) {
    const b = document.getElementById(id);
    if (b) b.disabled = disabled;
  }
}
function edUndoOnce() {
  const url = ed.history && ed.history.pop();
  updateUndoButton();
  edAdjustReset(true);
  if (!url) return;
  const img = new Image();
  img.onload = () => {
    edCanvas.width = img.naturalWidth; edCanvas.height = img.naturalHeight;
    edCtx.drawImage(img, 0, 0);
    ed.cropRect = null; ed.cropMove = null; ed.cropResize = null; ed.pan = null; edCropBox.style.display = 'none';
    edCanvas.style.cursor = '';
    cancelShape(false);
    ed.dirty = true; updateResizeInfo();
  };
  img.onerror = () => alert('1つ戻せませんでした');
  img.src = url;
}
document.getElementById('ed-undo').onclick = edUndoOnce;
document.getElementById('ed-undo2').onclick = edUndoOnce;

// グリッド線（三分割）の表示切替。キャンバスの表示範囲に重ね、
// ズーム・回転・リサイズ等で表示サイズが変わったら追従する。
const edGrid = document.getElementById('ed-grid');
const edGridCheck = document.getElementById('ed-grid-check');
function updateEdGrid() {
  if (!edGridCheck.checked || !edCanvas.clientWidth) {
    edGrid.style.display = 'none';
    return;
  }
  edGrid.style.display = 'block';
  edGrid.style.left = edCanvas.offsetLeft + 'px';
  edGrid.style.top = edCanvas.offsetTop + 'px';
  edGrid.style.width = edCanvas.clientWidth + 'px';
  edGrid.style.height = edCanvas.clientHeight + 'px';
}
edGridCheck.addEventListener('change', updateEdGrid);
if (window.ResizeObserver) new ResizeObserver(updateEdGrid).observe(edCanvas);
window.addEventListener('resize', updateEdGrid);
// ---------------- rename（拡張子より前を変更） ----------------
document.getElementById('ed-rename').onclick = async () => {
  const cur = ed.filename || '';
  const dot = cur.lastIndexOf('.');
  const stem = dot > 0 ? cur.slice(0, dot) : cur;
  const ext = dot > 0 ? cur.slice(dot) : '';
  const next = prompt(`新しいファイル名（拡張子 ${ext} はそのまま）`, stem);
  if (next === null) return;
  if (!next.trim() || next.trim() === stem) return;
  let j = null;
  try {
    const r = await fetch('/api/rename', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: ed.path, name: next.trim() }),
    });
    j = await r.json();
  } catch (err) {
    alert('変更に失敗しました（通信エラー）');
    return;
  }
  if (!j || !j.ok) {
    alert('変更に失敗しました: ' + ((j && j.error) || 'unknown error'));
    return;
  }
  ed.path = j.path; ed.filename = j.filename;
  document.getElementById('ed-title').textContent = '編集中: ' + j.filename;
  // 背後の一覧・ビューア表示も追従させる
  const p = state.photos[lbIndex];
  if (p && p.path !== j.path) {
    const q = s => (s.includes('?') ? s.slice(s.indexOf('?')) : '');
    if (j.path.startsWith('edit/')) {
      const nm = j.path.slice(5);
      p.original = '/editphoto/' + nm + q(p.original);
      if (p.thumb) p.thumb = '/editthumb/' + nm + q(p.thumb);
    } else {
      p.original = '/photo/' + j.path + q(p.original);
      if (p.thumb) {
        p.thumb = '/thumb/' + j.path.replace(/\.[^.]*$/, '') + '_thumb.webp' + q(p.thumb);
      }
      if (p.view) {
        p.view = '/view/' + j.path.replace(/\.[^.]*$/, '') + '_view.webp' + q(p.view);
      }
    }
    p.path = j.path; p.filename = j.filename;
  }
};

document.querySelectorAll('#editor .ed-side > button[data-tool]').forEach(b => {
  b.onclick = () => {
    ed.tool = (ed.tool === b.dataset.tool) ? null : b.dataset.tool;
    document.querySelectorAll('#editor .ed-side > button[data-tool]')
      .forEach(x => x.classList.toggle('on', x.dataset.tool === ed.tool));
    document.querySelectorAll('#editor .ed-panel')
      .forEach(x => x.classList.toggle('on', x.id === 'ed-panel-' + ed.tool));
    edCropBox.style.display = 'none'; ed.cropRect = null; ed.cropMove = null; ed.cropResize = null; ed.pan = null;
    edCanvas.style.cursor = '';
    cancelShape(true);
    // 調整ツール以外に移ったら調整の基準スナップショットを捨てる
    // （古い基準に古いスライダー値を重ね掛けしないため）
    if (ed.tool !== 'adjust') edAdjustReset();
    updateBrushCursor();
  };
});
[['ed-mosaic-strength', 'ed-mosaic-strength-v'], ['ed-mosaic-size', 'ed-mosaic-size-v'],
 ['ed-blur-strength', 'ed-blur-strength-v'], ['ed-blur-size', 'ed-blur-size-v'],
  ['ed-rect-width', 'ed-rect-width-v'], ['ed-arrow-width', 'ed-arrow-width-v'],
  ['ed-pen-width', 'ed-pen-width-v']].forEach(([a, b]) => {
  document.getElementById(a).addEventListener('input', e => {
    document.getElementById(b).textContent = e.target.value;
    updateBrushCursor();
  });
});
window.addEventListener('resize', updateBrushCursor);

// ---------------- tone adjust ----------------
// 明るさ / シャドウ / ハイライト / コントラスト / 彩度 / 色温度 / 色合いの
// スライダー調整（-100〜+100、中央 0）。スライダーを動かすと
// 調整前のキャンバスを基準スナップショットに保持し、そこから全項目を
// かけ直してリアルタイムに反映する（連続ドラッグ中は rAF で間引き）。
// 回転・切抜き・リサイズ・筆操作・1つ戻す・ツール切替で基準は破棄され、
// スライダーは 0 に戻る。保存時には表示中の内容がそのまま使われる。
const ED_ADJUST_TOOLS = ['brightness', 'contrast', 'highlight', 'shadow', 'whites', 'blacks',
  'clarity', 'dehaze', 'colortemp', 'tint', 'colorcast', 'vibrance', 'saturation',
  'vignette', 'grain', 'noise', 'sharpness', 'softness'];
function edAdjustReset(skipFlush) {
  // 基準を捨てる前に、プレビュー表示中の内容を元解像度で確定させる
  if (!skipFlush) flushEdPreview();
  ed.previewPending = null;
  ed.activeFilterName = null;
  ed.adjustBaseData = null;
  ed.adjustProxy = null;
  edTiltReset();
  edFilterReset();
  if (!ed.adjust) ed.adjust = {};
  for (const k of ED_ADJUST_TOOLS) ed.adjust[k] = 0;
  document.querySelectorAll('#editor input[type="range"][data-adjust]').forEach(el => {
    el.value = 0;
    const v = document.getElementById(el.id + '-v');
    if (v) v.textContent = '0';
  });
}
function ensureAdjustBase() {
  if (ed.adjustBaseData || !edCanvas.width || !edCanvas.height) return;
  edPushHistory();
  try {
    ed.adjustBaseData = edCtx.getImageData(0, 0, edCanvas.width, edCanvas.height);
  } catch (err) {
    ed.adjustBaseData = null;
    alert('画像が大きすぎるため調整できません');
  }
}
let adjustQueued = false;
function queueAdjustApply() {
  if (adjustQueued) return;
  adjustQueued = true;
  requestAnimationFrame(() => { adjustQueued = false; applyAdjustments(); });
}
function applyAdjustments() {
  const base = ed.adjustBaseData;
  if (!base || !edCanvas.width || !edCanvas.height) return;
  if (base.width !== edCanvas.width || base.height !== edCanvas.height) return;
  if (!ed.adjustProxy) ed.adjustProxy = edMakeProxyFromImageData(base);
  if (ed.adjustProxy) {
    const pdata = ed.adjustProxy.data;
    const out = new ImageData(new Uint8ClampedArray(pdata.data), pdata.width, pdata.height);
    applyAdjustPixels(out.data, ed.adjust || {}, pdata.width, pdata.height);
    applyMonoSepia(out, ED_FILTERS[ed.activeFilterName]);
    ed.adjustProxy.canvas.getContext('2d').putImageData(out, 0, 0);
    edDrawProxy(ed.adjustProxy.canvas);
    ed.previewPending = { kind: 'adjust' };
  } else {
    applyAdjustmentsFull();
  }
}
function applyAdjustmentsFull() {
  const base = ed.adjustBaseData;
  if (!base || !edCanvas.width || !edCanvas.height) return;
  if (base.width !== edCanvas.width || base.height !== edCanvas.height) return;
  const out = new ImageData(new Uint8ClampedArray(base.data), base.width, base.height);
  applyAdjustPixels(out.data, ed.adjust || {}, base.width, base.height);
  applyMonoSepia(out, ED_FILTERS[ed.activeFilterName]);
  edCtx.putImageData(out, 0, 0);
}
// 明るさはガンマ補正としてトーンカーブに畳み込む（右=ガンマ小=明るく）。
// シャドウ／ハイライトのカーブをかけた後に適用するため、相乗りでも破綻しない。
function buildEdToneLut(shadow, highlight, brightness, whites, blacks) {
  const sh = Math.max(-1, Math.min(1, shadow));
  const hi = Math.max(-1, Math.min(1, highlight));
  const br = Math.max(-1, Math.min(1, brightness || 0));
  const wh = Math.max(-1, Math.min(1, whites || 0));
  const bl = Math.max(-1, Math.min(1, blacks || 0));
  const gamma = Math.pow(2, -br);
  const lut = new Float64Array(1025);
  for (let i = 0; i < lut.length; i++) {
    const y = i / (lut.length - 1);
    const dark = y < 0.5;
    const x = dark ? 2 * y : 2 * (1 - y);
    const amount = dark ? -2 * sh : 2 * hi;
    const mapped = x / (x + (1 - x) * Math.exp(amount * (1 - x)));
    let v = dark ? mapped / 2 : 1 - mapped / 2;
    v = Math.pow(v, gamma);
    // 白レベルは明部だけ、黒レベルは暗部だけを押し上げる／押し下げる
    v += wh * 0.30 * v * v * v + bl * 0.30 * (1 - v) * (1 - v) * (1 - v);
    lut[i] = Math.max(0, Math.min(1, v)) * 255;
  }
  return lut;
}
function applyAdjustPixels(d, a, w, h) {
  const sh = ((a.shadow || 0)) / 100;
  const hi = ((a.highlight || 0)) / 100;
  const br = ((a.brightness || 0)) / 100;
  const wh = ((a.whites || 0)) / 100;
  const bl = ((a.blacks || 0)) / 100;
  const toneLUT = (sh !== 0 || hi !== 0 || br !== 0 || wh !== 0 || bl !== 0)
    ? buildEdToneLut(sh, hi, br, wh, bl) : null;
  const st = ((a.saturation || 0)) / 100;
  const vb = ((a.vibrance || 0)) / 100;
  const tp = ((a.colortemp || 0)) / 100;
  const tn = ((a.tint || 0)) / 100;
  // コントラストは 256 階調 LUT に畳む
  const cc = (a.contrast || 0) * 2.55;
  const cf = (259 * (cc + 255)) / (255 * (259 - cc));
  const cLUT = new Uint8ClampedArray(256);
  for (let i = 0; i < 256; i++) cLUT[i] = (i - 128) * cf + 128;
  let rG = 1 + 0.28 * tp, bG = 1 - 0.28 * tp, gG = 1;
  // 色かぶり補正: 画像全体の平均色がグレーになるよう RGB のゲインを揃える
  // （グレーワールド方式）。右で補正を強め、左で色かぶりを強める。
  const cast = ((a.colorcast || 0)) / 100;
  if (cast !== 0) {
    let sr = 0, sg = 0, sb = 0, n = 0;
    const step = Math.max(1, Math.floor(d.length / 4 / 50000)) * 4;
    for (let i = 0; i < d.length; i += step) {
      sr += d[i]; sg += d[i + 1]; sb += d[i + 2]; n++;
    }
    if (n > 0) {
      const mr = sr / n, mg = sg / n, mb = sb / n;
      const target = (mr + mg + mb) / 3;
      const gain = m => {
        if (m <= 0) return 1;
        const full = Math.max(0.5, Math.min(2, target / m));
        return 1 + (full - 1) * cast;
      };
      rG *= gain(mr); gG *= gain(mg); bG *= gain(mb);
    }
  }
  // 色合いは Lightroom と同じ向き（右=マゼンタ寄り、左=グリーン寄り）
  const gOff = -40 * tn;
  const satF = 1 + st;
  for (let i = 0; i < d.length; i += 4) {
    let r = d[i], g = d[i + 1], b = d[i + 2];
    if (toneLUT) {
      const lum = 0.299 * r + 0.587 * g + 0.114 * b;
      if (lum > 0 && lum < 255) {
        const pos = Math.min(1024, lum * 1024 / 255);
        const index = Math.floor(pos);
        const target = toneLUT[index] + (toneLUT[Math.min(index + 1, 1024)] - toneLUT[index]) * (pos - index);
        let scale = target / lum;
        const max = Math.max(r, g, b);
        if (max > lum) scale = Math.min(scale, (255 - target) / (max - lum));
        r = target + (r - lum) * scale;
        g = target + (g - lum) * scale;
        b = target + (b - lum) * scale;
      }
    }
    r *= rG; g = g * gG + gOff; b *= bG;
    r = cLUT[r < 0 ? 0 : (r > 255 ? 255 : Math.round(r))];
    g = cLUT[g < 0 ? 0 : (g > 255 ? 255 : Math.round(g))];
    b = cLUT[b < 0 ? 0 : (b > 255 ? 255 : Math.round(b))];
    if (st !== 0 || vb !== 0) {
      const y = 0.299 * r + 0.587 * g + 0.114 * b;
      // 自然な彩度は彩度の低い色ほど強く効く（肌色などを守る）
      const mx = Math.max(r, g, b), mn = Math.min(r, g, b);
      const satAmt = mx > 0 ? (mx - mn) / mx : 0;
      const f = satF * (1 + vb * (1 - satAmt));
      r = y + (r - y) * f; g = y + (g - y) * f; b = y + (b - y) * f;
    }
    d[i] = r; d[i + 1] = g; d[i + 2] = b;
  }
  const dh = Math.max(-100, Math.min(100, a.dehaze || 0));
  if (dh !== 0 && w > 2 && h > 2) edDehaze(d, w, h, dh);
  const cl = Math.max(-100, Math.min(100, a.clarity || 0));
  if (cl !== 0 && w > 2 && h > 2) edClarity(d, w, h, cl);
  const nr = Math.max(0, Math.min(100, a.noise || 0));
  if (nr > 0 && w > 2 && h > 2) edNoiseReduce(d, w, h, nr);
  const sp = Math.max(0, Math.min(100, a.sharpness || 0));
  if (sp > 0 && w > 2 && h > 2) edSharpness(d, w, h, sp);
  const sf = Math.max(0, Math.min(100, a.softness || 0));
  if (sf > 0 && w > 2 && h > 2) edSoftness(d, w, h, sf);
  const vg = ((a.vignette || 0)) / 100;
  const gr = Math.max(0, Math.min(100, a.grain || 0));
  if ((vg !== 0 || gr > 0) && w > 1 && h > 1) {
    const cx = (w - 1) / 2, cy = (h - 1) / 2;
    const maxDist = Math.sqrt(cx * cx + cy * cy) || 1;
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const i = (y * w + x) * 4;
        if (vg !== 0) {
          // 周辺減光: 左で四隅を暗く、右で明るく
          const dist = Math.sqrt((x - cx) * (x - cx) + (y - cy) * (y - cy)) / maxDist;
          const t = Math.max(0, Math.min(1, (dist - 0.35) / 0.65));
          const f = Math.max(0.05, 1 + vg * 0.9 * t * t * (3 - 2 * t));
          d[i] *= f; d[i + 1] *= f; d[i + 2] *= f;
        }
        if (gr > 0) {
          // グレイン: 画素位置で決まる疑似乱数（かけ直しても模様が変わらない）。
          // 中間調で強く、明部・暗部では弱める。
          const hash = Math.sin((y * w + x) * 127.1) * 43758.5453;
          const n = (hash - Math.floor(hash) - 0.5) * gr * 0.9;
          const lum = (0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2]) / 255;
          const amt = n * Math.max(0.15, 1 - Math.abs(lum - 0.5) * 1.6);
          d[i] += amt; d[i + 1] += amt; d[i + 2] += amt;
        }
      }
    }
  }
}
// 分離型ボックスブラー（スライディングウィンドウで半径によらず高速）。
// src は RGBA 配列、戻り値は RGB のみ詰めた Float32Array。
function edBoxBlurRGB(src, w, h, radius) {
  const tmp = new Float32Array(w * h * 3);
  const out = new Float32Array(w * h * 3);
  const win = radius * 2 + 1;
  for (let y = 0; y < h; y++) {
    let sr = 0, sg = 0, sb = 0;
    for (let k = -radius; k <= radius; k++) {
      const x = Math.max(0, Math.min(w - 1, k));
      const i = (y * w + x) * 4;
      sr += src[i]; sg += src[i + 1]; sb += src[i + 2];
    }
    for (let x = 0; x < w; x++) {
      const o = (y * w + x) * 3;
      tmp[o] = sr / win; tmp[o + 1] = sg / win; tmp[o + 2] = sb / win;
      const xa = Math.max(0, Math.min(w - 1, x - radius));
      const xb = Math.max(0, Math.min(w - 1, x + radius + 1));
      const ia = (y * w + xa) * 4, ib = (y * w + xb) * 4;
      sr += src[ib] - src[ia]; sg += src[ib + 1] - src[ia + 1]; sb += src[ib + 2] - src[ia + 2];
    }
  }
  for (let x = 0; x < w; x++) {
    let sr = 0, sg = 0, sb = 0;
    for (let k = -radius; k <= radius; k++) {
      const y = Math.max(0, Math.min(h - 1, k));
      const i = (y * w + x) * 3;
      sr += tmp[i]; sg += tmp[i + 1]; sb += tmp[i + 2];
    }
    for (let y = 0; y < h; y++) {
      const o = (y * w + x) * 3;
      out[o] = sr / win; out[o + 1] = sg / win; out[o + 2] = sb / win;
      const ya = Math.max(0, Math.min(h - 1, y - radius));
      const yb = Math.max(0, Math.min(h - 1, y + radius + 1));
      const ia = (ya * w + x) * 3, ib = (yb * w + x) * 3;
      sr += tmp[ib] - tmp[ia]; sg += tmp[ib + 1] - tmp[ia + 1]; sb += tmp[ib + 2] - tmp[ia + 2];
    }
  }
  return out;
}
// 明瞭度: 大きめ半径のアンシャープマスクを中間調中心に効かせる。
// 半径は画像サイズ比例なので、プレビューと元解像度で見え方が揃う。
function edClarity(d, w, h, clarity) {
  const radius = Math.max(2, Math.min(40, Math.round(Math.min(w, h) * 0.01)));
  const blur = edBoxBlurRGB(d, w, h, radius);
  const amt = (clarity / 100) * 1.2;
  for (let p = 0, i = 0; p < w * h; p++, i += 4) {
    const lum = (0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2]) / 255;
    const weight = Math.max(0, 1 - Math.abs(lum - 0.5) * 2);
    const f = amt * weight;
    const o = p * 3;
    d[i] += (d[i] - blur[o]) * f;
    d[i + 1] += (d[i + 1] - blur[o + 1]) * f;
    d[i + 2] += (d[i + 2] - blur[o + 2]) * f;
  }
}
// かすみの除去: ダークチャネル（RGB最小値）のぼかしから霧の濃さを見積もり、
// 大気光ぶんを差し引く簡易版。左に動かすと逆にかすみを足す。
function edDehaze(d, w, h, dehaze) {
  const A = 240;
  if (dehaze < 0) {
    const k = (-dehaze / 100) * 0.45;
    for (let i = 0; i < d.length; i += 4) {
      d[i] += (A - d[i]) * k;
      d[i + 1] += (A - d[i + 1]) * k;
      d[i + 2] += (A + 8 - d[i + 2]) * k;
    }
    return;
  }
  const dark = new Uint8ClampedArray(w * h * 4);
  for (let p = 0, i = 0; p < w * h; p++, i += 4) {
    const m = Math.min(d[i], d[i + 1], d[i + 2]);
    dark[i] = dark[i + 1] = dark[i + 2] = m;
  }
  const radius = Math.max(2, Math.min(60, Math.round(Math.min(w, h) * 0.02)));
  const blur = edBoxBlurRGB(dark, w, h, radius);
  const k = (dehaze / 100) * 0.85;
  for (let p = 0, i = 0; p < w * h; p++, i += 4) {
    const t = Math.max(0.35, 1 - k * (blur[p * 3] / A));
    d[i] = (d[i] - A) / t + A;
    d[i + 1] = (d[i + 1] - A) / t + A;
    d[i + 2] = (d[i + 2] - A) / t + A;
  }
}
// シャープネス: 半径1のアンシャープマスク。小さな差分はノイズ増幅を避けて弱める。
function edSharpness(d, w, h, sharpness) {
  const blur = edBoxBlurRGB(d, w, h, 1);
  const amt = (sharpness / 100) * 1.5;
  for (let p = 0, i = 0; p < w * h; p++, i += 4) {
    const o = p * 3;
    for (let c = 0; c < 3; c++) {
      const diff = d[i + c] - blur[o + c];
      const gate = Math.min(1, Math.abs(diff) / 8);
      d[i + c] += diff * amt * gate;
    }
  }
}
// ソフトネス: レンズぼかし風（edLensBlur）で全体をぼやけさせる。
// フィルムカメラ風にシャープネスを和らげる用途を想定（滲みはなし）。
// 半径は画像サイズ比例なので、プレビューと元解像度で見え方が揃う。
// RGB 詰め配列（Float32Array）用の分離型ボックスブラー
function edBoxBlurPacked(src, w, h, radius) {
  const tmp = new Float32Array(w * h * 3);
  const out = new Float32Array(w * h * 3);
  const win = radius * 2 + 1;
  for (let y = 0; y < h; y++) {
    let sr = 0, sg = 0, sb = 0;
    for (let k = -radius; k <= radius; k++) {
      const x = Math.max(0, Math.min(w - 1, k));
      const i = (y * w + x) * 3;
      sr += src[i]; sg += src[i + 1]; sb += src[i + 2];
    }
    for (let x = 0; x < w; x++) {
      const o = (y * w + x) * 3;
      tmp[o] = sr / win; tmp[o + 1] = sg / win; tmp[o + 2] = sb / win;
      const xa = Math.max(0, Math.min(w - 1, x - radius));
      const xb = Math.max(0, Math.min(w - 1, x + radius + 1));
      const ia = (y * w + xa) * 3, ib = (y * w + xb) * 3;
      sr += src[ib] - src[ia]; sg += src[ib + 1] - src[ia + 1]; sb += src[ib + 2] - src[ia + 2];
    }
  }
  for (let x = 0; x < w; x++) {
    let sr = 0, sg = 0, sb = 0;
    for (let k = -radius; k <= radius; k++) {
      const y = Math.max(0, Math.min(h - 1, k));
      const i = (y * w + x) * 3;
      sr += tmp[i]; sg += tmp[i + 1]; sb += tmp[i + 2];
    }
    for (let y = 0; y < h; y++) {
      const o = (y * w + x) * 3;
      out[o] = sr / win; out[o + 1] = sg / win; out[o + 2] = sb / win;
      const ya = Math.max(0, Math.min(h - 1, y - radius));
      const yb = Math.max(0, Math.min(h - 1, y + radius + 1));
      const ia = (ya * w + x) * 3, ib = (yb * w + x) * 3;
      sr += tmp[ib] - tmp[ia]; sg += tmp[ib + 1] - tmp[ia + 1]; sb += tmp[ib + 2] - tmp[ia + 2];
    }
  }
  return out;
}
// レンズぼかし風: ボックスブラーを3回重ねて円形に近い滑らかなぼけにする。
// 明部を滲ませるブルームやスクリーン合成はしない（全体がぼやける形）。
function edLensBlur(d, w, h, radius) {
  const r = Math.max(1, Math.round(radius * 0.7));
  let blur = edBoxBlurRGB(d, w, h, r);
  blur = edBoxBlurPacked(blur, w, h, r);
  blur = edBoxBlurPacked(blur, w, h, r);
  return blur;
}
function edSoftness(d, w, h, softness) {
  const radius = Math.max(2, Math.min(24, Math.round(Math.min(w, h) * 0.008)));
  const blur = edLensBlur(d, w, h, radius);
  const k = (softness / 100) * 0.85;
  for (let p = 0, i = 0; p < w * h; p++, i += 4) {
    const o = p * 3;
    d[i] += (blur[o] - d[i]) * k;
    d[i + 1] += (blur[o + 1] - d[i + 1]) * k;
    d[i + 2] += (blur[o + 2] - d[i + 2]) * k;
  }
}
// ノイズ除去: 分離型ボックスブラーを作り、エッジ部では弱く混ぜる
// （輪郭をなるべく残す簡易版）。
function edNoiseReduce(d, w, h, nr) {
  const radius = nr < 34 ? 1 : (nr < 67 ? 2 : 3);
  const alpha = (nr / 100) * 0.85;
  const src = new Uint8ClampedArray(d);
  const tmp = new Float32Array(d.length);
  const win = radius * 2 + 1;
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      let r = 0, g = 0, b = 0;
      for (let k = -radius; k <= radius; k++) {
        const xx = Math.max(0, Math.min(w - 1, x + k));
        const i = (y * w + xx) * 4;
        r += src[i]; g += src[i + 1]; b += src[i + 2];
      }
      const o = (y * w + x) * 4;
      tmp[o] = r / win; tmp[o + 1] = g / win; tmp[o + 2] = b / win;
    }
  }
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      let r = 0, g = 0, b = 0;
      for (let k = -radius; k <= radius; k++) {
        const yy = Math.max(0, Math.min(h - 1, y + k));
        const i = (yy * w + x) * 4;
        r += tmp[i]; g += tmp[i + 1]; b += tmp[i + 2];
      }
      const o = (y * w + x) * 4;
      const br2 = r / win, bg2 = g / win, bb2 = b / win;
      const diff = Math.abs(src[o] - br2) + Math.abs(src[o + 1] - bg2) + Math.abs(src[o + 2] - bb2);
      const a2 = alpha / (1 + diff / 60);
      d[o] = src[o] + (br2 - src[o]) * a2;
      d[o + 1] = src[o + 1] + (bg2 - src[o + 1]) * a2;
      d[o + 2] = src[o + 2] + (bb2 - src[o + 2]) * a2;
    }
  }
}
document.querySelectorAll('#editor input[type="range"][data-adjust]').forEach(el => {
  el.addEventListener('input', () => {
    const v = Math.max(-100, Math.min(100, parseInt(el.value, 10) || 0));
    const lbl = document.getElementById(el.id + '-v');
    if (lbl) lbl.textContent = String(v);
    if (!ed.adjust) ed.adjust = {};
    ed.adjust[el.dataset.adjust] = v;
    ensureAdjustBase();
    if (ed.adjustBaseData) { ed.dirty = true; queueAdjustApply(); }
  });
  // スライダーを離したら元解像度で確定させる
  el.addEventListener('change', () => flushEdPreview());
});
// 調整パネルのリセット。全項目を 0 に戻して基準スナップショットから
// かけ直す（基準と履歴は保持するので、続けて調整し直せる）。
document.getElementById('ed-adjust-reset').onclick = () => {
  if (!ed.adjust) ed.adjust = {};
  // フィルター由来のモノクロ／セピアも含めて素の状態に戻す
  ed.activeFilterName = null;
  document.querySelectorAll('#ed-panel-filter [data-filter]').forEach(b =>
    b.classList.toggle('on', b.dataset.filter === 'natural'));
  for (const k of ED_ADJUST_TOOLS) ed.adjust[k] = 0;
  document.querySelectorAll('#editor input[type="range"][data-adjust]').forEach(el => {
    el.value = 0;
    const v = document.getElementById(el.id + '-v');
    if (v) v.textContent = '0';
  });
  if (ed.adjustBaseData) { applyAdjustments(); flushEdPreview(); }
};

// ---------------- brush cursor ----------------
// モザイク・ぼかし選択中は、写真上のカーソルを「太さ」と同じ直径の円にする
// （表示倍率で換算。回転・リサイズ等で表示サイズが変わっても追従する）。
function brushDiameter() {
  const el = document.getElementById(ed.tool === 'mosaic' ? 'ed-mosaic-size' : 'ed-blur-size');
  const idx = Math.max(0, Math.min(4, (parseInt(el && el.value, 10) || 3) - 1));
  return ed.brushSizes[idx];
}
function updateBrushCursor() {
  // 手のひら選択中はつまむカーソル（ドラッグ中は握る形）
  if (ed.tool === 'hand') {
    edCanvas.style.cursor = ed.pan ? 'grabbing' : 'grab';
    return;
  }
  if ((ed.tool !== 'mosaic' && ed.tool !== 'blur') || !edCanvas.width) {
    edCanvas.style.cursor = '';
    return;
  }
  const r = edCanvas.getBoundingClientRect();
  const d = Math.max(4, Math.round(brushDiameter() * r.width / edCanvas.width));
  const c = Math.min(d, 128); // ブラウザのカーソル画像の上限
  const h = Math.floor(c / 2);
  const svg = `<svg xmlns='http://www.w3.org/2000/svg' width='${c}' height='${c}'>`
    + `<circle cx='${h}' cy='${h}' r='${h - 1.5}' fill='none' stroke='black' stroke-width='2.5'/>`
    + `<circle cx='${h}' cy='${h}' r='${h - 1.5}' fill='none' stroke='white' stroke-width='1'/></svg>`;
  edCanvas.style.cursor = `url("data:image/svg+xml,${encodeURIComponent(svg)}") ${h} ${h}, crosshair`;
}

// canvas 上の座標を画像ピクセル座標に変換する
function edPos(e) {
  const r = edCanvas.getBoundingClientRect();
  return { x: (e.clientX - r.left) * edCanvas.width / r.width,
           y: (e.clientY - r.top) * edCanvas.height / r.height };
}

// ---------------- crop ----------------
// トリミングの縦横比を取得する。「比率維持」は元画像と同じ比率、
// 「4:3」「3:2」「16:9」は固定比率、「自由選択」は null（比率固定なし）。
function edCropAspect() {
  const el = document.querySelector('input[name="ed-ratio"]:checked');
  const v = el ? el.value : 'free';
  if (v === 'keep') return edCanvas.width / edCanvas.height;
  if (v === '4:3') return 4 / 3;
  if (v === '3:2') return 3 / 2;
  if (v === '16:9') return 16 / 9;
  return null;
}
function cropRectOf() {
  const d = ed.cropDrag;
  if (!d) return null;
  let x0 = Math.min(d.x0, d.x1), y0 = Math.min(d.y0, d.y1);
  let w = Math.abs(d.x1 - d.x0), h = Math.abs(d.y1 - d.y0);
  const a = edCropAspect();
  if (a) {
    h = w / a;
    y0 = (d.y1 < d.y0) ? d.y0 - h : d.y0;
    x0 = (d.x1 < d.x0) ? d.x0 - w : d.x0;
  }
  x0 = Math.max(0, Math.min(edCanvas.width - 1, x0));
  y0 = Math.max(0, Math.min(edCanvas.height - 1, y0));
  w = Math.max(1, Math.min(w, edCanvas.width - x0));
  h = Math.max(1, Math.min(h, edCanvas.height - y0));
  return { x: Math.round(x0), y: Math.round(y0), w: Math.round(w), h: Math.round(h) };
}
function placeCropBox(r) {
  const cr = edCanvas.getBoundingClientRect(), wr = edWrap.getBoundingClientRect();
  const sx = cr.width / edCanvas.width, sy = cr.height / edCanvas.height;
  edCropBox.style.display = 'block';
  // ed-cropbox はスクロールする ed-wrap 内の absolute 配置のため、
  // 画面上の差分にスクロール量を足して内容座標に戻す。
  // 足さないと拡大＋スクロール時に枠がスクロール分だけずれる。
  // 赤枠等は canvas の rect のみで換算するため影響を受けない。
  edCropBox.style.left = (cr.left - wr.left + edWrap.scrollLeft + r.x * sx) + 'px';
  edCropBox.style.top = (cr.top - wr.top + edWrap.scrollTop + r.y * sy) + 'px';
  edCropBox.style.width = (r.w * sx) + 'px';
  edCropBox.style.height = (r.h * sy) + 'px';
}
function drawCropBox() {
  const r = cropRectOf();
  if (!r) { edCropBox.style.display = 'none'; ed.cropRect = null; return; }
  ed.cropRect = r;
  placeCropBox(r);
}
// 選択済み枠の内側か（移動つまみ判定）。画像ピクセル座標で比べる。
function cropHitTest(pt) {
  const r = ed.cropRect;
  if (!r || r.w < 2 || r.h < 2) return false;
  return pt.x >= r.x && pt.x <= r.x + r.w && pt.y >= r.y && pt.y <= r.y + r.h;
}
// 枠辺・角の近傍か（サイズ変更つまみ判定）。画面上で約12pxの当たり幅にするため
// 表示倍率で画像ピクセルに換算する。戻り値は 'nw'/'n'/.../'se' か null。
function cropHandleAt(pt) {
  const r = ed.cropRect;
  if (!r || r.w < 2 || r.h < 2 || !edCanvas.width) return null;
  const cw = edCanvas.getBoundingClientRect().width;
  if (!cw) return null;
  let tol = 12 * edCanvas.width / cw;
  tol = Math.max(2, Math.min(tol, r.w / 2, r.h / 2));
  const x0 = r.x, x1 = r.x + r.w, y0 = r.y, y1 = r.y + r.h;
  const nearL = pt.x >= x0 - tol && pt.x <= x0 + tol && pt.y >= y0 - tol && pt.y <= y1 + tol;
  const nearR = pt.x >= x1 - tol && pt.x <= x1 + tol && pt.y >= y0 - tol && pt.y <= y1 + tol;
  const nearT = pt.y >= y0 - tol && pt.y <= y0 + tol && pt.x >= x0 - tol && pt.x <= x1 + tol;
  const nearB = pt.y >= y1 - tol && pt.y <= y1 + tol && pt.x >= x0 - tol && pt.x <= x1 + tol;
  if (nearL && nearT) return 'nw';
  if (nearR && nearT) return 'ne';
  if (nearL && nearB) return 'sw';
  if (nearR && nearB) return 'se';
  if (nearL) return 'w';
  if (nearR) return 'e';
  if (nearT) return 'n';
  if (nearB) return 's';
  return null;
}
function cropCursorFor(h) {
  if (h === 'nw' || h === 'se') return 'nwse-resize';
  if (h === 'ne' || h === 'sw') return 'nesw-resize';
  if (h === 'n' || h === 's') return 'ns-resize';
  if (h === 'e' || h === 'w') return 'ew-resize';
  return '';
}
// つまみドラッグでのサイズ変更後を計算する。比率固定あり（比率維持・4:3・3:2・16:9）ならその縦横比を保つ。
// handle: 動かす辺・角、o: 元枠、dx/dy: 画像ピクセルでの移動量。
function cropResizeTo(handle, o, dx, dy) {
  const W = edCanvas.width, H = edCanvas.height, MIN = 2;
  const a = edCropAspect();
  const keep = a !== null;
  let x = o.x, y = o.y, w = o.w, h = o.h;
  const clampFree = () => {
    w = Math.max(MIN, w); h = Math.max(MIN, h);
    x = Math.max(0, Math.min(W - w, x)); y = Math.max(0, Math.min(H - h, y));
    w = Math.min(w, W - x); h = Math.min(h, H - y);
  };
  if (!keep) {
    if (handle.indexOf('e') >= 0) { x = o.x; w = o.w + dx; }
    if (handle.indexOf('w') >= 0) { x = o.x + dx; w = o.w - dx; }
    if (handle.indexOf('s') >= 0) { y = o.y; h = o.h + dy; }
    if (handle.indexOf('n') >= 0) { y = o.y + dy; h = o.h - dy; }
    w = Math.max(MIN, w); h = Math.max(MIN, h);
    // 動かした辺だけを画像内に収め、固定辺は動かさない
    if (handle.indexOf('w') >= 0 && x < 0) { w += x; x = 0; w = Math.max(MIN, w); }
    if (handle.indexOf('n') >= 0 && y < 0) { h += y; y = 0; h = Math.max(MIN, h); }
    if (handle.indexOf('e') >= 0 && x + w > W) w = Math.max(MIN, W - x);
    if (handle.indexOf('s') >= 0 && y + h > H) h = Math.max(MIN, H - y);
    clampFree();
    return { x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h) };
  }
  // 比率維持: 角は優勢方向の移動量を採用し、対角を固定する。
  // 辺は幅/高さ方向に連動させ、直交方向は中央寄せで収める。
  if (handle === 'se' || handle === 'nw' || handle === 'ne' || handle === 'sw') {
    const east = handle.indexOf('e') >= 0, south = handle.indexOf('s') >= 0;
    const wDx = east ? o.w + dx : o.w - dx;
    const hDy = south ? o.h + dy : o.h - dy;
    const wFromH = hDy * a;
    let wT, hT;
    if (Math.abs(dx) >= Math.abs(dy)) { wT = wDx; hT = wT / a; }
    else { hT = hDy; wT = hT * a; }
    wT = Math.max(MIN, Math.max(MIN * a, wT)); hT = wT / a;
    if (handle === 'se') {
      let maxW = W - o.x, maxH = H - o.y;
      let ww = Math.min(wT, maxW); if (ww / a > maxH) ww = maxH * a;
      w = ww; h = ww / a; x = o.x; y = o.y;
    } else if (handle === 'nw') {
      let maxW = o.x + o.w, maxH = o.y + o.h;
      let ww = Math.min(wT, maxW); if (ww / a > maxH) ww = maxH * a;
      w = ww; h = ww / a; x = maxW - w; y = maxH - h;
    } else if (handle === 'ne') {
      let maxW = W - o.x, maxH = o.y + o.h;
      let ww = Math.min(wT, maxW); if (ww / a > maxH) ww = maxH * a;
      w = ww; h = ww / a; x = o.x; y = (o.y + o.h) - h;
    } else {
      let maxW = o.x + o.w, maxH = H - o.y;
      let ww = Math.min(wT, maxW); if (ww / a > maxH) ww = maxH * a;
      w = ww; h = ww / a; x = (o.x + o.w) - w; y = o.y;
    }
  } else if (handle === 'e' || handle === 'w') {
    const wT = handle === 'e' ? o.w + dx : o.w - dx;
    const maxW = handle === 'e' ? W - o.x : o.x + o.w;
    let ww = Math.min(Math.max(MIN, Math.max(MIN * a, wT)), maxW);
    let hh = ww / a;
    if (hh > H) { hh = H; ww = hh * a; if (ww > maxW) { ww = maxW; hh = ww / a; } }
    const cy = o.y + o.h / 2;
    let yy = cy - hh / 2;
    yy = Math.max(0, Math.min(H - hh, yy));
    w = ww; h = hh; y = yy;
    x = handle === 'e' ? o.x : (o.x + o.w) - w;
  } else {
    const hT = handle === 's' ? o.h + dy : o.h - dy;
    const maxH = handle === 's' ? H - o.y : o.y + o.h;
    let hh = Math.min(Math.max(MIN, hT), maxH);
    let ww = hh * a;
    if (ww > W) { ww = W; hh = ww / a; }
    const cx = o.x + o.w / 2;
    w = ww; h = hh; x = Math.max(0, Math.min(W - ww, cx - ww / 2));
    y = handle === 's' ? o.y : (o.y + o.h) - h;
  }
  w = Math.max(MIN, w); h = Math.max(MIN, h);
  x = Math.max(0, Math.min(W - w, x)); y = Math.max(0, Math.min(H - h, y));
  w = Math.min(w, W - x); h = Math.min(h, H - y);
  return { x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h) };
}
// トリミング選択中は枠辺ホバーでサイズ変更・枠内ホバーでつまむカーソルにする
function updateCropCursor(pt) {
  if (ed.tool !== 'crop') return;
  if (ed.cropResize) { edCanvas.style.cursor = cropCursorFor(ed.cropResize.handle); return; }
  if (ed.cropMove) { edCanvas.style.cursor = 'grabbing'; return; }
  if (ed.cropDrag) { edCanvas.style.cursor = 'crosshair'; return; }
  if (pt && ed.cropRect) {
    const h = cropHandleAt(pt);
    if (h) { edCanvas.style.cursor = cropCursorFor(h); return; }
    if (cropHitTest(pt)) { edCanvas.style.cursor = 'grab'; return; }
  }
  edCanvas.style.cursor = '';
}
document.getElementById('ed-crop-apply').onclick = () => {
  const r = ed.cropRect;
  if (!r || r.w < 2 || r.h < 2) { alert('範囲を選択してください'); return; }
  edPushHistory();
  const c = document.createElement('canvas');
  c.width = r.w; c.height = r.h;
  c.getContext('2d').drawImage(edCanvas, r.x, r.y, r.w, r.h, 0, 0, r.w, r.h);
  edCanvas.width = r.w; edCanvas.height = r.h;
  edCtx.drawImage(c, 0, 0);
  ed.cropRect = null; ed.cropMove = null; ed.cropResize = null; edCropBox.style.display = 'none';
  edCanvas.style.cursor = '';
  edAdjustReset();
  ed.dirty = true; updateResizeInfo();
};
document.getElementById('ed-crop-clear').onclick = () => {
  ed.cropDrag = null; ed.cropRect = null; ed.cropMove = null; ed.cropResize = null;
  edCropBox.style.display = 'none'; edCanvas.style.cursor = '';
};

// ---------------- mosaic / blur brush ----------------
// モザイクは画像原点に固定したグリッドで区切り、1ストローク中に塗った
// ブロックは再計算しない。ドラッグで重ね塗りしても、既にモザイク化された
// 画素をさらに平均化しないため、ブロック状が保たれる（ぼかし状にならない）。
function paintMosaic(cx, cy, radius, block) {
  const B = Math.max(1, Math.round(block));
  if (!ed.mosaicDone) ed.mosaicDone = new Set();
  // 作業範囲はブロック境界に合わせる（中途半端な塗りを残さない）
  const x0 = Math.max(0, Math.floor((cx - radius) / B) * B);
  const y0 = Math.max(0, Math.floor((cy - radius) / B) * B);
  const x1 = Math.min(edCanvas.width, Math.ceil((cx + radius) / B) * B);
  const y1 = Math.min(edCanvas.height, Math.ceil((cy + radius) / B) * B);
  const W = x1 - x0, H = y1 - y0;
  if (W <= 0 || H <= 0) return;
  const img = edCtx.getImageData(x0, y0, W, H);
  const d = img.data;
  const fills = [];
  const gx0 = x0 / B, gy0 = y0 / B;
  const gx1 = Math.floor((x1 - 1) / B), gy1 = Math.floor((y1 - 1) / B);
  for (let gy = gy0; gy <= gy1; gy++) {
    for (let gx = gx0; gx <= gx1; gx++) {
      const key = gx + ',' + gy;
      if (ed.mosaicDone.has(key)) continue;
      const bcx = gx * B + B / 2, bcy = gy * B + B / 2;
      const dx = bcx - cx, dy = bcy - cy;
      if (dx * dx + dy * dy > radius * radius) continue;
      const px0 = gx * B, py0 = gy * B;
      const px1 = Math.min(px0 + B, x1), py1 = Math.min(py0 + B, y1);
      let r = 0, g = 0, b = 0, a = 0, n = 0;
      for (let y = py0; y < py1; y++) {
        const row = (y - y0) * W;
        for (let x = px0; x < px1; x++) {
          const i = (row + (x - x0)) * 4;
          r += d[i]; g += d[i + 1]; b += d[i + 2]; a += d[i + 3]; n++;
        }
      }
      if (!n) continue;
      ed.mosaicDone.add(key);
      fills.push({ x: px0, y: py0, w: px1 - px0, h: py1 - py0,
                   c: `rgba(${Math.round(r / n)},${Math.round(g / n)},${Math.round(b / n)},${(a / n / 255).toFixed(3)})` });
    }
  }
  for (const f of fills) {
    edCtx.fillStyle = f.c;
    edCtx.fillRect(f.x, f.y, f.w, f.h);
  }
}
function paintBlur(cx, cy, radius, rad) {
  const x0 = Math.max(0, Math.floor(cx - radius - rad)), y0 = Math.max(0, Math.floor(cy - radius - rad));
  const x1 = Math.min(edCanvas.width, Math.ceil(cx + radius + rad)), y1 = Math.min(edCanvas.height, Math.ceil(cy + radius + rad));
  const W = x1 - x0, H = y1 - y0;
  if (W <= 0 || H <= 0) return;
  const src = edCtx.getImageData(x0, y0, W, H);
  const w = W, h = H, win = rad * 2 + 1;
  const sp = new Uint8ClampedArray(src.data);
  const tmp = new Float32Array(w * h * 4);
  for (let y = 0; y < h; y++) {  // 水平パス
    let r = 0, g = 0, b = 0, a = 0;
    for (let x = -rad; x <= rad; x++) {
      const i = (y * w + Math.min(w - 1, Math.max(0, x))) * 4;
      r += sp[i]; g += sp[i + 1]; b += sp[i + 2]; a += sp[i + 3];
    }
    for (let x = 0; x < w; x++) {
      const o = (y * w + x) * 4;
      tmp[o] = r / win; tmp[o + 1] = g / win; tmp[o + 2] = b / win; tmp[o + 3] = a / win;
      const io = (y * w + Math.min(w - 1, Math.max(0, x - rad))) * 4;
      const ia = (y * w + Math.min(w - 1, Math.max(0, x + rad + 1))) * 4;
      r += sp[ia] - sp[io]; g += sp[ia + 1] - sp[io + 1];
      b += sp[ia + 2] - sp[io + 2]; a += sp[ia + 3] - sp[io + 3];
    }
  }
  const out = src.data;
  for (let x = 0; x < w; x++) {  // 垂直パス（円内のみ書き戻し）
    let r = 0, g = 0, b = 0, a = 0;
    for (let y = -rad; y <= rad; y++) {
      const i = (Math.min(h - 1, Math.max(0, y)) * w + x) * 4;
      r += tmp[i]; g += tmp[i + 1]; b += tmp[i + 2]; a += tmp[i + 3];
    }
    for (let y = 0; y < h; y++) {
      const dx = x0 + x - cx, dy = y0 + y - cy;
      if (dx * dx + dy * dy <= radius * radius) {
        const o = (y * w + x) * 4;
        out[o] = r / win; out[o + 1] = g / win; out[o + 2] = b / win; out[o + 3] = a / win;
      }
      const io = (Math.min(h - 1, Math.max(0, y - rad)) * w + x) * 4;
      const ia = (Math.min(h - 1, Math.max(0, y + rad + 1)) * w + x) * 4;
      r += tmp[ia] - tmp[io]; g += tmp[ia + 1] - tmp[io + 1];
      b += tmp[ia + 2] - tmp[io + 2]; a += tmp[ia + 3] - tmp[io + 3];
    }
  }
  edCtx.putImageData(src, x0, y0);
}
function paintStroke(x0, y0, x1, y1) {
  const isM = ed.tool === 'mosaic';
  const sizeIdx = parseInt(document.getElementById(isM ? 'ed-mosaic-size' : 'ed-blur-size').value, 10) - 1;
  const strIdx = parseInt(document.getElementById(isM ? 'ed-mosaic-strength' : 'ed-blur-strength').value, 10) - 1;
  const radius = ed.brushSizes[sizeIdx] / 2;
  const dist = Math.hypot(x1 - x0, y1 - y0);
  const steps = Math.max(1, Math.ceil(dist / Math.max(2, radius / 3)));
  for (let i = 0; i <= steps; i++) {
    const x = x0 + (x1 - x0) * i / steps, y = y0 + (y1 - y0) * i / steps;
    if (isM) paintMosaic(x, y, radius, ed.mosaicBlocks[strIdx]);
    else paintBlur(x, y, radius, ed.blurRadii[strIdx]);
  }
  ed.dirty = true;
}
edCanvas.addEventListener('pointerdown', e => {
  if (!ed.tool) return;
  e.preventDefault();
  try { edCanvas.setPointerCapture(e.pointerId); } catch (err) { /* noop */ }
  const pt = edPos(e);
  if (ed.tool === 'hand') {
    // 手のひら: スクロール位置をつまんで表示場所を移動する（拡大時の見たい場所へ）
    ed.pan = { x: e.clientX, y: e.clientY,
      l: edWrap.scrollLeft, t: edWrap.scrollTop };
    edCanvas.style.cursor = 'grabbing';
    return;
  }
  if (ed.tool === 'crop') {
    // 選択済み枠の辺・角をつまんだらサイズ変更、内側なら移動、枠外は新規選択。
    if (!ed.cropDrag && !ed.cropMove && !ed.cropResize && ed.cropRect) {
      const h = cropHandleAt(pt);
      if (h) {
        ed.cropResize = { handle: h, sx: pt.x, sy: pt.y,
          ox: ed.cropRect.x, oy: ed.cropRect.y, w: ed.cropRect.w, h: ed.cropRect.h };
        edCanvas.style.cursor = cropCursorFor(h);
        return;
      }
      if (cropHitTest(pt)) {
        ed.cropMove = { sx: pt.x, sy: pt.y,
          ox: ed.cropRect.x, oy: ed.cropRect.y, w: ed.cropRect.w, h: ed.cropRect.h };
        edCanvas.style.cursor = 'grabbing';
        return;
      }
    }
    ed.cropMove = null; ed.cropResize = null;
    ed.cropDrag = { x0: pt.x, y0: pt.y, x1: pt.x, y1: pt.y };
    drawCropBox();
    updateCropCursor(pt);
  } else if (ed.tool === 'mosaic' || ed.tool === 'blur') {
    edPushHistory();
    ed.painting = true; ed.lastPt = pt;
    ed.mosaicDone = new Set(); // この1ストロークで塗ったモザイク枡の記録
    paintStroke(pt.x, pt.y, pt.x, pt.y);
  } else if (ed.tool === 'rect' || ed.tool === 'arrow' || ed.tool === 'pen') {
    edPushHistory();
    ed.dragSnap = snapEdCanvas();
    ed.shapeDrag = ed.tool === 'pen'
      ? { pts: [{ x: pt.x, y: pt.y }] }
      : { x0: pt.x, y0: pt.y, x1: pt.x, y1: pt.y };
  }
});

// ---------------- rect / arrow / pen shape ----------------
// ドラッグ中はスナップショットに戻してから図形を描く（プレビュー）。
// 指を離したときに確定する。小さすぎるドラッグは無効として履歴も戻す。
function edLineWidth() {
  const id = ed.tool === 'arrow' ? 'ed-arrow-width'
    : ed.tool === 'pen' ? 'ed-pen-width' : 'ed-rect-width';
  const el = document.getElementById(id);
  const idx = Math.max(0, Math.min(4, (parseInt(el && el.value, 10) || 3) - 1));
  return ed.lineWidths[idx];
}
function snapEdCanvas() {
  const c = document.createElement('canvas');
  c.width = edCanvas.width; c.height = edCanvas.height;
  c.getContext('2d').drawImage(edCanvas, 0, 0);
  return c;
}
function cancelShape(restore) {
  if (restore && ed.shapeDrag && ed.dragSnap) {
    edCtx.drawImage(ed.dragSnap, 0, 0);
    ed.history.pop(); updateUndoButton();
  }
  ed.shapeDrag = null; ed.dragSnap = null;
}
function strokeRoundRectPath(g, x, y, w, h, r) {
  g.beginPath();
  g.moveTo(x + r, y);
  g.lineTo(x + w - r, y);
  g.arcTo(x + w, y, x + w, y + r, r);
  g.lineTo(x + w, y + h - r);
  g.arcTo(x + w, y + h, x + w - r, y + h, r);
  g.lineTo(x + r, y + h);
  g.arcTo(x, y + h, x, y + h - r, r);
  g.lineTo(x, y + r);
  g.arcTo(x, y, x + r, y, r);
  g.closePath();
}
function drawArrowShape(g, x0, y0, x1, y1, lw) {
  const dx = x1 - x0, dy = y1 - y0;
  const len = Math.hypot(dx, dy);
  if (len < 5) return false;
  const ux = dx / len, uy = dy / len;
  const headLen = Math.max(lw * 3.5, 10), headW = Math.max(lw * 2.5, 8);
  const bx = x1 - ux * headLen, by = y1 - uy * headLen;
  g.strokeStyle = '#ff0000'; g.fillStyle = '#ff0000';
  g.lineWidth = lw; g.lineCap = 'round'; g.lineJoin = 'round';
  g.beginPath();
  g.moveTo(x0, y0); g.lineTo(bx, by);
  g.stroke();
  const px = -uy, py = ux;
  g.beginPath();
  g.moveTo(x1, y1);
  g.lineTo(bx + px * headW / 2, by + py * headW / 2);
  g.lineTo(bx - px * headW / 2, by - py * headW / 2);
  g.closePath();
  g.fill();
  return true;
}
function drawPenShape(g, s, lw) {
  const pts = s && s.pts;
  if (!pts || pts.length < 1) return false;
  let len = 0;
  for (let i = 1; i < pts.length; i++) len += Math.hypot(pts[i].x - pts[i - 1].x, pts[i].y - pts[i - 1].y);
  if (len < 5) return false;
  g.strokeStyle = '#ff0000';
  g.lineWidth = lw; g.lineCap = 'round'; g.lineJoin = 'round';
  g.beginPath();
  g.moveTo(pts[0].x, pts[0].y);
  for (let i = 1; i < pts.length; i++) g.lineTo(pts[i].x, pts[i].y);
  g.stroke();
  return true;
}
function drawShape(g, s) {
  const lw = edLineWidth();
  if (ed.tool === 'pen') return drawPenShape(g, s, lw);
  if (ed.tool === 'rect') {
    const x = Math.min(s.x0, s.x1), y = Math.min(s.y0, s.y1);
    const w = Math.abs(s.x1 - s.x0), h = Math.abs(s.y1 - s.y0);
    if (w < 4 || h < 4) return false;
    g.strokeStyle = '#ff0000';
    g.lineWidth = lw; g.lineJoin = 'round';
    strokeRoundRectPath(g, x, y, w, h, Math.max(2, Math.min(w, h) * 0.12));
    g.stroke();
    return true;
  }
  return drawArrowShape(g, s.x0, s.y0, s.x1, s.y1, lw);
}
function previewShape() {
  const s = ed.shapeDrag;
  if (!s || !ed.dragSnap) return;
  edCtx.drawImage(ed.dragSnap, 0, 0);
  drawShape(edCtx, s);
}
edCanvas.addEventListener('pointermove', e => {
  if (!ed.tool) return;
  const pt = edPos(e);
  if (ed.tool === 'hand' && ed.pan) {
    edWrap.scrollLeft = ed.pan.l - (e.clientX - ed.pan.x);
    edWrap.scrollTop = ed.pan.t - (e.clientY - ed.pan.y);
  } else if (ed.tool === 'crop' && ed.cropResize) {
    const rs = ed.cropResize;
    ed.cropRect = cropResizeTo(rs.handle,
      { x: rs.ox, y: rs.oy, w: rs.w, h: rs.h }, pt.x - rs.sx, pt.y - rs.sy);
    placeCropBox(ed.cropRect);
    edCanvas.style.cursor = cropCursorFor(rs.handle);
  } else if (ed.tool === 'crop' && ed.cropMove) {
    const m = ed.cropMove;
    const nx = Math.max(0, Math.min(edCanvas.width - m.w, Math.round(m.ox + (pt.x - m.sx))));
    const ny = Math.max(0, Math.min(edCanvas.height - m.h, Math.round(m.oy + (pt.y - m.sy))));
    ed.cropRect = { x: nx, y: ny, w: m.w, h: m.h };
    placeCropBox(ed.cropRect);
    edCanvas.style.cursor = 'grabbing';
  } else if (ed.tool === 'crop' && ed.cropDrag) {
    ed.cropDrag.x1 = pt.x; ed.cropDrag.y1 = pt.y;
    drawCropBox();
  } else if (ed.tool === 'crop') {
    updateCropCursor(pt);
  } else if (ed.painting && ed.lastPt && (ed.tool === 'mosaic' || ed.tool === 'blur')) {
    paintStroke(ed.lastPt.x, ed.lastPt.y, pt.x, pt.y);
    ed.lastPt = pt;
  } else if (ed.shapeDrag && (ed.tool === 'rect' || ed.tool === 'arrow')) {
    ed.shapeDrag.x1 = pt.x; ed.shapeDrag.y1 = pt.y;
    previewShape();
  } else if (ed.shapeDrag && ed.tool === 'pen') {
    const pts = ed.shapeDrag.pts;
    const last = pts[pts.length - 1];
    // 近すぎる点は間引く（履歴・描画の肥大化防止）
    if (Math.hypot(pt.x - last.x, pt.y - last.y) >= 2) {
      pts.push({ x: pt.x, y: pt.y });
      previewShape();
    }
  }
});
edCanvas.addEventListener('pointerup', (e) => {
  if (ed.shapeDrag && ed.dragSnap) {
    edCtx.drawImage(ed.dragSnap, 0, 0);
    if (drawShape(edCtx, ed.shapeDrag)) ed.dirty = true;
    else { ed.history.pop(); updateUndoButton(); }
    ed.shapeDrag = null; ed.dragSnap = null;
  }
  if (ed.pan) {
    ed.pan = null;
    if (ed.tool === 'hand') edCanvas.style.cursor = 'grab';
  }
  if (ed.cropResize) {
    ed.cropResize = null;
    try { updateCropCursor(edPos(e)); } catch (err) { edCanvas.style.cursor = ''; }
  } else if (ed.cropMove) {
    ed.cropMove = null;
    try { updateCropCursor(edPos(e)); } catch (err) { edCanvas.style.cursor = ''; }
  }
  ed.cropDrag = null; ed.painting = false; ed.lastPt = null; ed.mosaicDone = null;
});
edCanvas.addEventListener('pointercancel', () => {
  cancelShape(true);
  ed.cropDrag = null; ed.cropMove = null; ed.cropResize = null; ed.pan = null;
  if (ed.tool === 'hand') edCanvas.style.cursor = 'grab';
  ed.painting = false; ed.lastPt = null; ed.mosaicDone = null;
});

// ---------------- resize ----------------
function updateResizeInfo() {
  document.getElementById('ed-rs-cur').textContent = `現在: ${edCanvas.width}×${edCanvas.height}`;
  // 画像サイズが変わる操作（開く・回転・切抜き・リサイズ・1つ戻す）は
  // 全てここを通るので、表示ズームも fit に戻す。
  resetEdZoom();
  updateBrushCursor();
}
document.querySelectorAll('#ed-panel-resize [data-w]').forEach(b => {
  b.onclick = () => { document.getElementById('ed-rs-w').value = b.dataset.w; };
});
document.getElementById('ed-rs-swap').onclick = () => {
  const wEl = document.getElementById('ed-rs-w');
  const hEl = document.getElementById('ed-rs-h');
  const tmp = wEl.value;
  wEl.value = hEl.value;
  hEl.value = tmp;
};
document.getElementById('ed-rs-apply').onclick = () => {
  const L = parseInt(document.getElementById('ed-rs-long').value, 10) || 0;
  const W = parseInt(document.getElementById('ed-rs-w').value, 10) || 0;
  const H = parseInt(document.getElementById('ed-rs-h').value, 10) || 0;
  const cw = edCanvas.width, ch = edCanvas.height;
  let tw = 0, th = 0;
  if (L > 0) { const s = L / Math.max(cw, ch); tw = Math.round(cw * s); th = Math.round(ch * s); }
  else if (W > 0) { const s = W / cw; tw = W; th = Math.round(ch * s); }
  else if (H > 0) { const s = H / ch; th = H; tw = Math.round(cw * s); }
  else { alert('サイズを入力してください'); return; }
  tw = Math.max(1, Math.min(8192, tw)); th = Math.max(1, Math.min(8192, th));
  if (tw === cw && th === ch) return;
  edPushHistory();
  const c = document.createElement('canvas');
  c.width = tw; c.height = th;
  const g = c.getContext('2d');
  g.imageSmoothingQuality = 'high';
  g.drawImage(edCanvas, 0, 0, tw, th);
  edCanvas.width = tw; edCanvas.height = th;
  edCtx.imageSmoothingQuality = 'high';
  edCtx.drawImage(c, 0, 0);
  edAdjustReset();
  ed.dirty = true; updateResizeInfo();
};

// ---------------- editor save ----------------
// 元画像の拡張子から保存形式を決める（canvas が書き出せるものだけ元形式を維持）。
// png→PNG、webp→WebP、jpg/jpeg→JPEG、それ以外（gif/bmp/tiff/heic等）はJPEG。
function edSaveFormat() {
  const n = String(ed.filename || ed.path || '').toLowerCase();
  if (n.endsWith('.png')) return { mime: 'image/png', ext: '.png' };
  if (n.endsWith('.webp')) return { mime: 'image/webp', ext: '.webp' };
  return { mime: 'image/jpeg', ext: '.jpg' };
}
function edEncode() {
  flushEdPreview();
  // 希望形式→PNG→JPEG の順に試す（ブラウザが WebP 書き出し不可の場合等に備える）。
  // 実際に出力できた形式を { blob, mime, ext } で返す。
  const want = edSaveFormat().mime;
  const cands = [want, 'image/png', 'image/jpeg'].filter((v, i, a) => a.indexOf(v) === i);
  const extOf = mime => mime === 'image/png' ? '.png' : (mime === 'image/webp' ? '.webp' : '.jpg');
  return new Promise((res, rej) => {
    const tryNext = k => {
      if (k >= cands.length) { rej(new Error('encode failed')); return; }
      const mime = cands[k];
      try {
        edCanvas.toBlob(
          b => { if (b) res({ blob: b, mime, ext: extOf(mime) }); else tryNext(k + 1); },
          mime, mime === 'image/png' ? undefined : 0.92);
      } catch (err) { tryNext(k + 1); }
    };
    tryNext(0);
  });
}
function edStem() {
  const n = ed.filename || 'edit';
  const i = n.lastIndexOf('.');
  return i > 0 ? n.slice(0, i) : n;
}
// 編集結果（Blob）を selfphoto に保存する共通処理。
// 上書き保存 / 別名保存 / 編集フォルダに保存 の 3 程式を
// 編集保存バーとぼかしサービス（faceblur / bgblur）から共用する。
// 成功時は編集画面・拡大画面を閉じて一覧を更新する。戻り値は成否。
async function edSaveBlob(mode, blob, mime) {
  const extOf = mime => mime === 'image/png' ? '.png' : (mime === 'image/webp' ? '.webp' : '.jpg');
  const ext = extOf(mime);
  if (mode === 'overwrite') {
    if (!confirm(`「${ed.filename}」に上書き保存しますか？（元に戻せません）`)) return false;
  }
  const name = edStem() + '_edit' + ext;
  let url, fd, j = null;
  if (mode === 'library') {
    url = '/api/edit-save';
    fd = new FormData();
    fd.append('name', name);
    fd.append('src', ed.path);
    fd.append('file', blob, name);
  } else if (mode === 'saveas') {
    // 元画像と同じフォルダに別名保存する（撮影日時は EXIF で引き継がれるため
    // 並び順は変わらない）。edit/ が元なら編集フォルダに保存される。
    url = '/api/edit-saveas';
    fd = new FormData();
    fd.append('path', ed.path);
    fd.append('name', name);
    fd.append('file', blob, name);
  } else {
    url = '/api/edit-overwrite';
    fd = new FormData();
    fd.append('path', ed.path);
    fd.append('file', blob, 'edit' + ext);
  }
  try {
    const r = await fetch(url, { method: 'POST', body: fd });
    j = await r.json();
  } catch (err) {
    alert('保存に失敗しました（通信エラー）');
    return false;
  }
  if (!j || !j.ok) {
    alert('保存に失敗しました: ' + ((j && j.error) || 'unknown error'));
    return false;
  }
  closeEditor(true);
  document.getElementById('lb-close').click();
  if (mode === 'library' || (j.path && j.path.startsWith('edit/'))) setView('edits');
  else reload();
  return true;
}document.getElementById('ed-overwrite').onclick = async () => {
  const out = await edEncode().catch(() => null);
  if (!out) { alert('画像の書き出しに失敗しました'); return; }
  edSaveBlob('overwrite', out.blob, out.mime);
};
document.getElementById('ed-saveas').onclick = async () => {
  const out = await edEncode().catch(() => null);
  if (!out) { alert('画像の書き出しに失敗しました'); return; }
  edSaveBlob('saveas', out.blob, out.mime);
};
document.getElementById('ed-tolibrary').onclick = async () => {
  const out = await edEncode().catch(() => null);
  if (!out) { alert('画像の書き出しに失敗しました'); return; }
  edSaveBlob('library', out.blob, out.mime);
};

// ---------------- ぼかしサービス連携 (faceblur / bgblur) ----------------
// 「顔ぼかし」/「背景ぼかし」で同じコンテナのぼかしサービスを iframe で開く。
//   - 画像は iframe ロード後に postMessage で渡す（embed=selfphoto モード）。
//   - サービス側の保存ボタン（上書き保存 / 別名保存 / 編集フォルダに保存）は
//     postMessage {type:'selfphoto-save'} で結果 Blob を返すのでそれを保存する。
//   - 未導入なら確認 → /api/blur-install で導入（進行状況を表示）して開く。
const edBlurOv = document.getElementById('blur-ov');
const edBlurFrame = document.getElementById('blur-frame');
const edBlurMsg = document.getElementById('blur-msg');
const edBlurTitle = document.getElementById('blur-title');
const ED_BLUR_SERVICES = {
  faceblur: { label: '顔ぼかし', port: 3370 },
  bgblur: { label: '背景ぼかし', port: 3371 },
};
let edBlurBlob = null;   // iframe に渡す待ち画像（Blob）
let edBlurSent = false;  // postMessage 送信済みフラグ
let edBlurSvc = null;    // 表示中のサービス名

function edBlurHide() {
  edBlurOv.classList.remove('on');
  edBlurFrame.src = 'about:blank';
  edBlurMsg.classList.remove('on');
  edBlurBlob = null; edBlurSent = false; edBlurSvc = null;
}
document.getElementById('blur-back').onclick = () => edBlurHide();

async function edBlurOpen(svc) {
  flushEdPreview();
  const meta = ED_BLUR_SERVICES[svc];
  let j = null;
  try {
    const r = await fetch('/api/blur-service?name=' + svc);
    j = await r.json();
  } catch (err) { /* 後で判定 */ }
  if (!j || !j.ok) { alert('状態を取得できませんでした'); return; }
  edBlurSvc = svc;
  edBlurMsg.classList.remove('on');
  edBlurOv.classList.add('on');
  if (!j.installed || !j.running) {
    // 未導入 or 停止中 → 導入（install.sh は再実行で起動する）するか確認
    if (!confirm(`${meta.label}（${svc}）はこのコンテナにインストールされていません（または停止中）。インストールしますか？\n` +
                 'Git clone + インストールスクリプトの実行で、初回は数分かかります。')) {
      edBlurHide();
      return;
    }
    await edBlurInstall(svc);
    if (!(await edBlurWaitHealthy(svc, 60))) {
      edBlurMsg.classList.add('on');
      edBlurMsg.textContent = `${meta.label}（${svc}）の起動を確認できませんでした。\n「編集に戻る」で戻ってください。`;
      return;
    }
  }
  edBlurMsg.classList.remove('on');
  // 現在のキャンバス（編集結果）を送る Blob として保持
  const out = await edEncode().catch(() => null);
  edBlurBlob = out;
  edBlurSent = false;
  edBlurFrame.src = `/blur/${svc}/?embed=selfphoto&t=${Date.now()}`;
}
document.getElementById('ed-faceblur').onclick = () => edBlurOpen('faceblur');
document.getElementById('ed-bgblur').onclick = () => edBlurOpen('bgblur');

async function edBlurInstall(svc) {
  const label = ED_BLUR_SERVICES[svc].label;
  edBlurMsg.classList.add('on');
  edBlurMsg.textContent = `${label}（${svc}）をインストールしています…`;
  let started = false;
  try {
    const r = await fetch('/api/blur-install', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: svc }),
    });
    const j = await r.json();
    started = !!(j && j.ok) || (j && j.already);
    if (j && j.error) started = false;
  } catch (err) { started = false; }
  if (!started) {
    edBlurMsg.textContent = 'インストールを開始できませんでした';
    return;
  }
  // 進行状況を 2 秒ごとに表示し、done / error / idle で抜ける
  for (;;) {
    await new Promise(res => setTimeout(res, 2000));
    let j = null;
    try {
      const r = await fetch('/api/blur-install-status?name=' + svc);
      j = await r.json();
    } catch (err) { continue; }
    if (!j || !j.ok) continue;
    const lines = (j.log || []).slice(-12).join('\n');
    edBlurMsg.textContent = (j.state === 'running' ? '導入中…\n\n' : j.state + '\n\n') + lines;
    edBlurMsg.scrollTop = edBlurMsg.scrollHeight;
    if (j.state === 'done' || j.state === 'error' || j.state === 'idle') break;
  }
}

async function edBlurWaitHealthy(svc, timeoutSec) {
  const limit = Date.now() + timeoutSec * 1000;
  for (;;) {
    try {
      const r = await fetch('/api/blur-service?name=' + svc);
      const j = await r.json();
      if (j && j.ok && j.running) return true;
      if (j && j.install && j.install.state === 'error') return false;
    } catch (err) { /* リトライ */ }
    if (Date.now() > limit) return false;
    await new Promise(res => setTimeout(res, 1500));
  }
}

// iframe 側 (faceblur/bgblur) からの通知
window.addEventListener('message', async ev => {
  const d = ev.data || {};
  if (d.type === 'selfphoto-ready') {
    // iframe の準備ができたら編集キャンバスの画像を送る（load 時の送信と二重防止）
    edBlurSendBlob();
  } else if (d.type === 'selfphoto-save') {
    if (!edBlurSvc || !d.blob) return;
    const ok = await edSaveBlob(d.mode, d.blob, d.mime || 'image/png');
    if (ok) edBlurHide();
  }
});
function edBlurSendBlob() {
  if (edBlurSent || !edBlurBlob) return;
  edBlurSent = true;
  edBlurFrame.contentWindow.postMessage({
    type: 'selfphoto-load',
    blob: edBlurBlob.blob,
    mime: edBlurBlob.mime,
    name: (edStem() + edBlurBlob.ext),
  }, '*');
}
edBlurFrame.addEventListener('load', () => {
  // ready 通知は iframe 内アプリの起動後なので、load 時点でも一度送る。
  // 二重送信は edBlurSent で抑止し、側の準備ができていない場合は ready でもう一度。
  setTimeout(edBlurSendBlob, 300);
});

// infinite scroll は上の scroll ハンドラに統合

// ---------------- upload (file picker + drag & drop) ----------------
const fileInput = document.getElementById('file-input');
const dropzone = document.getElementById('dropzone');
// 旧 #up-bar は残置（互換用）。表示は Immich 風の #up-manager が担う。
// ファイル選択はサイドバーと右上の「アップロード」ボタンが開く。
fileInput.addEventListener('change', () => { uploadFiles([...fileInput.files]); fileInput.value = ''; });

// 右上のカメラボタン。iPhone では capture 属性でカメラが直接開き、
// 撮った写真がそのままアップロードされてライブラリに入る。
// PC では通常のファイル選択になる。
const cameraInput = document.getElementById('camera-input');
document.getElementById('upload-btn').onclick = () => fileInput.click();
document.getElementById('camera-btn').onclick = () => cameraInput.click();
cameraInput.addEventListener('change', () => {
  const files = [...cameraInput.files].map(f => {
    // iPhone の撮影ファイル名は image.jpg 等で重なりやすいので日時名に変える
    const d = new Date(f.lastModified || Date.now());
    const p = n => String(n).padStart(2, '0');
    const ext = (f.name.match(/\.[^.]+$/) || ['.jpg'])[0].toLowerCase();
    const name = `IMG_${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}${ext}`;
    return new File([f], name, { type: f.type, lastModified: f.lastModified });
  });
  if (files.length) uploadFiles(files);
  cameraInput.value = '';
});

let dragDepth = 0;
window.addEventListener('dragenter', e => {
  e.preventDefault();
  if (++dragDepth === 1) dropzone.classList.add('on');
});
window.addEventListener('dragover', e => e.preventDefault());
window.addEventListener('dragleave', e => {
  e.preventDefault();
  if (--dragDepth <= 0) { dragDepth = 0; dropzone.classList.remove('on'); }
});
window.addEventListener('drop', e => {
  e.preventDefault();
  dragDepth = 0; dropzone.classList.remove('on');
  if (!e.dataTransfer) return;
  const files = [];
  const walk = entry => {
    if (!entry) return;
    if (entry.isFile) {
      entry.file(f => files.push(f));
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      const readBatch = () => reader.readEntries(entries => {
        if (entries.length) { entries.forEach(walk); readBatch(); }
      });
      readBatch();
    }
  };
  const items = [...(e.dataTransfer.items || [])];
  if (items.length && items[0].webkitGetAsEntry) {
    items.forEach(it => walk(it.webkitGetAsEntry()));
    // entry.file() は非同期なので少し待ってから送る
    setTimeout(() => uploadFiles(files), 300);
  } else {
    uploadFiles([...e.dataTransfer.files]);
  }
});

const UPM_PARALLEL = 3;
const upm = { items: [], running: false, cancelled: false, active: 0,
  startedAt: 0, lastT: 0, lastSent: 0, speed: 0 };
const upmBox = document.getElementById('up-manager');
const upmList = document.getElementById('upm-list');
const upmFill = document.getElementById('upm-fill');
const upmTrack = document.getElementById('upm-track');
const upmSummary = document.getElementById('upm-summary');
const upmCount = document.getElementById('upm-count');
const upmTitle = document.getElementById('upm-title');
const upmRetry = document.getElementById('upm-retry');
function fmtBytes(n) {
  if (!n && n !== 0) return '-';
  if (n < 1024) return `${n} B`;
  const u = ['KB', 'MB', 'GB', 'TB'];
  let v = n / 1024, i = 0;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return `${v.toFixed(v >= 100 ? 0 : 1)} ${u[i]}`;
}
function fmtSpeed(bps) {
  if (!bps || bps <= 0) return '';
  return fmtBytes(Math.round(bps)) + '/s';
}
function fmtEta(sec) {
  if (!isFinite(sec) || sec < 0) return '';
  if (sec < 60) return `残り約${Math.ceil(sec)}秒`;
  const m = Math.floor(sec / 60), s = Math.ceil(sec % 60);
  return m < 60 ? `残り約${m}分${s}秒` : `残り約${Math.floor(m / 60)}時間${m % 60}分`;
}
function upmRow(item) {
  let row = upmList.querySelector(`[data-id="${item.id}"]`);
  if (row) return row;
  row = document.createElement('div');
  row.className = 'upm-item';
  row.dataset.id = item.id;
  row.dataset.st = item.status;
  const th = document.createElement('img');
  th.className = 'th';
  th.alt = '';
  if (item.previewUrl) th.src = item.previewUrl;
  const info = document.createElement('div');
  info.className = 'upm-info';
  const nm = document.createElement('div');
  nm.className = 'upm-name';
  nm.textContent = item.name;
  nm.title = item.name;
  const sub = document.createElement('div');
  sub.className = 'upm-sub';
  const bar = document.createElement('div');
  bar.className = 'upm-bar';
  const fill = document.createElement('div');
  bar.appendChild(fill);
  info.appendChild(nm); info.appendChild(sub); info.appendChild(bar);
  const st = document.createElement('div');
  st.className = 'upm-st';
  row.appendChild(th); row.appendChild(info); row.appendChild(st);
  upmList.appendChild(row);
  return row;
}
function upmPaintItem(item) {
  const row = upmRow(item);
  row.dataset.st = item.status;
  const fill = row.querySelector('.upm-bar > div');
  const st = row.querySelector('.upm-st');
  const sub = row.querySelector('.upm-sub');
  const pct = item.size > 0 ? Math.min(100, Math.round(item.loaded / item.size * 100)) : (item.status === 'done' ? 100 : 0);
  fill.style.width = `${item.status === 'queued' ? 0 : (item.status === 'processing' ? 100 : pct)}%`;
  if (item.status === 'queued') { st.textContent = '待機中'; sub.textContent = fmtBytes(item.size); }
  else if (item.status === 'uploading') { st.textContent = `${pct}%`; sub.textContent = `${fmtBytes(item.loaded)} / ${fmtBytes(item.size)}`; }
  else if (item.status === 'processing') { st.textContent = '処理中…'; sub.textContent = `${fmtBytes(item.size)} 送信済み`; }
  else if (item.status === 'done') { st.textContent = '完了'; sub.textContent = fmtBytes(item.size); }
  else if (item.status === 'skipped') { st.textContent = 'スキップ'; sub.textContent = '重複のためスキップ'; }
  else if (item.status === 'error') { st.textContent = 'エラー'; sub.textContent = item.error || '失敗'; }
  else if (item.status === 'cancelled') { st.textContent = '中止'; sub.textContent = fmtBytes(item.size); }
}
function upmPaintOverall() {
  const items = upm.items;
  const total = items.length;
  const doneN = items.filter(x => ['done', 'skipped', 'error', 'cancelled'].includes(x.status)).length;
  const okN = items.filter(x => x.status === 'done').length;
  const skipN = items.filter(x => x.status === 'skipped').length;
  const errN = items.filter(x => x.status === 'error').length;
  const cancelN = items.filter(x => x.status === 'cancelled').length;
  const sent = items.reduce((a, x) => a + Math.min(x.loaded, x.size), 0);
  const all = items.reduce((a, x) => a + x.size, 0) || 1;
  const pct = Math.min(100, Math.round(sent / all * 100));
  upmFill.style.width = `${pct}%`;
  upmTrack.className = 'upm-track' + (errN ? ' err' : (doneN === total && total ? ' done' : ''));
  upmCount.textContent = total ? `${doneN} / ${total}` : '';
  if (!total) {
    upmTitle.textContent = 'アップロード';
    upmSummary.textContent = '';
    return;
  }
  if (upm.running) {
    const now = Date.now();
    const dt = (now - upm.lastT) / 1000;
    if (dt >= 0.5 && dt > 0) {
      upm.speed = upm.speed * 0.6 + ((sent - upm.lastSent) / dt) * 0.4;
      upm.lastT = now; upm.lastSent = sent;
    }
    const activeN = items.filter(x => x.status === 'uploading' || x.status === 'processing').length;
    const cur = items.find(x => x.status === 'uploading' || x.status === 'processing');
    let extra = '';
    if (upm.speed > 0 && sent < all) extra = ` ・ ${fmtSpeed(upm.speed)} ・ ${fmtEta((all - sent) / upm.speed)}`;
    upmTitle.textContent = 'アップロード中';
    upmSummary.textContent = `${cur ? cur.name + ' を送信中' : '送信中…'}（${doneN} / ${total} 件）${extra}`;
    void activeN;
  } else {
    upmTitle.textContent = errN ? 'アップロード（エラーあり）' : 'アップロード完了';
    const parts = [`${okN} 件追加`];
    if (skipN) parts.push(`${skipN} 件スキップ`);
    if (errN) parts.push(`${errN} 件エラー`);
    if (cancelN) parts.push(`${cancelN} 件中止`);
    const secs = Math.max(1, Math.round((Date.now() - upm.startedAt) / 1000));
    upmSummary.textContent = `完了: ${parts.join('、')}（${secs}秒・合計${fmtBytes(all)}）`;
  }
  upmRetry.style.display = (!upm.running && errN) ? 'block' : 'none';
  document.getElementById('upm-cancel').style.display = upm.running ? 'block' : 'none';
}
function upmPump() {
  if (!upm.running || upm.cancelled) return;
  while (upm.active < UPM_PARALLEL) {
    const item = upm.items.find(x => x.status === 'queued');
    if (!item) break;
    upm.active++;
    item.status = 'uploading';
    upmPaintItem(item); upmPaintOverall();
    upmUploadOne(item).finally(() => {
      upm.active--;
      upmPaintItem(item); upmPaintOverall();
      if (upm.cancelled) { upmFinishIfIdle(); return; }
      upmPump();
      upmFinishIfIdle();
    });
  }
  upmPaintOverall();
}
function upmUploadOne(item) {
  return new Promise(resolve => {
    const fd = new FormData();
    fd.append('files', item.file, item.name);
    fd.append('manifest', JSON.stringify({ [item.name]: item.file.lastModified }));
    const xhr = new XMLHttpRequest();
    item.xhr = xhr;
    xhr.open('POST', '/api/upload', true);
    xhr.timeout = 0;
    xhr.upload.onprogress = e => {
      if (e.lengthComputable) item.loaded = e.loaded;
      else item.loaded = Math.max(item.loaded, 0);
      if (item.status === 'uploading') upmPaintItem(item);
      upmPaintOverall();
    };
    xhr.onload = () => {
      item.xhr = null;
      let j = null;
      try { j = JSON.parse(xhr.responseText); } catch (err) { /* noop */ }
      if (xhr.status >= 200 && xhr.status < 300 && j && (j.ok || (j.results && j.results.length))) {
        const r = (j.results || [])[0] || {};
        item.loaded = item.size;
        if (r.duplicate) item.status = 'skipped';
        else item.status = 'done';
        item.error = '';
      } else {
        const msg = (j && (j.error || ((j.errors || [])[0] || {}).error)) || `HTTP ${xhr.status}`;
        item.status = 'error';
        item.error = String(msg).slice(0, 120);
      }
      resolve();
    };
    xhr.onerror = () => {
      item.xhr = null;
      if (item.status !== 'cancelled') {
        item.status = upm.cancelled ? 'cancelled' : 'error';
        item.error = upm.cancelled ? '' : '通信エラー';
      }
      resolve();
    };
    xhr.onabort = () => {
      item.xhr = null;
      if (item.status !== 'done' && item.status !== 'skipped') item.status = 'cancelled';
      resolve();
    };
    xhr.ontimeout = () => {
      item.xhr = null;
      item.status = 'error';
      item.error = 'タイムアウト';
      resolve();
    };
    // 送信完了〜応答待ちはサーバ側の保存・サムネイル生成中
    xhr.upload.onload = () => {
      if (item.status === 'uploading') {
        item.loaded = item.size;
        item.status = 'processing';
        upmPaintItem(item); upmPaintOverall();
      }
    };
    try { xhr.send(fd); }
    catch (err) {
      item.status = 'error';
      item.error = String(err).slice(0, 120);
      resolve();
    }
  });
}
function upmFinishIfIdle() {
  const busy = upm.items.some(x => x.status === 'queued' || x.status === 'uploading' || x.status === 'processing');
  if (upm.active > 0 || busy) return;
  upm.running = false;
  upm.items.forEach(x => { x.xhr = null; });
  upmPaintOverall();
  upm.items.forEach(upmPaintItem);
  upmBox.classList.add('on');
  upmBox.classList.remove('min');
  loadMonths().catch(() => {});
  reload();
}
let upmIdSeq = 0;
async function uploadFiles(files) {
  if (!files || !files.length) return;
  const supported = [...files].filter(f =>
    /\.(jpe?g|png|heic|heif|webp|avif|tiff?|bmp|gif|mp4|mov|m4v|avi|mkv|webm|3gp|mts|m2ts|wmv)$/i.test(f.name));
  if (!supported.length) { alert('対応していないファイルです'); return; }
  const fresh = !upm.running;
  if (fresh) {
    upm.items.forEach(x => { if (x.previewUrl) URL.revokeObjectURL(x.previewUrl); });
    upm.items = [];
    upmList.innerHTML = '';
    upm.cancelled = false;
    upm.active = 0;
    upm.startedAt = Date.now();
    upm.lastT = Date.now();
    upm.lastSent = 0;
    upm.speed = 0;
  } else {
    upm.cancelled = false;
  }
  for (const f of supported) {
    const item = {
      id: ++upmIdSeq, file: f, name: f.name || 'upload',
      size: f.size || 0, loaded: 0, status: 'queued', error: '',
      xhr: null, previewUrl: null,
    };
    try {
      if (f.type && f.type.startsWith('image/')) item.previewUrl = URL.createObjectURL(f);
    } catch (err) { /* プレビュー無しで続行 */ }
    upm.items.push(item);
    upmPaintItem(item);
  }
  upm.running = true;
  upmBox.classList.add('on');
  upmBox.classList.remove('min');
  upmPaintOverall();
  upmPump();
  upmFinishIfIdle();
}
document.getElementById('upm-min').addEventListener('click', e => {
  e.stopPropagation();
  upmBox.classList.toggle('min');
});
document.getElementById('upm-head').addEventListener('click', () => {
  upmBox.classList.toggle('min');
});
document.getElementById('upm-cancel').addEventListener('click', e => {
  e.stopPropagation();
  if (!upm.running) return;
  if (!confirm('アップロードを中止しますか？（送信済みの分は保存されています）')) return;
  upm.cancelled = true;
  upm.items.forEach(x => {
    if (x.status === 'queued') x.status = 'cancelled';
    else if (x.xhr && (x.status === 'uploading' || x.status === 'processing')) {
      try { x.xhr.abort(); } catch (err) { /* noop */ }
    }
    upmPaintItem(x);
  });
  upmPaintOverall();
});
document.getElementById('upm-close').addEventListener('click', () => {
  if (upm.running) {
    upmBox.classList.remove('on');
    return;
  }
  upmBox.classList.remove('on');
});
upmRetry.addEventListener('click', () => {
  const failed = upm.items.filter(x => x.status === 'error');
  if (!failed.length) return;
  failed.forEach(x => { x.status = 'queued'; x.loaded = 0; x.error = ''; x.xhr = null; upmPaintItem(x); });
  upm.cancelled = false;
  upm.running = true;
  upm.startedAt = Date.now();
  upm.lastT = Date.now();
  upm.lastSent = upm.items.reduce((a, x) => a + Math.min(x.loaded, x.size), 0);
  upmBox.classList.remove('min');
  upmPaintOverall();
  upmPump();
});

// ---------- sync ----------
let syncRole = 'source';
function setSyncRole(r) {
  syncRole = (r === 'destination') ? 'destination' : 'source';
  document.getElementById('sync-role-source').classList.toggle('active', syncRole === 'source');
  document.getElementById('sync-role-dest').classList.toggle('active', syncRole === 'destination');
  document.getElementById('sync-role-desc').textContent = syncRole === 'source'
    ? 'このPCが「同期元」: 相手（同期先）へ写真データを送ります。保存すると相手は自動で「同期先」になります。'
    : 'このPCが「同期先」: 相手（同期元）から写真データを受け取ります。保存すると相手は自動で「同期元」になります。';
}
function renderSyncStatus(cfg) {
  const roleLabel = cfg.role === 'destination' ? '同期先' : '同期元';
  const peerLabel = cfg.peer_name ? cfg.peer_name + '（' + cfg.peer + '）' : (cfg.peer || '未設定');
  const last = cfg.last_sync ? '最終同期: ' + cfg.last_sync : '最終同期: まだありません';
  const result = cfg.last_result ? '結果: ' + cfg.last_result : '';
  document.getElementById('sync-status').textContent =
    '役割: ' + roleLabel + ' ／ 相手: ' + peerLabel + ' ／ 時刻: ' + (cfg.sync_time || '--:--') + ' ／ ' + last + (result ? ' ／ ' + result : '');
}
async function openSyncModal() {
  document.getElementById('sync-ov').classList.add('on');
  document.getElementById('sync-status').textContent = '読み込み中…';
  setSyncRole('source');
  try {
    const [peerRes, cfgRes] = await Promise.all([fetch('/api/sync/peers'), fetch('/api/sync/config')]);
    const peers = await peerRes.json();
    const cfg = await cfgRes.json();
    if (!cfg || cfg.error) { document.getElementById('sync-status').textContent = '設定の読み込みに失敗しました'; return; }
    setSyncRole(cfg.role === 'destination' ? 'destination' : 'source');
    const sel = document.getElementById('sync-peer');
    const cur = cfg.peer || '';
    const list = (peers && peers.peers) || [];
    sel.innerHTML = '';
    const def = document.createElement('option');
    def.value = ''; def.textContent = '-- 選択してください --';
    sel.appendChild(def);
    list.forEach(p => {
      const o = document.createElement('option');
      o.value = p.url; o.dataset.name = p.name;
      o.textContent = p.name + ' [' + p.dns + ']' + (p.online ? '' : '（オフライン）');
      if (p.url === cur) o.selected = true;
      sel.appendChild(o);
    });
    if (cur && !list.some(p => p.url === cur)) {
      const o = document.createElement('option');
      o.value = cur; o.selected = true;
      o.textContent = (cfg.peer_name ? cfg.peer_name + ' [' + cur + ']' : cur) + '（一覧外）';
      sel.appendChild(o);
    }
    document.getElementById('sync-time').value = cfg.sync_time || '03:00';
    renderSyncStatus(cfg);
  } catch (e) {
    document.getElementById('sync-status').textContent = '設定の読み込みに失敗しました';
  }
}
function closeSyncModal() {
  document.getElementById('sync-ov').classList.remove('on');
}
async function refreshSyncStatus() {
  try {
    const r = await fetch('/api/sync/config');
    const cfg = await r.json();
    if (cfg && !cfg.error) {
      renderSyncStatus(cfg);
      updateSidebarSync(cfg);
    }
  } catch (e) {}
}
document.getElementById('nav-sync').onclick = openSyncModal;
document.getElementById('side-sync').onclick = openSyncModal;
document.getElementById('btn-sync-close').onclick = closeSyncModal;
document.getElementById('sync-role-source').onclick = () => setSyncRole('source');
document.getElementById('sync-role-dest').onclick = () => setSyncRole('destination');
document.getElementById('sync-ov').addEventListener('click', e => {
  if (e.target === e.currentTarget) closeSyncModal();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') closeSyncModal();
});
document.getElementById('btn-sync-save').onclick = async () => {
  const sel = document.getElementById('sync-peer');
  const peer = sel.value;
  const peerName = sel.selectedOptions.length ? (sel.selectedOptions[0].dataset.name || '') : '';
  const syncTime = document.getElementById('sync-time').value;
  if (!peer) { alert('同期相手を選択してください'); return; }
  if (!syncTime) { alert('同期時刻を指定してください'); return; }
  const res = await fetch('/api/sync/config', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({role: syncRole, peer, peer_name: peerName, sync_time: syncTime})
  });
  const d = await res.json();
  if (!res.ok || !d.ok) { alert(d.error || '保存に失敗しました'); return; }
  alert(d.peer_message || '保存しました');
  refreshSyncStatus();
};
document.getElementById('btn-sync-now').onclick = async () => {
  const b = document.getElementById('btn-sync-now');
  b.disabled = true; b.textContent = '同期中…';
  try {
    const res = await fetch('/api/sync/run', {method: 'POST'});
    const d = await res.json();
    if (!res.ok || !d.ok) { alert(d.error || '同期に失敗しました'); }
    else {
      alert(d.message || '同期しました');
      if (d.direction === 'pull') { reload(); loadMonths(); }
    }
    refreshSyncStatus();
  } catch (e) {
    alert('同期に失敗しました');
  }
  b.disabled = false; b.textContent = '⚡ 今すぐ同期';
};
document.getElementById('btn-sync-stop').onclick = async () => {
  if (!confirm('同期を停止しますか？\n相手の指定が外れ、自動同期も行われなくなります。')) return;
  const b = document.getElementById('btn-sync-stop');
  b.disabled = true;
  try {
    const res = await fetch('/api/sync/stop', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({})
    });
    const d = await res.json();
    if (!res.ok || !d.ok) { alert(d.error || '停止に失敗しました'); }
    else { alert(d.peer_message || '同期を停止しました'); }
    document.getElementById('sync-peer').value = '';
    refreshSyncStatus();
  } catch (e) {
    alert('停止に失敗しました');
  }
  b.disabled = false;
};

loadMonths();
loadPhotos();
loadShrinkConfig();
refreshSidebarBackup();
refreshSidebarSync();
setInterval(() => { refreshSidebarBackup(); refreshSidebarSync(); }, 15000);
</script>
</body>
</html>
"""


def main() -> None:
    common.PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    common.THUMB_DIR.mkdir(parents=True, exist_ok=True)
    common.EDIT_PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    common.init_db()
    from . import backup
    backup.ensure_watch()
    threading.Thread(target=sync_scheduler_loop, daemon=True).start()
    server = ThreadingHTTPServer((common.HOST, common.PORT), Handler)
    server.daemon_threads = True

    def stop(signum, frame):
        # shutdown() をメインスレッドで呼ぶと serve_forever() とデッドロックするため
        # 別スレッドで実行する
        print(f"signal {signum}, shutting down", file=sys.stderr)
        import threading
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"selfphoto server on http://{common.HOST}:{common.PORT}", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
