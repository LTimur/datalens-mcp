# -*- coding: utf-8 -*-
"""MCP-сервер управления Yandex DataLens (датасеты, чарты, дашборды, вкладки) по API api.datalens.tech.

Транспорт: stdio (запускается локально у того, кто подключает клиента MCP).
Авторизация: ключ сервисного аккаунта (JSON) -> IAM-токен, как в dl_local.
Секреты в код/вывод не попадают; токен и ключ не печатаются.

Окружение:
  DL_KEY_PATH         путь к JSON-ключу сервисного аккаунта (обязательно)
  DL_ORG_ID           id организации DataLens (обязательно)
  DL_MCP_READONLY=1   запретить любую запись (apply=true будет отклонён)
  DL_MCP_BACKUP_DIR   куда складывать бэкапы перед записью (по умолчанию ~/.dl_mcp/backups)
  DL_MCP_CH_HOST / DL_MCP_CH_USER / DL_MCP_CH_PASSWORD   только для dl_rebind_dataset (чтение system.columns)

Правила записи: все изменяющие инструменты по умолчанию работают как dry-run
(apply=false) и показывают, что изменится; с apply=true перед записью делают бэкап
и после записи перечитывают объект. Удаления (поля, чарты, воркбуки) не выставлены.
"""
import copy
import datetime
import json
import os
import sys
import time
import uuid
from pathlib import Path

import jwt
import requests
from mcp.server.fastmcp import FastMCP

KEY_PATH = os.path.expanduser(os.environ.get('DL_KEY_PATH', ''))
ORG_ID = os.environ.get('DL_ORG_ID', '')
READ_ONLY = os.environ.get('DL_MCP_READONLY') == '1'
BACKUP_DIR = Path(os.path.expanduser(os.environ.get('DL_MCP_BACKUP_DIR', '~/.dl_mcp/backups')))
THROTTLE_SEC = 0.3
API_URL = 'https://api.datalens.tech'
IAM_URL = 'https://iam.api.cloud.yandex.net/iam/v1/tokens'

mcp = FastMCP('datalens')


class DLError(RuntimeError):
    pass


# ----------------------------------------------------------------------
# Клиент
# ----------------------------------------------------------------------

class Auth:
    """Сервисный аккаунт Yandex Cloud: JWT (PS256) из JSON-ключа -> IAM-токен (обновляется сам)."""

    def __init__(self, key_path: str, org_id: str):
        if not key_path or not os.path.exists(key_path):
            raise DLError('Не найден ключ сервисного аккаунта: задайте DL_KEY_PATH (путь к JSON-ключу)')
        if not org_id:
            raise DLError('Не задан DL_ORG_ID (id организации DataLens)')
        self.key = json.load(open(key_path))
        self.org_id = org_id
        self._token, self._exp = None, 0

    def token(self) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        now = int(time.time())
        assertion = jwt.encode({'aud': IAM_URL, 'iss': self.key['service_account_id'],
                                'iat': now, 'exp': now + 3600},
                               self.key['private_key'], algorithm='PS256',
                               headers={'kid': self.key['id']})
        r = requests.post(IAM_URL, json={'jwt': assertion}, timeout=60)
        r.raise_for_status()
        self._token, self._exp = r.json()['iamToken'], now + 3600
        return self._token

    def headers(self, version: str = '2') -> dict:
        return {'Authorization': f'Bearer {self.token()}', 'x-dl-org-id': self.org_id,
                'x-dl-api-version': version, 'Content-Type': 'application/json'}


_auth = None


def auth() -> Auth:
    global _auth
    if _auth is None:
        _auth = Auth(KEY_PATH, ORG_ID)
    return _auth


def rpc(method: str, payload: dict, version: str = '2') -> dict:
    """POST /rpc/{method}: пауза между вызовами, повтор при 429, ошибка с текстом ответа."""
    delay = 2.0
    for attempt in range(8):
        time.sleep(THROTTLE_SEC)
        r = requests.post(f'{API_URL}/rpc/{method}', headers=auth().headers(version),
                          json=payload, timeout=180)
        if r.status_code == 429 and attempt < 7:
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        if r.status_code >= 400:
            raise DLError(f'{method}: HTTP {r.status_code}: {r.text[:800]}')
        return r.json() if r.text else {}
    raise DLError(f'{method}: слишком много повторов (429)')


