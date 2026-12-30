"""Load optional local inputs without exposing their values in errors."""
import json
from pathlib import Path
import os
import tempfile


def load_configuration(path):
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError('Não foi possível ler o arquivo de configuração. Verifique o caminho, a codificação e o JSON.') from error
    if not isinstance(data, dict):
        raise ValueError('A configuração deve ser um objeto JSON.')
    for section, fields in {'poka': ('email', 'password'), 'lototo': ('login', 'password', 'first_select_option', 'duplication_mode', 'duplication_key')}.items():
        values = data.get(section, {})
        if not isinstance(values, dict):
            raise ValueError(f'A seção {section} deve ser um objeto JSON.')
        for field in fields:
            value = values.get(field)
            if value is not None and not isinstance(value, str):
                raise ValueError(f'O campo {section}.{field} deve ser texto ou null.')
        if section == 'lototo' and 'remember_credentials' in values and not isinstance(values['remember_credentials'], bool):
            raise ValueError('lototo.remember_credentials deve ser true ou false.')
    poka = data.get('poka', {})
    if 'okta' in poka and not isinstance(poka['okta'], bool):
        raise ValueError('poka.okta deve ser true ou false.')
    mode = (data.get('lototo', {}).get('duplication_mode') or '').strip()
    if mode not in ('', 'auto', 'manual'):
        raise ValueError('lototo.duplication_mode deve ser auto, manual, vazio ou null.')
    automation = data.get('automation', {})
    if not isinstance(automation, dict):
        raise ValueError('A seção automation deve ser um objeto JSON.')
    interval = automation.get('interval_minutes', 30)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ValueError('automation.interval_minutes deve ser um número em minutos.')
    if interval < 1:
        raise ValueError('automation.interval_minutes deve ser pelo menos 1 minuto.')
    browser = data.get('browser', {})
    if not isinstance(browser, dict):
        raise ValueError('A seção browser deve ser um objeto JSON.')
    if 'show_browser' in browser and not isinstance(browser['show_browser'], bool):
        raise ValueError('browser.show_browser deve ser true ou false.')
    app = data.get('app', {})
    if not isinstance(app, dict):
        raise ValueError('A seção app deve ser um objeto JSON.')
    if 'start_in_tray' in app and not isinstance(app['start_in_tray'], bool):
        raise ValueError('app.start_in_tray deve ser true ou false.')
    export = data.get('export', {})
    if not isinstance(export, dict):
        raise ValueError('A seção export deve ser um objeto JSON.')
    maximum_downloads = export.get('maximum_downloads', 10)
    if isinstance(maximum_downloads, bool) or not isinstance(maximum_downloads, int) or maximum_downloads < 1:
        raise ValueError('export.maximum_downloads deve ser um inteiro positivo.')
    return data


def save_configuration(path, data):
    path = Path(path)
    if not isinstance(data, dict):
        raise ValueError('A configuração deve ser um objeto JSON.')
    load_configuration(path) if path.exists() else None
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=str(parent), text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
