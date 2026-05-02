"""
Управление диалогами Telegram через Telethon.

Переменные окружения (файл .env рядом со скриптом):
  API_ID, API_HASH — с my.telegram.org
  TG_PHONE — номер в международном формате
  TG_PASSWORD — пароль 2FA (если включён)
  TELEGRAM_SESSION — имя файла сессии (по умолчанию telegram_cleanup)

Код входа из Telegram вводится в терминале при запросе.

Примеры:
  python telegram_cleanup.py list --limit 10
  python telegram_cleanup.py list --json chats_snapshot.json
  python telegram_cleanup.py delete --keep-file keep_ids.txt
  python telegram_cleanup.py delete --dry-run

Поведение delete:
  • Личный чат (не бот) — отзыв истории у вас и у собеседника там, где это даёт API (revoke).
  • Группа, супергруппа, канал — только ВЫХОД из чата, сама группа/канал для других не удаляется.
  • Боты — убрать диалог у себя, без revoke как у лички.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.types import Channel, Chat, User

load_dotenv()


def _require_env(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        print(f"В .env не задана переменная {name}", file=sys.stderr)
        sys.exit(1)
    return v


def build_client() -> TelegramClient:
    api_id = int(_require_env("API_ID"))
    api_hash = _require_env("API_HASH")
    session = os.environ.get("TELEGRAM_SESSION", "telegram_cleanup")
    return TelegramClient(session, api_id, api_hash)


def start_client(client: TelegramClient) -> None:
    """Подключение и вход: телефон и пароль из .env, код — из терминала."""
    phone = _require_env("TG_PHONE")
    password_raw = os.environ.get("TG_PASSWORD")
    if password_raw is None:
        password_raw = ""

    def password_cb() -> str:
        return password_raw

    def code_cb() -> str:
        return input("Введите код из Telegram: ").strip()

    client.start(
        phone=phone,
        password=password_cb,
        code_callback=code_cb,
    )


def load_keep_ids(path: Path) -> set[int]:
    if not path.is_file():
        return set()
    out: set[int] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.add(int(line))
    return out


def success_caption(entity: object) -> str:
    """Короткое пояснение после delete_dialog (не путать «удалил чат у всех» с выходом из группы)."""
    if isinstance(entity, User):
        if entity.bot:
            return "Диалог с ботом убран"
        return "Личный чат: очищено, история с отзывом где позволяет Telegram"
    if isinstance(entity, (Channel, Chat)):
        return "Вы вышли из группы/канала (чат у остальных не удалялся)"
    return "Готово"


def dryrun_caption(entity: object) -> str:
    if isinstance(entity, User):
        if entity.bot:
            return "удалить диалог с ботом"
        return "очистить личный чат (revoke)"
    if isinstance(entity, (Channel, Chat)):
        return "выйти из группы/канала (только уход, не удаление чата для других)"
    return "обработать"


def entity_kind(entity: object) -> str:
    if isinstance(entity, User):
        return "bot" if entity.bot else "user"
    if isinstance(entity, Chat):
        return "group"
    if isinstance(entity, Channel):
        if entity.megagroup:
            return "supergroup"
        return "channel"
    return type(entity).__name__


def dialog_display_name(dialog) -> str:
    if getattr(dialog, "title", None):
        return dialog.title
    ent = dialog.entity
    if isinstance(ent, User):
        parts = [ent.first_name or "", ent.last_name or ""]
        name = " ".join(p for p in parts if p).strip()
        if ent.username:
            name = f"{name} @{ent.username}" if name else f"@{ent.username}"
        return name or str(ent.id)
    return str(getattr(ent, "id", dialog.id))


async def cmd_list(client: TelegramClient, limit: int, json_path: Path | None) -> None:
    rows: list[dict] = []
    print(f"{'ID':<20} {'Тип':<12} Имя")
    print("-" * 60)
    async for dialog in client.iter_dialogs(limit=limit):
        row = {
            "id": dialog.id,
            "type": entity_kind(dialog.entity),
            "name": dialog_display_name(dialog),
        }
        rows.append(row)
        print(f"{dialog.id:<20} {row['type']:<12} {row['name']}")

    if json_path:
        json_path.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\nJSON сохранён: {json_path.resolve()}", file=sys.stderr)


async def cmd_delete(
    client: TelegramClient,
    keep_ids: set[int],
    dry_run: bool,
    dialog_limit: int | None,
) -> None:
    n = 0
    skipped = 0
    async for dialog in client.iter_dialogs(limit=dialog_limit):
        if dialog.id in keep_ids:
            skipped += 1
            continue
        revoke = isinstance(dialog.entity, User) and not getattr(dialog.entity, "bot", False)
        label = f"{dialog.id} ({entity_kind(dialog.entity)}) {dialog_display_name(dialog)}"
        try:
            if dry_run:
                print(f"[dry-run] {dryrun_caption(dialog.entity)}: {label}")
                n += 1
                continue
            await client.delete_dialog(dialog.entity, revoke=revoke)
            print(f"{success_caption(dialog.entity)} — {label}")
            n += 1
        except FloodWaitError as e:
            print(f"FloodWait {e.seconds}s, ждём…", file=sys.stderr)
            await asyncio.sleep(e.seconds)
            try:
                await client.delete_dialog(dialog.entity, revoke=revoke)
                print(f"{success_caption(dialog.entity)} (после ожидания) — {label}")
                n += 1
            except RPCError as err:
                print(f"Ошибка для {label}: {err}", file=sys.stderr)
        except RPCError as e:
            print(f"Ошибка для {label}: {e}", file=sys.stderr)

    print(
        f"\nГотово. Обработано удалений: {n}, пропущено (в keep-листе): {skipped}",
        file=sys.stderr,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram: список чатов и массовое удаление.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="Последние N диалогов: id, тип, имя")
    p_list.add_argument("--limit", type=int, default=10, help="Сколько диалогов (по умолчанию 10)")
    p_list.add_argument(
        "--json",
        type=Path,
        nargs="?",
        const=Path("chats_snapshot.json"),
        default=None,
        help="Сохранить список в JSON (по умолчанию chats_snapshot.json)",
    )

    p_del = sub.add_parser(
        "delete",
        help="Лички — очистка с revoke; группы/каналы — только выход (чат для других не удаляется)",
    )
    p_del.add_argument(
        "--keep-file",
        type=Path,
        default=Path("keep_ids.txt"),
        help="Файл: один числовой id в строке, чаты не удалять",
    )
    p_del.add_argument(
        "--dry-run",
        action="store_true",
        help="Только показать, что было бы удалено",
    )
    p_del.add_argument(
        "--max-dialogs",
        type=int,
        default=None,
        help="Ограничить число просмотренных диалогов (для теста)",
    )

    args = parser.parse_args()
    client = build_client()
    start_client(client)

    if args.command == "list":
        client.loop.run_until_complete(cmd_list(client, args.limit, args.json))
    else:
        keep = load_keep_ids(args.keep_file)
        if not keep and not args.dry_run:
            print(
                "Файл keep_ids.txt пуст или не найден — будут затронуты все диалоги.\n"
                "Для отмены добавьте id в keep_ids.txt или используйте --dry-run.",
                file=sys.stderr,
            )
            confirm = input("Продолжить удаление всех диалогов? введите YES: ")
            if confirm.strip() != "YES":
                print("Отменено.", file=sys.stderr)
                sys.exit(0)
        client.loop.run_until_complete(
            cmd_delete(client, keep, args.dry_run, args.max_dialogs)
        )

    client.disconnect()


if __name__ == "__main__":
    main()