# ----------------------------------------------------------------------
# Служебное: запись, бэкапы, JSON
# ----------------------------------------------------------------------

def need_write(apply: bool) -> None:
    if apply and READ_ONLY:
        raise DLError('Сервер запущен в режиме только чтения (DL_MCP_READONLY=1): apply=true отклонён')


def backup(kind: str, entry_id: str, obj) -> str:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    p = BACKUP_DIR / f'{kind}_{entry_id}_{datetime.datetime.now():%Y%m%d_%H%M%S}.json'
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')
    os.chmod(p, 0o600)
    return str(p)


def parse_json(text: str, what: str):
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise DLError(f'{what}: некорректный JSON: {e}')


def dry(plan: dict) -> dict:
    return {'dry_run': True, 'hint': 'повторите вызов с apply=true, чтобы применить', **plan}


# ----------------------------------------------------------------------
# Чтение: навигация
# ----------------------------------------------------------------------

@mcp.tool()
def dl_whoami() -> dict:
    """Проверка доступа: получает IAM-токен и читает корень коллекций. Ничего не меняет."""
    resp = rpc('getCollectionContent', {'collectionId': None, 'pageSize': 5})
    return {'ok': True, 'org_id': ORG_ID, 'read_only_mode': READ_ONLY,
            'root_items_sample': [{'entity': i.get('entity'), 'title': i.get('title')}
                                  for i in resp.get('items', [])]}


@mcp.tool()
def dl_list_collection(collection_id: str | None = None, filter_string: str | None = None,
                       page_token: str | None = None, page_size: int = 100) -> dict:
    """Содержимое коллекции (корень, если collection_id не задан): вложенные коллекции и воркбуки.
    Для следующей страницы передайте next_page_token."""
    payload = {'collectionId': collection_id, 'pageSize': page_size}
    if filter_string:
        payload['filterString'] = filter_string
    if page_token:
        payload['page'] = page_token
    resp = rpc('getCollectionContent', payload)
    items = [{'entity': i.get('entity'), 'id': i.get('workbookId') or i.get('collectionId') or i.get('id'),
              'title': i.get('title')} for i in resp.get('items', []) or []]
    return {'items': items, 'next_page_token': resp.get('nextPageToken')}


@mcp.tool()
def dl_list_workbook_entries(workbook_id: str, scope: str | None = None, page: int = 0,
                             page_size: int = 100) -> dict:
    """Объекты воркбука. scope: dash (дашборды), widget (чарты), dataset, connection; без scope - все."""
    payload = {'workbookId': workbook_id, 'page': page, 'pageSize': page_size}
    if scope:
        payload['scope'] = scope
    resp = rpc('getWorkbookEntries', payload)
    entries = [{'entry_id': e.get('entryId'), 'name': (e.get('key') or '').split('/')[-1],
                'scope': e.get('scope'), 'type': e.get('type')} for e in resp.get('entries', []) or []]
    return {'entries': entries, 'next_page_token': resp.get('nextPageToken')}


@mcp.tool()
def dl_get_workbook(workbook_id: str) -> dict:
    """Метаданные воркбука."""
    return rpc('getWorkbook', {'workbookId': workbook_id})


# ----------------------------------------------------------------------
# Чтение: дашборды и вкладки
# ----------------------------------------------------------------------

def _outline(entry: dict) -> dict:
    tabs = []
    for t in entry['data'].get('tabs', []):
        kinds, charts = {}, []
        for it in t.get('items', []):
            kinds[it.get('type')] = kinds.get(it.get('type'), 0) + 1
            if it.get('type') == 'widget':
                for w in (it.get('data') or {}).get('tabs', []):
                    charts.append({'chart_id': w.get('chartId'), 'title': w.get('title')})
        tabs.append({'tab_id': t.get('id'), 'title': t.get('title'), 'item_counts': kinds, 'charts': charts})
    return {'dashboard_id': entry.get('entryId'), 'rev_id': entry.get('revId'),
            'saved_id': entry.get('savedId'), 'published_id': entry.get('publishedId'), 'tabs': tabs}


