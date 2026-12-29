"""Attended LOTOTO login and selection of the current Poka export."""
from __future__ import annotations
import asyncio
import json
import re
import sys
import time
import tkinter as tk
from pathlib import Path
from urllib.parse import urlsplit
from playwright.async_api import Error as PlaywrightError


class ResultMissing(RuntimeError):
    """The result card did not appear within the configured observation window."""


class CredentialStore:
    SERVICE = 'LOTOTO automation: https://lototo.4-rl.net'
    ACCOUNT = 'saved-login'

    def __init__(self):
        self.backend = None
        if sys.platform == 'win32':
            try:
                from keyring.backends.Windows import WinVaultKeyring
                backend = WinVaultKeyring()
                if backend.priority > 0:
                    self.backend = backend
            except Exception:
                pass

    def load(self):
        if self.backend is None:
            return None
        try:
            raw = self.backend.get_password(self.SERVICE, self.ACCOUNT)
            data = json.loads(raw) if raw else None
            if data and isinstance(data.get('login'), str) and isinstance(data.get('password'), str):
                return data
        except Exception:
            print('Não foi possível ler as credenciais guardadas; será solicitado login manual.')
        return None

    def save(self, login, password):
        if self.backend is None:
            raise RuntimeError('Armazenamento protegido do Windows indisponível.')
        self.backend.set_password(self.SERVICE, self.ACCOUNT, json.dumps({'login': login, 'password': password}))

    def clear(self):
        if self.backend is not None:
            try:
                if self.backend.get_password(self.SERVICE, self.ACCOUNT) is not None:
                    self.backend.delete_password(self.SERVICE, self.ACCOUNT)
            except Exception:
                print('Não foi possível remover as credenciais guardadas. Verifique o Gerenciador de Credenciais do Windows.')


async def credentials_dialog(dialogs, store, saved=None, invalid=False, fixed=None):
    fixed = fixed or {}
    window = tk.Toplevel(dialogs.root)
    window.title('Login LOTOTO')
    window.resizable(False, False)
    frame = tk.Frame(window, padx=20, pady=16)
    frame.pack()
    tk.Label(frame, text='Destino: https://lototo.4-rl.net', font=('Arial', 11)).grid(row=0, column=0, columnspan=2, pady=8)
    if invalid:
        tk.Label(frame, text='Login ou senha recusados. Tente novamente.', fg='red').grid(row=1, column=0, columnspan=2)
    tk.Label(frame, text='Login', font=('Arial', 11)).grid(row=2, column=0, sticky='w')
    username = tk.Entry(frame, width=35, font=('Arial', 11))
    username.grid(row=2, column=1, pady=6)
    username.insert(0, (saved or {}).get('login', ''))
    tk.Label(frame, text='Senha', font=('Arial', 11)).grid(row=3, column=0, sticky='w')
    password = tk.Entry(frame, width=35, show='*', font=('Arial', 11))
    password.grid(row=3, column=1, pady=6)
    password.insert(0, (saved or {}).get('password', ''))
    if fixed.get('login'):
        username.configure(state='readonly')
    if fixed.get('password'):
        password.configure(state='readonly')
    remember = tk.BooleanVar(master=window, value=(saved or {}).get('_remember', bool((saved or {}).get('password'))))
    checkbox = tk.Checkbutton(frame, text='Guardar credenciais no Windows', variable=remember, font=('Arial', 10))
    checkbox.grid(row=4, column=0, columnspan=2, sticky='w')
    if store.backend is None:
        remember.set(False)
        checkbox.configure(state='disabled')
    warning = tk.Label(frame, text='', fg='red')
    warning.grid(row=5, column=0, columnspan=2)
    future = asyncio.get_running_loop().create_future()

    def finish(value):
        if not future.done():
            future.set_result(value)
        password.configure(state='normal')
        password.delete(0, tk.END)
        window.destroy()

    def submit(event=None):
        login, secret = username.get().strip(), password.get()
        if not login or not secret:
            warning.configure(text='Preencha login e senha.')
            return
        finish((login, secret, remember.get()))

    tk.Button(frame, text='Entrar', command=submit).grid(row=6, column=1, pady=10)
    tk.Button(frame, text='Cancelar', command=lambda: finish(None)).grid(row=6, column=0)
    window.protocol('WM_DELETE_WINDOW', lambda: finish(None))
    window.bind('<Return>', submit)
    window.lift()
    username.focus_set()
    try:
        result = await future
        if result is None:
            raise RuntimeError('Login LOTOTO cancelado pelo usuário.')
        return result
    finally:
        if window.winfo_exists():
            password.delete(0, tk.END)
            window.destroy()


