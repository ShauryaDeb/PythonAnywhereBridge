# PythonAnywhereBridge

A Flask application that keeps the original authenticated Canvas `GET /getassignments` API and adds a controlled GitHub-to-PythonAnywhere update route.

## Routes

- `GET /getassignments` — requires `X-API-Key` matching `LOCKER_API_KEY`.
- `GET /health` — returns a lightweight health JSON response.
- `POST /deploy` — requires `X-Deploy-Key` matching `DEPLOY_API_KEY`. Fetches only `flask_app.py` from the configured GitHub repo's configured branch, syntax-checks it, backs up the live file, atomically replaces it, and requests a PythonAnywhere web app reload via its API.

**No automatic GitHub webhook yet.** The `/deploy` route is deliberately a manually triggered authenticated endpoint. To auto-deploy on push, add a GitHub Actions workflow that sends the same header securely, not a public unauthenticated webhook.

## Initial PythonAnywhere setup

1. Copy `flask_app.py` into the **actual directory loaded by your PythonAnywhere WSGI file**. Keep its filename exactly `flask_app.py`.
2. Create `.env` alongside it using `.env.example`, and set real values. Never commit `.env`.
3. Install the packages listed in `requirements.txt` into the Python environment used by your web app.
4. Ensure the PythonAnywhere WSGI file imports `app` from this `flask_app.py`. Reload the app once in the PythonAnywhere Web tab.
5. Generate a long independent `DEPLOY_API_KEY` (for example, using `python -c "import secrets; print(secrets.token_urlsafe(48))"`). Obtain `PA_API_TOKEN` in PythonAnywhere's Account > API token page. Set `PA_USERNAME` and `PA_DOMAIN` to the account and live web app domain.
6. Test `GET https://YOUR_DOMAIN/health` before attempting deployment.
7. After editing `flask_app.py` in GitHub, trigger `POST https://YOUR_DOMAIN/deploy` with header `X-Deploy-Key: YOUR_DEPLOY_API_KEY`.

Example command (run on a trusted machine, not a browser address bar):

```bash
curl -X POST "https://YOUR_DOMAIN/deploy" \
  -H "X-Deploy-Key: YOUR_DEPLOY_API_KEY"
```

Example response: `{"status":"reload_requested","github_blob_sha":"...","backup":"..."}`.

If you get `unchanged`, the deployed file already matches the repository. If the syntax is invalid, the old app remains in place. If the reload API call fails, the script restores the backup and attempts another reload. **A syntactically valid file can still have startup errors; this is not a full health-checked rollback.** In that case, restore an earlier version through the PythonAnywhere console or API.

### Notes

- Keep the repo private if you later add any proprietary project code. Credentials belong only in PythonAnywhere environment variables / `.env`, not GitHub.
- Updating external dependencies requires a separate installation step; this endpoint deploys only one Python source file.
- The `threading.Lock` only protects concurrent requests within one worker, not across multiple web workers. The free plan's single-worker configuration is a natural starting point.
- The old `/getassignments` behavior is preserved. It skips submitted and overdue assignments.
- This needs real PythonAnywhere values and a one-time setup before it can be tested live.
- PythonAnywhere API reference: https://help.pythonanywhere.com/pages/API/
