# AGENTS.md

**Shared entrypoint for every AI coding agent and every reviewer of this repository**, people included.

This file is the one home of the rules: how code is written here, what a review checks, the self-review before a merge
request, the gates, and how the three products of this repository are released. Other files point here and keep only
what is specific to them: [`README.md`](README.md) what the bootstrapper, the Automator and the converter do and every
setting, [`scripts/README.md`](scripts/README.md) the catalog script, [`dbmoto-converter/README.md`](dbmoto-converter/README.md)
and [`dbmoto-converter/azure/README.md`](dbmoto-converter/azure/README.md) the converter and its two deployments,
[`mcp_server/README.md`](mcp_server/README.md) the MCP server, [`integration-tests/e2e/README.md`](integration-tests/e2e/README.md)
the live end-to-end harness. A tool-specific file added later (`CLAUDE.md`, editor rules) points here too.

The rules follow those of `gluesync-kotlin`, written for Python: where a rule there has no counterpart here it is left
out, and where this repository has its own risks (backups every older release wrote, Core Hub versions before 2.3, the
Automator that bundles the bootstrapper modules, the Windows exe, a public project) they are added. References such as
`!91` are merge requests of this project.

---

## What ships from here

| Product | Built from | Runs as | Tag |
|---|---|---|---|
| Bootstrapper | `main.py` and the modules it imports | Linux image (`Dockerfile`, `python:3.10-slim`, Docker Hub and Nexus) and Windows image (`Dockerfile.windows`, `gluesync-bootstrapper.exe` built with PyInstaller on Python 3.13), in the demo kits and the trial stacks | `tag-vX.Y.Z` (annotated; `-alpha.N` / `-rc.N` suffix, or `beta-*`, for a pre-release) |
| Automator | `automator_app/` plus the bootstrapper modules it imports (below) | `gluesync-automator-linux` and the signed `gluesync-automator-windows.exe` (PyInstaller, Python 3.11), downloaded from molo17.com; the round trip of the demo kits runs `automator_roundtrip.py` from the bootstrapper image | `automator-X.Y.Z` |
| Syniti Replicate (DBMoto) metadata converter | `dbmoto-converter/` | AWS Lambda (`deploy_lambda`) and the Azure mirror (`deploy:azure`), called by the converter page of molo17.com | `dbmoto-vX.Y.Z` |

