# -*- coding: utf-8 -*-
"""Контрольные точки проекта + выгрузка на GitHub через REST API.

Зачем: в этой системе нет git и сломан DNS, но API GitHub доступен по IP
с правильным SNI. Скрипт делает полную копию проекта в папку
"контрольная точка N" и заливает всё дерево на GitHub одним коммитом.

Примеры:
  python save_checkpoint.py --dry-run
  python save_checkpoint.py
  python save_checkpoint.py --push --repo OWNER/REPO --token-file "C:\\...\\github_token.txt"

Без --push создаётся только локальная копия.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import sys

API_HOST = "api.github.com"
# IP фронтендов GitHub: пробуем по очереди, TLS проверяется по имени api.github.com.
API_IPS = ["140.82.112.5", "140.82.112.6", "140.82.112.7", "140.82.121.4"]

CHECKPOINT_RE = re.compile(r"^контрольная точк[аи]\s+(\d+)$", re.IGNORECASE)
SKIP_DIRS = {".git", "__pycache__", ".secrets", ".venv", "venv", "node_modules"}
SKIP_FILES = {"Thumbs.db", "desktop.ini", ".DS_Store"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".tmp", ".log"}
MAX_FILE_BYTES = 40 * 1024 * 1024  # выше GitHub может отказать на простом API


class ApiError(Exception):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
        super().__init__("HTTP %s: %s" % (status, str(payload)[:400]))


def _request(method, path, token=None, payload=None, timeout=60):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {
        "User-Agent": "dsh-checkpoint/1.0",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    last_err = None
    for ip in API_IPS:
        try:
            ctx = ssl.create_default_context()
            raw = socket.create_connection((ip, 443), timeout=timeout)
            ssock = ctx.wrap_socket(raw, server_hostname=API_HOST)
            conn = http.client.HTTPSConnection(API_HOST, 443, timeout=timeout, context=ctx)
            conn.sock = ssock
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
        except (OSError, ssl.SSLError) as exc:
            last_err = exc
            continue
        parsed = None
        if data:
            try:
                parsed = json.loads(data.decode("utf-8"))
            except Exception:
                parsed = data[:300].decode("utf-8", "replace")
        if resp.status >= 400:
            raise ApiError(resp.status, parsed)
        return parsed
    raise ApiError("offline", "нет соединения с api.github.com: %s" % last_err)


def _skip_path(rel_parts):
    for part in rel_parts:
        if part in SKIP_DIRS:
            return True
    return False


def _walk_files(root, run_root, include_checkpoints=True):
    """Вернуть [(rel_path, abs_path)] без мусора."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        parts = [] if rel_dir == "." else rel_dir.split(os.sep)
        if _skip_path(parts):
            dirnames[:] = []
            continue
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS
            and not (include_checkpoints is False and CHECKPOINT_RE.match(d))
        )
        for name in sorted(filenames):
            if name in SKIP_FILES or os.path.splitext(name)[1].lower() in SKIP_SUFFIXES:
                continue
            abs_path = os.path.join(dirpath, name)
            rel = os.path.relpath(abs_path, root).replace(os.sep, "/")
            out.append((rel, abs_path))
    return out


def _checkpoints(root):
    found = []
    for name in os.listdir(root):
        full = os.path.join(root, name)
        m = CHECKPOINT_RE.match(name)
        if m and os.path.isdir(full):
            found.append((int(m.group(1)), name))
    return sorted(found)


