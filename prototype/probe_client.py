# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = ["aiohttp>=3.10", "beautifulsoup4>=4.12"]
# ///
"""Той самий вхід, але кодом САМОЇ інтеграції (`api.py` + `parser.py`), без Home Assistant.

Навіщо: прото́тип probe.py — ручна реалізація входу, і її «Картки не знайдено» може бути
її власним багом. Цей скрипт жене живий сайт через `FajnaClient` — рівно так, як це робить
координатор у HA (сесія з DummyCookieJar, крок за кроком). Якщо тут вхід проходить до SMS —
баг у probe.py. Якщо й тут «відхилено на phone» — значить, зламана сама інтеграція.

Запуск у СВОЄМУ терміналі (питає телефон, SMS-код, пароль):

    uv run prototype/probe_client.py

Секрети на екран не виводяться. Нічого не зберігається.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import getpass
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

import aiohttp

OUT = Path(__file__).resolve().parent / "out"
TOKEN_FILE = OUT / "client_token.json"
WATCH_LOG = OUT / "watch_client.log"

# --- Підвантажуємо чотири модулі інтеграції як окремий пакет (без HA-шного __init__). ---
_SRC = Path(__file__).resolve().parent.parent / "custom_components" / "fajna_clinic"
_TMP = Path(tempfile.mkdtemp(prefix="fajna_lib_"))
_PKG = _TMP / "fajna_clinic"
_PKG.mkdir()
(_PKG / "__init__.py").write_text("")
for _name in ("const.py", "models.py", "parser.py", "api.py"):
    shutil.copy(_SRC / _name, _PKG / _name)
sys.path.insert(0, str(_TMP))

from fajna_clinic.api import (  # noqa: E402
    AuthExpired,
    FajnaClient,
    FajnaError,
    LoginRejected,
    decode_token,
)
from fajna_clinic.const import FIELD_PASSWORD, FIELD_PHONE, FIELD_PIN  # noqa: E402


def normalize_phone(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 10 and digits.startswith("0"):
        digits = "38" + digits
    if len(digits) == 12 and digits.startswith("380"):
        return "+" + digits
    return raw


def ask(field: str) -> str:
    if field == FIELD_PHONE:
        return normalize_phone(input("  Номер телефону: "))
    if field == FIELD_PIN:
        return input("  SMS-код: ").strip()
    if field == FIELD_PASSWORD:
        return getpass.getpass("  Пароль: ")
    return input(f"  Значення для «{field}»: ")


def session_marker(token: str) -> str:
    """Короткий відбиток `sessionId` із токена — щоб бачити ротацію, не показуючи сам id."""
    try:
        sid = decode_token(token).get("sessionId", "")
    except Exception:
        sid = ""
    short = hashlib.sha256(str(sid).encode()).hexdigest()[:8] if sid else "немає"
    return f"sessionId#{short}"


async def do_login(client: FajnaClient) -> str:
    print("== Вхід кодом інтеграції ==")
    field: str | None = await client.start_login()
    step = 0
    while field is not None:
        step += 1
        print(f"-- Крок {step}: сайт просить поле «{field}»")
        value = ask(field)
        if field == FIELD_PHONE:
            print(f"   (надсилаю {value})")
        field = await client.submit(value)
    token = client.token
    assert token
    claims = decode_token(token)
    print("\nВхід ПРОЙДЕНО.")
    print(f"  поля JWT: {sorted(claims)}; ім'я: {claims.get('name')!r}; {session_marker(token)}")
    return token


RECHECKS = 5
RECHECK_PAUSE = 120  # секунд


async def describe_answer(client: FajnaClient) -> str:
    """Що саме відповів сайт: статус, редірект, заголовок сторінки. Без даних кабінету."""
    from fajna_clinic.const import ACCOUNT_PATH

    try:
        status, html, location = await client._request("GET", ACCOUNT_PATH)
    except FajnaError as err:
        return f"запит не вдався: {err!r}"
    title = ""
    if "<title>" in html:
        title = html.split("<title>", 1)[1].split("</title>", 1)[0].strip()[:80]
    fields = [n for n in ("phone", "pin", "password") if f'name="{n}"' in html]
    return f"статус {status}, редірект {location or '—'}, title «{title}», поля входу {fields}"


def log_line(line: str) -> None:
    print(line, flush=True)
    OUT.mkdir(exist_ok=True)
    with WATCH_LOG.open("a") as f:
        f.write(line + "\n")


async def watch(client: FajnaClient, minutes: int) -> None:
    """Опитує кабінет що `minutes` хв, рівно як координатор HA (той самий клієнт,
    `fetch_account`). Пише, чи сервер видав НОВИЙ токен і чи змінився `sessionId` —
    тобто чи продовжується сесія від активності, і скільки вона живе. Найсвіжіший
    токен кладемо у файл: `--resume` продовжить після перерви без повторного входу."""
    started = datetime.now(UTC)
    token = client.token
    assert token
    TOKEN_FILE.write_text(json.dumps({"saved_at": started.isoformat(), "token": token}))
    log_line(
        f"\n== Спостереження що {minutes} хв (як HA). Журнал: {WATCH_LOG}. Ctrl+C спиняє ==\n"
        f"{started:%Y-%m-%d %H:%M} UTC  старт  {session_marker(token)}"
    )
    while True:
        await asyncio.sleep(minutes * 60)
        now = datetime.now(UTC)
        age = (now - started).total_seconds() / 3600
        try:
            data = await client.fetch_account()
        except AuthExpired:
            log_line(
                f"{now:%Y-%m-%d %H:%M} UTC  +{age:.1f} год  СХОЖЕ НА КІНЕЦЬ СЕСІЇ: "
                f"{await describe_answer(client)}"
            )
            # HA тут одразу просить вхід. Перевіряємо, чи це не короткий збій.
            for attempt in range(1, RECHECKS + 1):
                await asyncio.sleep(RECHECK_PAUSE)
                try:
                    await client.list_persons()
                except AuthExpired:
                    log_line(f"   повторна перевірка {attempt}/{RECHECKS}: досі «мертва»")
                    continue
                except FajnaError as err:
                    log_line(f"   повторна перевірка {attempt}/{RECHECKS}: помилка {err!r}")
                    continue
                log_line(
                    f"   ОЖИЛА через {attempt * RECHECK_PAUSE // 60} хв: це був збій, "
                    "а HA на ньому попросив би вхід"
                )
                break
            else:
                log_line(f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC  СЕСІЯ ПОМЕРЛА остаточно")
                return
            continue
        except FajnaError as err:
            log_line(f"{now:%Y-%m-%d %H:%M} UTC  +{age:.1f} год  тимчасова помилка: {err!r}")
            continue
        new_token = client.token
        rotated = new_token != token
        if rotated and new_token:
            marker = session_marker(new_token)
            same_sid = session_marker(token) == marker
            note = f"НОВИЙ токен ({marker}, {'той самий sessionId' if same_sid else 'ІНШИЙ sessionId'})"
            token = new_token
            TOKEN_FILE.write_text(json.dumps({"saved_at": now.isoformat(), "token": token}))
        else:
            note = "токен без змін"
        log_line(
            f"{now:%Y-%m-%d %H:%M} UTC  +{age:.1f} год  жива, карток {len(data.persons)}  {note}"
        )


def watch_minutes() -> int | None:
    if "--watch" in sys.argv:
        i = sys.argv.index("--watch")
        return int(sys.argv[i + 1]) if i + 1 < len(sys.argv) else 30
    return None


async def main() -> None:
    minutes = watch_minutes()
    resume = "--resume" in sys.argv
    # Рівно як create_client() у HA: сесія, що НЕ зберігає cookie (клієнт веде токен сам).
    session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    try:
        if resume:
            if not TOKEN_FILE.exists():
                sys.exit("Збереженого токена немає: спершу запустіть без --resume.")
            saved = json.loads(TOKEN_FILE.read_text())
            client = FajnaClient(session, saved["token"])
            print(f"Продовжую зі збереженого токена від {saved['saved_at']} ({session_marker(saved['token'])}).")
        else:
            client = FajnaClient(session)
            await do_login(client)
        if minutes is not None:
            await watch(client, minutes)
        else:
            # Разова перевірка: що відповідає сайт на цей токен просто зараз.
            print(f"Відповідь сайту: {await describe_answer(client)}")
            names = await client.list_persons()
            print(f"Сесія ЖИВА, карток: {len(names)}")
    except LoginRejected as err:
        print(f"\n!! Сайт ВІДХИЛИВ крок «{err.args[0]}» (та сама форма знову): вхід інтеграції зламано.")
    except AuthExpired as err:
        print(f"\n!! Сесія не діє: {err!r}")
    except FajnaError as err:
        print(f"\n!! Помилка клієнта: {err!r}")
    finally:
        await session.close()
        shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
