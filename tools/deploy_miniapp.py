"""Deploy a reviewed source archive to the existing VPS, with code rollback.

Run with the VPS virtualenv: python deploy_miniapp.py /tmp/tagmarkets-miniapp.tgz
No account data or secrets may be present in the source archive.
"""
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urljoin
from dotenv import dotenv_values, set_key

ROOT = Path("/opt/tagmarkets")
FILES = {"accounts.py", "account_lock.py", "agent.py", "analytics.py", "bot.py", "coordination.py", "domain.py", "fx.py",
         "ibportal.py", "miniapp.py", "partner.py", "projects.py", "activity.py", "lists.py", "banks.py", "insights.py", "spend.py", "income.py", "backup.py", "devices.py", "push.py", "live.py", "goals.py", "friends.py", "store.py", "trades.py", "webhook_server.py", "lean.py",
         "requirements.txt", "README.md", "docs/MINIAPP.md", "docs/todo.md", "web/index.html",
         "web/core.js", "web/app.js", "web/style.css", "web/preview.json", "web/releases.json", "web/privacy.html",
         "tools/deploy_miniapp.py", "tools/rollback_miniapp.py",
         "tools/audit.py", "docs/AUDIT_HOWTO.md",
         # картинки раздела «Частые вопросы» (в откате — необязательные)
         "web/faq-neo-card.jpg", "web/faq-neo-stats.jpg", "web/faq-sonic-card.jpg",
         "web/faq-sonic-stats.jpg", "web/faq-license.jpg", "web/faq-mt5.jpg", "web/faq-neo-myfxbook.jpg",
         # тема до первой отрисовки и шрифт интерфейса (в откате — необязательные)
         "web/theme.js", "web/inter-latin.woff2", "web/inter-cyrillic.woff2", "web/inter-latin-ext.woff2"}
SERVICES = ["tagmarkets-webhook"]
# До 23.09.2026 бот был отдельной службой; теперь он работает в процессе
# вебхука (aiogram грузится один раз — минус ~150 МБ). Прежнюю службу гасим,
# а при возврате на код без встроенного бота — поднимаем: бот нужен ровно один.
OLD_BOT = "tagmarkets-bot"


def wait_for_service(base: str, attempts: int = 45, pause: float = 2.0) -> None:
    """Ждём, пока служба после перезапуска начнёт отвечать.

    Прогрев (курсы валют, база, бот) бывает дольше полминуты, поэтому ждём до полутора минут;
    раньше 15 попыток по 2 секунды ронял выкладку «Connection refused» на ровном месте.
    """
    last = None
    for _ in range(attempts):
        try:
            with urlopen(base + "/health", timeout=3) as r:
                if r.status == 200:
                    return
                last = RuntimeError(f"/health answered {r.status}")
        except OSError as exc:
            last = exc
        time.sleep(pause)
    raise RuntimeError(f"Service did not become healthy within {attempts * pause:.0f}s: {last}")


def probe(base: str, path: str, attempts: int = 10, pause: float = 2.0) -> None:
    """GET base+path с повторами при отказе соединения; ответ с кодом (в том числе 401) отдаём вызывающему."""
    for attempt in range(attempts):
        try:
            with urlopen(base + path, timeout=5) as r:
                if r.status != 200:
                    raise RuntimeError(f"{path} answered {r.status}")
                return
        except HTTPError:
            raise
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(pause)


def old_bot_service() -> None:
    embedded = "await bot.main()" in (ROOT / "webhook_server.py").read_text(encoding="utf-8")
    subprocess.run(["systemctl", "disable" if embedded else "enable", "--now", OLD_BOT], check=False)
# Выкладка идёт автоматически после каждого слияния в main (см.
# .github/workflows/deploy.yml), и снимки с копиями баз копились бы без
# предела. Откат предлагает последние 10 — храним с запасом; ежедневные
# копии backup.sh (*.tar.gz) здесь не трогаются.
KEEP_SNAPSHOTS = 15
KEEP_RELEASES = 10


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def prune() -> None:
    """Убрать старые снимки выкладок и распакованные архивы, кроме последних."""
    for folder, pattern, keep in ((ROOT / "backup", r"\d{8}-\d{6}-miniapp", KEEP_SNAPSHOTS),
                                  (ROOT / "releases", r"\d{8}-\d{6}", KEEP_RELEASES)):
        if not folder.is_dir():
            continue
        found = sorted(p for p in folder.iterdir()
                       if p.is_dir() and not p.is_symlink() and re.fullmatch(pattern, p.name))
        for old in found[:-keep]:
            shutil.rmtree(old, ignore_errors=True)


def install_fcm_key(source) -> None:
    """Ключ сервера Firebase (передаёт deploy_cli из секрета GitHub) → data/fcm-service-account.json."""
    if not source:
        return
    src = Path(source)
    try:
        import json
        data = json.loads(src.read_text(encoding="utf-8"))
        if data.get("type") == "service_account" and data.get("private_key"):
            target = ROOT / "data" / "fcm-service-account.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".part")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
            set_key(str(ROOT / ".env"), "FCM_SERVICE_ACCOUNT", str(target))
            print("Firebase key installed", flush=True)
    finally:
        src.unlink(missing_ok=True)


