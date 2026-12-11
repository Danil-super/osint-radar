# Instructions for coding agents

- Work in Python 3.11+ and preserve offline numbering metadata scope.
- Do not add people-search, personal-profile enumeration, leaked databases or scraping of restricted services. Do not transmit subscriber numbers to third-party lookups.
- No tokens, personal input, query logs, or local datasets in Git. Never print tokens in terminal logs or commit .env.
- Preserve the mandatory Telegram private-chat allowlist and masked reports.
- Keep source failures independent and unavailable sources explicit. Do not claim current carrier or active subscriber status without authorized verification.
- Run `python -m unittest discover -s tests -v` before changes are considered ready. Test both offline mode and phonenumbers installed.
- Test using synthetic fixtures, never real subscriber records.
- Follow docs/CODEX_DEPLOY.md for the deployment handoff. Do not deploy unless the owner explicitly requests deployment.
