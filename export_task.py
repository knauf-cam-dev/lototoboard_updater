"""JSON-defined Poka export workflow using an already authenticated page."""
from __future__ import annotations

import asyncio
import re
import sys
import time
import unicodedata
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from playwright.async_api import Error as PlaywrightError


def normalise(text):
    text = unicodedata.normalize('NFKD', text or '')
    return re.sub(r'\s+', ' ', ''.join(c for c in text if not unicodedata.combining(c))).strip().lower()


def relative_seconds(text):
    """Return a conservative age; unknown/ambiguous labels are not accepted."""
    value = normalise(text)
    if re.fullmatch(r'(just now|now|moments? ago|agora|agora mesmo|ha instantes|hace un momento|ahora|ahora mismo)', value):
        return 0
    if re.fullmatch(r'(less than a minute ago|ha menos de (um|1) minuto|hace menos de (un|1) minuto)', value):
        return 59
    value = re.sub(r'^(ha|hace|about|aproximadamente|cerca de)\s+', '', value)
    value = re.sub(r'\s+(ago|atras)$', '', value)
    match = re.fullmatch(r'(\d+|a|an|one|um|uma|un|una)\s*(seconds?|secs?|segundos?|segs?|s|minutes?|mins?|minutos?|m|hours?|hrs?|horas?|h|days?|dias?|d)', value)
    if not match:
        return None
    number, unit = match.groups()
    amount = int(number) if number.isdigit() else 1
    if unit.startswith(('sec', 'seg')) or unit == 's':
        return amount
    if unit.startswith(('min',)) or unit == 'm':
        # '9 minutes' is less than 10, whereas '10 minutes' is rejected.
        return amount * 60
    if unit.startswith(('hour', 'hr', 'hora')) or unit == 'h':
        return amount * 3600
    return amount * 86400


def absolute_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except ValueError:
        return None


def notification_age(metadata, now=None):
    timestamp = absolute_time(metadata.get('datetime'))
    if timestamp is not None:
        return (time.time() if now is None else now) - timestamp
    return relative_seconds(metadata.get('text', ''))


