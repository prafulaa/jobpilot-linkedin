# JobPilot (LinkedIn Edition)

A local, human-in-the-loop LinkedIn Easy Apply assistant with grounded form filling, safety rails, and a local web dashboard.

## Features
- **Grounded Form Engine:** Answers screening questions only from your explicit answer bank (`answers.yaml`), profile facts (`profile_base.yaml`), and resume — never invents experience or credentials. Unknown questions park cleanly with the exact fact needed.
- **Safety Rails:** Dry-run mode by default (`first_run_dry_run: true`), daily warm-up caps, kill switch (`data/STOP`), submission-intent tracking (`uncertain` review state), and automatic throttle backoff.
- **Local Web Dashboard:** Manage queues, review parked questions, inspect application outcomes, and control runs at `http://127.0.0.1:8637`.
- **End-to-End Tested:** Includes offline Playwright simulations of multi-step LinkedIn Easy Apply modals.

## Quick Start
1. Install Python 3.11+ and dependencies:
   ```bash
   pip install -r requirements.txt
   playwright install chromium
   ```
2. Copy the example config files and add your own details:
   ```bash
   cp profile_base.example.yaml profile_base.yaml
   cp config.example.yaml config.yaml
   cp answers.example.yaml answers.yaml
   ```
3. Place your resume at `data/resume.pdf`.
4. Launch the dashboard:
   ```bash
   python webapp.py
   ```
   Or run the CLI directly:
   ```bash
   python main.py search
   python main.py triage
   python main.py apply --dry-run
   ```

## Running Tests
```bash
pytest -p no:cacheprovider
```

## License
MIT