@mcp.tool()
def dl_get_dashboard(dashboard_id: str, full: bool = False) -> dict:
    """Дашборд. По умолчанию - краткая структура (вкладки, число элементов по типам, чарты на вкладках);
    full=true - полный JSON (может быть очень большим)."""
    entry = rpc('getDashboard', {'dashboardId': dashboard_id})['entry']
    return entry if full else _outline(entry)


# ----------------------------------------------------------------------
# Чтение: датасеты, чарты, подключения
# ----------------------------------------------------------------------

@mcp.tool()
def dl_get_dataset(dataset_id: str, full: bool = False) -> dict:
    """Датасет. По умолчанию - сводка: источник, подключение, поля (guid, название, режим, тип, формула),
    ошибки компонентов; full=true - полный JSON."""
    resp = rpc('getDataset', {'datasetId': dataset_id})
    if full:
        return resp
    d = resp['dataset']
    src = (d.get('sources') or [{}])[0]
    return {
        'dataset_id': dataset_id, 'name': resp.get('name'), 'workbook_id': resp.get('workbook_id'),
        'revision_id': d.get('revision_id'),
        'source': {'connection_id': src.get('connection_id'),
                   'db_name': (src.get('parameters') or {}).get('db_name'),
                   'table_name': (src.get('parameters') or {}).get('table_name'),
                   'raw_columns': len(src.get('raw_schema') or [])},
        'fields': [{'guid': f.get('guid'), 'title': f.get('title'), 'calc_mode': f.get('calc_mode'),
                    'type': f.get('cast'), 'source': f.get('source'), 'formula': f.get('formula') or None,
                    'description': f.get('description') or None, 'hidden': f.get('hidden')}
                   for f in d.get('result_schema', [])],
        'component_errors': (d.get('component_errors') or {}).get('items') or [],
    }


@mcp.tool()
def dl_get_wizard_chart(chart_id: str) -> dict:
    """Полный JSON Wizard-чарта (visualization, поля, фильтры, датасет)."""
    return rpc('getWizardChart', {'chartId': chart_id})


@mcp.tool()
def dl_get_connection(connection_id: str) -> dict:
    """Подключение (пароль API не отдаёт)."""
    return rpc('getConnection', {'connectionId': connection_id})


def _run_chart(chart_id: str) -> requests.Response:
    # getChartData работает только с v3
    return requests.post(f'{API_URL}/rpc/getChartData', headers=auth().headers('3'),
                         json={'chartId': chart_id}, timeout=180)


@mcp.tool()
def dl_run_chart(chart_id: str, max_rows: int = 20) -> dict:
    """Выполнить чарт (getChartData, API v3) с сохранёнными настройками, без значений селекторов дашборда.
    Возвращает статус, число строк и первые max_rows строк."""
    r = _run_chart(chart_id)
    if r.status_code != 200:
        return {'ok': False, 'status': r.status_code, 'error': r.text[:500]}
    results = r.json().get('results', [])
    rows = [row for x in results for row in x.get('rows', [])]
    return {'ok': True, 'status': 200, 'rows_total': len(rows), 'rows_sample': rows[:max_rows]}


@mcp.tool()
def dl_check_dashboard(dashboard_id: str) -> dict:
    """Боевая проверка дашборда: запускает каждый чарт на каждой вкладке (только чтение).
    Успех чарта = HTTP 200; падение = 427 DATA_FETCHING_ERROR без подробностей."""
    entry = rpc('getDashboard', {'dashboardId': dashboard_id})['entry']
    out, bad = [], 0
    for t in entry['data'].get('tabs', []):
        for it in t.get('items', []):
            if it.get('type') != 'widget':
                continue
            for w in (it.get('data') or {}).get('tabs', []):
                cid = w.get('chartId')
                r = _run_chart(cid)
                ok = r.status_code == 200
                bad += not ok
                rows = None
                if ok:
                    rows = sum(len(x.get('rows', [])) for x in r.json().get('results', []))
                out.append({'tab': t.get('title'), 'chart_id': cid, 'title': w.get('title'),
                            'ok': ok, 'status': r.status_code, 'rows': rows,
                            'error': None if ok else r.text[:200]})
    return {'charts_total': len(out), 'failed': bad, 'charts': out}


