"""Track the automation tab and its popup descendants, not unrelated tabs."""
from __future__ import annotations

import asyncio
from playwright.async_api import Error as PlaywrightError


class AutomationTabs:
    def __init__(self, root_page, foreground_page):
        self.root = root_page
        self.foreground = foreground_page
        self._pages = []
        self._handlers = {}
        self._pending = set()
        self._closed = False
        self._register(root_page)

    def _register(self, page):
        if self._closed or page in self._pages:
            return
        self._pages.append(page)

        def on_popup(popup):
            self._register(popup)
            # Restore only after an automation popup, never on a focus timer.
            task = asyncio.create_task(self.restore_foreground())
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

        page.on('popup', on_popup)
        self._handlers[page] = on_popup

    async def owns(self, page):
        if self._closed:
            return False
        chain = []
        current = page
        while current is not None and current not in chain:
            if current in self._pages:
                for child in reversed(chain):
                    self._register(child)
                return True
            chain.append(current)
            try:
                current = await current.opener()
            except PlaywrightError:
                return False
        return False

    async def pages(self):
        # Opener metadata covers a popup event that has not yet been delivered.
        for page in self.root.context.pages:
            if not page.is_closed():
                await self.owns(page)
        return [page for page in self._pages if not page.is_closed()]

    async def restore_foreground(self):
        if self._closed or self.foreground.is_closed():
            return
        try:
            await self.foreground.bring_to_front()
        except PlaywrightError:
            pass

    async def close(self):
        self._closed = True
        for page, handler in self._handlers.items():
            page.remove_listener('popup', handler)
        for task in list(self._pending):
            task.cancel()
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        self._handlers.clear()
