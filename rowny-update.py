#!/usr/bin/env python3
"""Prepare and test an RW System image with the Rowny patch."""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

UPSTREAM = "https://github.com/STEALTHNET-APP/STEALTHNET-RW-SYSTEM.git"
UPSTREAM_IMAGE = "ghcr.io/stealthnet-app/stealthnet-rw-system"
UPSTREAM_LABEL = "io.rowny.rw.upstream"
PATCH_LABEL = "io.rowny.rw.patch"
REVISION_LABEL = "org.opencontainers.image.revision"
PLATFORMS = ("linux/amd64", "linux/arm64")


def run(*args, cwd=None, read=False, check=True, quiet=False, env=None):
    return subprocess.run(
        args, cwd=cwd, check=check, text=True, capture_output=read or quiet, env=env,
    )


def git(repo, *args):
    return run("git", *args, cwd=repo, read=True).stdout.strip()


def extend_module_catalog(path):
    """Merge Rowny's modules when upstream also appends to module.rs."""
    text = path.read_text(encoding="utf-8")
    additions = {
        "OauthNative": (
            "Site", "Вход в приложение через Google и Яндекс",
            "Завершает вход из браузера в Rowny VPN. Использует настройки действующего модуля входа.",
            "Приложение Rowny VPN", "oauth_native",
        ),
        "AppNotifications": (
            "Marketing", "Уведомления Rowny VPN",
            "Публикует объявления для пользователей приложения Rowny VPN.",
            "Админка · приложение Rowny VPN", "app_notifications",
        ),
    }
    for variant in additions:
        if not re.search(rf"(?m)^\s*{variant},$", text):
            enum_start = text.index("pub enum ModuleId {")
            enum_end = text.index("\n}", enum_start)
            text = text[:enum_end] + f"\n    {variant}," + text[enum_end:]

    catalog_start = text.index("pub static CATALOG:")
    catalog_end = text.index("\n];", catalog_start)
    catalog = text[catalog_start:catalog_end]
    for variant, (group, title, description, where, _) in additions.items():
        if f"ModuleId::{variant}," not in catalog:
            catalog += (
                f"\n    info(\n        ModuleId::{variant},\n"
                f"        ModuleGroup::{group},\n"
                f"        \"{title}\",\n"
                f"        \"{description}\",\n"
                f"        \"{where}\",\n"
                "        false,\n    ),"
            )
    # Catalog entries include ModuleInfo struct literals; count top-level entries by
    # the module identifiers, whose number is also the enum's stable ordinal count.
    count = len(re.findall(r"ModuleId::\w+,", catalog))
    declared = re.search(r"(pub static CATALOG: \[ModuleInfo; )\d+(\] = \[)", catalog)
    if not declared:
        raise ValueError("Не найден размер каталога модулей RW System.")
    catalog = catalog[:declared.start()] + declared.group(1) + str(count) + declared.group(2) + catalog[declared.end():]
    text = text[:catalog_start] + catalog + text[catalog_end:]

    all_start = text.index("pub const ALL: [ModuleId;")
    all_end = text.index("\n    ];", all_start)
    all_block = text[all_start:all_end]
    for variant in additions:
        if f"ModuleId::{variant}," not in all_block:
            all_block += f"\n        ModuleId::{variant},"
    count = len(re.findall(r"ModuleId::\w+,", all_block))
    all_block = re.sub(r"(pub const ALL: \[ModuleId; )\d+(\] = \[)", rf"\g<1>{count}\g<2>", all_block, count=1)
    text = text[:all_start] + all_block + text[all_end:]

    anchor = '            ModuleId::TicketFiles => "ticket_files",'
    if anchor not in text:
        raise ValueError("Не найдено стабильное место для Rowny в сопоставлении модулей.")
    mapping = "\n".join(
        f'            ModuleId::{variant} => "{value}",'
        for variant, value in ((key, details[4]) for key, details in additions.items())
        if f'ModuleId::{variant} => ' not in text
    )
    text = text.replace(anchor, anchor + ("\n" + mapping if mapping else ""), 1)
    path.write_text(text, encoding="utf-8")


