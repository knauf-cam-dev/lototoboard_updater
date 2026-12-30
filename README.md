# LOTOTOBoard Updater

Windows desktop application that automates Poka export and LOTOTO import workflows with Playwright and Tkinter.

## Requirements

- Windows
- Python 3.12 or newer
- Microsoft Edge

## Setup

From a Command Prompt in the project directory, run:

```cmd
run.cmd
```

The script creates a local virtual environment, installs dependencies, and starts the application.

For manual setup:

```cmd
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python app.py
```

## Configuration

Open **Configuration** in the application to set:

- Poka email
- LOTOTO credentials and import options
- Automation interval
- Browser visibility
- Start directly in the system tray
- Maximum number of export downloads to keep

If an automation step fails, the application displays the failure in the status area,
waits five minutes, closes the browser, and starts the full workflow again.

Local settings are stored in `config.json`.

## Notes

- The persistent browser profile is stored locally in `.edge-profile`.
- Downloaded exports are stored locally in `downloads`.
- `config.json`, browser profile data, downloads, virtual environments, and Python cache files are ignored by Git.