# ----------------------------------------------------------------------
# Запись: переименование, перенос, создание
# ----------------------------------------------------------------------

@mcp.tool()
def dl_rename_entry(entry_id: str, name: str, apply: bool = False) -> dict:
    """Переименовать объект (дашборд, датасет, чарт, подключение) по entry_id. Для воркбука - dl_rename_workbook."""
    need_write(apply)
    if not apply:
        return dry({'action': 'renameEntry', 'entry_id': entry_id, 'new_name': name})
    rpc('renameEntry', {'entryId': entry_id, 'name': name})
    return {'applied': True, 'entry_id': entry_id, 'new_name': name}


@mcp.tool()
def dl_rename_workbook(workbook_id: str, title: str, apply: bool = False) -> dict:
    """Переименовать воркбук."""
    need_write(apply)
    old = rpc('getWorkbook', {'workbookId': workbook_id}).get('title')
    if not apply:
        return dry({'action': 'updateWorkbook', 'workbook_id': workbook_id, 'old_title': old, 'new_title': title})
    rpc('updateWorkbook', {'workbookId': workbook_id, 'title': title})
    return {'applied': True, 'workbook_id': workbook_id, 'old_title': old, 'new_title': title}


@mcp.tool()
def dl_move_workbook(workbook_id: str, collection_id: str | None, apply: bool = False) -> dict:
    """Перенести воркбук в коллекцию (collection_id=null - в корень). Публичные ссылки не ломаются."""
    need_write(apply)
    wb = rpc('getWorkbook', {'workbookId': workbook_id})
    plan = {'action': 'moveWorkbook', 'workbook_id': workbook_id, 'title': wb.get('title'),
            'from_collection_id': wb.get('collectionId'), 'to_collection_id': collection_id}
    if not apply:
        return dry(plan)
    rpc('moveWorkbook', {'workbookId': workbook_id, 'collectionId': collection_id})
    return {'applied': True, **plan}


@mcp.tool()
def dl_create_collection(title: str, parent_id: str | None = None, description: str = '',
                         apply: bool = False) -> dict:
    """Создать коллекцию."""
    need_write(apply)
    if not apply:
        return dry({'action': 'createCollection', 'title': title, 'parent_id': parent_id})
    return {'applied': True, 'result': rpc('createCollection', {
        'title': title, 'parentId': parent_id, 'description': description})}


@mcp.tool()
def dl_create_workbook(title: str, collection_id: str | None = None, description: str = '',
                       apply: bool = False) -> dict:
    """Создать пустой воркбук."""
    need_write(apply)
    if not apply:
        return dry({'action': 'createWorkbook', 'title': title, 'collection_id': collection_id})
    return {'applied': True, 'result': rpc('createWorkbook', {
        'title': title, 'collectionId': collection_id, 'description': description})}