class ExportTaskRunner:
    def __init__(self, context, page, task, base, tabs, status_callback=None, maximum_downloads=10):
        self.context = context
        self.tabs = tabs
        self.page = page
        self.task = task
        self.base = base
        self.status_callback = status_callback
        self.current_step = ''
        self.timeout = task.get('default_timeout_seconds', 60)
        self.requested_at = None
        self.saved_path = None
        self.pending_download = None
        self.maximum_downloads = maximum_downloads

    def remaining_ms(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'Tempo esgotado na etapa {self.current_step}.')
        return max(1, int(remaining * 1000))

    def prune_downloads(self):
        directory = self.base / self.task.get('download_directory', 'downloads')
        files = [path for path in directory.glob('*.xlsx') if path.is_file()]
        files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        for old_path in files[self.maximum_downloads:]:
            try:
                old_path.unlink()
                print(f'Exportação antiga removida: {old_path}', flush=True)
            except OSError as error:
                print(f'Não foi possível remover exportação antiga {old_path}: {error}', file=sys.stderr)

    def target(self, step):
        if 'role' in step:
            return self.page.get_by_role(step['role'], name=re.compile(re.escape(step['name']), re.I)).first
        return self.page.locator(step['selector']).nth(step.get('index', 0))

    async def document_ready(self, deadline):
        await self.page.wait_for_load_state('load', timeout=self.remaining_ms(deadline))
        await self.page.wait_for_function(
            "document.readyState === 'complete'", polling=100, timeout=self.remaining_ms(deadline)
        )

    async def stable_dom(self, selector, deadline, loading_selector=None, min_wait=1.0, required_text=None, root=None):
        """Require a visible scope, no advertised loader and a quiet DOM window."""
        search_root = self.page if root is None else root
        started = time.monotonic()
        previous, stable_since = None, None
        while True:
            self.remaining_ms(deadline)
            if self.page.is_closed():
                raise RuntimeError('A janela do Poka foi fechada.')
            await self.document_ready(deadline)
            scopes = search_root.locator(selector)
            scope = None
            for index in range(await scopes.count()):
                item = scopes.nth(index)
                if await item.is_visible():
                    scope = item
                    break
            if scope is not None:
                busy = await scope.evaluate("el => el.classList.contains('_outlet--is-loading') || el.getAttribute('aria-busy') === 'true'")
                if loading_selector:
                    loaders = search_root.locator(loading_selector)
                    for index in range(await loaders.count()):
                        if await loaders.nth(index).is_visible():
                            busy = True
                            break
                snapshot = await scope.evaluate("""(el, ignoreTime) => {
                    const copy = el.cloneNode(true);
                    if (ignoreTime) copy.querySelectorAll('time').forEach(t => t.remove());
                    return {html: copy.innerHTML, text: el.innerText};
                }""", root is not None)
                acceptable = not busy and (required_text is None or normalise(required_text) in normalise(snapshot['text']))
                now = time.monotonic()
                if acceptable:
                    if snapshot['html'] != previous:
                        previous, stable_since = snapshot['html'], now
                    elif stable_since is not None and now - stable_since >= self.task.get('dom_quiet_seconds', 0.8) and now - started >= min_wait:
                        return scope
                else:
                    previous, stable_since = None, None
            await asyncio.sleep(0.15)

    async def notification_panel(self, deadline):
        config = self.task['notifications']
        while True:
            self.remaining_ms(deadline)
            panels = self.page.locator(config.get('panel_selector', 'side-wrapper'))
            visible = []
            for index in range(await panels.count()):
                panel = panels.nth(index)
                if await panel.is_visible():
                    tabs = panel.locator(config['tabs_selector'])
                    if await tabs.count() >= 2 and await tabs.nth(0).is_visible() and await tabs.nth(1).is_visible():
                        visible.append(panel)
            if len(visible) > 1:
                raise RuntimeError('Mais de um side-wrapper visível contém duas abas. Restrinja panel_selector no JSON.')
            if visible:
                return visible[0]
            await asyncio.sleep(0.15)

    async def notification_links(self, index, deadline):
        panel = await self.notification_panel(deadline)
        links = panel.locator('subnav-tabs div._tabs > a')
        await links.nth(index).wait_for(state='visible', timeout=self.remaining_ms(deadline))
        count = await links.count()
        if count < 2:
            raise RuntimeError(f'As abas de notificações não foram encontradas em subnav-tabs div._tabs: {count}.')
        tab = links.nth(index)
        if not await tab.is_visible():
            raise RuntimeError(f'A aba {index + 1} das notificações não está visível.')
        print(
            f'Notificações: aba {index + 1} encontrada como '
            f'{(await tab.inner_text()).strip()!r}, href={(await tab.get_attribute("href"))!r}.',
            flush=True,
        )
        return panel, tab

    async def notification_outlet(self, deadline):
        config = self.task['notifications']
        panel = await self.notification_panel(deadline)
        return await self.stable_dom(
            config['outlet_selector'], deadline,
            config['loading_selector'], min_wait=1.0, root=panel,
        )

    async def select_notification_tab(self, index, deadline):
        panel, tab = await self.notification_links(index, deadline)
        if await tab.get_attribute('aria-disabled') == 'true':
            raise RuntimeError(f'A aba {index + 1} das notificações está desabilitada.')
        label = 'Não lida' if index == 0 else 'Tudo'
        print(f'Notificações: clicando na aba {label}.', flush=True)
        try:
            await tab.click(timeout=min(5000, self.remaining_ms(deadline)))
        except PlaywrightError as error:
            print(f'Notificações: clique normal falhou na aba {label}; usando dispatch_event.', flush=True)
            await tab.dispatch_event('click', timeout=min(5000, self.remaining_ms(deadline)))
            print(f'Notificações: evento click enviado na aba {label}.', flush=True)
        await asyncio.sleep(0.75)
        return await self.notification_outlet(deadline)

    async def find_recent(self, outlet):
        config = self.task['notifications']
        items = outlet.locator(config['item_selector'])
        for index in range(await items.count()):
            item = items.nth(index)
            if not await item.is_visible():
                continue
            titles = item.locator('p')
            matched = False
            for title_index in range(await titles.count()):
                title = titles.nth(title_index)
                metadata = await title.evaluate("el => [el.textContent, el.getAttribute('title'), el.getAttribute('name')].filter(Boolean).join(' ')")
                if config['title_fragment'].lower() in metadata.lower():
                    matched = True
                    break
            if not matched:
                continue
            times = item.locator('div time')
            if not await times.count():
                continue
            metadata = await times.first.evaluate("el => ({text: el.textContent, datetime: el.getAttribute('datetime')})")
            age = notification_age(metadata)
            if age is None or not (0 <= age < config['max_age_seconds']):
                continue
            timestamp = absolute_time(metadata.get('datetime'))
            # Absolute timestamps permit a stronger link to this export request.
            if timestamp is not None and self.requested_at is not None and timestamp < self.requested_at - config.get('clock_tolerance_seconds', 5):
                continue
            return item
        return None

    async def refresh_notifications(self, outlet, deadline):
        print('Notificações: alternando all -> unread.', flush=True)
        await self.select_notification_tab(1, deadline)
        outlet = await self.select_notification_tab(0, deadline)
        print('Notificações: retorno concluído para unread.', flush=True)
        return outlet

    async def download_item(self, item, deadline):
        # Subscribe before clicking, including downloads originating in a popup.
        future = asyncio.get_running_loop().create_future()
        attached = []
        checks = set()

        async def accept_owned(download):
            try:
                if await self.tabs.owns(download.page) and not future.done():
                    future.set_result(download)
            except PlaywrightError:
                pass

        def on_download(download):
            # Observe ownership only; unrelated downloads are never saved or cancelled.
            task = asyncio.create_task(accept_owned(download))
            checks.add(task)
            task.add_done_callback(checks.discard)

        def attach(page):
            page.on('download', on_download)
            attached.append(page)

        for page in self.context.pages:
            attach(page)
        self.context.on('page', attach)
        try:
            await item.click(timeout=self.remaining_ms(deadline))
            download = await asyncio.wait_for(future, self.remaining_ms(deadline) / 1000)
            name = re.split(r'[/\\]', download.suggested_filename)[-1]
            if not name.lower().endswith('.xlsx'):
                raise RuntimeError('A notificação não iniciou um download XLSX. Nenhum novo clique foi feito.')
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name)
            directory = self.base / self.task.get('download_directory', 'downloads')
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            path = directory / f'{stamp}_{uuid.uuid4().hex[:8]}_{name}'
            try:
                await asyncio.wait_for(download.save_as(str(path)), self.remaining_ms(deadline) / 1000)
                if not zipfile.is_zipfile(path):
                    raise RuntimeError('O arquivo baixado não é um XLSX válido.')
                with zipfile.ZipFile(path) as workbook:
                    if 'xl/workbook.xml' not in workbook.namelist():
                        raise RuntimeError('O download não contém uma pasta de trabalho Excel.')
            except BaseException:
                if path.exists():
                    path.unlink()
                raise
            self.saved_path = path
            self.prune_downloads()
            print(f'Arquivo XLSX salvo: {path}', flush=True)
        except asyncio.TimeoutError as error:
            raise TimeoutError('O download não terminou no prazo. Não houve novo clique; verifique o navegador antes de repetir.') from error
        finally:
            self.context.remove_listener('page', attach)
            for page in attached:
                page.remove_listener('download', on_download)
            for check in list(checks):
                check.cancel()
            if checks:
                await asyncio.gather(*checks, return_exceptions=True)
            if not future.done():
                future.cancel()

    async def wait_and_download(self, deadline):
        if self.pending_download is None:
            raise RuntimeError('Nenhuma exportação pendente após a etapa de alternância.')
        await self.download_item(self.pending_download, deadline)
        self.pending_download = None

    async def alternate_tabs(self, step):
        deadline = time.monotonic() + step.get('timeout_seconds', 300)
        interval = step.get('interval_seconds', 10)
        outlet = await self.select_notification_tab(0, deadline)
        while time.monotonic() < deadline:
            candidate = await self.find_recent(outlet)
            if candidate is not None:
                self.pending_download = candidate
                return
            print('Notificações: aguardando 10 segundos antes de alternar para Tudo.', flush=True)
            await asyncio.sleep(min(interval, self.remaining_ms(deadline) / 1000))
            outlet = await self.select_notification_tab(1, deadline)
            print('Notificações: aguardando 10 segundos antes de voltar para Não lida.', flush=True)
            await asyncio.sleep(min(interval, self.remaining_ms(deadline) / 1000))
            outlet = await self.select_notification_tab(0, deadline)
        raise TimeoutError('Nenhuma exportação recente encontrada nas abas de notificações.')

    async def run(self):
        for step in self.task['steps']:
            self.current_step = step['id']
            print(f'Etapa de exportação: {self.current_step}', flush=True)
            if self.status_callback:
                labels = {
                    'abrir_templates': 'Abrindo templates',
                    'pesquisar_lototo': 'Pesquisando LOTOTO',
                    'abrir_primeiro_template': 'Abrindo o primeiro template',
                    'solicitar_xlsx': 'Solicitando exportação XLSX',
                    'aguardar_dois_segundos': 'Aguardando a exportação',
                    'abrir_notificacoes': 'Abrindo notificações',
                    'aguardar_lista_notificacoes': 'Aguardando lista de notificações',
                    'alternar_abas': 'Alternando abas',
                    'baixar_exportacao_recente': 'Baixando exportação recente',
                }
                self.status_callback(f"Digest: {labels.get(step['id'], step['id'].replace('_', ' '))}")
            deadline = time.monotonic() + step.get('timeout_seconds', self.timeout)
            action = step['action']
            if action == 'open':
                await self.page.goto(step['url'], wait_until='load', timeout=self.remaining_ms(deadline))
            elif action == 'search':
                await self.document_ready(deadline)
                field = self.target(step)
                await field.fill(step['value'], timeout=self.remaining_ms(deadline))
                await self.stable_dom(
                    step['result_selector'], deadline,
                    step.get('loading_selector'), step.get('min_wait_seconds', 1.5),
                    required_text=step['value'],
                )
            elif action == 'click':
                await self.document_ready(deadline)
                if step.get('marks_export_request'):
                    self.requested_at = time.time()
                await self.target(step).click(timeout=self.remaining_ms(deadline))
            elif action == 'sleep':
                await asyncio.sleep(step['seconds'])
            elif action == 'wait_notifications':
                await self.notification_outlet(deadline)
            elif action == 'alternate_tabs':
                await self.alternate_tabs(step)
            elif action == 'download_recent':
                await self.wait_and_download(deadline)
            else:
                raise ValueError(f'Ação de exportação desconhecida: {action}')
        if self.saved_path is None:
            raise RuntimeError('A tarefa terminou sem salvar um XLSX.')
        return self.page