class LototoTaskRunner:
    def __init__(self, page, task, dialogs, exported_path, configuration=None, status_callback=None):
        self.page, self.task, self.dialogs = page, task, dialogs
        self.exported_path = Path(exported_path) if exported_path else None
        self.current_step = ''
        self.store = CredentialStore()
        self.configuration = configuration or {}
        self.status_callback = status_callback
        self.dedup_menu_opened = False

    async def credentials(self, saved=None, invalid=False):
        configured = self.configuration.get('lototo', {})
        values = dict(saved or {})
        fixed = {}
        configured_login = (configured.get('login') or '').strip()
        if configured_login and values.get('login') != configured_login:
            values.pop('password', None)
        if 'remember_credentials' in configured:
            values['_remember'] = configured['remember_credentials']
        if not invalid:
            for field in ('login', 'password'):
                value = configured.get(field)
                if value is not None and (value if field == 'password' else value.strip()):
                    values[field] = value if field == 'password' else value.strip()
                    fixed[field] = values[field]
            if values.get('login') and values.get('password'):
                remember = configured.get('remember_credentials', bool(saved and saved.get('password')))
                return values['login'], values['password'], remember
        else:
            # After rejection, ask again; do not retry known-bad configured secrets.
            values.pop('password', None)
        return await credentials_dialog(self.dialogs, self.store, values, invalid, fixed)

    def check_origin(self):
        url = urlsplit(self.page.url)
        if url.scheme != 'https' or url.netloc != 'lototo.4-rl.net':
            raise RuntimeError('A aba LOTOTO saiu do domínio autorizado. Operação interrompida.')

    def milliseconds(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'Tempo esgotado na etapa {self.current_step}.')
        return max(1, int(remaining * 1000))

    async def ready(self, deadline):
        await self.page.wait_for_load_state('load', timeout=self.milliseconds(deadline))
        await self.page.wait_for_function("document.readyState === 'complete'", polling=100, timeout=self.milliseconds(deadline))
        self.check_origin()

    async def visible(self, selector):
        items = self.page.locator(selector)
        for index in range(await items.count()):
            candidate = items.nth(index)
            if await candidate.is_visible():
                return candidate
        return None

    async def wait_login_state(self, deadline, submitted=False, before=None):
        config = self.task['login']
        while True:
            self.milliseconds(deadline)
            if self.page.is_closed():
                raise RuntimeError('A aba LOTOTO foi fechada.')
            self.check_origin()
            try:
                if submitted and await self.visible(config['error_selector']) is not None:
                    return 'error'
                if submitted:
                    if self.page.url != before and urlsplit(self.page.url).path.rstrip('/') != '/login':
                        await self.ready(deadline)
                        return 'success'
                else:
                    if await self.visible(config['password_selector']) is not None:
                        return 'credentials'
                    if urlsplit(self.page.url).path.rstrip('/') != '/login':
                        await self.ready(deadline)
                        return 'success'
            except PlaywrightError:
                pass
            await asyncio.sleep(0.15)

    async def login(self, seconds):
        config = self.task['login']
        await self.page.goto(config['url'], wait_until='load', timeout=seconds * 1000)
        await self.ready(time.monotonic() + seconds)
        saved = self.store.load()
        invalid = False
        for attempt in range(config.get('max_attempts', 5)):
            if await self.wait_login_state(time.monotonic() + seconds) == 'success':
                return
            login, password, remember = await self.credentials(saved, invalid)
            deadline = time.monotonic() + seconds
            await self.ready(deadline)
            if await self.wait_login_state(deadline) == 'success':
                return
            fields = self.page.locator(config['fields_selector'])
            if await fields.count() < 2 or await fields.nth(1).get_attribute('type') != 'password':
                raise RuntimeError('Os dois primeiros campos editáveis não correspondem a login/senha. Ajuste fields_selector no JSON.')
            await fields.nth(0).fill(login, timeout=self.milliseconds(deadline))
            await fields.nth(1).fill(password, timeout=self.milliseconds(deadline))
            # Select the nearest container holding the password and a button.
            group = fields.nth(1).locator("xpath=ancestor::*[.//button][1]")
            button = group.locator(config['button_selector']).first
            # Errors from the preceding attempt must clear before another result.
            if invalid:
                error = await self.visible(config['error_selector'])
                if error is not None:
                    await self.page.goto(config['url'], wait_until='load', timeout=self.milliseconds(deadline))
                    await self.ready(deadline)
                    fields = self.page.locator(config['fields_selector'])
                    await fields.nth(0).fill(login, timeout=self.milliseconds(deadline))
                    await fields.nth(1).fill(password, timeout=self.milliseconds(deadline))
                    group = fields.nth(1).locator("xpath=ancestor::*[.//button][1]")
                    button = group.locator(config['button_selector']).first
            before = self.page.url
            await button.click(timeout=self.milliseconds(deadline))
            outcome = await self.wait_login_state(deadline, submitted=True, before=before)
            if outcome == 'success':
                if remember:
                    try:
                        self.store.save(login, password)
                    except Exception:
                        print('Login efetuado, mas não foi possível guardar as credenciais com proteção do Windows.')
                else:
                    self.store.clear()
                del password
                return
            del password
            self.store.clear()
            saved = {'login': login}
            invalid = True
            print('LOTOTO recusou as credenciais; solicitando nova entrada.')
        raise RuntimeError('Limite de tentativas atingido. Verifique suas credenciais antes de executar novamente.')

    async def select_export(self, step):
        path = self.exported_path
        if path is None or not path.is_file() or path.suffix.lower() != '.xlsx':
            raise RuntimeError('Não há XLSX da exportação desta execução. Execute primeiro a tarefa poka_export.')
        deadline = time.monotonic() + step.get('timeout_seconds', 60)
        await self.ready(deadline)
        fields = self.page.locator(step['selector'])
        # A hidden file input can be filled directly; no native chooser is needed.
        until = time.monotonic() + step.get('input_discovery_seconds', 3)
        while not await fields.count() and time.monotonic() < until:
            self.milliseconds(deadline)
            await asyncio.sleep(0.15)
        if await fields.count():
            if await fields.count() != 1:
                raise RuntimeError('Mais de um input de arquivo encontrado. Restrinja selector no JSON.')
            await fields.first.set_input_files(str(path.resolve()), timeout=self.milliseconds(deadline))
        else:
            async with self.page.expect_file_chooser(timeout=self.milliseconds(deadline)) as chooser:
                await self.page.get_by_role('button', name='.xlsx', exact=False).first.click(timeout=self.milliseconds(deadline))
            file_chooser = await chooser.value
            await file_chooser.set_files(str(path.resolve()), timeout=self.milliseconds(deadline))
        print(f'LOTOTO: arquivo associado ao input: {path.name}; aguardando controles de importação.', flush=True)
        await self.wait_file_controls(step, deadline)

    async def wait_file_controls(self, step, deadline):
        started = time.monotonic()
        previous = None
        quiet_since = None
        expected_name = self.exported_path.name
        expected_size = self.exported_path.stat().st_size
        while True:
            self.milliseconds(deadline)
            self.check_origin()
            # Document load alone does not cover asynchronous workbook parsing.
            state = await self.page.evaluate('''(cfg) => {
                const visible = el => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
                const files = document.querySelectorAll(cfg.file);
                const select = document.querySelector(cfg.select);
                const group = [...document.querySelectorAll(cfg.dedup)].find(visible);
                const buttons = group ? [...group.querySelectorAll('button')] : [];
                const options = select ? [...select.options].filter(o => !o.disabled && o.value !== '' && o.textContent.trim()) : [];
                const loading = [...document.querySelectorAll(cfg.loading)].some(visible);
                return {
                    fileName: files.length === 1 && files[0].files.length === 1 ? files[0].files[0].name : null,
                    fileSize: files.length === 1 && files[0].files.length === 1 ? files[0].files[0].size : null,
                    ready: visible(select) && !select.disabled && options.length > 0 &&
                        buttons.length >= 2 && buttons.slice(0,2).every(b => visible(b) && !b.disabled) && !loading,
                    signature: JSON.stringify({options: options.map(o => [o.value, o.textContent]), buttons: buttons.map(b => [b.textContent, b.disabled])})
                };
            }''', {
                'file': step.get('selector', "input[type='file']"),
                'select': step.get('ready_select_selector', 'label select'),
                'dedup': step.get('ready_dedup_selector', 'div.seg.dedup-toggle'),
                'loading': step.get('loading_selector', "[aria-busy='true']"),
            })
            has_selected_file = state['fileName'] is not None or state['fileSize'] is not None
            if has_selected_file and (state['fileName'] != expected_name or state['fileSize'] != expected_size):
                raise RuntimeError('O input não contém o XLSX esperado desta execução. Operação interrompida.')
            now = time.monotonic()
            if state['ready']:
                if state['signature'] != previous:
                    previous, quiet_since = state['signature'], now
                elif quiet_since is not None and now - quiet_since >= step.get('controls_quiet_seconds', 1) and now - started >= step.get('minimum_wait_seconds', 2):
                    print('LOTOTO: controles de importação disponíveis e estáveis após associar o XLSX.', flush=True)
                    return
            else:
                previous, quiet_since = None, None
            await asyncio.sleep(0.2)

    async def wait_unique_visible(self, locator, deadline, description):
        while True:
            self.milliseconds(deadline)
            self.check_origin()
            visible = []
            for index in range(await locator.count()):
                candidate = locator.nth(index)
                if await candidate.is_visible():
                    visible.append(candidate)
            if len(visible) > 1:
                raise RuntimeError(f'Mais de um elemento encontrado: {description}. Restrinja o seletor da tarefa.')
            if visible:
                return visible[0]
            await asyncio.sleep(0.15)

    async def select_first_option(self, step):
        option = (self.configuration.get('lototo', {}).get('first_select_option') or '').strip()
        if not option:
            print('LOTOTO: primeira opção não configurada; mantendo a seleção atual.')
            return
        deadline = time.monotonic() + step.get('timeout_seconds', 60)
        await self.ready(deadline)
        field = self.page.locator(step['selector']).first
        await field.wait_for(state='visible', timeout=self.milliseconds(deadline))
        # select_option waits for the requested option to appear after XLSX parsing.
        await field.select_option(label=option, timeout=self.milliseconds(deadline))
        print('LOTOTO: opção configurada selecionada no primeiro select.')

    async def select_duplication_mode(self, step):
        mode = (self.configuration.get('lototo', {}).get('duplication_mode') or '').strip()
        if not mode:
            print('LOTOTO: modo de duplicação não configurado; mantendo o modo atual.')
            return
        if mode not in ('auto', 'manual'):
            raise ValueError('lototo.duplication_mode deve ser auto ou manual.')
        deadline = time.monotonic() + step.get('timeout_seconds', 60)
        await self.ready(deadline)
        group = await self.wait_unique_visible(self.page.locator(step['selector']), deadline, 'controle de duplicação')
        button = group.locator('button').nth(0 if mode == 'auto' else 1)
        await button.click(timeout=self.milliseconds(deadline))
        print(f'LOTOTO: modo de duplicação selecionado: {mode}.')

    async def select_duplication_key(self, step):
        settings = self.configuration.get('lototo', {})
        if (settings.get('duplication_mode') or '').strip() != 'manual':
            return
        key = (settings.get('duplication_key') or '').strip()
        if not key:
            print('LOTOTO: chave de duplicação não configurada; mantendo as chaves atuais.')
            return
        deadline = time.monotonic() + step.get('timeout_seconds', 60)
        await self.ready(deadline)
        trigger = await self.wait_unique_visible(self.page.locator(step['trigger_selector']), deadline, 'abertura das chaves de duplicação')
        await trigger.click(timeout=self.milliseconds(deadline))
        menu = await self.wait_unique_visible(self.page.locator(step['menu_selector']), deadline, 'menu de chaves de duplicação')
        self.dedup_menu_opened = True
        # Match the complete label text, not a substring or a checkbox value.
        expression = re.compile(r'^\s*' + r'\s+'.join(re.escape(part) for part in key.split()) + r'\s*$')
        label = await self.wait_unique_visible(menu.locator('label').filter(has_text=expression), deadline, 'label da chave configurada')
        checkbox = label.locator("input[type='checkbox']")
        if await checkbox.count() == 1:
            if not await checkbox.first.is_checked():
                await label.click(timeout=self.milliseconds(deadline))
            while not await checkbox.first.is_checked():
                self.milliseconds(deadline)
                await asyncio.sleep(0.15)
        else:
            await label.click(timeout=self.milliseconds(deadline))
        print('LOTOTO: chave configurada selecionada; demais chaves não foram alteradas.')

    async def close_duplication_menu(self, step):
        if not self.dedup_menu_opened:
            return
        deadline = time.monotonic() + step.get('timeout_seconds', 60)
        if await self.visible(step['menu_selector']) is not None:
            trigger = await self.wait_unique_visible(
                self.page.locator(step['trigger_selector']), deadline, 'fechamento das chaves de duplicação'
            )
            await trigger.click(timeout=self.milliseconds(deadline))
            while await self.visible(step['menu_selector']) is not None:
                self.milliseconds(deadline)
                self.check_origin()
                await asyncio.sleep(0.15)
        self.dedup_menu_opened = False
        print('LOTOTO: menu de duplicação fechado.')

    async def submit_import(self, step):
        deadline = time.monotonic() + step.get('timeout_seconds', 60)
        await self.ready(deadline)
        if await self.visible('section.card.result') is not None:
            raise RuntimeError('Um resultado já está visível antes do envio. Operação interrompida para não aceitar resultado antigo.')
        anchor = self.page.locator(step['anchor_selector'])
        if await anchor.count() != 1:
            raise RuntimeError('Não foi encontrado um único campo de arquivo para localizar o botão de importação.')
        button = await self.find_submit_button(anchor.first, step, deadline)
        label = ' '.join((await button.inner_text()).split())
        print(f'LOTOTO: botão de confirmação identificado: {label!r}.', flush=True)
        chooser_opened = asyncio.Event()

        def unexpected_chooser(chooser):
            chooser_opened.set()

        # Interception avoids treating a new file chooser as a successful import.
        self.page.on('filechooser', unexpected_chooser)
        try:
            await button.click(timeout=self.milliseconds(deadline))
            await asyncio.sleep(min(0.5, self.milliseconds(deadline) / 1000))
            if chooser_opened.is_set():
                raise RuntimeError('O botão acionado abriu um seletor de arquivos, não a importação. Não haverá nova tentativa automática. Informe o texto ou HTML do botão de importar.')
        finally:
            self.page.remove_listener('filechooser', unexpected_chooser)
        print('LOTOTO: clique de confirmação efetuado; aguardando conflito ou resultado.', flush=True)

    async def find_submit_button(self, anchor, step, deadline):
        while True:
            self.milliseconds(deadline)
            self.check_origin()
            # Scan ancestors nearest first, but skip the file-selection action.
            ancestors = anchor.locator('xpath=ancestor::*')
            # XPath node sets are in document order: inspect deepest first.
            for index in reversed(range(await ancestors.count())):
                group = ancestors.nth(index)
                candidates = group.locator(step['button_selector'])
                eligible = []
                for n in range(await candidates.count()):
                    candidate = candidates.nth(n)
                    if not await candidate.is_visible():
                        continue
                    metadata = await candidate.evaluate("""el => ({
                        text: [el.textContent, el.getAttribute('aria-label'), el.getAttribute('title')].filter(Boolean).join(' '),
                        inModal: !!el.closest('.conflict-modal'),
                        inFileLabel: !!(el.closest('label') && el.closest('label').querySelector('input[type=file]'))
                    })""")
                    if metadata['inModal'] or metadata['inFileLabel']:
                        continue
                    if re.search(step.get('exclude_text_regex', r'(?i)\.xlsx|(?:selecionar|escolher)\s+arquivo|choose\s+file|browse'), metadata['text']):
                        continue
                    text = step.get('button_text')
                    if text and ' '.join((await candidate.inner_text()).split()) != text.strip():
                        continue
                    eligible.append(candidate)
                if len(eligible) > 1:
                    raise RuntimeError('Há vários botões primários que não são de seleção de arquivo. Preencha button_text na etapa confirmar_importacao com o texto exato do botão de importar.')
                if eligible:
                    button = eligible[0]
                    if await button.is_enabled():
                        return button
                    break  # Wait for this closest action, not a different outer one.
            await asyncio.sleep(0.2)

    async def resolve_conflict(self, modal, step, deadline):
        summary = modal.locator(step['summary_selector'])
        await summary.wait_for(state='visible', timeout=self.milliseconds(deadline))
        await summary.locator(step['summary_button_selector']).nth(1).click(timeout=self.milliseconds(deadline))
        body = modal.locator(step['body_selector'])
        await body.wait_for(state='visible', timeout=self.milliseconds(deadline))
        await body.locator(step['confirm_button_selector']).last.click(timeout=self.milliseconds(deadline))
        print('LOTOTO: segundo botão do resumo e último botão de confirmação acionados no modal de conflitos.')

    async def wait_import_result(self, step):
        deadline = time.monotonic() + step.get('timeout_seconds', 300)
        handled = False
        completion_text = step.get('completion_text', 'Importação concluída')
        submit_selector = step.get('submit_button_selector', 'button.btn.primary')
        submit_text_pattern = re.compile(
            step.get('submit_text_exclude_regex', r'(?i)\.xlsx|(?:selecionar|escolher)\s+arquivo|choose\s+file|browse')
        )
        absence_started = None
        while time.monotonic() < deadline:
            self.check_origin()
            if self.page.is_closed():
                raise RuntimeError('A aba LOTOTO foi fechada.')
            if await self.visible(step['result_selector']) is not None:
                await self.ready(deadline)
                # Check again after navigation/document readiness.
                if await self.visible(step['result_selector']) is not None:
                    print('LOTOTO: section.card.result encontrado; processo concluído.', flush=True)
                    return
            try:
                completion = self.page.get_by_text(completion_text, exact=False)
                if await completion.count() and await completion.first.is_visible():
                    print('LOTOTO: texto de conclusão encontrado.', flush=True)
                    await asyncio.sleep(5)
                    return
            except PlaywrightError:
                pass

            submit_buttons = self.page.locator(submit_selector)
            import_button_visible = False
            try:
                for index in range(await submit_buttons.count()):
                    button = submit_buttons.nth(index)
                    if not await button.is_visible():
                        continue
                    text = ' '.join((await button.inner_text()).split())
                    if text and submit_text_pattern.search(text):
                        continue
                    import_button_visible = True
                    break
            except PlaywrightError:
                import_button_visible = True
            if import_button_visible:
                absence_started = None
            elif absence_started is None:
                absence_started = time.monotonic()
            elif time.monotonic() - absence_started >= 5:
                print('LOTOTO: botão de importação ausente por 5 segundos.', flush=True)
                await asyncio.sleep(5)
                return

            if not handled:
                modal = await self.visible(step['modal_selector'])
                if modal is not None:
                    await self.resolve_conflict(modal, step, deadline)
                    handled = True  # Never submit the same conflict twice.
            await asyncio.sleep(0.2)
        raise ResultMissing('O cartão de resultado não apareceu no prazo após o envio.')

    async def run_attempt(self):
        for step in self.task['steps']:
            self.current_step = step['id']
            print(f'Etapa LOTOTO: {self.current_step}', flush=True)
            if self.status_callback:
                labels = {
                    'login_lototo': 'Entrando no LOTOTO',
                    'abrir_importacao': 'Abrindo importação',
                    'selecionar_exportacao_atual': 'Selecionando a exportação',
                    'selecionar_primeira_opcao': 'Selecionando a primeira opção',
                    'selecionar_modo_duplicacao': 'Selecionando o modo de duplicação',
                    'selecionar_chave_duplicacao': 'Selecionando a chave de duplicação',
                    'fechar_menu_duplicacao': 'Fechando opções de duplicação',
                    'confirmar_importacao': 'Confirmando a importação',
                    'aguardar_conflitos_e_resultado': 'Aguardando conflitos e resultado',
                }
                self.status_callback(f"Digest: {labels.get(step['id'], step['id'].replace('_', ' '))}")
            seconds = step.get('timeout_seconds', 60)
            if step['action'] == 'login':
                await self.login(seconds)
            elif step['action'] == 'open':
                await self.page.goto(step['url'], wait_until='load', timeout=seconds * 1000)
                await self.ready(time.monotonic() + seconds)
            elif step['action'] == 'select_export':
                await self.select_export(step)
            elif step['action'] == 'select_first_option':
                await self.select_first_option(step)
            elif step['action'] == 'select_duplication_mode':
                await self.select_duplication_mode(step)
            elif step['action'] == 'select_duplication_key':
                await self.select_duplication_key(step)
            elif step['action'] == 'close_duplication_menu':
                await self.close_duplication_menu(step)
            elif step['action'] == 'submit_import':
                await self.submit_import(step)
            elif step['action'] == 'wait_import_result':
                await self.wait_import_result(step)
            else:
                raise ValueError('Ação LOTOTO desconhecida no JSON.')
        return self.page

    async def run(self):
        attempts = self.task.get('max_process_attempts', 3)
        if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
            raise ValueError('max_process_attempts deve ser um inteiro positivo.')
        for attempt in range(1, attempts + 1):
            self.dedup_menu_opened = False
            try:
                return await self.run_attempt()
            except ResultMissing:
                if attempt == attempts:
                    raise RuntimeError('LOTOTO: resultado ausente após o limite de tentativas. Verifique no sistema se a importação foi aplicada antes de repetir.') from None
                print(f'LOTOTO: resultado ausente. Reiniciando somente o processo LOTOTO ({attempt + 1}/{attempts}), com o mesmo XLSX. Um envio anterior pode ter sido aplicado.', flush=True)
                await asyncio.sleep(self.task.get('retry_delay_seconds', 3))
