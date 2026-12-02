# datalens-mcp

MCP-сервер для управления [Yandex DataLens](https://datalens.yandex.cloud/) по API: датасеты, чарты,
дашборды, вкладки, воркбуки и коллекции. Транспорт — stdio: сервер запускается локально у того, кто
подключает клиента MCP (Claude Code, Claude Desktop и др.), ключ сервисного аккаунта остаётся на этой машине.

## Установка

Нужен Python ≥ 3.10.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`mcp` 2.x переименовал `FastMCP`, поэтому версия закреплена `<2`.

## Авторизация

Сервисный аккаунт Yandex Cloud с авторизованным ключом (JSON) и ролью `datalens.admin` на организации
(для записи; для чтения достаточно роли с правом чтения), плюс «рабочее место» DataLens. Ключ обменивается
на IAM-токен автоматически.

## Подключение (Claude Code)

```
claude mcp add datalens \
  -e DL_KEY_PATH=/abs/path/key.json -e DL_ORG_ID=<id организации> -e DL_MCP_READONLY=1 \
  -- /abs/path/.venv/bin/python /abs/path/server.py
```

Без `DL_MCP_READONLY=1` запись разрешена. Для Claude Desktop — те же `command`/`args`/`env` в `mcpServers`.

## Переменные окружения

| Переменная | Назначение |
|---|---|
| `DL_KEY_PATH` | JSON-ключ сервисного аккаунта (обязательно) |
| `DL_ORG_ID` | id организации DataLens (обязательно) |
| `DL_MCP_READONLY=1` | запретить запись: `apply=true` отклоняется |
| `DL_MCP_BACKUP_DIR` | куда класть бэкапы перед записью (по умолчанию `~/.dl_mcp/backups`) |
| `DL_MCP_CH_HOST/USER/PASSWORD` | только для `dl_rebind_dataset`: чтение `system.columns` в ClickHouse по HTTPS (порт 443) |

## Инструменты

Чтение: `dl_whoami`, `dl_list_collection`, `dl_list_workbook_entries`, `dl_get_workbook`,
`dl_get_dashboard` (краткая структура или `full`), `dl_get_dataset` (сводка или `full`),
`dl_get_wizard_chart`, `dl_get_connection`, `dl_run_chart` (getChartData), `dl_check_dashboard`
(запуск всех чартов дашборда).

Запись (все по умолчанию dry-run, `apply=true` — применить; перед записью бэкап, после — перечитывание):
`dl_rename_entry`, `dl_rename_workbook`, `dl_move_workbook`, `dl_create_collection`, `dl_create_workbook`,
`dl_clone_workbook`, `dl_dashboard_tab` (rename / add / move / remove), `dl_update_dashboard`,
`dl_update_wizard_chart`, `dl_update_dataset`, `dl_rebind_dataset`.

Не выставлены намеренно: удаление полей, чартов, датасетов, воркбуков и смена паролей подключений.
`dl_update_dataset` останавливается, если правка убирает поля (чарты на них падают с 427), пока не
передан `allow_field_removal=true`.

## Особенности API, которые учтены

- `getChartData` работает только с `x-dl-api-version: 3`, остальные методы — с `2`.
- Дашборд сохраняется как save → перечитать → publish с проверкой `revId == savedId == publishedId`
  (`save` в одиночку не публикует изменения).
- Обновление датасета — с актуальным `revision_id`.
- 429 — повтор с растущей паузой; между вызовами пауза 0.3 с.

## Статус проверки

Проверено на живом DataLens (чтение и dry-run): авторизация, обход коллекций и воркбуков, структура
дашборда, сводка датасета, запуск чарта, dry-run всех операций с вкладками, защита от удаления полей,
stdio-протокол через клиент MCP, блокировка записи при `DL_MCP_READONLY=1`.

**Запись с `apply=true` не проверена**: вкладки (id новой вкладки — случайные 10 hex-символов, у существующих
бывают короткие вроде `37`), `dl_update_dashboard`, `dl_update_wizard_chart`, `dl_update_dataset`,
`dl_rebind_dataset`, `dl_clone_workbook`. Первую запись пробуйте на тестовом воркбуке.

Проект не аффилирован с Yandex.