**Automator is not only `automator_app/`.** It imports the bootstrapper's own modules and bundles them in its
binaries: `create_all_entities`, `export_template_from_corehub`, `courier_*`, `commons`, `gs1_import`, `import_plan`,
`import_options`, `function_collection`, `create_user_defined_functions`, `fan_in`, `ai_settings`, `agent_overrides`,
`transactions_audit`, and what they import in turn. A bootstrapper fix in one of those modules does not reach Automator
users until an `automator-*` tag is released (see [Releases](#releases)).

## Conventions

- **Language**: everything committed is English: code, comments, documentation, commit messages, merge request
  descriptions and review comments.
- **Python 3.10 to 3.13.** CI tests on 3.11 (`python:3.11-bookworm`), the Automator binaries are built on 3.11, the Linux
  bootstrapper image runs 3.10 (`python:3.10-slim`) and the Windows exe 3.13; Sonar analyses as 3.11. Code runs on all of
  them: nothing that needs 3.11 or later (`tomllib`, `datetime.UTC`, `except*`, `typing.Self`), and no `X | Y` in an
  annotation (`pyinstaller_syntax_check` fails on it; write `Optional[X]` / `Union[X, Y]`).
- **Dependencies.** `requirements.txt` is the Automator, the MCP server and the tests; `requirements-bootstrapper.txt` is
  what the Windows exe installs. A package `main.py` or its modules newly import goes in both, and a new bootstrapper
  module in `BUNDLED_MODULES` (`bootstrapper_exe.py`): `test_bootstrapper_windows_image.py` fails otherwise. The Linux
  image installs the SDK packages one by one in `Dockerfile` and copies the `gluesync-client-sdk` submodule. Most
  requirements are unpinned, so CI and the next build take the newest release: a pin, when needed, says why.
- **Settings come from environment variables** with a default in the code (`os.getenv("…", "<default>")`), and a command
  line flag where the CLI has one. A new variable, a changed default or a new flag goes in the README section of its
  feature in the same merge request; a variable the Linux image needs also goes in `Dockerfile` as `ARG`/`ENV`.
- **A new behaviour that changes what an existing install, backup or kit does comes off by default, or behind its own
  setting**, and the merge request says which: `AUTOMATOR_ROUNDTRIP_SAMPLE` unset keeps the full round trip (!102), the
  import options are all off by default (README "Importing a backup into a new Gluesync"), `ADMIN_PASSWORD` unset keeps a
  random password (!60).
- **Comments say why**, only where the code does not show it. A module docstring says what the module is for.
- **Commit messages and merge request titles follow Conventional Commits** (`fix(courier): …`, `feat(automator): …`,
  `ci: …`, `docs: …`), with the ticket key in the title or the description when there is one (`GS-1488`, `GSPRJ-1811`).
- **This project is public.** Code, tests, fixtures, commit messages and merge request descriptions hold no customer
  name, backup, hostname, log or credential: fixtures are synthetic (`integration-tests/fixtures/synthetic/`, !69) or
  anonymized (`gs1_converter`, !78), and a customer case is described by its shape, not its name.

## Python coding rules

No linter runs in CI. `pyinstaller_syntax_check` and Sonar check part of these (see [Quality gates](#quality-gates)); the
review checks the rest. Apply them to every line you add or change, not only where a tool points.

| Rule | Instead of | Write | Checked by |
|---|---|---|---|
| Annotations work on Python 3.10 under PyInstaller | `def f(x: str | None)`, `-> dict | None` | `Optional[str]`, `Union[A, B]` from `typing` | `pyinstaller_syntax_check` |
| Core Hub through the shared client | `requests.get(f"{url}/pipelines")` in a module | `fetch_core_hub` (`commons.py`) or the Automator's client in `automator_app/corehub.py`, which add timeouts, retry GETs only (502/503/504, connection errors), refresh the session on a 401 and honour the dry-run guard (`utils/core_hub_client.py`) | review |
| A write goes through the dry-run guard | a POST/PUT/DELETE sent with a client that skips `guard_write` | the shared client; a new client calls `import_options.guard_write(method, path)` before a write | review |
| Version checks through `corehub_version` | parsing `GET /version` again, assuming 2.3+ when it is unreadable | `commons.corehub_version(token)` + `utils.udf_signature.parse_corehub_version`, compared with a named constant (`GROUPED_MATRIX_MIN_COREHUB_VERSION`) | review |
| A secret never reaches a log | `logger.info(f"payload {body}")` of a body that can hold a password, token or header value | `utils.redact.redact(body)`; a password is never printed, not even once (!60) | review |
| A file holding a secret is private and whole | `open(path, "w").write(token)` | `os.open(..., 0o600)` on a temporary name, then `os.replace` (`commons.save_admin_credentials`) | review |
| No silent `except` | `except Exception: pass`, `except Exception: return None` | the failure is logged with what was being done, re-raised with its cause (`raise … from e`), or turned into a result the caller reports (a warning in the import report, `transactionsAuditError` in an export, !103) | Sonar, review |
| A failure is counted where the user reads it | an entity refused but the run reported PASS | the per-entity outcome reaches the report and the summary line (!66); the exit code follows `_exit_code` in `create_all_entities.py` | review |
| Exit from a frozen exe | the builtin `exit(1)` | `sys.exit(1)`: `exit` does not exist in a PyInstaller exe (!64) | review |
| One constant per repeated literal | the same route, header, key or message in two places | one module-level constant (`COURIER_AGENT_TAG`, `MASKED_HEADER_VALUE`) | Sonar `python:S1192`, review |
| Small functions | a function past Sonar's cognitive complexity limit | split into named helpers (!79, !80) | Sonar `python:S3776` |
| Catalog fields with `.get()` | `agent["databaseName"]` on an `agents.json` row | `.get("databaseName")`: rows come from the portal catalog and a column can be missing (!89) | review |
| Paths with `os.path` / `pathlib` | `"/opt/config/" + name` | `os.path.join(...)`: the same code runs in the Windows image under `C:\opt\…` (README "Windows container image") | review |
| Readable names | `d`, `r`, `tmp` for a value that lives more than three lines | `pipeline`, `response`, `entity_payload`; `e` in an `except` is fine | review |

## Review rules

These rules apply to every review, human or AI, of the merge request and of the lines it adds. The
[Python coding rules](#python-coding-rules) apply too. How a review is run is in
[Reviewing a merge request](#reviewing-a-merge-request).

- **Every backup an older release wrote still restores.** The YAML export, the full and all-pipelines ZIPs, `agents-config.yaml`,
  the plan JSON and the Courier block are read by later bootstrappers, Automators and the Gluesync UI import. A new key
  is optional on read and absent means the old behaviour (`sourceDataType` null or missing = discovery, !105;
  `customHostCredentials` falls back to `hostCredentialsCustomProperties`, !67; the old `enabled/targetAgentId/deepTrace`
  audit keys still read, !103); a removed key is ignored on read, not refused (`telemetry`, !93). A key renamed or given
  another meaning breaks old backups. The UI import (`gluesync-nodejs-monorepo`) warns on a key it does not know: a new
  export key names that follow-up (!105).
- **Export and restore stay symmetric.** What an export writes, the restore reads back to the same configuration, and a
  second export equals the first. A merge request that changes one side changes the other and the round trip
  (`automator_roundtrip.py`, its checks and what they ignore) in the same change (!62, !98, !99, !103, !106). Ids made up
  on restore (NoSQL columns, custom table columns) are compared by name, never by value (!98).
- **Core Hub before 2.3 still works**, and so does every Core Hub the change does not target. A route or field that only a
  newer Core Hub has is used behind `corehub_version` or a 404 that means "not there", with a warning, not a failure:
  the function collection before 2.3 (!62), AI settings before 2.3.0.1, Courier before 2.3.2.2 (!95, !99), token
  collection scopes before gluesync-kotlin !2954 (!88), the transactions audit before 2.3.4.0 (!103). An unreadable
  `GET /version` never means 2.3+ (`_version_or_override`). A field older Core Hubs do not know is sent only when they
  ignore unknown keys, and the description says so (`sourceSchema`, `applyDefaultCase`, !65, !87).
- **The Core Hub contract.** Read the route on the matching branch of `gluesync-kotlin` (see [Set up](#1-set-up)): the
  body, the status codes and what each means. A 4xx is Core Hub's refusal and is reported with its message; only GETs
  are retried, never a POST, PUT or DELETE whose answer was lost (`utils/core_hub_client.py`); a 409 on create is an
  update only where Core Hub says so (!88). A request that waits on a job polls it with a bound
  (`FUNCTION_COLLECTION_PUBLICATION_TIMEOUT_SECONDS`, !62). Chronos is reached through Core Hub's `/chronos` route first
  (!101).
- **Nothing is written before the plan is known to work.** Validation runs before the first write: a refused plan, a
  masked secret in an archive, a collection another pipeline holds, a header value Core Hub cannot keep, a duplicate target
  column are refused up front, not half-applied (!67, !69, !85, !88, !95). `--dry-run` writes nothing (`guard_write`);
  Preview only reads (!69, !70). A pipeline left half-created is reported, and the next run resumes or refuses it.
- **A secret is never exported, logged or sent as a placeholder.** Without `include_secrets` a password, a custom secret
  key (the `AgentExtensions.kt` regex), an outbound header value or a token is written masked; a restore refuses an
  archive that still holds a mask (`*******`, `********`) where a value is needed, and never sends the mask to Core Hub
  (!67, !88). Personal API tokens, U2M refresh tokens and backup keys are not exported at all (!63, !68, !88). New log
  lines go through `redact` (!60). Known gap, a change of its own: `trustStorePassword`, `keyStorePassword` and
  `certificatePassword` are still written in clear without secrets (!67).
- **Names are matched as Core Hub matches them.** Schema, table and column names keep the case the user wrote
  (`applyDefaultCase: false`, !87); lookups are case-insensitive only where the dialect is (`import_plan`), a dotted name is
  not split to guess a schema (!91), and an `@@n` multi-member key is an exact id (!75, !85). Each target column gets its own
  id, through `_TargetBuild.target_column_id` (!61).
- **Large pipelines stay usable.** Backups of 500 to 2000 entities are normal. No per-entity re-parse of the TABLE_LIST
  YAML (!100), no per-row discovery call (!86), no per-table column lookup unless the YAML lists columns (!81), no
  re-render loop in the Automator page (!85). A new loop over entities states its cost.
- **The Automator serves one run at a time.** Imports, previews and entity creation take `_IMPORT_LOCK` and answer 409 to a
  second one; blocking work runs in `run_in_threadpool` so the event loop keeps answering (!69, !81). A run always leaves
  `running` (`try/finally`), and a failed step is reported, never left as a hang.
- **A bootstrapper change that Automator bundles says so.** The description says whether the next `automator-*` release
  ships it (see [Releases](#releases)), and a new module the Automator needs is reachable by its specs
  (`automator-*.spec` `hiddenimports`, or imported by a module already there).
- **Both images and both Automator binaries.** A change to `main.py` or a bundled module says what the Windows exe does:
  `requirements-bootstrapper.txt`, `BUNDLED_MODULES`, the `C:\` paths, no `USE_SDK` or Logstash there (!64). A change to
  `Dockerfile.windows`, `gluesync-bootstrapper-windows.spec` or the Windows scripts is checked by the Windows image jobs,
  which run only on protected refs (below).
- **CI and release jobs.** A change to `.gitlab-ci.yml` keeps the rules of every job (which refs, `allow_failure`,
  protected-only runners and variables), fails loudly on a denied cloud call (!74), publishes `latest` only for a GA tag
  (!56), and signs and verifies the Windows Automator before publishing it. A job that prints a token, or a variable made
  unprotected in this public project, is a blocker (!96).
- **No real service in a test.** `conftest.py` blocks every request to a host other than localhost; a test uses
  `integration-tests/fake_corehub.py`, a mock of `fetch_core_hub`, or a local server. Live tests belong in
  `integration-tests/e2e/` behind the `e2e` marker.
- **A new test runs in CI.** CI runs only `test_bootstrapper_*.py` and the modules listed in `GROUPS` of
  `scripts/ci/run_unit_shard.py` (plus the PyInstaller and converter tests): a new test file is named
  `test_bootstrapper_*.py` or added to `GROUPS`, otherwise no pipeline ever runs it. `parallel:` of
  `bootstrapper_core_unit_tests` stays equal to `SHARDS`.
- **A fix comes with the test that reproduces the bug.** The test fails without the fix and passes with it (!61: 12 of 17
  failed on `main`). A behaviour a unit test cannot reach (Core Hub's answer, a kit) is verified on a lab Core Hub or a demo
  kit, and the description says which, or says that it was not verified yet (!87, !99, !106).
- **The README stays true.** A merge request that changes a behaviour, a YAML key, a flag, an environment variable or a
  default that the README describes changes that text in the same change.

## Self-review before a merge request

**An adversarial self-review comes before every merge request**, as in `gluesync-kotlin`. This is the rule;
[Self-review procedure](#self-review-procedure) says how to run it.

- **When.** Before a merge request is opened, and before it is marked ready when commits were added since. Not on later
  pushes.
- **What.** Sections 1 to 4 of [Reviewing a merge request](#reviewing-a-merge-request) on the whole branch against its
  merge base, with every rule in this file.
- **Cold.** A fresh AI agent (a new session, never a fork of the session that did the work) or a colleague reviews the
  branch as someone who did not write it and tries to refute it. It gets only the fixed brief of the procedure, nothing
  from the work on the branch (the session, its plan, a summary of the change, earlier rounds' findings, the author's
  notes, memories or replies), and finds the rest itself. A choice that only those explain is a finding.
- **Fixed, not posted.** Every finding the branch introduces is fixed on the branch, nits included, test first for a
  bug, at its cause and everywhere the same problem occurs, not only at the line reported. A plausible finding is
  settled, reproduced or ruled out. Nothing is posted on the merge request.
- **Rounds.** After the fixes, a new cold reviewer reviews the whole branch again the same way, until a round finds
  nothing above a nit that the branch introduced; those nits are fixed too. Three rounds at most: when the third still
  finds more than nits, its findings are fixed and the author stops and asks the owner of the branch whether to run
  another round.
- **Left out.** Only what the branch did not introduce: a pre-existing problem, or a fix that a rule sends to a change of
  its own. The merge request description says so.

## Opening a merge request

**Every merge request is opened the same way**: a Conventional Commits title, target `main` (a merge request stacked on
another targets that branch and says so, as !106 did on !95), the author as assignee, `daniele.angeli` as reviewer, and an English description with:
what changes, why (the kit, job or ticket where it was seen), how it was tested (the CI unit shards as
`scripts/ci/run_unit_shard.py` runs them and their count, the PyInstaller check, and a lab Core Hub or demo-kit run when the
change talks to Core Hub), the Core Hub versions it needs or still supports, the setting and its default for a new
behaviour, whether the next Automator release ships it, and the ticket. A change that needs a step outside this
repository (Core Hub in `gluesync-kotlin`, the UI import in `gluesync-nodejs-monorepo`, a kit in `gluesync-demo-kits`,
the docs) names it, with the merge request there when it exists and the order to merge in. Releasing is a separate step
([Releases](#releases)).

## Quality gates

| Job (`.gitlab-ci.yml`) | When | What runs | Fails on |
|---|---|---|---|
| `pyinstaller_syntax_check` | merge requests, `main`, `automator-*` tags | `integration-tests/test_pyinstaller_compatibility.py --quick-check`, then its unit tests, on every `.py` outside `dbmoto-converter/` and the SDK | an `X | Y` annotation |
| `bootstrapper_core_unit_tests` (4 shards) | merge requests, `main`, `automator-*` tags | `scripts/ci/run_unit_shard.py`: `unittest` on `test_bootstrapper_*.py` and the modules in `GROUPS`, `pytest` on the GS1 files (with `node` for the JS helper test) | a failing test, a group that collects nothing, `parallel:` different from `SHARDS` |
| `automator_smoke_linux` | merge requests, `main`, `automator-*` tags | the Automator from source on a free port, `scripts/automator_smoke_check.py` | the UI or `/api/healthz` not served within 180 s |
| `dbmoto_converter_tests` | merge requests, `main`, `dbmoto-*` tags | `unittest discover` in `dbmoto-converter/tests` | a failing test |
| `fetch_agents` | `main`, release tags; merge requests only when `COURIER_BACKOFFICE_TOKEN` is visible (protected branches) | `scripts/fetch-agents.py`, `agents.json` from the portal catalog as an artifact for the build jobs | a catalog read error |
| `automator_smoke_windows`, `bootstrapper_windows_image_*`, `bootstrapper_windows_smoke_*` | protected refs only (the Windows runners take nothing else); the image jobs when the image's files changed or on `tag-*` / `beta-*` | the Automator from source on Windows; the Windows image built, pushed to Nexus and smoke-tested (`scripts/windows-image-smoke.ps1`) | a failed build or smoke. The `ltsc2019` jobs have `allow_failure: true` |
| `build-sonar` | merge requests, `main` | SonarQube, waiting for the quality gate | any new issue on new code, or more than 3% duplicated new lines (no coverage threshold). The job has `allow_failure: true`: the pipeline stays green when it fails |
| `deploy`, `automator_build*`, `automator_sign_windows`, `automator_smoke_signed_windows`, `automator_publish`, `deploy_lambda`, `deploy:azure`, `update_budibase_version` | tags only | see [Releases](#releases) | a build, signature, push, deploy or catalog error |

- A merge request from an unprotected branch gets no Windows job and no `fetch_agents` (its builds use the committed
  `agents.json`). A change to `Dockerfile.windows`, the Windows specs, `scripts/windows-image-*.ps1`,
  `scripts/ci/*.ps1` or the Automator Windows build is first exercised on `main` or on a tag (!96): the review reads
  those files with care, and the author says how they were tried.
- No merge request job builds the Linux image or the Automator binaries: a change to `Dockerfile` or an
  `automator-*.spec` is checked first on an alpha tag (`tag-vX.Y.Z-alpha.N`) or a local build.
- About 50 files of `integration-tests/` are not in any CI group; they run only with a local `pytest`. Run the whole
  suite locally before a merge request (`python3 -m pytest -m "not e2e"` in a 3.11 venv with `requirements.txt`,
  `pytest` and `nodejs-wheel-binaries`), and the four shards as CI does (`python3 scripts/ci/run_unit_shard.py 1`…`4`).
- No linter and no formatter run: the coding rules are checked by the review and, in part, by Sonar.
- GitLab does not require a green pipeline to merge here: the gates hold because nobody merges a red one.

## Releases

Each product is released from its own tag on `main`; nothing is released from a merge request.

| Product | Tag | What the tag pipeline does |
|---|---|---|
| Bootstrapper | `tag-vX.Y.Z` (annotated; `beta-*` for a beta) | `deploy` builds the Linux image and pushes it to Docker Hub and Nexus (`latest` on Nexus for a GA `tag-vX.Y.Z` only), the Windows images (`ltsc2022`, `ltsc2019`), then `update_budibase_version` sets `latestVersionGA` (`latestVersionAlpha` / `latestVersionBeta` for a pre-release) of the `bootstrapper` row of the portal agent catalog through Courier |
| Automator | `automator-X.Y.Z` | builds `gluesync-automator-linux` and `gluesync-automator-windows.exe`, signs and verifies the exe, smoke-tests the signed exe, publishes both to the molo17.com downloads, and updates the `automator` catalog row |
| DBMoto converter (`dbmoto-converter/`) | `dbmoto-vX.Y.Z` | `deploy_lambda` (AWS Lambda) and `deploy:azure` (the Azure mirror, independent of AWS) |

### Every release gets release notes in the Gluesync docs

Each bootstrapper, Automator or DBMoto converter release must have its release notes pushed to the Gluesync docs.
A release is not done until they are. The docs live in
[gluesync-docs-contents](https://gitlab.com/molo17srl/products/gluesync/gluesync-docs-contents) (default branch
`master`), on the current docs version's pages (today `src/gluesync/v2.3/modules/gs-modules/pages/`):

| Product | Page |
|---|---|
| Bootstrapper | `bootstrapper.adoc` |
| Automator | `automator.adoc` |
| DBMoto converter | `convert-db-moto-metadata-xml.adoc` |

- Add one `=== X.Y.Z` section per version, newest first, above the previous one, with `Released: _Month D, YYYY_` and
  one bullet per user-visible change. An Automator release ends with `* Embeds Bootstrapper X.Y.Z;`.
- Follow the tone in that repository's `.cursor/rules/release-notes-tone-of-voice.mdc`: describe what changes for the
  user, not the code.
- If earlier releases are missing from the page, add them too. The docs must not skip a version.
- Push on a `docs/<product>-<version>` branch and open a merge request to `master`. Several products released together
  can share one branch and MR (e.g. `docs/bootstrapper-2.8.26-automator-1.4.32`).
- Write the notes from the merge requests in the release (`git log --merges <previous tag>..<new tag>`), not from the
  tag message alone.

### Does the change need an Automator release?

**Rule.** When you change bootstrapper code, or release a bootstrapper version, check whether the change also affects
Automator. If it does, tell the user and propose releasing Automator too. Do not push an `automator-*` tag without the
user's go-ahead.

How to check:

```bash
git fetch --tags origin
LAST=$(git tag -l 'automator-[0-9]*' --sort=-creatordate | head -1)
git diff --stat "$LAST" origin/main -- '*.py' utils agents.json 'automator*.spec' gluesync-automator-linux.spec \
  ':!integration-tests' ':!tests' ':!dbmoto-converter' ':!scripts'
```

Anything listed there besides tests is shipped by the next Automator release. Name the changes (with their MRs) when
you propose it, and propose the next patch version after `$LAST`.

## Reviewing a merge request

A review answers one question: what goes wrong, for whom, when this merge request is merged as it is. Each finding is a
concrete scenario, checked against the code before it is reported.

### 1. Set up

1. **Read the context.** The description, the ticket it links (GS, GSSD, GSPRJ), the merge request it is stacked on or
   depends on, the target branch, and the earlier threads when this is not the first round.
2. **Write down the head SHA, the target and the merge base.** The review covers that head.
3. **Read the diff against the merge base**, the list of files first. Leave out `gstest.xml`, `udf_import_package/`,
   generated goldens and fixture data unless the change is about them; read `agents.json` only when it was edited by hand.
4. **Read the pipeline of the head**: the job names and their status, not the logs. A red job is named in the summary;
   so is a Windows job that did not run because the branch is unprotected.
5. **Read each changed file whole, with what it calls and what calls it**: the CLI path (`main.py`,
   `create_all_entities.py`) and the Automator path (`automator_app/app.py`, `corehub.py`, `import_backup.py`) of the same
   feature; the export of what a restore reads and the reverse; the round-trip check of an exported section.
6. **Read the other side of a contract** when the merge request calls or changes one. In `gluesync-kotlin`, read the
   route on `master` (the next Core Hub) and on the `release/<version>` branch of the Core Hub GA, and on the feature
   branch the description names; the oldest Core Hub the change still has to serve is in the description or in a
   `corehub_version` check. In `gluesync-nodejs-monorepo`, read the YAML import on `main` when an export key changes. A
   part that could not be read makes a finding `plausible`, not `confirmed`.

### 2. Review by area

A small merge request is one area. A large one is split by area so that each is read in full with the code around it.

| Area | What goes wrong here | Seen in this repository |
|---|---|---|
| Entity and table creation (`create_all_entities.py`, `create_all_tables.py`, `entity_mapping.py`) | a column id shared by two targets; a type, length or precision lost; a table not created and the entity saved onto nothing; a name re-cased | !61, !65, !66, !87, !104 |
| Export (`export_template_from_corehub.py`, `automator_app/corehub.py`) | a section silently missing; a schedule attached to a made-up table; a source type not written; a read error that drops data instead of being reported | !91, !103, !105 |
| Restore and import (`automator_app/import_backup.py`, `import_plan.py`, `import_options.py`, `main.py`) | an older backup refused; a masked value sent; a half-applied plan; wrong credentials on a cross-dialect duplicate; a dry run that writes | !67, !69, !79, !81, !93 |
| Round trip (`automator_roundtrip.py`) | a difference reported on identical configuration; a real difference ignored; a sample that cuts a chain | !98, !99, !102, !106 |
| Courier (`courier_*.py`) | a route kind the validator does not mirror; a token widened; a live pipeline's collection taken; a header value lost on an origin move | !88, !95, !99, !106 |
| Function collection, UDFs, schedules (`function_collection.py`, `create_user_defined_functions.py`, `utils/udf_signature.py`, `utils/chronos_client.py`) | entities saved before the collection is installed; a UDF signature for the wrong Core Hub; Chronos unreachable from the Automator | !62, !85, !101 |
| Automator web app (`automator_app/app.py`, `static/`) | a second run not refused; the event loop blocked; a Preview that hangs or differs from Customize; a pipeline left in Draft | !69, !76, !77, !85, !86 |
| GS1 import (`gs1_migration/`, `gs1_import.py`) | goldens no longer byte for byte; a re-import refused as a keyspace clash; a secret read from the GS1 file | !78, !84 |
| Security and secrets (`utils/redact.py`, `commons.py`, CI variables) | a password or token in a log, an export or a job log; a private file world-readable; a cache or variable an MR pipeline can overwrite | !60, !67, !96 |
| Images, specs, CI (`Dockerfile*`, `*.spec`, `bootstrapper_exe.py`, `.gitlab-ci.yml`, `scripts/`) | a module missing from the exe; a protected-only job on an unprotected ref; `latest` moved by an alpha; a denied cloud call read as "missing" | !56, !64, !74, !94, !96 |
| DBMoto converter (`dbmoto-converter/`) | output different between Lambda and Azure; a deploy that touches another region | !71, !72, !74, !90 |
| Tests | a fix with no test that fails without it; a new test file no CI group runs; a real network call | !62, !86, !103 |

Every review, whatever its size, also makes these passes over the lines the merge request adds:

- **The rules.** Each coding rule and each review rule, including those no gate checks. A rule comment applies to every
  occurrence in the merge request, not only to the line where it is posted.
- **Old backups and old Core Hubs.** A backup written before this change, a Core Hub before 2.3 and before the version the
  change targets.
- **Both entry points.** The CLI / image path and the Automator path of the same feature.
- **Secrets.** Logs, exports, reports, job logs, files.
- **Scale.** A pipeline of 1000 entities.

The failures that matter most here, in order:

- data or configuration lost on restore: an entity, a column, a type, a schedule, a credential, without a word;
- a backup, or a Core Hub version, that worked and no longer does;
- a secret exposed: in a log, an export, a file or a public CI job;
- a run reported successful while part of it failed, so nobody looks;
- a write made before the run knew it would be refused, leaving a half-configured pipeline;
- a release that ships a broken image, exe or catalog version.

### 3. Verify every finding

A finding is reported only after trying to refute it: read again the code paths it names and look for what would make
it false (a check in a caller, a fallback on read, a retry in the client, a test that covers it). What is the same at
the merge base is `pre-existing`, not introduced by the merge request. The verdict goes with the finding:

| Verdict | Meaning |
|---|---|
| confirmed | traced end to end through the code (the export, the restore, the Core Hub call), or reproduced by a test against `fake_corehub.py` or a lab run |
| plausible | holds if an assumption is true, and the report names it (how Core Hub answers, a backup shape that could not be produced, a repository that was not read) |
| refuted | dropped from the report; the report says how many were dropped |

A reviewer that cannot run code says which files and lines it traced for each finding. A person reproduces a serious or
disputed finding with a test on the branch that fails, and runs the same on the merge base. Write down what was checked
and found right as well, so that the next round does not redo it.

### 4. Severity

| Severity | When |
|---|---|
| blocker | configuration lost or corrupted on export or restore; an older backup or a supported Core Hub that no longer works; a secret exposed; a write in a dry run; a broken image, exe, signature or release pipeline |
| major | wrong behaviour in a realistic case that fails loudly or has a workaround; a broken contract with Core Hub or the UI import; a run that hangs or retries without a bound; a failure reported as success |
| minor | an edge case; a misleading message or report line; a missing validation; a cost with a bounded effect |
| nit | readability, duplication and style |

Severity measures the effect, not the rule. A breach of a rule in this file names the rule and is fixed before merging,
even when it is a nit.

### 5. What is not reported

- **A failing test or job**: the red job is named once in the summary, with the test's name, not reported as findings.
- **An issue SonarQube has posted on the merge request**: it comments each one, and the gate fails on any of them. A red
  `build-sonar` is named once in the summary; since the job may fail without stopping the pipeline, the summary says it
  has to be green before merging.
- **An `X | Y` annotation**: `pyinstaller_syntax_check` fails on it.
- **A preference** no rule states: a different name, another way to write the same thing.
- **A problem in another repository** (Core Hub, the UI, a kit, the docs) is not a finding on this merge request: it goes
  in a general thread, marked as a follow-up there, with what was read.

Style is not on this list: no tool checks it here, so a breach of a coding rule is reported. Neither is a missing test:
coverage is not enforced, and a test file outside the CI groups never runs.

### 6. The report and the threads

The report stays out of the merge request branch. It holds the merge request, the head SHA, the target and the merge
base, the pipeline status, the areas, what was not covered, and how many findings were refuted; a summary table, most
severe first (`# | severity | verdict | area | finding | file:line`); and for each finding its `path:line` at the head,
**Scenario** (the state or input, the steps, the wrong outcome), **Evidence** (the lines that make it happen),
**Suggestion** (the fix, when it is clear) and **Verification** (what was traced, or the test that reproduces it).

On the merge request, everything is in English and short: one summary note (the head reviewed, what was found right,
what was not covered, the list of threads) and one thread per finding, on its line at the head, starting with its kind:
**Bug**, **Risk**, **Test**, **Design**, **Question**, or **Rule** (naming the rule). A finding with no single line goes
in a general thread. On the next round, each open thread is checked against the new head: resolved when fixed,
answered when not.

### Self-review procedure

The rule is in [Self-review before a merge request](#self-review-before-a-merge-request). It runs sections 1 to 4 with
these differences:

- **Setup.** The reviewer works on its own worktree of the head (`git worktree add --detach <path> <branch>`), never on
  the author's checkout. Before the merge request is opened there are no threads; before marking it ready, it reads the
  threads others left (Sonar, colleagues), not the author's replies. When `main` has moved on, the author rebases first.
- **The reviewer** gets this fixed brief and nothing else, filled in by the author:

  ```
  Cold self-review of a gluesync-bootstrapper branch, as AGENTS.md says.
  Worktree: <absolute path of the worktree of the head>
  Branch: <branch>
  Target: <target branch>
  Merge base: <sha>
  Head: <sha>
  Merge request: !<iid>, or none yet
  Ticket: <GS-NNNN, GSSD-NNNN, GSPRJ-NNNN or other key>, or none
  ```

  No summary of the change, no area to look at, no finding or fix of an earlier round. It reads the merge request
  description, the ticket and the threads others left itself, reads no note or memory about the branch, merge request
  or ticket and ignores any already in its context, covers the whole diff, says which areas and claims it checked,
  verifies every finding, and returns each with severity, verdict, `file:line`, scenario, evidence, suggestion and how
  it was verified. It edits and posts nothing.
- **After each round** the author fixes what the rule says, commits, and starts a new reviewer with the same brief at
  the new head, on the whole branch. Sections 5 and 6 do not apply.
