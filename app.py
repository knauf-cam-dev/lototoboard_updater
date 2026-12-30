"""Run a JSON-defined, attended Poka login in the installed Microsoft Edge."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import tkinter as tk
from pathlib import Path
from tkinter import simpledialog, ttk
import threading
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from export_task import ExportTaskRunner
from browser_session import AutomationTabs
from lototo_task import LototoTaskRunner
from configuration import load_configuration, save_configuration


class LoginComplete(Exception):
    def __init__(self, page):
        self.page = page


class Cancelled(Exception):
    pass


class Dialogs:
    def __init__(self, configuration=None, root=None):
        self.configuration = configuration or {}
        self.root = root or tk.Tk()
        if root is None:
            self.root.withdraw()
        self.notice = None

    async def pump(self):
        while True:
            await asyncio.sleep(0.05)

    def email(self, page):
        host = urlsplit(page.url).hostname or "unknown host"
        answer = (self.configuration.get("poka", {}).get("email") or "").strip()
        if answer:
            if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", answer):
                raise ValueError("poka.email inválido na configuração; corrija ou deixe vazio.")
            return answer
        answer = simpledialog.askstring(
            "Poka login",
            f"Enter your Knauf email address.\n\n"
            f"Sign-in destination: {host}\n"
            "Continue only if you recognise this corporate sign-in page.",
            parent=self.root,
        )
        if answer is None:
            raise Cancelled("Email entry cancelled.")
        answer = answer.strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", answer):
            raise Cancelled("A valid email address was not provided.")
        return answer

    def notify(self, message):
        self.dismiss()
        self.notice = tk.Toplevel(self.root)
        self.notice.title("Poka login")
        self.notice.attributes("-topmost", True)
        tk.Label(
            self.notice, text=message, wraplength=420,
            justify="left", font=("Arial", 11), padx=24, pady=20,
        ).pack()
        tk.Button(self.notice, text="Dismiss", command=self.dismiss).pack(pady=12)
        self.notice.protocol("WM_DELETE_WINDOW", self.dismiss)
        self.notice.lift()

    def dismiss(self):
        if self.notice is not None:
            self.notice.destroy()
            self.notice = None

    def close(self):
        self.root.destroy()


class TaskRunner:
    def __init__(self, context, task, dialogs, tabs, status_callback=None, configuration=None):
        self.context = context
        self.task = task
        self.dialogs = dialogs
        self.tabs = tabs
        self.status_callback = status_callback
        self.steps = {step["id"]: step for step in task["steps"]}
        if len(self.steps) != len(task["steps"]):
            raise ValueError("Step IDs must be unique.")
        self.success_url = re.compile(task["success_url_regex"])
        self.default_timeout = task.get("default_timeout_seconds", 60)
        self.page = tabs.root
        self.current_step = ""
        self.configuration = configuration or {}

    async def ready(self, page):
        """Gate actions on document load, including newly opened SSO tabs."""
        if page.is_closed() or page.url == "about:blank":
            return False
        try:
            return await page.evaluate("document.readyState === 'complete'")
        except PlaywrightError:
            return False  # A redirect can destroy the execution context.

    async def check_success(self):
        pages = await self.tabs.pages()
        if not pages:
            raise Cancelled("The automation browser was closed.")
        for page in pages:
            if self.success_url.search(page.url) and await self.ready(page):
                raise LoginComplete(page)

    def locator(self, frame, spec):
        if "near_text" in spec:
            # Use the nearest ancestor containing the named action, not the
            # first Select button elsewhere on the authentication page.
            anchor = frame.get_by_text(spec["near_text"], exact=False).first
            name = spec["name"]
            if "'" in name:
                raise ValueError("near_text button names cannot contain apostrophes.")
            group = anchor.locator(
                "xpath=ancestor::*[.//*[self::button or @role='button']"
                f"[contains(normalize-space(.), '{name}')]][1]"
            )
            return group.get_by_role(
                spec.get("role", "button"), name=name,
                exact=spec.get("exact", True),
            )
        if "css" in spec:
            return frame.locator(spec["css"])
        if "role" in spec:
            return frame.get_by_role(
                spec["role"], name=spec["name"],
                exact=spec.get("exact", False),
            )
        return frame.get_by_text(spec["text"], exact=spec.get("exact", False))

    async def find(self, spec):
        # Authentication may use a same-tab redirect, popup or iframe.
        for page in reversed(await self.tabs.pages()):
            if not await self.ready(page):
                continue
            for frame in page.frames:
                try:
                    if not await frame.evaluate("document.readyState === 'complete'"):
                        continue
                    candidates = self.locator(frame, spec)
                    for index in range(await candidates.count()):
                        candidate = candidates.nth(index)
                        if not await candidate.is_visible():
                            continue
                        if spec.get("editable") and not await candidate.is_editable():
                            continue
                        if spec.get("enabled") and not await candidate.is_enabled():
                            continue
                        return page, candidate
                except PlaywrightError:
                    continue  # Detached frames and in-flight redirects are retried.
        return None

    async def probe(self, cases):
        await self.check_success()
        for case in cases:
            match = await self.find(case["selector"])
            if match is not None:
                return case, match
        return None

    async def wait_cases(self, cases, seconds):
        # The entire probe is deadline-bounded, so a slow browser response
        # cannot extend the optional email-choice wait beyond its budget.
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                found = await asyncio.wait_for(self.probe(cases), timeout=remaining)
            except asyncio.TimeoutError:
                return None
            if found is not None:
                return found
            await asyncio.sleep(min(0.15, max(0, deadline - time.monotonic())))

    async def target(self, step):
        cases = list(step.get("interrupts", []))
        cases.append({"selector": step["selector"], "target": True})
        found = await self.wait_cases(
            cases, step.get("timeout_seconds", self.default_timeout)
        )
        if found is None:
            raise TimeoutError(f"Timed out at step '{step['id']}'.")
        case, (page, locator) = found
        self.page = page
        if not case.get("target"):
            return case["next"], None
        return None, locator

    async def run(self):
        step_id = self.task["start"]
        try:
            while step_id is not None:
                self.current_step = step_id
                step = self.steps[step_id]
                print(f"Step: {step_id}", flush=True)
                action = step["action"]
                next_step = step.get("next")
                if self.status_callback:
                    labels = {
                        "open_poka": "Entrando no Poka",
                        "entry_screen": "Aguardando a tela de login do Poka",
                        "click_knauf_signin": "Clicando no login com Knauf",
                        "optional_email_choice": "Aguardando a escolha de login",
                        "click_email_option": "Clicando em entrar com email",
                        "enter_email": "Inserindo o email do Poka",
                        "click_next": "Clicando em próximo",
                        "wait_auto_or_push": "Aguardando autenticação automática ou push",
                        "select_push": "Selecionando notificação push",
                        "confirm_push": "Aguardando aprovação no dispositivo",
                        "wait_home": "Aguardando a página inicial do Poka",
                    }
                    self.status_callback(f"Digest: {labels.get(step_id, step_id.replace('_', ' '))}")

                if action == "open":
                    if self.tabs.root.is_closed():
                        raise Cancelled("A aba de automação do Poka foi fechada.")
                    self.page = self.tabs.root
                    await self.page.goto(
                        step["url"], wait_until="load",
                        timeout=step.get("timeout_seconds", self.default_timeout) * 1000,
                    )
                elif action == "manual_login":
                    poka = self.configuration.get("poka", {})
                    email = (poka.get("email") or "").strip()
                    password = poka.get("password") or ""
                    if not email or not password:
                        raise ValueError("Configure email e senha do Poka para o login manual.")
                    switch = self.page.locator('button[data-e2e="login-switch-to-manual"]')
                    await switch.wait_for(state="visible", timeout=self.default_timeout * 1000)
                    await switch.click(timeout=self.default_timeout * 1000)
                    username = self.page.locator("#username")
                    password_field = self.page.locator('input[type="password"]')
                    await username.wait_for(state="visible", timeout=self.default_timeout * 1000)
                    await username.fill(email, timeout=self.default_timeout * 1000)
                    await password_field.wait_for(state="visible", timeout=self.default_timeout * 1000)
                    await password_field.fill(password, timeout=self.default_timeout * 1000)
                    sign_in = self.page.locator('button[data-e2e="login-sign-in-button"]')
                    await sign_in.wait_for(state="visible", timeout=self.default_timeout * 1000)
                    await sign_in.click(timeout=self.default_timeout * 1000)
                    next_step = step.get("next")
                elif action == "wait_any":
                    cases = step["cases"]
                    if step_id == "entry_screen":
                        okta = self.configuration.get("poka", {}).get("okta", True)
                        cases = [
                            case for case in cases
                            if ("login-switch-to-manual" in str(case.get("selector", ""))) != okta
                        ]
                    found = await self.wait_cases(
                        cases, step.get("timeout_seconds", self.default_timeout)
                    )
                    if found is None:
                        if "on_timeout" not in step:
                            raise TimeoutError(f"Timed out at step '{step_id}'.")
                        next_step = step["on_timeout"]
                    else:
                        case, (self.page, _) = found
                        next_step = case["next"]
                elif action in ("click", "prompt_fill"):
                    redirect, locator = await self.target(step)
                    if redirect is not None:
                        next_step = redirect
                    else:
                        if action == "prompt_fill":
                            value = self.dialogs.email(self.page)
                            # The browser can advance while a native dialog is open.
                            redirect, locator = await self.target(step)
                            if redirect is not None:
                                next_step = redirect
                            else:
                                await locator.fill(value, timeout=self.default_timeout * 1000)
                            del value
                        else:
                            await locator.click(timeout=self.default_timeout * 1000)
                elif action == "notify":
                    await self.check_success()
                    self.dialogs.notify(step["message"])
                elif action == "wait_success":
                    await self.wait_cases([], step.get("timeout_seconds", 300))
                    raise TimeoutError(f"Timed out at step '{step_id}'.")
                else:
                    raise ValueError(f"Unsupported action: {action}")
                step_id = next_step
            raise RuntimeError("Task ended without reaching the Poka home page.")
        except LoginComplete as completed:
            self.page = completed.page
            self.dialogs.dismiss()
            return self.page


async def main(task_paths, foreground_url, config_path, dialogs=None, status_callback=None):
    configuration = load_configuration(config_path)
    show_browser = configuration.get("browser", {}).get("show_browser", True)
    tasks = [json.loads(path.read_text(encoding="utf-8")) for path in task_paths]
    task = tasks[0]
    base = Path(__file__).resolve().parent
    profile = base / task.get("edge_profile_directory", ".edge-profile")
    if dialogs is None:
        dialogs = Dialogs(configuration)
    else:
        dialogs.configuration = configuration
    ui_task = asyncio.create_task(dialogs.pump())
    if status_callback:
        status_callback('Digest')
    exit_code = 0
    try:
        async with async_playwright() as playwright:
            # chromium is Playwright's engine API. channel='msedge' selects
            # the already installed Edge executable; it downloads nothing.
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile), channel="msedge", headless=not show_browser,
                no_viewport=True, accept_downloads=True,
            )
            try:
                runner = None
                tabs = None
                try:
                    # Keep at least one restored page open: closing the final
                    # page can terminate the persistent Edge context.
                    existing_pages = [page for page in context.pages if not page.is_closed()]
                    poka_page = existing_pages[0] if existing_pages else await context.new_page()
                    for existing_page in existing_pages[1:]:
                        await existing_page.close()
                    foreground_page = await context.new_page()
                    tabs = AutomationTabs(poka_page, foreground_page)
                    try:
                        await foreground_page.goto(foreground_url, wait_until="load", timeout=60000)
                    except PlaywrightError:
                        print("A aba Knaufcam foi aberta, mas não terminou de carregar; verifique-a manualmente.", file=sys.stderr)
                    await tabs.restore_foreground()
                    page = poka_page
                    exported_path = None
                    for current_task in tasks:
                        if current_task.get("runner", "login") == "export":
                            if status_callback:
                                status_callback("Digest: exporting Poka data")
                            if page.is_closed():
                                raise Cancelled("A aba de automação do Poka foi fechada.")
                            maximum_downloads = configuration.get("export", {}).get("maximum_downloads", 10)
                            runner = ExportTaskRunner(
                                context, page, current_task, base, tabs=tabs,
                                status_callback=status_callback,
                                maximum_downloads=maximum_downloads,
                            )
                        elif current_task.get("runner", "login") == "lototo":
                            if status_callback:
                                status_callback("Digest: LOTOTO login and import")
                            if foreground_page.is_closed():
                                raise Cancelled("A aba LOTOTO foi fechada.")
                            runner = LototoTaskRunner(foreground_page, current_task, dialogs, exported_path, configuration, status_callback=status_callback)
                        elif current_task.get("runner", "login") == "login":
                            if status_callback:
                                status_callback("Digest: logging into Poka")
                            runner = TaskRunner(
                                context, current_task, dialogs, tabs,
                                status_callback=status_callback,
                                configuration=configuration,
                            )
                        else:
                            raise ValueError("Unknown task runner in JSON.")
                        result_page = await runner.run()
                        if current_task.get("runner", "login") == "export":
                            exported_path = runner.saved_path
                        if current_task.get("runner", "login") != "lototo":
                            page = result_page
                    print("Tarefas concluídas. O navegador será fechado.", flush=True)
                except (Cancelled, TimeoutError, ValueError, RuntimeError) as error:
                    exit_code = 1
                    print(str(error), file=sys.stderr)
                    dialogs.notify(f"{error}\n\nClose the automation Edge window to exit.")
                except PlaywrightError as error:
                    exit_code = 1
                    message = (
                        f"Browser operation failed at step '{getattr(runner, 'current_step', 'initialisation')}'. "
                        "Check the sign-in screen and the JSON selectors. "
                        "Close the automation Edge window to exit."
                    )
                    detail = str(error).splitlines()[0].strip()
                    if detail:
                        print(f"{message} {detail}", file=sys.stderr)
                    else:
                        print(message, file=sys.stderr)
                    dialogs.notify(message)
            finally:
                if tabs is not None:
                    await tabs.close()
                await context.close()
    finally:
        ui_task.cancel()
        try:
            await ui_task
        except asyncio.CancelledError:
            pass
        if status_callback:
            status_callback('Sync' if exit_code == 0 else 'Pending')
    return exit_code


class AppInterface:
    STATES = ('Pending', 'Digest', 'Sync')
    DISPLAY_STATES = {'Pending': 'Pending', 'Digest': 'Digest', 'Sync': 'Sync'}

    def __init__(self, task_paths, foreground_url, config_path):
        self.task_paths = task_paths
        self.foreground_url = foreground_url
        self.config_path = config_path
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.root = tk.Tk()
        self.root.title('LOTOTOBoard Updater')
        self.root.geometry('430x280')
        self.root.resizable(False, False)
        self.root.configure(bg='#6b7280')
        self.root.overrideredirect(True)
        self.dialogs = Dialogs(load_configuration(config_path), self.root)
        self.running = False
        self.automation_task = None
        self.schedule_id = None
        self.countdown_id = None
        self.next_run_at = None
        self.sync_blink_id = None
        self.digest_blink_id = None
        self.sync_blink_on = True
        self.digest_blink_on = True
        self.tray = None

        container = tk.Frame(self.root, bg='#6b7280')
        container.pack(fill='both', expand=True, padx=2, pady=2)

        title = tk.Frame(container, bg='#20262e', height=44)
        title.pack(fill='x')
        title.pack_propagate(False)
        self.drag_offset = None

        def begin_drag(event):
            self.drag_offset = (event.x_root, event.y_root,
                                self.root.winfo_x(), self.root.winfo_y())

        def drag(event):
            if self.drag_offset is not None:
                start_x, start_y, window_x, window_y = self.drag_offset
                self.root.geometry(f'+{window_x + event.x_root - start_x}+{window_y + event.y_root - start_y}')

        def end_drag(event):
            self.drag_offset = None

        title.bind('<Button-1>', begin_drag)
        title.bind('<B1-Motion>', drag)
        title.bind('<ButtonRelease-1>', end_drag)
        tk.Label(title, text='LOTOTOBoard Updater', bg='#20262e', fg='white',
                 font=('Segoe UI', 12, 'bold')).pack(side='left', padx=14)
        title.winfo_children()[0].bind('<Button-1>', begin_drag)
        title.winfo_children()[0].bind('<B1-Motion>', drag)
        title.winfo_children()[0].bind('<ButtonRelease-1>', end_drag)
        tk.Button(title, text='×', command=self.hide, bd=0, bg='#20262e', fg='white',
                  activebackground='#b42318', width=3).pack(side='right', pady=6)

        body = tk.Frame(container, bg='#f3f5f7')
        body.pack(fill='both', expand=True, padx=24, pady=18)
        self.canvas = tk.Canvas(body, width=230, height=118, highlightthickness=0, bg='#f3f5f7')
        self.canvas.pack()
        self.labels = {}
        positions = ((55, 58), (115, 58), (175, 58))
        for state, (x, y) in zip(self.STATES, positions):
            self.canvas.create_oval(x - 22, y - 22, x + 22, y + 22, outline='#aab3bd',
                                    width=3, tags=f'ring_{state}')
            self.labels[state] = self.canvas.create_text(x, y + 34, text=self.DISPLAY_STATES[state],
                                                         fill='#5f6975', font=('Segoe UI', 9))
        self.status_label = tk.Label(body, text='Pending', bg='#f3f5f7', fg='#20262e',
                                     font=('Segoe UI', 11, 'bold'))
        self.status_label.pack(pady=(2, 10))

        actions = tk.Frame(body, bg='#f3f5f7')
        actions.pack()
        self.execute_button = tk.Button(actions, text='▶  Execute automation', command=self.execute_or_stop, bd=0,
                  bg='#1677ff', fg='white', activebackground='#0958b7',
                  font=('Segoe UI', 10, 'bold'), padx=16, pady=8)
        self.execute_button.pack(side='left', padx=6)
        tk.Button(actions, text='⚙  Configuration', command=self.open_configuration, bd=0,
                  bg='#ffffff', fg='#20262e', activebackground='#e7eaee',
                  font=('Segoe UI', 10), padx=14, pady=8).pack(side='left', padx=6)

        self.set_status('Pending')
        self.root.protocol('WM_DELETE_WINDOW', self.hide)
        self.root.after(10, self.pump_asyncio)
        self.start_tray()
        self.schedule_next()
        configuration = load_configuration(self.config_path)
        if configuration.get('app', {}).get('start_in_tray', False):
            self.root.withdraw()

    def pump_asyncio(self):
        try:
            self.loop.run_until_complete(asyncio.sleep(0))
        except RuntimeError:
            pass
        if self.loop.is_running():
            pass
        self.root.after(10, self.pump_asyncio)

    def set_status(self, state):
        if self.sync_blink_id is not None:
            self.root.after_cancel(self.sync_blink_id)
            self.sync_blink_id = None
        if self.digest_blink_id is not None:
            self.root.after_cancel(self.digest_blink_id)
            self.digest_blink_id = None
        if ':' in state:
            base, detail = state.split(':', 1)
            base = base.strip()
            detail = detail.strip()
        else:
            base, detail = state, ''
        if base not in self.STATES:
            base = 'Pending'
        active = {'Pending': '#6b7280', 'Digest': '#1677ff', 'Sync': '#1f9d55'}
        for name in self.STATES:
            current = active[name] if name == base else '#f3f5f7'
            outline = active[name] if name == base else '#aab3bd'
            self.canvas.itemconfigure(f'ring_{name}', fill=current, outline=outline)
        display_base = self.DISPLAY_STATES[base]
        if base == 'Sync' and not detail:
            detail = 'Realtime Sync'
        self.status_label.configure(text=f'{display_base}: {detail}' if detail else display_base)
        if base == 'Sync':
            self.sync_blink_on = True
            self.sync_blink_id = self.root.after(500, self.blink_sync)
        elif base == 'Digest':
            self.digest_blink_on = True
            self.digest_blink_id = self.root.after(500, self.blink_digest)

    def blink_sync(self):
        self.sync_blink_on = not self.sync_blink_on
        fill = '#1f9d55' if self.sync_blink_on else '#d8eee2'
        self.canvas.itemconfigure('ring_Sync', fill=fill)
        self.sync_blink_id = self.root.after(500, self.blink_sync)

    def blink_digest(self):
        self.digest_blink_on = not self.digest_blink_on
        fill = '#1677ff' if self.digest_blink_on else '#d6e4ff'
        self.canvas.itemconfigure('ring_Digest', fill=fill)
        self.digest_blink_id = self.root.after(500, self.blink_digest)

    def execute_or_stop(self):
        if self.running:
            self.stop()
            return
        self.execute()

    def stop(self):
        if self.automation_task is not None:
            self.automation_task.cancel()
        if self.schedule_id is not None:
            self.root.after_cancel(self.schedule_id)
            self.schedule_id = None
        if self.countdown_id is not None:
            self.root.after_cancel(self.countdown_id)
            self.countdown_id = None
        self.running = False
        self.execute_button.configure(text='▶  Execute automation', bg='#1677ff')
        self.set_status('Pending')

    def execute(self):
        if self.running:
            return
        if self.schedule_id is not None:
            self.root.after_cancel(self.schedule_id)
            self.schedule_id = None
        if self.countdown_id is not None:
            self.root.after_cancel(self.countdown_id)
            self.countdown_id = None
        self.running = True
        self.execute_button.configure(text='■  Stop automation', bg='#b42318')
        self.set_status('Digest: starting automation')
        self.automation_task = self.loop.create_task(main(
            self.task_paths, self.foreground_url, self.config_path,
            dialogs=self.dialogs,
            status_callback=lambda state: self.root.after(0, self.set_status, state),
        ))

        def completed(future):
            self.running = False
            self.execute_button.configure(text='▶  Execute automation', bg='#1677ff')
            try:
                code = future.result()
                if code == 0:
                    self.root.after(0, self.set_status, 'Sync')
                    self.schedule_next()
                else:
                    self.root.after(
                        0, self.set_status,
                        'Pending: automation failed; retrying in 5 minutes',
                    )
                    self.schedule_retry()
            except Exception as error:
                print(f'Application error: {error}', file=sys.stderr)
                self.root.after(
                    0, self.set_status,
                    f'Pending: {error}; retrying in 5 minutes',
                )
                self.schedule_retry()

        self.automation_task.add_done_callback(completed)

    def schedule_retry(self):
        if self.schedule_id is not None:
            self.root.after_cancel(self.schedule_id)
        if self.countdown_id is not None:
            self.root.after_cancel(self.countdown_id)
            self.countdown_id = None
        self.next_run_at = time.monotonic() + 5 * 60
        self.schedule_id = self.root.after(5 * 60 * 1000, self.execute)
        self.update_countdown()

    def schedule_next(self):
        if self.schedule_id is not None:
            self.root.after_cancel(self.schedule_id)
        if self.countdown_id is not None:
            self.root.after_cancel(self.countdown_id)
            self.countdown_id = None
        try:
            configuration = load_configuration(self.config_path)
            interval = float(configuration.get('automation', {}).get('interval_minutes', 30))
        except (OSError, ValueError):
            interval = 30
        self.next_run_at = time.monotonic() + interval * 60
        self.schedule_id = self.root.after(int(interval * 60 * 1000), self.execute)
        self.update_countdown()

    def update_countdown(self):
        if self.next_run_at is None:
            return
        remaining = max(0, int(self.next_run_at - time.monotonic()))
        minutes, seconds = divmod(remaining, 60)
        self.root.after(0, self.set_status,
                        f'Sync: Realtime Sync - next cycle in {minutes:02d}:{seconds:02d}')
        self.countdown_id = self.root.after(1000, self.update_countdown)

    def open_configuration(self):
        config = load_configuration(self.config_path)
        poka = config.get('poka', {})
        lototo = config.get('lototo', {})
        automation = config.get('automation', {})
        browser = config.get('browser', {})
        app = config.get('app', {})
        export = config.get('export', {})
        window = tk.Toplevel(self.root)
        window.title('Configuration')
        window.geometry('520x820')
        window.minsize(520, 820)
        window.resizable(True, True)
        window.configure(bg='#f3f5f7')
        window.attributes('-topmost', True)

        values = {}
        sections = tk.Frame(window, bg='#f3f5f7', padx=18, pady=14)
        sections.pack(fill='x')

        def field(parent, label, key, value='', password=False, row=0):
            tk.Label(parent, text=label, bg='#f3f5f7', anchor='w').grid(
                row=row, column=0, sticky='w', pady=5)
            entry = tk.Entry(parent, width=34, show='*' if password else '')
            entry.grid(row=row, column=1, pady=5, padx=(10, 0))
            entry.insert(0, value)
            values[key] = entry

        tk.Label(sections, text='Poka', bg='#f3f5f7', font=('Segoe UI', 11, 'bold')).grid(
            row=0, column=0, columnspan=2, sticky='w')
        field(sections, 'Email', 'poka.email', poka.get('email', ''), row=1)
        okta = tk.BooleanVar(value=poka.get('okta', True))
        poka_password = tk.StringVar(value=poka.get('password', ''))
        tk.Checkbutton(sections, text='Okta', variable=okta,
                       bg='#f3f5f7').grid(row=2, column=1, sticky='w', pady=6)
        password_label = tk.Label(sections, text='Senha', bg='#f3f5f7', anchor='w')
        password_entry = tk.Entry(sections, width=34, show='*', textvariable=poka_password)
        password_label.grid(row=3, column=0, sticky='w', pady=5)
        password_entry.grid(row=3, column=1, pady=5, padx=(10, 0))

        def toggle_poka_password():
            if okta.get():
                password_label.grid_remove()
                password_entry.grid_remove()
            else:
                password_label.grid()
                password_entry.grid()

        okta.trace_add('write', lambda *_args: toggle_poka_password())
        toggle_poka_password()
        tk.Label(sections, text='LOTOTO', bg='#f3f5f7', font=('Segoe UI', 11, 'bold')).grid(
            row=4, column=0, columnspan=2, sticky='w', pady=(8, 0))
        field(sections, 'Login', 'lototo.login', lototo.get('login', ''), row=5)
        field(sections, 'Password', 'lototo.password', lototo.get('password', ''), True, row=6)
        field(sections, 'First option', 'lototo.first_select_option', lototo.get('first_select_option', ''), row=7)
        field(sections, 'Duplication mode', 'lototo.duplication_mode', lototo.get('duplication_mode', ''), row=8)
        field(sections, 'Duplication key', 'lototo.duplication_key', lototo.get('duplication_key', ''), row=9)
        field(sections, 'Automation interval (minutes)', 'automation.interval_minutes',
              str(automation.get('interval_minutes', 30)), row=10)
        remember = tk.BooleanVar(value=lototo.get('remember_credentials', False))
        tk.Checkbutton(sections, text='Remember credentials', variable=remember,
                       bg='#f3f5f7').grid(row=11, column=1, sticky='w', pady=6)
        tk.Label(sections, text='Navegador', bg='#f3f5f7',
                 font=('Segoe UI', 11, 'bold')).grid(
            row=12, column=0, columnspan=2, sticky='w', pady=(10, 0))
        show_browser = tk.BooleanVar(value=browser.get('show_browser', True))
        tk.Checkbutton(sections, text='Mostrar navegador durante as automações',
                       variable=show_browser, bg='#f3f5f7').grid(
            row=13, column=0, columnspan=2, sticky='w', pady=6)
        tk.Label(sections, text='Aplicativo', bg='#f3f5f7',
                 font=('Segoe UI', 11, 'bold')).grid(
            row=14, column=0, columnspan=2, sticky='w', pady=(10, 0))
        start_in_tray = tk.BooleanVar(value=app.get('start_in_tray', False))
        tk.Checkbutton(sections, text='Inicialização direto na bandeja',
                       variable=start_in_tray, bg='#f3f5f7').grid(
            row=15, column=0, columnspan=2, sticky='w', pady=6)
        tk.Label(sections, text='Exportação', bg='#f3f5f7',
                 font=('Segoe UI', 11, 'bold')).grid(
            row=16, column=0, columnspan=2, sticky='w', pady=(10, 0))
        field(sections, 'Maximum export downloads', 'export.maximum_downloads',
              str(export.get('maximum_downloads', 10)), row=17)
        warning = tk.Label(sections, text='', fg='#b42318', bg='#f3f5f7')
        warning.grid(row=18, column=0, columnspan=2)

        def save():
            try:
                interval = float(values['automation.interval_minutes'].get().strip())
                if interval < 1:
                    raise ValueError('O intervalo deve ser pelo menos 1 minuto.')
                maximum_downloads = int(values['export.maximum_downloads'].get().strip())
                if maximum_downloads < 1:
                    raise ValueError('Maximum export downloads deve ser pelo menos 1.')
            except ValueError as error:
                warning.configure(text=str(error))
                return
            data = {
                'automation': {'interval_minutes': interval},
                'browser': {'show_browser': show_browser.get()},
                'app': {'start_in_tray': start_in_tray.get()},
                'export': {'maximum_downloads': maximum_downloads},
                'poka': {
                    'email': values['poka.email'].get().strip(),
                    'password': poka_password.get(),
                    'okta': okta.get(),
                },
                'lototo': {
                    'login': values['lototo.login'].get().strip(),
                    'password': values['lototo.password'].get(),
                    'remember_credentials': remember.get(),
                    'first_select_option': values['lototo.first_select_option'].get().strip(),
                    'duplication_mode': values['lototo.duplication_mode'].get().strip(),
                    'duplication_key': values['lototo.duplication_key'].get().strip(),
                },
            }
            try:
                save_configuration(self.config_path, data)
                load_configuration(self.config_path)
                self.dialogs.configuration = data
                self.schedule_next()
                window.destroy()
            except (OSError, ValueError) as error:
                warning.configure(text=str(error))

        buttons = tk.Frame(window, bg='#f3f5f7')
        buttons.pack(fill='x', pady=(0, 14))
        tk.Button(buttons, text='Cancel', command=window.destroy).pack(side='right', padx=18)
        tk.Button(buttons, text='Save', command=save, bg='#1677ff', fg='white').pack(side='right', padx=6)

    def hide(self):
        self.root.withdraw()

    def show(self, icon=None, item=None):
        self.root.after(0, self._show_front)

    def _show_front(self):
        self.root.deiconify()
        self.root.state('normal')
        self.root.lift()
        self.root.attributes('-topmost', True)
        self.root.after(50, lambda: self.root.attributes('-topmost', False))
        self.root.focus_force()

    def start_tray(self):
        try:
            from PIL import Image, ImageDraw
            import pystray
            image = Image.new('RGBA', (64, 64), '#20262e')
            draw = ImageDraw.Draw(image)
            draw.ellipse((12, 12, 52, 52), fill='#1677ff', outline='white', width=3)

            def close(icon, item):
                if not self.loop.is_closed():
                    for task in asyncio.all_tasks(self.loop):
                        task.cancel()
                self.root.after(0, self.close_application)

            menu = pystray.Menu(
                pystray.MenuItem('Show', self.show, default=True),
                pystray.MenuItem('Close', close),
            )
            self.tray = pystray.Icon('LOTOTOBoard Updater', image, 'LOTOTOBoard Updater', menu)
            threading.Thread(target=self.tray.run, daemon=True).start()
        except (ImportError, Exception):
            self.tray = None

    def close_application(self):
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.dialogs.close()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks", nargs="*", type=Path)
    parser.add_argument("--foreground-url", default="https://lototo.4-rl.net/knaufcam")
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parent / "config.json")
    args = parser.parse_args()
    try:
        base = Path(__file__).resolve().parent
        task_paths = args.tasks or [
            base / "tasks/poka_login.json",
            base / "tasks/poka_export.json",
            base / "tasks/lototo_import.json",
        ]
        AppInterface(
            [path.resolve() for path in task_paths],
            args.foreground_url,
            args.config.resolve(),
        ).run()
    except KeyboardInterrupt:
        pass