@mcp.tool()
def dl_clone_workbook(source_workbook_id: str, target_collection_id: str, new_title: str,
                      description: str = '', apply: bool = False) -> dict:
    """Клонировать воркбук целиком (датасеты, подключения, чарты, дашборд) через export->import.
    Пароли подключений в клоне стираются; датасеты и чарты клона смотрят на старые данные."""
    need_write(apply)
    src = rpc('getWorkbook', {'workbookId': source_workbook_id})
    plan = {'action': 'clone', 'source_title': src.get('title'), 'target_collection_id': target_collection_id,
            'new_title': new_title}
    if not apply:
        return dry(plan)
    def wait(status_method, id_field, id_value):
        deadline = time.time() + 120
        while True:
            st = rpc(status_method, {id_field: id_value})
            if st['status'] == 'success':
                return
            if st['status'] == 'error':
                raise DLError(f'{status_method}: {st.get("notifications")}')
            if time.time() > deadline:
                raise DLError(f'{status_method} не завершился за 120 с')
            time.sleep(2)

    export_id = rpc('startWorkbookExport', {'workbookId': source_workbook_id})['exportId']
    wait('getWorkbookExportStatus', 'exportId', export_id)
    export_data = rpc('getWorkbookExportResult', {'exportId': export_id})['data']
    imp = rpc('startWorkbookImport', {'data': export_data, 'title': new_title, 'description': description,
                                      'collectionId': target_collection_id})
    wait('getWorkbookImportStatus', 'importId', imp['importId'])
    return {'applied': True, **plan, 'new_workbook_id': imp['workbookId']}


# ----------------------------------------------------------------------
# Запись: дашборды и вкладки
# ----------------------------------------------------------------------

def _publish_dashboard(dashboard_id: str, entry: dict, data: dict) -> dict:
    """save -> перечитать -> publish -> проверка revId == savedId == publishedId
    (mode='save' в одиночку не публикует изменения в живую версию)."""
    saved = rpc('updateDashboard', {'entry': {'entryId': dashboard_id, 'data': data,
                                              'meta': entry.get('meta') or {}, 'revId': entry.get('revId')},
                                    'mode': 'save'})
    new_rev = saved['entry']['revId']
    refetched = rpc('getDashboard', {'dashboardId': dashboard_id, 'revId': new_rev})['entry']
    rpc('updateDashboard', {'entry': {'entryId': dashboard_id, 'data': refetched['data'],
                                      'meta': refetched.get('meta') or {}, 'revId': new_rev},
                            'mode': 'publish'})
    v = rpc('getDashboard', {'dashboardId': dashboard_id})['entry']
    if not (v.get('revId') == v.get('savedId') == v.get('publishedId') == new_rev):
        raise DLError(f"publish не долетел: revId={v.get('revId')} savedId={v.get('savedId')} "
                      f"publishedId={v.get('publishedId')}, ожидали везде {new_rev}")
    return v


def _find_tab(data: dict, tab: str) -> int:
    tabs = data.get('tabs', [])
    by_id = [i for i, t in enumerate(tabs) if t.get('id') == tab]
    if by_id:
        return by_id[0]
    by_title = [i for i, t in enumerate(tabs) if t.get('title') == tab]
    if len(by_title) == 1:
        return by_title[0]
    raise DLError(f'Вкладка {tab!r}: найдено по названию {len(by_title)}, по id 0. '
                  f'Есть: {[(t.get("id"), t.get("title")) for t in tabs]}')


@mcp.tool()
def dl_dashboard_tab(dashboard_id: str, action: str, tab: str | None = None,
                     new_title: str | None = None, position: int | None = None,
                     apply: bool = False) -> dict:
    """Операции над вкладками дашборда.
    action:
      rename - переименовать вкладку tab (id или точное название) в new_title;
      add    - добавить пустую вкладку new_title (position - индекс, по умолчанию в конец);
      move   - переставить вкладку tab на position (0 = первая);
      remove - удалить вкладку tab (последнюю удалить нельзя; чарты вкладки остаются в воркбуке).
    Сохранение = save + publish с проверкой; перед записью делается бэкап дашборда."""
    need_write(apply)
    entry = rpc('getDashboard', {'dashboardId': dashboard_id})['entry']
    data = copy.deepcopy(entry['data'])
    tabs = data['tabs']
    before = [(t.get('id'), t.get('title')) for t in tabs]

    if action == 'rename':
        if not (tab and new_title):
            raise DLError('rename: нужны tab и new_title')
        tabs[_find_tab(data, tab)]['title'] = new_title
    elif action == 'add':
        if not new_title:
            raise DLError('add: нужен new_title')
        tpl = tabs[0] if tabs else {}
        new = {k: ({} if isinstance(v, dict) else [] if isinstance(v, list) else None) for k, v in tpl.items()}
        new.update({'id': uuid.uuid4().hex[:10], 'title': new_title,
                    'items': [], 'layout': [], 'connections': [], 'aliases': {}})
        tabs.insert(len(tabs) if position is None else position, new)
    elif action == 'move':
        if tab is None or position is None:
            raise DLError('move: нужны tab и position')
        t = tabs.pop(_find_tab(data, tab))
        tabs.insert(position, t)
    elif action == 'remove':
        if not tab:
            raise DLError('remove: нужен tab')
        if len(tabs) <= 1:
            raise DLError('Нельзя удалить единственную вкладку')
        removed = tabs.pop(_find_tab(data, tab))
    else:
        raise DLError("action: rename | add | move | remove")

    after = [(t.get('id'), t.get('title')) for t in tabs]
    plan = {'action': action, 'dashboard_id': dashboard_id, 'tabs_before': before, 'tabs_after': after}
    if action == 'remove':
        plan['removed_items'] = len(removed.get('items', []))
    if not apply:
        return dry(plan)
    plan['backup'] = backup('dashboard', dashboard_id, {'entry': entry})
    v = _publish_dashboard(dashboard_id, entry, data)
    plan['tabs_now'] = [(t.get('id'), t.get('title')) for t in v['data']['tabs']]
    return {'applied': True, **plan}


