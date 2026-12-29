import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from export_task import ExportTaskRunner
from lototo_task import LototoTaskRunner


class FakePage:
    url = 'https://lototo.4-rl.net/import'

    def __init__(self, states):
        self.states = iter(states)

    async def evaluate(self, _script, _config):
        return next(self.states)

    def is_closed(self):
        return False


class ExportDownloadRetentionTests(unittest.TestCase):
    def test_keeps_only_the_configured_number_of_newest_exports(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            downloads = base / 'downloads'
            downloads.mkdir()
            paths = [downloads / f'export-{index}.xlsx' for index in range(4)]
            for index, path in enumerate(paths):
                path.write_bytes(b'xlsx')
                os.utime(path, (index + 1, index + 1))

            runner = ExportTaskRunner(
                context=None,
                page=None,
                task={'download_directory': 'downloads'},
                base=base,
                tabs=None,
                maximum_downloads=2,
            )
            runner.prune_downloads()

            remaining = sorted(downloads.glob('*.xlsx'))
            self.assertEqual(2, len(remaining))
            self.assertIn(paths[-1], remaining)


def state(file_name=None, file_size=None, ready=True):
    return {
        'fileName': file_name,
        'fileSize': file_size,
        'ready': ready,
        'signature': '{"options":["export"],"buttons":["auto","manual"]}',
    }


class WaitFileControlsTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_through_temporarily_empty_file_input(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'export.xlsx'
            path.write_bytes(b'x')
            page = FakePage([
                state(ready=False),
                state('export.xlsx', 1),
                state('export.xlsx', 1),
            ])
            runner = LototoTaskRunner(page, {}, None, path)
            step = {
                'selector': "input[type='file']",
                'ready_select_selector': 'label select',
                'ready_dedup_selector': 'div.seg.dedup-toggle',
                'loading_selector': '[aria-busy="true"]',
                'minimum_wait_seconds': 0,
                'controls_quiet_seconds': 0,
            }

            await asyncio.wait_for(
                runner.wait_file_controls(step, asyncio.get_running_loop().time() + 2),
                timeout=1,
            )

    async def test_accepts_input_cleared_after_import_controls_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'export.xlsx'
            path.write_bytes(b'x')
            page = FakePage([
                state(ready=False),
                state(ready=True),
                state(ready=True),
            ])
            runner = LototoTaskRunner(page, {}, None, path)
            step = {
                'selector': "input[type='file']",
                'ready_select_selector': 'label select',
                'ready_dedup_selector': 'div.seg.dedup-toggle',
                'loading_selector': '[aria-busy="true"]',
                'minimum_wait_seconds': 0,
                'controls_quiet_seconds': 0,
            }

            await asyncio.wait_for(
                runner.wait_file_controls(step, asyncio.get_running_loop().time() + 2),
                timeout=1,
            )

    async def test_rejects_a_different_selected_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'export.xlsx'
            path.write_bytes(b'x')
            page = FakePage([state('other.xlsx', 1)])
            runner = LototoTaskRunner(page, {}, None, path)
            step = {'selector': "input[type='file']"}

            with self.assertRaisesRegex(RuntimeError, 'XLSX esperado'):
                await runner.wait_file_controls(step, asyncio.get_running_loop().time() + 2)


if __name__ == '__main__':
    unittest.main()