def extend_catalog_registry(path):
    text = path.read_text(encoding="utf-8")
    module_decl = "pub mod app_notifications;"
    if module_decl not in text:
        anchor = "pub mod app_api;"
        if anchor not in text:
            raise ValueError("Не найдено место для регистрации модуля уведомлений.")
        text = text.replace(anchor, anchor + "\n" + module_decl, 1)

    oauth = "        Arc::new(oauth::OauthModule),"
    if "Arc::new(oauth::NativeOauthModule)," not in text:
        if oauth not in text:
            raise ValueError("Не найден OAuth-модуль в реестре RW System.")
        text = text.replace(oauth, oauth + "\n        Arc::new(oauth::NativeOauthModule),", 1)
    native = "        Arc::new(oauth::NativeOauthModule),"
    if "Arc::new(app_notifications::AppNotificationsModule)," not in text:
        text = text.replace(native, native + "\n        Arc::new(app_notifications::AppNotificationsModule),", 1)

    test_anchor = "                ModuleId::Oauth,"
    tests_start = text.index("#[cfg(test)]")
    tests = text[tests_start:]
    if "ModuleId::OauthNative," not in tests:
        if test_anchor not in tests:
            raise ValueError("Не найден список ожидаемых модулей в тесте каталога.")
        tests = tests.replace(
            test_anchor,
            test_anchor + "\n                ModuleId::OauthNative,\n                ModuleId::AppNotifications,",
            1,
        )
        text = text[:tests_start] + tests
    elif "ModuleId::AppNotifications," not in tests:
        raise ValueError("Проверка каталога содержит только один из модулей Rowny.")
    path.write_text(text, encoding="utf-8")


def extend_module_page(path):
    text = path.read_text(encoding="utf-8")
    import_line = "import { AppNotifications } from './AppNotifications';"
    if import_line not in text:
        anchor = "import { OauthSetup } from './OauthSetup';"
        if anchor not in text:
            raise ValueError("Не найдено место для импорта интерфейса уведомлений.")
        text = text.replace(anchor, import_line + "\n" + anchor, 1)

    session = "const { reload, me } = useSession();"
    if session in text:
        text = text.replace(session, "const { reload, me, can } = useSession();", 1)
    elif "const { reload, me, can } = useSession();" not in text:
        raise ValueError("Не найдено получение разрешений администратора модулей.")

    anchor = "      {cfg.schema.length === 0 && INLINE_SCREENS[view.info.id] ? ("
    if "view.info.id === 'app_notifications' ? (" not in text:
        if anchor not in text:
            raise ValueError("Не найдено место для интерфейса модуля уведомлений.")
        replacement = (
            "      {view.info.id === 'app_notifications' ? (\n"
            "        view.active && <AppNotifications canPublish={can('marketing')} />\n"
            "      ) : cfg.schema.length === 0 && INLINE_SCREENS[view.info.id] ? ("
        )
        text = text.replace(anchor, replacement, 1)
    path.write_text(text, encoding="utf-8")


def extend_server_tests(path):
    text = path.read_text(encoding="utf-8")
    module_decl = "mod app_notifications;"
    if module_decl not in text:
        anchor = "mod app_links;"
        if anchor not in text:
            raise ValueError("Не найдено место для тестов уведомлений приложения.")
        text = text.replace(anchor, anchor + "\n" + module_decl, 1)
    path.write_text(text, encoding="utf-8")


def prepare(repo, ref, patch, worktree):
    source = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if worktree.exists():
        raise ValueError(f"Путь уже существует: {worktree}")
    if not patch.is_file():
        raise ValueError(f"Патч не найден: {patch}")
    run("git", "worktree", "add", "--detach", str(worktree), source, cwd=repo)
    if run("git", "apply", "--index", "--3way", str(patch), cwd=worktree, check=False).returncode:
        conflicts = git(worktree, "diff", "--name-only", "--diff-filter=U").splitlines()
        resolvers = {
            "crates/sn-domain/src/module.rs": extend_module_catalog,
            "crates/sn-modules/src/catalog/mod.rs": extend_catalog_registry,
            "crates/sn-server/src/tests.rs": extend_server_tests,
            "web/src/admin/modules/ModulePage.tsx": extend_module_page,
        }
        if not conflicts or any(path not in resolvers for path in conflicts):
            raise ValueError(f"Патч требует ручного переноса. Конфликты остались в {worktree}.")
        # Restore only conflicted upstream files, then merge Rowny's additions while
        # retaining modules and UI added by newer upstream commits.
        for path in conflicts:
            run("git", "checkout", source, "--", path, cwd=worktree)
            resolvers[path](worktree / path)
            run("git", "add", path, cwd=worktree)
    run(
        "git", "-c", "user.name=Rowny VPN builds", "-c", "user.email=builds@rowny.invalid",
        "commit", "-m", f"Add Rowny features to RW System {source}", cwd=worktree,
    )
    print(f"Исходники готовы: {worktree} ({git(worktree, 'rev-parse', 'HEAD')})", flush=True)