@mcp.tool()
def dl_update_dashboard(dashboard_id: str, data_json: str, apply: bool = False) -> dict:
    """Заменить data дашборда целиком (JSON строкой - то, что вернул dl_get_dashboard(full=true) в entry.data,
    после правки). Сравнивает вкладки/элементы до и после; запись = save + publish с проверкой."""
    need_write(apply)
    entry = rpc('getDashboard', {'dashboardId': dashboard_id})['entry']
    new = parse_json(data_json, 'data_json')
    if not isinstance(new, dict) or 'tabs' not in new:
        raise DLError("data_json должен быть объектом дашборда с ключом 'tabs'")

    def shape(d):
        return [{'tab': t.get('title'), 'items': len(t.get('items', []))} for t in d.get('tabs', [])]
    plan = {'dashboard_id': dashboard_id, 'shape_before': shape(entry['data']), 'shape_after': shape(new)}
    if not apply:
        return dry(plan)
    plan['backup'] = backup('dashboard', dashboard_id, {'entry': entry})
    v = _publish_dashboard(dashboard_id, entry, new)
    return {'applied': True, **plan, 'shape_now': shape(v['data'])}


# ----------------------------------------------------------------------
# Запись: чарты
# ----------------------------------------------------------------------

@mcp.tool()
def dl_update_wizard_chart(chart_id: str, data_json: str, apply: bool = False) -> dict:
    """Заменить data Wizard-чарта (JSON строкой - поле data из dl_get_wizard_chart после правки).
    Перед записью - бэкап; после - проверка запуском чарта (getChartData)."""
    need_write(apply)
    cur = rpc('getWizardChart', {'chartId': chart_id})
    new = parse_json(data_json, 'data_json')
    if not isinstance(new, dict):
        raise DLError('data_json должен быть объектом')
    plan = {'chart_id': chart_id, 'keys_changed': sorted(k for k in set(new) | set(cur['data'])
                                                         if new.get(k) != cur['data'].get(k))}
    if not apply:
        return dry(plan)
    plan['backup'] = backup('wizard', chart_id, cur)
    last = None
    for payload in ({'entryId': chart_id, 'data': new, 'mode': 'publish', 'template': 'datalens'},
                    {'entryId': chart_id, 'data': new, 'mode': 'publish'},
                    {'chartId': chart_id, 'data': new, 'mode': 'publish'}):
        try:
            rpc('updateWizardChart', payload)
            last = None
            break
        except DLError as e:  # форма payload у этого метода капризна: пробуем варианты, как в наших скриптах
            last = e
    if last:
        raise last
    r = _run_chart(chart_id)
    return {'applied': True, **plan, 'run_ok': r.status_code == 200,
            'run_error': None if r.status_code == 200 else r.text[:300]}


