# Contributing to PrintOps

Thank you for your interest in contributing to PrintOps! This document provides guidelines and instructions for contributing.

## Table of Contents

- [Code of Conduct](#code-of-conduct)
- [Before You Start](#before-you-start)
- [Documentation Requirements](#documentation-requirements)
- [Getting Started](#getting-started)
- [Development Setup](#development-setup)
- [Making Changes](#making-changes)
- [Code Style](#code-style)
- [Internationalization (i18n)](#internationalization-i18n)
- [Authentication & Permissions](#authentication--permissions)
- [Testing](#testing)
- [CI Pipeline](#ci-pipeline)
- [Submitting Changes](#submitting-changes)
- [Becoming a Maintainer](#becoming-a-maintainer)
- [Reporting Bugs](#reporting-bugs)
- [Requesting Features](#requesting-features)

## Code of Conduct

Please read and follow our [Code of Conduct](CODE_OF_CONDUCT.md) to keep our community welcoming and respectful.

## Before You Start

**Every contribution starts with an issue.** Before writing any code or opening a pull request:

1. **Open a new issue** or **comment on an existing one** describing what you'd like to work on
2. **Wait for agreement** — discuss the approach with a maintainer so we're aligned on scope and direction
3. **Get assigned** — once we agree, a maintainer will assign the issue to you
4. **Then start coding** — only open a PR for an issue that is assigned to you

**No assigned issue = no PR.** Pull requests without a corresponding assigned issue will be closed.

This keeps everyone on the same page, avoids wasted effort on changes that may not fit the project's direction, and prevents multiple contributors from working on the same thing.

### Keep implementation status visible

Use one assigned PrintOps issue per independently testable change. For each
implementation item in a Bambuddy comparison, open the PrintOps issue before
starting. Link related upstream work and any existing PrintOps issue or pull
request. Coordinate work on the existing branch when it already owns the change.

Apply `status:in-progress` only to the issue or issues you are actively working
on. Name the assignee and record the branch or pull request when available.
Use `status:planned` for work that has yet to begin, including assigned or
queued items. When you pause, hand off or finish work, update the status label
and the issue body's status line together.
Use `status:follow-up` for paused work or pending acceptance and
`status:ready-for-review` once the change is ready for review.
Close implementation issues when their changes have landed and their acceptance
criteria are satisfied. For security-sensitive work, keep the public status
generic and coordinate details through the process in [SECURITY.md](SECURITY.md).

## Documentation Requirements

The PrintOps website hosts the user wiki in [English](https://printops.mysyslab.de/en/wiki/)
and [German](https://printops.mysyslab.de/de/wiki/). Maintain instructions,
screenshots, and user-facing references in the website wiki.

- Describe the affected wiki page in the issue or code PR when a change affects
  installation, configuration, commands, URLs, workflows, or UI labels.
- Prepare the German and English updates in the website sources. Keep section IDs
  stable, verify the links and language switch in a local preview, and coordinate
  publication with the code change.
- Link the published wiki article in the code PR, or name the article and its
  publication status while the update is pending. For a change that needs no
  documentation, give the reason in the PR.
- Keep contribution, architecture, testing, security and release procedures in
  the [repository documentation](docs/README.md).

## Getting Started

1. **Fork the repository** on GitHub
2. **Clone your fork** locally:
   ```bash
   git clone https://github.com/YOUR_USERNAME/printops.git
   cd printops
   ```
3. **Add the upstream remote**:
   ```bash
   git remote add upstream https://github.com/ichwars/PrintOps.git
   ```

## Development Setup

### Prerequisites

- Python 3.11+
- Node.js 20+
- npm

### Backend Setup

```bash
# Create virtual environment
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install --require-hashes -r requirements-dev.lock.txt

# Install pre-commit hooks
pre-commit install

# Run backend (--loop asyncio matches production; avoids a uvloop TLS bug
# that can truncate Virtual Printer FTP uploads on slow storage — see #1896)
DEBUG=true uvicorn backend.app.main:app --reload --host 0.0.0.0 --port 8000 --loop asyncio
```

### Frontend Setup

```bash
cd frontend

# Install dependencies
npm install

# Run development server
npm run dev
```

The frontend will be available at `http://localhost:5173` and will proxy API requests to the backend.

### Running with Docker

```bash
# Run the full application
docker compose up -d --build

# Run tests in Docker (mirrors CI)
docker compose -f docker-compose.test.yml run --rm backend-test
docker compose -f docker-compose.test.yml run --rm frontend-test
```

## Making Changes

1. **Create a branch** from `main` for your changes:
   ```bash
   git checkout main
   git pull origin main
   git checkout -b feature/your-feature-<issue-number>
   # or
   git checkout -b fix/your-bug-fix-<issue-number>
   ```

2. **Make your changes** following our code style guidelines

3. **Test your changes** thoroughly

4. **Commit your changes** with clear, descriptive messages:
   ```bash
   git commit -m "Add feature: description of what you added"
   ```

### Branch Naming

Every branch name carries the number of the issue it works on, and every branch
is cut from `main`. The topic is lowercase, descriptive and written without
umlauts (`ä` → `ae`, `ö` → `oe`, `ü` → `ue`, `ß` → `ss`).

- `feature/<topic>-<issue-number>` - New features
- `fix/<topic>-<issue-number>` - Bug fixes
- `docs/`, `refactor/`, `test/` - Documentation, refactoring and tests; agree on
  the prefix before creating the branch, and keep the issue number in the name

When a branch covers several issues, the leading issue goes in the name. If the
issue is unclear, ask before creating the branch. The `codex/` prefix is retired.

## Code Style

### Backend (Python)

We use [Ruff](https://github.com/astral-sh/ruff) for linting and formatting. Configuration is in `pyproject.toml`.

```bash
# Check linting
ruff check backend/

# Auto-fix issues
ruff check --fix backend/

# Format code
ruff format backend/

# Check formatting without changes
ruff format --check backend/
```

### Frontend (TypeScript/React)

We use ESLint for linting and TypeScript for type checking:

```bash
cd frontend

# Lint
npm run lint

# Type check
npm run typecheck
```

`npm run build` bundles the frontend with Vite and writes production assets to
`static/`. It does not check TypeScript types. Run `npm run typecheck` before
bundling changes you intend to ship; it checks both the app and Vite configuration
through the root project references. Incremental results are stored under
`frontend/node_modules/.tmp/` and can be removed when a clean check is needed.

From the repository root, `./test_frontend.sh` runs typecheck, lint, tests and
a production build in a temporary directory. It reports failure if any stage fails. The separate required CI
typecheck job gates frontend tests and builds. Docker source builds also run
`npm run typecheck` before bundling, including container releases. Windows
installer packaging also validates types.

### Backend type checking

CI checks `backend/app` with BasedPyright on Linux and Python 3.13, using
`requirements-dev.lock.txt`. Existing diagnostics are recorded in
`.basedpyright/baseline.json`. Lock mode fails on new diagnostics and on stale
entries after a fix. The analysis package is pinned separately from the app.

```bash
npm ci --prefix tools/backend-typecheck --ignore-scripts --no-audit --no-fund
node tools/backend-typecheck/node_modules/basedpyright/index.js --pythonpath "$(command -v python)" --baselinemode=lock
```

Run this with the same Python version and locked dependencies as CI.
`./test_backend.sh` uses four workers by default. Override the worker count or
interpreter with `PRINTOPS_TEST_WORKERS` or `PRINTOPS_TEST_PYTHON`.
With `--full` and a local `TEST_POSTGRES_URL` it runs both database variants.

### Pre-commit Hooks

Pre-commit hooks run automatically on `git commit` and include Ruff linting/formatting, trailing whitespace fixes, YAML/JSON validation, and import shadowing checks. To run manually:

```bash
pre-commit run --all-files
```

## Internationalization (i18n)

The frontend uses [react-i18next](https://react.i18next.com/) for all user-facing text. **Never hardcode user-visible strings** — always use translation keys.

### Locale Files

Translations live in `frontend/src/i18n/locales/`:

| File | Language |
|------|----------|
| `en.ts` | English (primary) |
| `de.ts` | German |
| `fr.ts` | French |
| `ja.ts` | Japanese |
| `pt-BR.ts` | Brazilian Portuguese |
[...]
check for possibly more files!!!

### Adding New Strings

1. Add the key to the appropriate section in **all three** locale files
2. Use the `useTranslation` hook in your component:

```tsx
import { useTranslation } from 'react-i18next';

function MyComponent() {
  const { t } = useTranslation();
  return <span>{t('section.myNewKey')}</span>;
}
```

3. Keys are organized by feature (e.g., `spoolman.`, `nav.`, `common.`)

### Important Notes

- All three locale files must use the **same key structure** — same nesting, same key paths
- Always add keys to all three locales to maintain parity
- Run frontend tests after changes — locale parity is validated
- If you find structural inconsistencies between locales, fix them — different key paths cause silent fallback to English

## Authentication & Permissions

PrintOps has an optional authentication system. When auth is enabled, API endpoints are protected by granular permissions.

### How It Works

Authentication is **opt-in** — when disabled, all endpoints are open. The system uses `RequirePermissionIfAuthEnabled` which:

- Checks if auth is enabled in settings
- If disabled: allows the request through (no-op)
- If enabled: validates JWT token/API key and checks the user has the required permission

### Adding Auth to New Endpoints

Use the `RequirePermissionIfAuthEnabled` dependency in your route:

```python
from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.permissions import Permission

@router.get("/my-resource")
async def get_my_resource(
    _: User | None = RequirePermissionIfAuthEnabled(Permission.RESOURCE_READ),
):
    ...
```

### Permission Convention

Permissions follow the `resource:action` pattern (e.g., `filaments:read`, `printers:control`). Standard actions:

| Action | Usage |
|--------|-------|
| `read` | View/list resources |
| `create` | Create new resources |
| `update` | Modify existing resources |
| `delete` | Remove resources |

Some resources have additional actions. Examples: `printers:control` for live printer controls
such as stop/pause/resume, `printers:files` for printer storage access, `queue:create` for
creating queue items that may dispatch immediately when scheduled ASAP, `library:upload` for
File Manager uploads/imports, and `archives:reprint_own` / `archives:reprint_all` for archive
reprint eligibility. Archive reprint still needs `queue:create` before it can enqueue a job.

### Adding New Permissions

1. Add the permission to the `Permission` enum in `backend/app/core/permissions.py`
2. Add it to the appropriate category in `PERMISSION_CATEGORIES`
3. Add it to the relevant default groups (`Administrators` gets all, `Operators` and `Viewers` as appropriate)
4. Use it in your route with `RequirePermissionIfAuthEnabled`

### Default Groups

| Group | Access Level |
|-------|-------------|
| **Administrators** | All permissions |
| **Operators** | Full control of printers, own items in archives/queue, read-only settings |
| **Viewers** | Read-only access to all resources |

## Testing

The easiest way to run tests is with the provided scripts in the project root:

```bash
./test_frontend.sh    # TypeScript check + ESLint + Vitest + production build
./test_backend.sh     # Ruff lint/format + pytest (parallel)
./test_docker.sh      # Full Docker build, unit tests, and integration tests
./test_all.sh         # All of the above (frontend → backend → docker)
./test_security.sh    # Security scans (bandit, pip-audit, npm-audit)
```

For a committed editorial change, use the same checker as the PR:

```bash
git fetch origin main
base=$(git merge-base origin/main HEAD)
python3 tools/check_pr_scope.py profile "$base"
python3 tools/check_pr_scope.py docs "$base"
```

The docs command applies to the `docs` profile. It verifies newly added relative
Markdown links, heading anchors, whitespace, and the current changelog structure.
The `full` profile covers code, dependencies, migrations, CI, security and
maintenance policy, as well as changes outside the editorial allowlist.

`test_docker.sh` runs the complete backend suite once, then checks the running
production image. Use `--integration-only` to run the production checks and
the integration pytest suite on their own. See `--help` for the other flags.

`test_security.sh` runs fast scans by default. Use `--full` for the complete suite (CodeQL, Trivy, etc.) or specify individual scans like `./test_security.sh bandit codeql`.

### Running Tests Individually

**Backend** — tests are in `backend/tests/` with `unit/` and `integration/` subdirectories:

```bash
pytest backend/tests/ -v           # All tests
pytest backend/tests/unit/         # Unit tests only
pytest backend/tests/ --cov=backend  # With coverage
```

**Frontend** — tests use [Vitest](https://vitest.dev/) and are in `frontend/src/__tests__/`:

```bash
cd frontend
npm run test:run       # Single run
npm test               # Watch mode
npm run test:coverage  # With coverage
```

### Running HTTP integration tests with PostgreSQL

Set `TEST_POSTGRES_URL` to a local PostgreSQL test instance. The test account must be able to create databases. Each pytest process creates its own app and fixture databases with unique names, then removes them on exit. Tests marked `sqlite_only` are skipped in this mode.

```bash
TEST_POSTGRES_URL="$PRINTOPS_POSTGRES_TEST_URL" python -m pytest \
  backend/tests/postgres/test_suite_isolation.py \
  backend/tests/integration/test_project_value_compatibility.py
```

### Comparing PostgreSQL upgrade schemas

With `PRINTOPS_POSTGRES_TEST_URL` set to a local test server, run `python -m tools.check_postgres_upgrade` from the project root. The check upgrades separate databases from the PrintOps 1.2.8.1 and 1.2.8.2 tags and compares each with a fresh database. It also compares the schema before and after another startup. It checks columns, constraints, indexes, triggers and sequences. Any difference causes the check to fail and prints the affected definition.

## CI Pipeline

Pull requests trigger automated CI checks via GitHub Actions (`.github/workflows/ci.yml`):

- **Backend**: Ruff lint + format check, unit/integration tests, pip-audit
- **Frontend**: ESLint, TypeScript type check, Vitest tests, production build
- **Docker**: Full image build, backend/frontend tests in Docker, integration health checks
- **Security**: CodeQL analysis, dependency audits

Run the editorial docs check locally before pushing docs-only changes. For
changes to the app, run `./test_all.sh` before pushing. For CI-only changes,
run the relevant workflow checks locally and verify the pull request on GitHub.

The profile and production HTTP checks run alongside the existing GitHub
checks during the pilot. Once the repository variable `PRINTOPS_CI_FAST_PATH`
is `enabled`, editorial pull requests run the docs check and the required
`PrintOps PR Validation` job. Full changes still run the complete backend
suite in the Docker test jobs. The production Docker job checks the running
image over HTTP and verifies its runtime privileges. Main and release commits
still run the full profile.

## Submitting Changes

1. **Push your branch** to your fork:
   ```bash
   git push origin feature/your-feature-name
   ```

2. **Create a Pull Request** on GitHub:
   - Target the protected `main` branch
   - Use a clear, descriptive title
   - Fill out the PR template completely
   - Link any related issues
   - Include before/after screenshots for any visual changes

3. **Wait for review** - maintainers will review your PR and may request changes

### PR Guidelines

- Keep PRs focused and reasonably sized
- One feature or fix per PR
- Update documentation if needed
- Add tests for new functionality
- Ensure all tests pass
- Follow the existing code style
- **Visual changes require screenshots** — if your PR changes any frontend UI, include before/after screenshots showing the old and new appearance

## Becoming a Maintainer

PrintOps needs maintainers who can review safely, not just merge quickly. A
contributor can be nominated for co-maintainer access after they have:

- landed multiple focused PRs with tests and documentation where needed
- reviewed other contributors' PRs with clear, actionable feedback
- demonstrated care around security-sensitive areas such as auth, dependency
  updates, Docker/runtime changes, migrations, and release automation
- responded well to review and followed up on regressions

Maintainer nomination should happen in a public issue or discussion. The
nomination should summarize the contributor's recent work, expected ownership
area, and any areas where they should still request a second specialist review.

Co-maintainers are expected to:

- avoid self-approving sensitive changes
- require one human approval for auth, permissions, release, Docker, database,
  dependency-lock, and document-issuance changes
- document emergency bypasses with a follow-up issue or PR
- help keep CODEOWNERS accurate as ownership grows

## Reporting Bugs

Use the [Bug Report template](https://github.com/ichwars/PrintOps/issues/new?template=bug_report.yml) and include:

- Clear description of the bug
- Steps to reproduce
- Expected vs actual behavior
- Your environment (OS, Python version, browser)
- Printer model and firmware version
- Relevant logs

## Requesting Features

Use the [Feature Request template](https://github.com/ichwars/PrintOps/issues/new?template=feature_request.yml) and include:

- Clear description of the feature
- Use case / problem it solves
- Proposed solution
- Alternatives considered

## Questions?

- Check the [Documentation](https://printops.mysyslab.de/en/wiki/)
- Open a [Discussion](https://github.com/ichwars/PrintOps/discussions)
- Review existing [Issues](https://github.com/ichwars/PrintOps/issues)

---

Thank you for contributing to PrintOps!