def create_checkpoint(root, dry_run=False):
    found = _checkpoints(root)
    next_n = (found[-1][0] + 1) if found else 1
    name = "контрольная точка %d" % next_n
    dest = os.path.join(root, name)
    if dry_run:
        print("[dry-run] создал бы:", dest)
        return None
    os.makedirs(dest, exist_ok=True)
    files = _walk_files(root, root, include_checkpoints=False)
    copied = 0
    for rel, abs_path in files:
        target = os.path.join(dest, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(abs_path, target)
        copied += 1
    print("создана '%s': %d файлов" % (name, copied))
    return name


def _blob_sha(data):
    h = hashlib.sha1(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def _read_token(path):
    if not path or not os.path.isfile(path):
        raise SystemExit("нет файла с токеном: %s" % path)
    with open(path, "r", encoding="utf-8-sig") as fh:
        token = fh.read().strip()
    if not token:
        raise SystemExit("файл с токеном пуст")
    return token


def push(root, owner, repo, token, branch, private, message):
    # 1. репозиторий
    try:
        _request("GET", "/repos/%s/%s" % (owner, repo), token)
        print("репозиторий существует: %s/%s" % (owner, repo))
    except ApiError as exc:
        if exc.status != 404:
            raise
        created = _request("POST", "/user/repos", token, {
            "name": repo, "private": bool(private), "auto_init": False,
            "description": "Бессмертный. Сказки Старой Руси — ТЗ и контрольные точки",
        })
        print("создан репозиторий: %s" % created.get("html_url"))

    # 2. текущая ветка
    ref_sha = None
    base_tree = None
    try:
        ref = _request("GET", "/repos/%s/%s/git/ref/heads/%s" % (owner, repo, branch), token)
        ref_sha = ref["object"]["sha"]
        commit = _request("GET", "/repos/%s/%s/git/commits/%s" % (owner, repo, ref_sha), token)
        base_tree = commit["tree"]["sha"]
    except ApiError as exc:
        if exc.status not in (404, 409):  # 409 = пустой репозиторий без коммитов
            raise

    if ref_sha is None:
        # В пустой репозиторий Git Data API не пускает (409 на blobs).
        # Создаём первый коммит через Contents API, дальше всё работает как обычно.
        try:
            _request("PUT", "/repos/%s/%s/contents/README.md" % (owner, repo), token, {
                "message": "инициализация репозитория",
                "content": base64.b64encode("# Бессмертный. ТЗ\n".encode("utf-8")).decode("ascii"),
            })
        except ApiError as exc:
            if exc.status not in (409, 422):
                raise
        ref = _request("GET", "/repos/%s/%s/git/ref/heads/%s" % (owner, repo, branch), token)
        ref_sha = ref["object"]["sha"]
        commit = _request("GET", "/repos/%s/%s/git/commits/%s" % (owner, repo, ref_sha), token)
        base_tree = commit["tree"]["sha"]

    remote = {}
    if base_tree:
        tree = _request("GET", "/repos/%s/%s/git/trees/%s?recursive=1" % (owner, repo, base_tree), token)
        for item in tree.get("tree", []):
            if item.get("type") == "blob":
                remote[item["path"]] = item["sha"]

    # 3. локальные файлы
    local = {}
    skipped_big = []
    for rel, abs_path in _walk_files(root, root, include_checkpoints=True):
        size = os.path.getsize(abs_path)
        if size > MAX_FILE_BYTES:
            skipped_big.append((rel, size))
            continue
        with open(abs_path, "rb") as fh:
            local[rel] = fh.read()

    entries = []
    new_blobs = 0
    for rel, data in sorted(local.items()):
        sha = _blob_sha(data)
        if remote.get(rel) == sha:
            continue
        blob = _request("POST", "/repos/%s/%s/git/blobs" % (owner, repo), token, {
            "content": base64.b64encode(data).decode("ascii"),
            "encoding": "base64",
        })
        entries.append({"path": rel, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        new_blobs += 1
    for rel in sorted(set(remote) - set(local)):
        entries.append({"path": rel, "mode": "100644", "type": "blob", "sha": None})

    if not entries:
        print("изменений нет, выгружать нечего")
        return
    tree_payload = {"tree": entries}
    if base_tree:
        tree_payload["base_tree"] = base_tree
    new_tree = _request("POST", "/repos/%s/%s/git/trees" % (owner, repo), token, tree_payload)
    commit_payload = {"message": message, "tree": new_tree["sha"], "parents": [ref_sha] if ref_sha else []}
    new_commit = _request("POST", "/repos/%s/%s/git/commits" % (owner, repo), token, commit_payload)
    if ref_sha:
        _request("PATCH", "/repos/%s/%s/git/refs/heads/%s" % (owner, repo, branch), token, {
            "sha": new_commit["sha"], "force": False,
        })
    else:
        _request("POST", "/repos/%s/%s/git/refs" % (owner, repo), token, {
            "ref": "refs/heads/%s" % branch, "sha": new_commit["sha"],
        })
    print("выгружено: файлов %d (новых блобов %d), коммит %s"
          % (len(local), new_blobs, new_commit["sha"][:10]))
    for rel, size in skipped_big:
        print("  пропущен крупный файл: %s (%.1f МБ)" % (rel, size / 1048576.0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    help="папка проекта (по умолчанию родитель папки tools)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--repo", help="OWNER/REPO")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--private", action="store_true", default=True)
    ap.add_argument("--public", dest="private", action="store_false")
    ap.add_argument("--token-file")
    ap.add_argument("--message", default="контрольная точка")
    ap.add_argument("--no-checkpoint", action="store_true", help="только выгрузка, без новой папки")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        raise SystemExit("нет папки проекта: %s" % root)

    if not args.no_checkpoint:
        create_checkpoint(root, dry_run=args.dry_run)

    if args.push:
        if not args.repo or "/" not in args.repo:
            raise SystemExit("нужен --repo OWNER/REPO")
        owner, repo = args.repo.split("/", 1)
        token = _read_token(args.token_file)
        push(root, owner, repo, token, args.branch, args.private, args.message)
    elif not args.dry_run:
        print("локально готово; для выгрузки добавьте --push --repo OWNER/REPO --token-file PATH")


if __name__ == "__main__":
    main()