# ----------------------------------------------------------------------
# Запись: датасеты
# ----------------------------------------------------------------------

@mcp.tool()
def dl_update_dataset(dataset_id: str, dataset_json: str, allow_field_removal: bool = False,
                      apply: bool = False) -> dict:
    """Заменить датасет (JSON строкой - объект dataset из dl_get_dataset(full=true), после правки:
    описания/названия/формулы полей, новые поля и т.п.). revision_id подставляется автоматически.
    Если правка убирает поля - остановка (ловушка: три слоя ссылок, чарты падают 427), обойти:
    allow_field_removal=true. Перед записью - бэкап; после - сверка GUID полей и ошибок компонентов."""
    need_write(apply)
    cur = rpc('getDataset', {'datasetId': dataset_id})
    new = parse_json(dataset_json, 'dataset_json')
    if not isinstance(new, dict) or 'result_schema' not in new:
        raise DLError("dataset_json должен быть объектом датасета с 'result_schema'")
    g_old = {f['guid'] for f in cur['dataset']['result_schema']}
    g_new = {f['guid'] for f in new['result_schema']}
    plan = {'dataset_id': dataset_id, 'fields_before': len(g_old), 'fields_after': len(g_new),
            'fields_added': sorted(g_new - g_old), 'fields_removed': sorted(g_old - g_new)}
    if plan['fields_removed'] and not allow_field_removal:
        raise DLError(f"Правка убирает поля {plan['fields_removed']}: чарты и формулы на них могут упасть. "
                      f"Если это осознанно - allow_field_removal=true")
    if not apply:
        return dry(plan)
    plan['backup'] = backup('dataset', dataset_id, cur)
    new = copy.deepcopy(new)
    new['revision_id'] = cur['dataset'].get('revision_id')
    new.pop('component_errors', None)
    rpc('updateDataset', {'datasetId': dataset_id, 'data': {'dataset': new}})
    after = rpc('getDataset', {'datasetId': dataset_id})['dataset']
    errs = (after.get('component_errors') or {}).get('items') or []
    return {'applied': True, **plan, 'fields_now': len(after['result_schema']), 'component_errors': errs or None}


def _ch_columns(db: str, table: str) -> dict:
    host = os.environ.get('DL_MCP_CH_HOST')
    user, pwd = os.environ.get('DL_MCP_CH_USER'), os.environ.get('DL_MCP_CH_PASSWORD')
    if not (host and user and pwd):
        raise DLError('Для dl_rebind_dataset нужны DL_MCP_CH_HOST, DL_MCP_CH_USER и DL_MCP_CH_PASSWORD '
                      '(чтение system.columns)')
    q = ("SELECT name, type FROM system.columns WHERE database = {db:String} AND table = {t:String} "
         "ORDER BY position FORMAT TSV")
    r = requests.post(f'https://{host}:443/', params={'param_db': db, 'param_t': table}, data=q.encode(),
                      auth=(user, pwd), timeout=60)
    if r.status_code != 200:
        raise DLError(f'ClickHouse: HTTP {r.status_code}: {r.text[:300]}')
    return dict(ln.split('\t') for ln in r.text.splitlines() if '\t' in ln)


def _native(t: str):
    lc = t.startswith('LowCardinality(')
    if lc:
        t = t[15:-1]
    nullable = t.startswith('Nullable(')
    if nullable:
        t = t[9:-1]
    return t.lower(), nullable, lc


def _user_type(base: str) -> str:
    if base.startswith(('int', 'uint')):
        return 'integer'
    if base.startswith(('float', 'decimal')):
        return 'float'
    if base.startswith('date'):
        return 'date' if base == 'date' else 'genericdatetime'
    return 'string'