def main():
    if os.name != "posix" or not ROOT.is_dir() or not (ROOT / ".env").is_file():
        raise SystemExit("Only run on the existing /opt/tagmarkets Linux server")
    import fcntl
    lock_handle = open(ROOT / ".release.lock", "a+b")
    fcntl.flock(lock_handle, fcntl.LOCK_EX)
    archive = Path(sys.argv[1]).resolve()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stage = ROOT / "releases" / stamp
    backup = ROOT / "backup" / (stamp + "-miniapp")
    stage.mkdir(parents=True)
    backup.mkdir(parents=True, mode=0o700)
    with tarfile.open(archive, "r:gz") as bundle:
        names = set()
        for member in bundle.getmembers():
            if not member.isfile() or member.name not in FILES:
                raise SystemExit("Archive contains unexpected files")
            names.add(member.name)
        if names != FILES:
            raise SystemExit("Archive is incomplete")
        bundle.extractall(stage, filter="data")
    python = str(ROOT / "venv/bin/python")
    run(python, "-m", "compileall", "-q", str(stage))
    # тесты гоняет CI до слияния; на сервер они не попадают и память не занимают
    run("node", "--check", str(stage / "web/app.js"))
    print("web/app.js syntax PASS", flush=True)
    for name in FILES | {".env"}:
        src = ROOT / name
        if src.is_file():
            target = backup / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    settings = dotenv_values(ROOT / ".env")
    stopped = False
    migrated_accounts = False
    try:
        run("systemctl", "stop", *SERVICES)
        stopped = True
        for key, default in (("STATE_DB", "data/state.db"), ("TRADES_DB", "data/trades.db")):
            path = Path(settings.get(key) or default)
            if not path.is_absolute():
                path = ROOT / path
            if path.is_file():
                source = sqlite3.connect(path)
                destination = sqlite3.connect(backup / (key.lower() + ".db"))
                source.backup(destination)
                destination.close()
                source.close()
        acc_path = Path(settings.get("ACCOUNTS_FILE") or "data/accounts.json")
        if not acc_path.is_absolute():
            acc_path = ROOT / acc_path
        if acc_path.is_file():
            shutil.copy2(acc_path, backup / "accounts-before.json")
        for name in FILES:
            target = ROOT / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage / name, target)
        shutil.rmtree(ROOT / "tests", ignore_errors=True)   # прежние выкладки возили тесты на сервер
        migrated_accounts = True
        run(python, "-c", "from dotenv import load_dotenv; load_dotenv('.env'); import accounts; accounts.migrate_passwords()", cwd=ROOT)
        set_key(str(ROOT / ".env"), "MINI_APP_URL", "https://crownfail.shop/tagmarkets/app/")
        install_fcm_key(sys.argv[2] if len(sys.argv) > 2 else None)
        # Если служба работает под непривилегированным пользователем tagmarkets,
        # сохраняем ему владение data/logs и право чтения .env после root-миграций.
        if subprocess.run(["id", "tagmarkets"], capture_output=True).returncode == 0:
            subprocess.run(["chown", "-R", "tagmarkets:tagmarkets", str(ROOT / "data"), str(ROOT / "logs")], check=True)
            subprocess.run(["chown", "root:tagmarkets", str(ROOT / ".env")], check=True)
            os.chmod(ROOT / ".env", 0o640)
            subprocess.run(["chown", "root:tagmarkets", str(ROOT)], check=True)
            os.chmod(ROOT, 0o750)
        old_bot_service()
        run("systemctl", "start", *SERVICES)
        port = int(settings.get("WEBHOOK_PORT") or 8443)
        base = f"http://127.0.0.1:{port}"
        wait_for_service(base)
        probe(base, "/app/")
        try:
            probe(base, "/api/bootstrap")
        except HTTPError as exc:
            if exc.code != 401:
                raise
        else:
            raise RuntimeError("API unexpectedly allows unsigned access")
        run("systemctl", "is-active", *SERVICES)
        public = "https://crownfail.shop/tagmarkets/app/"
        for name in ("index.html", "app.js", "style.css"):
            url = public if name == "index.html" else urljoin(public, name) + f"?release={stamp}"
            expected = (ROOT / "web" / name).read_bytes()
            for attempt in range(3):
                try:
                    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; TagMarketsDeploy/1.0)"})
                    with urlopen(req, timeout=10) as response:
                        if response.status == 200 and response.read() == expected:
                            break
                except OSError:
                    pass
                if attempt == 2:
                    raise RuntimeError(f"Public mini-app serves outdated or unavailable {name}")
                time.sleep(2)
        print("Public mini-app assets PASS", flush=True)
    except Exception:
        # хвост журнала службы в лог выкладки — чтобы причину сбоя видно без захода на сервер
        subprocess.run(["journalctl", "-u", SERVICES[0], "-n", "40", "--no-pager"], check=False)
        if stopped:
            for source in backup.rglob("*"):
                if source.is_file() and source.relative_to(backup).as_posix() in FILES | {".env"}:
                    shutil.copy2(source, ROOT / source.relative_to(backup))
            if migrated_accounts and (backup / "accounts-before.json").is_file():
                shutil.copy2(backup / "accounts-before.json", acc_path)
            old_bot_service()
            run("systemctl", "restart", *SERVICES)
            print("Deployment rolled back; user databases were preserved", flush=True)
        raise
    try:
        run(python, "-c", "from dotenv import load_dotenv; load_dotenv('.env'); import accounts; from pathlib import Path; [accounts.encrypt_snapshot(str(p)) for p in Path('backup').glob('*/accounts-before.json')]", cwd=ROOT, capture_output=True)
    except subprocess.CalledProcessError:
        print("Warning: historical account backups still need credential migration", flush=True)
    print("Deployed. Backup:", backup)
    print("URL: https://crownfail.shop/tagmarkets/app/")
    try:
        prune()
    except OSError as exc:
        print("Warning: old snapshots were not pruned:", exc, flush=True)


if __name__ == "__main__":
    main()
