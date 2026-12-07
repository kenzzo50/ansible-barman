#!/usr/bin/env python3
"""
Backup Semanal 3-2-1 Atlassian Cloud (Jira OCPE + Confluence DDS) — ERS CloudOps / Kenzzo CloudOps.

Exporta 100% dos projetos/issues do Jira Cloud e espaços/páginas do Confluence Cloud
(JSON integral + HTML individual + resumos Markdown), compacta com SHA-256 e replica
nas 3 camadas 3-2-1 com política estrita de retenção KEEP=1 (o novo substitui o antigo
somente após upload confirmado):
  1. Local:            /var/backups/atlassian/
  2. Cloudflare R2:    bucket ers-barman-backups / prefixo atlassian-backup/
  3. Google Drive:     gdrive:ERS-CloudOps/02_Backups_Contabo_VPS/Atlassian_Jira_Confluence/
"""
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import boto3
import yaml

VAULT_PASS = "/home/ers/.ansible_vault_pass"
VAULT_APIS = "/home/ers/workspace/ansible-access/group_vars/all/vault_apis.yml"
VAULT_BARMAN = "/home/ers/workspace/ansible-barman/group_vars/all/vault.yml"

LOCAL_DIR = Path("/var/backups/atlassian")
ARCHIVE_PREFIX = "atlassian_jira_confluence_"
R2_PREFIX = "atlassian-backup/"
GDRIVE_DIR = "gdrive:ERS-CloudOps/02_Backups_Contabo_VPS/Atlassian_Jira_Confluence"
KEEP_COPIES = 1


def load_vault(path: str) -> dict:
    raw = subprocess.check_output(
        ["ansible-vault", "view", path, "--vault-password-file", VAULT_PASS],
        text=True,
    )
    return yaml.safe_load(raw) or {}


def slugify(text: str, max_len: int = 60) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", (text or "sem_titulo").strip()).strip("_")
    return (s or "page")[:max_len]