@mcp.tool()
def dl_rebind_dataset(dataset_id: str, db: str, table: str, force: bool = False, apply: bool = False) -> dict:
    """Перепривязать однотабличный датасет на другую таблицу ClickHouse (db.table): меняет источник и
    raw_schema по system.columns новой таблицы; GUID полей и формулы не трогает. Лечит и устаревшую
    raw_schema (ILLEGAL_TYPE toInt64OrNull) - перепривязкой на ту же таблицу.
    Подключение датасета должно быть уже на хосте DL_MCP_CH_HOST (смену подключения/пароля сервер не делает).
    Если у поля пропадает колонка - остановка, обойти: force=true."""
    need_write(apply)
    full = rpc('getDataset', {'datasetId': dataset_id})
    d = copy.deepcopy(full['dataset'])
    src = d['sources'][0]
    old = (src['parameters'].get('db_name'), src['parameters'].get('table_name'))
    conn = rpc('getConnection', {'connectionId': src['connection_id']})

    def find(o, k):
        if isinstance(o, dict):
            if k in o:
                return o[k]
            for v in o.values():
                r = find(v, k)
                if r is not None:
                    return r
        elif isinstance(o, list):
            for v in o:
                r = find(v, k)
                if r is not None:
                    return r
    host = find(conn, 'host')
    new_cols = _ch_columns(db, table)
    ch_host = os.environ['DL_MCP_CH_HOST']
    if host != ch_host:
        raise DLError(f'Подключение датасета на {host}, а не на {ch_host}: сначала переключите подключение')
    if not new_cols:
        raise DLError(f'Таблица {db}.{table} не найдена в ClickHouse')
    old_cols = {e['name']: e for e in src['raw_schema']}
    removed = [n for n in old_cols if n not in new_cols]
    added = [n for n in new_cols if n not in old_cols]
    changed = []
    for n, t in new_cols.items():
        if n in old_cols:
            base, nl, lc = _native(t)
            e = old_cols[n]
            nt = e.get('native_type') or {}
            if nt.get('name') != base or bool(nt.get('nullable')) != nl or bool(nt.get('lowcardinality')) != lc:
                changed.append(n)
                e['native_type'] = {**nt, 'name': base, 'nullable': nl, 'lowcardinality': lc,
                                    'native_type_class_name': 'clickhouse_native_type'}
                e['user_type'] = _user_type(base)
    for n in added:
        base, nl, lc = _native(new_cols[n])
        src['raw_schema'].append({'user_type': _user_type(base), 'description': '', 'title': n, 'name': n,
                                  'native_type': {'name': base, 'lowcardinality': lc, 'nullable': nl,
                                                  'native_type_class_name': 'clickhouse_native_type'},
                                  'lock_aggregation': False, 'nullable': True, 'has_auto_aggregation': False})
    src['raw_schema'] = [e for e in src['raw_schema'] if e['name'] in new_cols]
    broken = [f['title'] for f in d['result_schema']
              if f.get('calc_mode') == 'direct' and f.get('source') in removed]
    plan = {'dataset_id': dataset_id, 'name': full.get('name'), 'source_before': '%s.%s' % old,
            'source_after': f'{db}.{table}', 'columns_removed': removed, 'columns_added': added,
            'columns_type_changed': changed, 'fields_losing_column': broken}
    if broken and not force:
        raise DLError(f'СТОП: у полей {broken} пропадёт колонка. Осознанно: force=true. План: {plan}')
    if not apply:
        return dry(plan)
    plan['backup'] = backup('dataset', dataset_id, full)
    src['parameters'] = {**src['parameters'], 'db_name': db, 'table_name': table}
    src['title'] = table
    for a in d.get('source_avatars', []):
        if a.get('source_id') == src['id']:
            a['title'] = f'{db}.{table}'
    d.pop('result_schema_aux', None)
    d.pop('component_errors', None)
    rpc('updateDataset', {'datasetId': dataset_id, 'data': {'dataset': d}})
    after = rpc('getDataset', {'datasetId': dataset_id})['dataset']
    errs = (after.get('component_errors') or {}).get('items') or []
    same = {f['guid'] for f in full['dataset']['result_schema']} == {f['guid'] for f in after['result_schema']}
    return {'applied': True, **plan, 'guids_preserved': same, 'component_errors': errs or None}


def main():
    mcp.run(transport='stdio')


if __name__ == '__main__':
    main()