def image_source(worktree):
    if git(worktree, "status", "--porcelain"):
        raise ValueError("Закоммитьте разрешённые правки в отдельном worktree перед сборкой.")
    if git(worktree, "rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("Нужна полная история Git для номера сборки RW System.")
    lineage = git(worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()
    if len(lineage) != 2:
        raise ValueError("Сборка должна состоять из одного коммита патча поверх коммита RW System.")
    revision, source = lineage
    git(worktree, "grep", "-q", "/auth/oauth/native/start/", revision, "--",
        "crates/sn-server/src/routes/client_oauth.rs")
    git(worktree, "cat-file", "-e", f"{revision}:crates/sn-store/src/rowny_schema_v1.sql")
    manifest = tomllib.loads((worktree / "Cargo.toml").read_text(encoding="utf-8"))
    prefix, _, _ = manifest["workspace"]["package"]["version"].rpartition(".")
    version = f"{prefix}.{git(worktree, 'rev-list', '--count', source)}"
    return revision, source, version


def wait_for(*command):
    deadline = time.monotonic() + 75
    while True:
        result = run(*command, check=False, quiet=True)
        if result.returncode == 0:
            return result.stdout.strip()
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Проверка контейнера не прошла: {' '.join(command)}")
        time.sleep(2)


def smoke(image):
    network = f"rowny-check-{secrets.token_hex(6)}"
    database = f"{network}-db"
    app = f"{network}-app"
    password = secrets.token_hex(24)
    url = f"postgresql://stealthnet:{password}@postgres:5432/stealthnet"
    key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    run("docker", "network", "create", network, quiet=True)
    try:
        run("docker", "run", "-d", "--name", database, "--network", network,
            "--network-alias", "postgres", "-e", "POSTGRES_USER=stealthnet",
            "-e", "POSTGRES_DB=stealthnet", "-e", f"POSTGRES_PASSWORD={password}",
            "postgres:16-alpine", quiet=True)
        wait_for("docker", "exec", database, "pg_isready", "-h", "127.0.0.1",
                 "-U", "stealthnet", "-d", "stealthnet")
        env = ("-e", f"DATABASE_URL={url}", "-e", f"SN_SECRET_KEY={key}",
               "-e", "SN_PUBLIC_URL=https://rowny-test.example",
               "-e", "SN_RUN_WORKER=false", "-e", "SN_RUN_BOT=false",
               "-e", "SN_UPDATE_CHECK=false")
        migration = run("docker", "run", "--rm", "--network", network, *env,
                        image, "migrate", check=False, quiet=True)
        if migration.returncode:
            raise RuntimeError("Образ не смог применить миграции к тестовой базе.")
        run("docker", "run", "-d", "--name", app, "--network", network, *env, image, quiet=True)
        wait_for("docker", "exec", app, "curl", "-fsS", "http://127.0.0.1:8080/api/health")
        site = json.loads(wait_for(
            "docker", "exec", app, "curl", "-fsS", "http://127.0.0.1:8080/api/public/site",
        ))
        if site.get("oauth_native") is not False:
            raise RuntimeError("В запущенном образе отсутствует проверяемый модуль OAuth Rowny.")
    finally:
        run("docker", "rm", "-f", "-v", app, database, check=False, quiet=True)
        run("docker", "network", "rm", network, check=False, quiet=True)


def publish_image(candidate, repository, source, *, verify_channel=None):
    run("docker", "push", candidate)
    if verify_channel is not None:
        verify_channel()
    cli_tag = f"{repository}:sha-{source}"
    old = run("docker", "manifest", "inspect", cli_tag, read=True, check=False)
    if old.returncode:
        if not missing_image(old.stderr):
            raise RuntimeError("Не удалось проверить тег сборки для CLI. Тег main оставлен прежним.")
        run("docker", "tag", candidate, cli_tag)
        run("docker", "push", cli_tag)
    else:
        # A stock installation may refer to this tag directly. Replacing it
        # in place can make Compose recreate the app outside the migration check.
        print(f"Тег {cli_tag} уже опубликован. Повторную сборку получит обновление из админки.")
    channel = f"{repository}:main"
    run("docker", "tag", candidate, channel)
    run("docker", "push", channel)


def check_repository(repository):
    if not isinstance(repository, str) or not re.fullmatch(
        r"ghcr\.io/[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*", repository,
    ):
        raise ValueError("Укажите собственный репозиторий образов ghcr.io/<владелец>/<имя>.")
    if repository == UPSTREAM_IMAGE:
        raise ValueError("Для сборок Rowny требуется отдельный репозиторий образов.")


def build(worktree, repository, platform, push, *, patch_digest=None, verify_channel=None):
    check_repository(repository)
    revision, source, version = image_source(worktree)
    candidate = f"{repository}:sha-{revision}"
    built_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    labels = ["--label", f"{UPSTREAM_LABEL}={source}"]
    if patch_digest:
        labels.extend(("--label", f"{PATCH_LABEL}={patch_digest}"))
    ci_repository = os.environ.get("GITHUB_REPOSITORY", "")
    if os.environ.get("GITHUB_ACTIONS") == "true" and repository == f"ghcr.io/{ci_repository.lower()}":
        labels.extend(("--label", f"org.opencontainers.image.source=https://github.com/{ci_repository}"))
    run("docker", "build", "--platform", platform, "--tag", candidate,
        *labels,
        "--build-arg", f"SN_COMMIT={revision}", "--build-arg", f"SN_VERSION={version}",
        "--build-arg", f"SN_BUILT_AT={built_at}", ".", cwd=worktree)
    smoke(candidate)
    if push:
        publish_image(candidate, repository, source, verify_channel=verify_channel)
    print(f"Образ проверен: {candidate}", flush=True)
    return candidate


def missing_image(message):
    detail = message.lower()
    return not any(word in detail for word in ("unauthorized", "denied", "forbidden")) and any(
        word in detail for word in ("manifest unknown", "no such manifest", "not found")
    )


def registry_labels(image, platform, *, missing_ok=False):
    result = run("docker", "buildx", "imagetools", "inspect", image,
                 "--format", "{{json .Image}}", read=True, check=False)
    if result.returncode:
        if missing_ok and missing_image(result.stderr):
            return None
        raise RuntimeError(f"Не удалось прочитать образ {image}. Проверьте доступ к реестру и Docker Buildx.")
    info = json.loads(result.stdout)
    if not isinstance(info, dict):
        raise ValueError(f"Реестр вернул неполные метаданные для {image}.")
    os_name, arch = platform.split("/")
    if "config" not in info:
        info = info.get(platform) or info.get(platform + "/v8") or {}
    if info.get("os") != os_name or info.get("architecture") != arch:
        raise ValueError(f"В {image} отсутствует сборка для {platform}.")
    return info["config"].get("Labels") or {}


def patch_checksum(path):
    # The bundle may be unpacked with different text line endings.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def prepared_tree(repo, source, patch, builds, checksum):
    builds.mkdir(parents=True, exist_ok=True)
    worktree = builds / f"{source[:12]}-{checksum[:12]}"
    if not worktree.exists():
        prepare(repo, source, patch, worktree)
    if image_source(worktree)[1] != source:
        raise ValueError(f"Готовый worktree не соответствует исходникам {source}: {worktree}")
    return worktree


def sync(repo, patch, builds, repository, platform, push):
    check_repository(repository)
    run("git", "fetch", "origin", "main", cwd=repo)
    source = git(repo, "rev-parse", "FETCH_HEAD^{commit}")
    changes = patch_checksum(patch)
    worktree = prepared_tree(repo, source, patch, builds, changes)
    build(worktree, repository, platform, push, patch_digest=changes)


@contextmanager
def update_lock(path):
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Обновление уже выполняется или файл блокировки недоступен.") from error
        yield


def init_config(path, repository, platform, publish, install_dir=None):
    check_repository(repository)
    with path.open("x", encoding="utf-8") as file:
        file.write(
            f'image_repo = "{repository}"\nplatform = "{platform}"\n'
            f'publish = {str(publish).lower()}\n'
            'repo = "STEALTHNET-RW-SYSTEM"\nbuilds = "builds"\npatch = "rowny-core.patch"\n'
        )
        if install_dir is not None:
            file.write(f"install_dir = {json.dumps(str(install_dir.resolve()), ensure_ascii=False)}\n")
    print(f"Настройки сохранены в {path}.")


def configured_platform(value):
    if value == "auto":
        value = run("docker", "info", "--format", "{{.OSType}}/{{.Architecture}}", read=True).stdout.strip()
        value = {"linux/x86_64": "linux/amd64", "linux/aarch64": "linux/arm64"}.get(value, value)
    if value not in PLATFORMS:
        raise ValueError("Укажите в конфигурации linux/amd64 или linux/arm64.")
    return value


def read_config(config_file):
    try:
        with config_file.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError as error:
        raise ValueError(f"Файл {config_file} отсутствует. Сначала выполните команду init.") from error


def update(config_file, *, check_only=False, bootstrap=False):
    config = read_config(config_file)
    repository = config.get("image_repo")
    check_repository(repository)
    push = config.get("publish", False)
    if not isinstance(push, bool):
        raise ValueError("Поле publish должно иметь значение true или false.")
    if bootstrap and (check_only or not push):
        raise ValueError("Первый выпуск требует включённой публикации.")
    platform = configured_platform(config.get("platform", "auto"))
    root = config_file.parent
    with update_lock(config_file.with_suffix(".lock")):
        refresh_release(
            root / config.get("repo", "STEALTHNET-RW-SYSTEM"),
            root / config.get("patch", "rowny-core.patch"),
            root / config.get("builds", "builds"),
            repository, platform, push, check_only=check_only, bootstrap=bootstrap,
        )


def verify_channel_source(repo, source, current):
    if current is None:
        return
    previous = current.get(UPSTREAM_LABEL, "")
    if not re.fullmatch("[0-9a-f]{40}", previous):
        raise ValueError("У текущего образа нет метки исходников Rowny. Проверьте адрес канала.")
    if run("git", "merge-base", "--is-ancestor", previous, source, cwd=repo, check=False).returncode:
        raise ValueError("Канал Rowny уже содержит более новые или несовместимые исходники.")


def refresh_release(repo, patch, builds, repository, platform, push, *, check_only=False, bootstrap=False):
    checksum = patch_checksum(patch)
    official = registry_labels(f"{UPSTREAM_IMAGE}:main", "linux/amd64")
    source = official.get(REVISION_LABEL, "")
    if not re.fullmatch("[0-9a-f]{40}", source):
        raise ValueError("У официального образа RW System отсутствует контрольный коммит.")
    channel = f"{repository}:main"
    current = registry_labels(channel, platform, missing_ok=True) if (push or check_only) and not bootstrap else None
    if current and current.get(UPSTREAM_LABEL) == source and current.get(PATCH_LABEL) == checksum:
        print(f"Канал Rowny уже содержит сборку {source[:12]} с текущим патчем.")
        return
    if check_only:
        print(f"Официальная сборка {source[:12]} ещё не выпущена в канале Rowny с текущим патчем.")
        return
    if repo.exists():
        if git(repo, "remote", "get-url", "origin").removesuffix(".git") != UPSTREAM.removesuffix(".git"):
            raise ValueError(f"Origin клона {repo} должен указывать на официальный RW System.")
        run("git", "fetch", "origin", "main", cwd=repo)
    else:
        run("git", "clone", "--branch", "main", UPSTREAM, str(repo))
    git(repo, "merge-base", "--is-ancestor", source, "origin/main")
    verify_channel_source(repo, source, current)
    worktree = prepared_tree(repo, source, patch, builds, checksum)
    def check_before_promotion():
        verify_channel_source(repo, source, registry_labels(channel, platform, missing_ok=True))

    build(worktree, repository, platform, push, patch_digest=checksum,
          verify_channel=check_before_promotion if push else None)


def host_update(root, repository):
    check_repository(repository)
    keys = ("SN_IMAGE", "SN_IMAGE_REPO", "SN_UPDATE_REGISTRY", "SN_UPDATE_REPOSITORY", "SN_UPDATE_TAG")
    values = {}
    for line in (root / "deploy/.env").read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() in keys:
            values[name.strip()] = value.strip().strip("\"'")
    if (values.get("SN_IMAGE_REPO"), values.get("SN_UPDATE_REGISTRY"),
            values.get("SN_UPDATE_REPOSITORY"), values.get("SN_UPDATE_TAG")) != (
            repository, "https://ghcr.io", repository.removeprefix("ghcr.io/"), "main"):
        raise ValueError("Настройки deploy/.env должны указывать на один канал Rowny.")
    if (git(root, "status", "--porcelain", "--untracked-files=no")
            or git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}") != "origin/main"):
        raise ValueError("CLI-обновлению нужен чистый установочный клон, отслеживающий origin/main.")
    current = values.get("SN_IMAGE") or "stealthnet:local"
    if run("docker", "image", "inspect", current, check=False, quiet=True).returncode:
        raise ValueError("Текущий образ панели отсутствует локально. Используйте обновление из админки.")
    run("git", "fetch", "origin", "main", cwd=root)
    source = git(root, "rev-parse", "FETCH_HEAD^{commit}")
    git(root, "merge-base", "--is-ancestor", "HEAD", source)
    candidate = f"{repository}:sha-{source}"
    if run("docker", "pull", candidate, check=False).returncode:
        raise ValueError(f"Готовый образ Rowny отсутствует: {candidate}. Обновление не запущено.")
    marker = run(
        "docker", "image", "inspect", "-f", '{{index .Config.Labels "io.rowny.rw.upstream"}}',
        candidate, read=True,
    ).stdout.strip()
    if marker != source:
        raise ValueError("Образ не имеет метки сборки Rowny для этого коммита. Обновление не запущено.")
    env = {key: value for key, value in os.environ.items() if key != "SN_BUILD"}
    env["SN_IMAGE_REPO"] = repository
    run("sh", str(root / "install.sh"), "update", cwd=root, env=env)


def image_arguments(parser):
    parser.add_argument("--image-repo", required=True)
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    parser.add_argument("--push", action="store_true", help="опубликовать образ после успешной проверки")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("rowny-update.toml"))
    commands = parser.add_subparsers(dest="command", required=True)
    default_patch = Path(__file__).with_name("rowny-core.patch")
    source = commands.add_parser("prepare", help="применить патч в отдельном worktree")
    source.add_argument("--repo", type=Path, required=True)
    source.add_argument("--ref", default="origin/main")
    source.add_argument("--patch", type=Path, default=default_patch)
    source.add_argument("--worktree", type=Path, required=True)
    image = commands.add_parser("build", help="собрать образ и проверить его в тестовом контейнере")
    image.add_argument("--worktree", type=Path, required=True)
    image_arguments(image)
    refresh = commands.add_parser("sync", help="получить свежий upstream, применить патч и собрать образ")
    refresh.add_argument("--repo", type=Path, required=True)
    refresh.add_argument("--patch", type=Path, default=default_patch)
    refresh.add_argument("--builds", type=Path, required=True)
    image_arguments(refresh)
    host = commands.add_parser("host-update", help="проверить образ Rowny и вызвать штатный updater")
    host.add_argument("--install-dir", type=Path)
    host.add_argument("--image-repo")
    init = commands.add_parser("init", help="сохранить настройки сборки один раз")
    init.add_argument("--image-repo", required=True)
    init.add_argument("--platform", choices=("auto", *PLATFORMS), default="auto")
    init.add_argument("--publish", action="store_true", help="разрешить публикацию из команды update")
    init.add_argument("--install-dir", type=Path, help="запомнить путь к панели для host-update")
    release = commands.add_parser("update", help="подготовить последнюю проверенную версию RW System")
    release.add_argument("--check", action="store_true", help="проверить канал без сборки и публикации")
    release.add_argument("--bootstrap", action="store_true", help="первый выпуск в новом репозитории образов")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.repo.resolve(), args.ref, args.patch.resolve(), args.worktree.resolve())
        elif args.command == "build":
            build(args.worktree.resolve(), args.image_repo, args.platform, args.push)
        elif args.command == "sync":
            sync(args.repo.resolve(), args.patch.resolve(), args.builds.resolve(),
                 args.image_repo, args.platform, args.push)
        elif args.command == "host-update":
            if args.install_dir and args.image_repo:
                root, repo = args.install_dir, args.image_repo
            else:
                config = read_config(args.config)
                root = args.install_dir or config.get("install_dir")
                repo = args.image_repo or config.get("image_repo")
            if not root:
                raise ValueError("Укажите install_dir в конфигурации или передайте --install-dir.")
            host_update((args.config.resolve().parent / root).resolve(), repo)
        elif args.command == "init":
            init_config(args.config.resolve(), args.image_repo, args.platform, args.publish, args.install_dir)
        else:
            update(args.config.resolve(), check_only=args.check, bootstrap=args.bootstrap)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            # Commands may contain the disposable smoke database's credentials.
            error = error.stderr if error.stderr and error.cmd[0] == "git" else "Внешняя команда завершилась ошибкой."
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