def api_get(base_url: str, path: str, headers: dict, params: dict | None = None) -> dict:
    url = f"{base_url.rstrip('/')}{path}"
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def export_jira(base_url: str, headers: dict, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    projects = api_get(base_url, "/rest/api/3/project/search", headers, {"maxResults": 50})
    proj_list = projects.get("values", [])
    (out_dir / "projects.json").write_text(json.dumps(proj_list, ensure_ascii=False, indent=2), encoding="utf-8")

    # Jira API v3 (/rest/api/3/search/jql) exige JQL limitada (bounded query)
    proj_keys = [p.get("key") for p in proj_list if p.get("key")]
    if proj_keys:
        jql = "project IN (" + ",".join(f'"{k}"' for k in proj_keys) + ") ORDER BY key ASC"
    else:
        jql = 'created >= "2000-01-01" ORDER BY key ASC'

    issues = []
    next_token = None
    post_headers = {**headers, "Content-Type": "application/json"}
    while True:
        body = {"jql": jql, "maxResults": 100, "fields": ["*all"]}
        if next_token:
            body["nextPageToken"] = next_token
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/rest/api/3/search/jql",
            data=json.dumps(body).encode("utf-8"),
            headers=post_headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        batch = res.get("issues", [])
        issues.extend(batch)
        next_token = res.get("nextPageToken")
        if res.get("isLast", True) or not next_token or not batch:
            break

    (out_dir / "issues_full.json").write_text(json.dumps(issues, ensure_ascii=False, indent=2), encoding="utf-8")

    # Resumo legível em Markdown (pronto para consulta ou migração)
    md_lines = [
        "# Backup Jira Cloud — ERS CloudOps / Kenzzo CloudOps",
        f"- **Exportado em:** {datetime.datetime.now().strftime('%d/%m/%Y %H:%M:%S BRT')}",
        f"- **Projetos:** {len(proj_list)} | **Total de Issues:** {len(issues)}",
        "",
        "| Chave | Tipo | Status | Resumo | Atualizado em |",
        "|---|---|---|---|---|",
    ]
    for it in issues:
        f = it.get("fields") or {}
        key = it.get("key", "-")
        itype = (f.get("issuetype") or {}).get("name", "-")
        status = (f.get("status") or {}).get("name", "-")
        summary = (f.get("summary") or "-").replace("|", "/").replace("\n", " ")
        upd = (f.get("updated") or "")[:19]
        md_lines.append(f"| `{key}` | {itype} | {status} | {summary} | {upd} |")
    (out_dir / "JIRA_RESUMO.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return {"projects": len(proj_list), "issues": len(issues)}


def export_confluence(base_url: str, headers: dict, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    pages_dir = out_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    spaces_res = api_get(base_url, "/wiki/rest/api/space", headers, {"limit": 50})
    spaces = spaces_res.get("results", [])
    (out_dir / "spaces.json").write_text(json.dumps(spaces, ensure_ascii=False, indent=2), encoding="utf-8")

    pages = []
    start = 0
    limit = 50
    while True:
        res = api_get(
            base_url,
            "/wiki/rest/api/content",
            headers,
            {"type": "page", "status": "current", "expand": "body.storage,version,space,ancestors", "start": start, "limit": limit},
        )
        batch = res.get("results", [])
        pages.extend(batch)
        if len(batch) < limit:
            break
        start += limit

    (out_dir / "pages_full.json").write_text(json.dumps(pages, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        "# Backup Confluence Cloud — ERS CloudOps / Kenzzo CloudOps",
        f"- **Exportado em:** {datetime.datetime.now().strftime('%d/%m/%Y %H:%M:%S BRT')}",
        f"- **Espaços:** {len(spaces)} | **Total de Páginas:** {len(pages)}",
        "",
        "| ID | Espaço | Versão | Título | Arquivo Local |",
        "|---|---|---|---|---|",
    ]
    for p in pages:
        pid = str(p.get("id", ""))
        sp_key = (p.get("space") or {}).get("key", "UNKNOWN")
        title = (p.get("title") or "Sem Titulo").replace("|", "/")
        ver = (p.get("version") or {}).get("number", 1)
        html = ((p.get("body") or {}).get("storage") or {}).get("value", "")
        sp_dir = pages_dir / slugify(sp_key, 24)
        sp_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{pid}_{slugify(title)}.html"
        doc_html = (
            f"<!DOCTYPE html><html lang='pt-BR'><head><meta charset='UTF-8'>"
            f"<title>{title}</title></head><body><h1>{title}</h1>"
            f"<p><small>Space: {sp_key} | Page ID: {pid} | Version: {ver}</small></p><hr/>"
            f"{html}</body></html>"
        )
        (sp_dir / fname).write_text(doc_html, encoding="utf-8")
        md_lines.append(f"| `{pid}` | `{sp_key}` | v{ver} | {title} | `pages/{sp_dir.name}/{fname}` |")

    (out_dir / "CONFLUENCE_INDEX.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return {"spaces": len(spaces), "pages": len(pages)}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def prune_local(local_dir: Path, keep: int) -> int:
    mains = sorted(
        [p.name for p in local_dir.glob(f"{ARCHIVE_PREFIX}*.tar.gz")],
        reverse=True,
    )
    keep_set = set(mains[:keep]) | {f"{m}.sha256" for m in mains[:keep]}
    removed = 0
    for p in local_dir.iterdir():
        if p.name.startswith(ARCHIVE_PREFIX) and p.name not in keep_set:
            p.unlink(missing_ok=True)
            print(f"[LOCAL] Removido backup antigo: {p.name}")
            removed += 1
    return removed


def upload_and_prune_r2(v_barman: dict, archive: Path, checksum: Path, keep: int) -> dict:
    bucket = v_barman["vault_r2_bucket"]
    s3 = boto3.client(
        "s3",
        endpoint_url=v_barman["vault_r2_endpoint"],
        aws_access_key_id=v_barman["vault_r2_access_key"],
        aws_secret_access_key=v_barman["vault_r2_secret_key"],
        region_name="auto",
    )
    key_arch = f"{R2_PREFIX}{archive.name}"
    key_sha = f"{R2_PREFIX}{checksum.name}"
    s3.upload_file(str(archive), bucket, key_arch)
    s3.upload_file(str(checksum), bucket, key_sha)
    print(f"[R2] Upload concluído: s3://{bucket}/{key_arch}")

    # Retenção exata KEEP=1 (novo substitui o antigo somente após upload confirmado)
    objs = s3.list_objects_v2(Bucket=bucket, Prefix=R2_PREFIX)
    all_keys = [o["Key"] for o in objs.get("Contents", [])]
    mains = sorted(
        [k for k in all_keys if os.path.basename(k).startswith(ARCHIVE_PREFIX) and k.endswith(".tar.gz")],
        reverse=True,
    )
    keep_set = set(mains[:keep]) | {f"{k}.sha256" for k in mains[:keep]}
    removed = 0
    for k in all_keys:
        if os.path.basename(k).startswith(ARCHIVE_PREFIX) and k not in keep_set:
            s3.delete_object(Bucket=bucket, Key=k)
            print(f"[R2] Removido backup antigo: {k}")
            removed += 1
    return {"bucket": bucket, "key": key_arch, "kept": len(mains[:keep]), "removed": removed}


def find_rclone_cfg() -> str:
    for cand in ("/home/ers/.config/rclone/rclone.conf", "/root/.config/rclone/rclone.conf"):
        if os.path.exists(cand):
            r = subprocess.run(["rclone", "--config", cand, "listremotes"], capture_output=True, text=True)
            if r.returncode == 0 and "gdrive:" in r.stdout:
                return cand
    raise RuntimeError("Remote 'gdrive:' não encontrado em rclone.conf")


def upload_and_prune_gdrive(archive: Path, checksum: Path, keep: int) -> dict:
    cfg = find_rclone_cfg()
    base_cmd = ["rclone", "--config", cfg, "--bind", "0.0.0.0"]
    subprocess.run(base_cmd + ["mkdir", GDRIVE_DIR], check=False, timeout=60)
    subprocess.run(
        base_cmd + ["copy", "--drive-chunk-size", "128M", "--retries", "5", "--timeout", "10m", str(archive), f"{GDRIVE_DIR}/"],
        check=True,
        timeout=300,
    )
    subprocess.run(
        base_cmd + ["copy", "--retries", "5", str(checksum), f"{GDRIVE_DIR}/"],
        check=True,
        timeout=120,
    )
    print(f"[GDRIVE] Upload concluído: {GDRIVE_DIR}/{archive.name}")

    # Retenção exata KEEP=1 (sem curto-circuito; remove backups e .sha256 antigos)
    lsf = subprocess.run(base_cmd + ["lsf", "--files-only", f"{GDRIVE_DIR}/"], capture_output=True, text=True, check=True, timeout=90)
    files = [f.strip() for f in lsf.stdout.splitlines() if f.strip()]
    mains = sorted([f for f in files if f.startswith(ARCHIVE_PREFIX) and f.endswith(".tar.gz")], reverse=True)
    keep_set = set(mains[:keep]) | {f"{m}.sha256" for m in mains[:keep]}
    removed = 0
    for f in files:
        if f.startswith(ARCHIVE_PREFIX) and f not in keep_set:
            subprocess.run(base_cmd + ["deletefile", f"{GDRIVE_DIR}/{f}"], check=False, timeout=90)
            print(f"[GDRIVE] Removido backup antigo: {f}")
            removed += 1

    # Preserva permissão do rclone.conf do usuário ers
    if cfg == "/home/ers/.config/rclone/rclone.conf" and os.geteuid() == 0:
        subprocess.run(["chown", "ers:ers", cfg], check=False)
        subprocess.run(["chmod", "600", cfg], check=False)
    return {"dir": GDRIVE_DIR, "file": archive.name, "kept": len(mains[:keep]), "removed": removed}


def emit_influx_metrics(v_apis: dict, archive_name: str, size_bytes: int, jira_cnt: int, conf_cnt: int):
    now_ts = int(time.time())
    lines = []
    for dest in ("local", "r2", "gdrive"):
        lines.append(
            f'backup_dr_status,host=contabo-vps,job=atlassian_jira_confluence,destination={dest} '
            f'status=0i,size_bytes={size_bytes}i,copies=1i,jira_issues={jira_cnt}i,confluence_pages={conf_cnt}i,'
            f'last_run_ts={now_ts}i,last_success_ts={now_ts}i,archive="{archive_name}"'
        )
    data = ("\n".join(lines) + "\n").encode("utf-8")
    url = "http://127.0.0.1:8086/write?db=telegraf_contabo"
    headers = {"Content-Type": "text/plain"}
    inf_user = v_apis.get("vault_influxdb_admin_user") or "admin"
    inf_pass = v_apis.get("vault_influxdb_admin_password") or ""
    if inf_pass:
        tok = base64.b64encode(f"{inf_user}:{inf_pass}".encode()).decode()
        headers["Authorization"] = f"Basic {tok}"
    try:
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            print(f"[INFLUX] Métricas gravadas em telegraf_contabo (HTTP {r.status})")
    except Exception as e:
        print(f"[INFLUX] Aviso ao gravar métricas: {e}")


def main() -> int:
    v_apis = load_vault(VAULT_APIS)
    v_barman = load_vault(VAULT_BARMAN)

    base_url = v_apis["vault_jira_base_url"].rstrip("/")
    email = v_apis["vault_jira_email"]
    token = v_apis["vault_jira_api_token"]
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}", "Accept": "application/json"}

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_name = f"{ARCHIVE_PREFIX}{ts}.tar.gz"
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    archive_path = LOCAL_DIR / archive_name
    sha_path = LOCAL_DIR / f"{archive_name}.sha256"

    with tempfile.TemporaryDirectory(prefix="atlassian_bkp_") as tmp:
        work = Path(tmp)
        print("1/5 Exportando Jira Cloud (projetos + issues completas)...")
        jira_stats = export_jira(base_url, headers, work / "jira")
        print(f"    Jira OK: {jira_stats['projects']} projeto(s), {jira_stats['issues']} issue(s)")

        print("2/5 Exportando Confluence Cloud (espaços + páginas HTML/JSON)...")
        conf_stats = export_confluence(base_url, headers, work / "confluence")
        print(f"    Confluence OK: {conf_stats['spaces']} espaço(s), {conf_stats['pages']} página(s)")

        manifest = {
            "generated_at_brt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S -03"),
            "source": base_url,
            "retention_policy": "KEEP=1 (novo substitui o antigo após validação)",
            "jira": jira_stats,
            "confluence": conf_stats,
            "archive": archive_name,
        }
        (work / "MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"3/5 Compactando {archive_path} + SHA-256...")
        tmp_tar = LOCAL_DIR / f".{archive_name}.tmp"
        with tarfile.open(tmp_tar, "w:gz") as tar:
            tar.add(work, arcname=f"atlassian_backup_{ts}")
        tmp_tar.replace(archive_path)
        digest = sha256_file(archive_path)
        sha_path.write_text(f"{digest}  {archive_name}\n", encoding="utf-8")
        size_b = archive_path.stat().st_size
        print(f"    Pacote pronto: {archive_name} ({round(size_b / 1024, 1)} KB | sha256={digest[:16]}...)")

    print("4/5 Enviando para Cloudflare R2 e Google Drive (retenção exata: 1 cópia)...")
    r2_res = upload_and_prune_r2(v_barman, archive_path, sha_path, KEEP_COPIES)
    gd_res = upload_and_prune_gdrive(archive_path, sha_path, KEEP_COPIES)

    print("5/5 Aplicando retenção local (1 cópia) e gravando métricas...")
    loc_rem = prune_local(LOCAL_DIR, KEEP_COPIES)
    emit_influx_metrics(v_apis, archive_name, size_b, jira_stats["issues"], conf_stats["pages"])

    summary = {
        "ok": True,
        "archive": archive_name,
        "size_kb": round(size_b / 1024, 1),
        "sha256": digest,
        "jira": jira_stats,
        "confluence": conf_stats,
        "retention": {"keep": KEEP_COPIES, "local_removed": loc_rem, "r2": r2_res, "gdrive": gd_res},
    }
    (LOCAL_DIR / "LAST_BACKUP_SUMMARY.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("BACKUP ATLASSIAN 3-2-1 CONCLUIDO:", json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
