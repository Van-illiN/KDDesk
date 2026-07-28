# CLAUDE.md

Памятка для будущих сессий Claude Code в этом репозитории. Не дублирует
README.md/PROJECT_PLAN.md — только то, что нужно знать до первого чтения
кода.

## О проекте

**KDDesk** — desktop-приложение удалённого доступа (аналог AnyDesk) на
Python: aiortc (WebRTC) + FastAPI-сигналинг + PySide6 GUI, монорепо из
трёх независимых модулей.

## Карта модулей

```
signaling-server/   FastAPI: /health + WebSocket-сигналинг (/ws/{device_id})
client/              host.py / controller.py (консоль) + app/gui (GUI)
shared/               protocol.py — общий формат сообщений
```

- Каждый модуль — независимый uv-проект со своим `pyproject.toml`,
  `.venv`, `ruff`/`mypy`-конфигом.
- `shared/` подключается к `client/` и `signaling-server/` как **editable
  path-зависимость** (`[tool.uv.sources]`), а не через общий workspace —
  поэтому `shared/` обязан физически лежать рядом с `client/` и
  `signaling-server/` (соседняя директория), это не переносимый отдельно
  пакет. Импортируется как `import protocol` в обоих модулях.
- `pyproject.toml`-имена пакетов (`remotedesk-client`,
  `remotedesk-shared`, `remotedesk-signaling-server`) — внутренние
  идентификаторы, сознательно не переименованы при переходе продукта на
  имя KDDesk (этап 7.0) — пользователь их не видит.
  ## Версии сборки

Разряды X.Y.Z — не классический semver (закреплено в `PROJECT_PLAN.md`,
этап 8Д):

| Разряд | Смысл | `min_supported_version` |
|---|---|---|
| Z | фиксы, обновление необязательно | переносится с сервера без изменений |
| Y | важное изменение, обновиться нужно | = новая версия |
| X | слом протокола, сборки разных X не соединяются | = новая версия |

- `min_supported_version` выводится из того, какой разряд изменился.
  **Выбор разряда — решение человека, автоинкремента нет**: по дифу не
  видно, что правка в `verification.py` ломает канал `auth`, а правка в
  `viewer_window.py` — нет.
- Источник истины — `client/app/version.py` (`__version__`).
  `client/pyproject.toml` `[project].version` поднимается тем же
  коммитом, расхождение ловит `client/tests/test_version.py`.
  `installer.iss` берёт версию из `build.ps1` через `KDDESK_VERSION`;
  имя папки установки версию не содержит — иначе ломаются обновление,
  автозапуск и разрешения фаервола.
- Изменения только в документации версию **не поднимают**.
- Страховка в `release.ps1`: если с прошлого git-тега менялись
  `shared/protocol.py`, `client/app/webrtc/verification.py` или
  `client/app/webrtc/host_session.py`, а поднят только Z — выкладка
  отклоняется до явного `-Force`.
- **Каждый отчёт по задаче заканчивается разделом «Версия сборки»** — см.
  раздел «Правила процесса».

## Команды

В каждой из трёх директорий модуля (`shared/`, `signaling-server/`, `client/`):

```powershell
uv run ruff check .
uv run ruff format --check .
uv run mypy app        # в client/ — uv run mypy app release_tools.py gen_release_key.py
                       # в shared/ — uv run mypy protocol.py update_manifest.py
uv run pytest
```

Интеграционные тесты (реальный WebRTC-хендшейк, отдельным процессом
поднимают сигнальный сервер — не входят в обычный `pytest`):

```powershell
cd client
uv run pytest tests/test_reconnect_after_stop.py -m integration --override-ini=addopts=
```

Сборка `.exe` (только `client/`):

```powershell
cd client
.\build.ps1
uv run python check_build.py
```

Подготовка файлов для Project knowledge (stdlib-only, без зависимостей):

```powershell
uv run python tools/export_knowledge.py
```

## Принятые решения (с причинами — не переоткрывать без веской причины)

- **Пароль проверяется на стороне хоста (peer-to-peer) через HMAC**, не
  на сигнальном сервере — сервер пароль никогда не видит, иначе E2EE-
  верификация отпечатков сертификатов теряет смысл (сервер сам мог бы
  провести MITM).
- **Rate limiter — in-memory sliding window**, не `slowapi`: `slowapi`
  ограничивает HTTP-запросы, а лимитировать нужно WebSocket-сообщения
  `OFFER`, для которых он не подходит.
- **PyInstaller, режим `onedir`** (не `onefile`, не `Nuitka`): проще с
  нативными зависимостями `aiortc`; `onefile` каждый раз распаковывает
  сотни МБ во временную папку (медленный старт) и чаще ловит ложные
  срабатывания антивирусов.
- **ICE-конфигурация (STUN/TURN) приходит от сервера в payload
  REGISTER-ack**, не хардкожена в клиенте: смена STUN/TURN-адреса не
  требует пересборки `.exe`, TURN-креды по определению короткоживущие и
  не годятся для хардкода. Fallback на дефолтный Google STUN, если сервер
  ничего не прислал (старый сервер / TURN не настроен) — обязателен, это
  единственный способ тестировать без реального VPS.
- **TURN-креды — схема coturn `use-auth-secret`, HMAC-SHA1**: это
  требование протокола coturn REST API, не выбор алгоритма проекта.
- **Никаких новых runtime-зависимостей без явного обоснования** — если
  задача, кажется, требует новую зависимость, сначала объяснить, почему
  нельзя обойтись stdlib/уже используемым стеком.

## Правила процесса

- Для полноценных этапов — Plan Mode (сначала план, потом изменения);
  для маленьких точечных задач (как эта) можно без него.
- `TODO(этап 7)` — проверяется только на реальном VPS/coturn/домене;
  `TODO(prod)` — продакшн-улучшения, не блокирующие текущий этап (пример:
  перенос rate limiter'а в Redis при нескольких инстансах сервера).
- **`tools/knowledge_manifest.txt` и статус в `PROJECT_PLAN.md`
  обновляются в той же задаче**, где добавляются/удаляются файлы — не
  отдельным шагом позже.

- `README.md` и `PROJECT_PLAN.md` — на русском.
- Каждый отчёт по задаче заканчивается двумя разделами: «Версия сборки»
  (см. ниже) и «Что добавить в Project knowledge».

## Текущий этап

Этап 7 (VPS) — подготовка 7.0 завершена, остались 7.1/7.4/7.5.
