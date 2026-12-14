# SQL RAG Project Handoff

**Last Updated:** 2026-12-13  
**Repository Path:** `c:\Users\steve\Documents\GitHub\SQL_RAG`  
**Stack:** Python 3.9+, Ollama (LLM), ChromaDB + `sentence-transformers` (`all-MiniLM-L6-v2`) (RAG), SQLAlchemy / `pyodbc` (SQLite & SQL Server), Pydantic v2, Streamlit (Web UI)

---

## 1. Project Overview

**SQL RAG** is a natural-language-to-SQL application designed for healthcare analytics (HIPAA / local-first architecture defined in `SPARC_Documents/`). Users ask questions in plain English; the application retrieves relevant database schema context from a ChromaDB vector store, prompts an Ollama LLM to generate SQL (`SQLite` or `T-SQL`), validates the SQL for safety and schema compliance, executes it, and displays the results.

The project supports two operating modes:
- **Demo Mode:** Local SQLite database (`demo.db`) rebuilt from `data/healthyR_data.rda` (~187,721 clinical/billing rows normalized across `Patients`, `Visits`, and `healthyR_data`).
- **Production Mode:** Enterprise Microsoft SQL Server via `pyodbc` / SQLAlchemy, configured via `config/*.yaml` and environment variables.

---

## 2. Repository & Architecture Map

```text
SQL_RAG/
├── src/
│   ├── main.py                      # CLI entry point (auto-starts Ollama, configures logging)
│   ├── core/
│   │   ├── config.py                # Loads env vars + config/*.yaml into AppConfig (Pydantic)
│   │   ├── orchestrator.py          # RAGOrchestrator: Retrieve -> Prompt -> Generate/Validate (3 retries) -> Execute
│   │   ├── logger.py                # setup_logging(), configure_logging(dictConfig), get_logger()
│   │   ├── exceptions.py            # SQLRAGException, ConfigurationError, DatabaseError, LLMGenerationError, SecurityError, ValidationError
│   │   └── rate_limiter.py          # Thread-safe token bucket rate limiter
│   ├── database/
│   │   ├── models.py                # DatabaseConfig (password repr=False), QueryResult, SchemaElement
│   │   ├── connection_pool.py       # ConnectionPool wrapping SQLAlchemy adapters
│   │   ├── query_executor.py        # Safe query execution wrapper
│   │   ├── schema_loader.py         # Extracts SchemaElement list via adapter
│   │   └── adapters/                # SQLite & SQL Server adapters
│   ├── llm/
│   │   ├── ollama_client.py         # OllamaClient (HTTP /api/generate, retries, rate limit, ensure_service_running)
│   │   ├── prompt_builder.py        # Dialect-aware prompt builder (SQLite / T-SQL), 500-char input validation
│   │   ├── sql_parser.py            # Extracts SQL from LLM output
│   │   └── models.py                # LLMConfig, LLMResponse
│   ├── rag/
│   │   ├── embedding_service.py     # HuggingFace SentenceTransformer wrapper
│   │   ├── vector_store.py          # Persistent ChromaDB client
│   │   ├── context_retriever.py     # Top-k schema retrieval & prompt context formatting
│   │   └── models.py                # RAGConfig, Document
│   ├── validation/
│   │   └── validator.py             # SQLValidator (prohibited keywords, table/column checks, JOIN/SELECT limits, TOP/LIMIT check)
│   └── ui/
│       └── app.py                   # Streamlit chat UI
├── config/
│   ├── database.yaml                # SQL Server connection, pool, query & schema settings
│   ├── ollama.yaml                  # Ollama base_url, model, generation params, retries
│   ├── rag.yaml                     # ChromaDB persist_directory, embeddings, top_k
│   ├── logging.yaml                 # Console + RotatingFileHandler -> data/logs/app.log
│   └── security.yaml                # Auth, RBAC, SQL injection flags (loaded, not yet enforced)
├── scripts/
│   ├── rebuild_demo_db.py           # Rebuilds demo.db from data/healthyR_data.rda with Patients/Visits/healthyR_data + indices
│   ├── ingest_schema.py             # Extracts DB schema into ChromaDB vector store
│   ├── export_schema.py             # Exports any DB schema to JSON (CLI utility)
│   ├── setup_healthyr_demo.py       # Legacy ingestion script (single table)
│   └── inspect_healthyr.py          # Inspects raw .rda file structure
├── data/
│   ├── healthyR_data.rda            # Source healthcare dataset
│   ├── vector_db/                   # Default ChromaDB persistence (gitignored)
│   ├── vector_db_demo/              # Demo ChromaDB persistence
│   └── logs/app.log                 # Rotating application log (gitignored)
├── SPARC_Documents/                 # Full requirements, architecture, scenarios, completion plan
├── tests/                           # Unit, integration, and E2E tests (pytest)
├── USER_GUIDE.md                    # Demo & Production setup, ERD, example queries, 4 user scenarios
├── ANALYSIS.md                      # Static analysis, coverage, and SPARC compliance audit
├── README.md                        # Project overview & SPARC document summaries
├── run_demo.ps1                     # Windows PowerShell launcher for Demo CLI
├── Makefile                         # setup, test, lint, clean, run (Streamlit)
└── pyproject.toml / requirements.txt
```

---

## 3. Recent Completed Work

1. **Automated Ollama Startup (`src/llm/ollama_client.py`, `src/main.py`)**
   - Added `OllamaClient.ensure_service_running(config)` to check the configured port, locate `ollama` (PATH or `%LOCALAPPDATA%\Programs\Ollama\ollama.exe`), spawn `ollama serve`, and wait up to 20s for readiness.
2. **Normalized Demo Database (`scripts/rebuild_demo_db.py`, `demo.db`)**
   - Rebuilt `demo.db` from `data/healthyR_data.rda` into three linked tables (`Patients`, `Visits`, `healthyR_data`) joined via `PatientID` and `mrn`, with synthetic patient demographics (`faker` optional) and indexes (`idx_patients_mrn`, `idx_visits_patientid`, `idx_healthyr_patientid`, `idx_healthyr_mrn`).
3. **File Logging Enabled (`src/core/logger.py`, `src/main.py`, `config/logging.yaml`)**
   - Added `configure_logging(config)` using `logging.config.dictConfig`, automatically creating `data/logs/` and writing rotating logs (10MB x 5) to `data/logs/app.log` alongside console output.
4. **Schema Export Utility (`scripts/export_schema.py`)**
   - CLI tool supporting both `sqlite` and `sqlserver` to dump `SchemaElement` metadata to JSON for documentation and debugging.
5. **Comprehensive Documentation (`USER_GUIDE.md`, `README.md`)**
   - Added Demo & Production instructions, Mermaid ERD, working SQLite queries, sample T-SQL production queries, and 4 role-based usage scenarios, linked prominently from `README.md`.
6. **Configuration & Validation Foundation (`src/core/config.py`, `src/validation/validator.py`, `src/core/orchestrator.py`)**
   - Loads `database.yaml`, `ollama.yaml`, `rag.yaml`, `logging.yaml`, and `security.yaml` with `${VAR:default}` environment variable substitution.
   - `RAGOrchestrator` validates every generated SQL query (prohibited keywords, table/column checks, max 5 JOINs, max 3 SELECTs, mandatory `TOP`/`LIMIT`/`COUNT`) and feeds validation errors back to the LLM for up to 3 attempts.

---

## 4. Common Commands

### Run Demo (CLI)
```powershell
.\run_demo.ps1
```

### Run Web UI (Streamlit)
```powershell
# For demo mode, set SQLite env vars first:
$env:DB_TYPE='sqlite'
$env:DB_NAME='demo.db'
streamlit run src/ui/app.py
```

### Run Production (CLI)
```powershell
$env:DB_TYPE='sqlserver'
$env:DB_HOST='prod-db.example.com'
$env:DB_NAME='MedicalDB'
$env:DB_USER='readonly_user'
$env:DB_PASSWORD='your_password'
python src/main.py
```

### Schema & Database Utilities
```powershell
# Rebuild demo.db from data/healthyR_data.rda
python scripts/rebuild_demo_db.py

# Export schema to JSON (demo)
python scripts/export_schema.py --type sqlite --database demo.db --output demo_schema.json

# Export schema to JSON (SQL Server)
python scripts/export_schema.py --type sqlserver --host prod-db --database MedicalDB --output prod_schema.json

# Ingest schema into ChromaDB vector store
python scripts/ingest_schema.py --type sqlserver --host prod-db --database MedicalDB --password <pwd> --persist-dir ./data/vector_db
```

### Test & Lint
```powershell
pytest tests/
pytest --cov=src tests/
pylint src tests
mypy src
```

---

## 5. Known Issues, Gotchas & Technical Debt

These verified items should be front-of-mind when resuming work:

1. **HIPAA / Local-Only Model Warning (`config/ollama.yaml:9`)**
   - `ollama.model.name` is currently set to `qwen3-coder-next:cloud` (commented out: `hf.co/defog/sqlcoder-7b-2:Q5_K_M`). A `:cloud` tag routes prompts to remote servers, which violates SPARC NFR-2 (local-only processing) if used with real PHI. Switch back to a local Ollama model before connecting to any production database.
2. **`RAG_PERSIST_DIRECTORY` Ignored in Demo Launcher (`run_demo.ps1` vs `config/rag.yaml`)**
   - `run_demo.ps1` sets `$env:RAG_PERSIST_DIRECTORY='./data/vector_db_demo'`, but `config/rag.yaml` hardcodes `persist_directory: ./data/vector_db` without env-var interpolation. Changing `config/rag.yaml` to `${RAG_PERSIST_DIRECTORY:./data/vector_db}` fixes this so demo and production vector stores stay separate.
3. **CLI (`src/main.py`) vs. Streamlit UI (`src/ui/app.py`) Drift**
   - `src/ui/app.py` does **not** call `OllamaClient.ensure_service_running()` or `configure_logging(app_config.logging)`.
   - `src/main.py` has an unused `schema_loader = SchemaLoader(pool)` variable, mixes `print()` and `logger` calls, uses f-string logging (`W1203`), and lost an earlier helper refactor (`initialize_services` / `process_user_input`) during a file restore.
4. **Schema JSON Format Mismatch**
   - `SQLValidator._load_from_json()` (used by `src/ui/app.py` with `schema.json`) expects `{ "TableName": { "columns": [{"name": "..."}] } }` (produced by `inspect_schema.py`).
   - `scripts/export_schema.py` outputs a flat list of `SchemaElement` dicts (`[{ "name": ..., "type": ..., "description": ..., "metadata": ... }]`). Either support both formats in `SQLValidator._load_from_json()` or standardize the export format.
5. **SQLite Ingestion Password Guard (`scripts/ingest_schema.py:100`)**
   - `ingest_schema.py` exits with an error if `--password` / `DB_PASSWORD` is empty even when `--type sqlite` is passed (unlike `scripts/export_schema.py`, which properly exempts SQLite).
6. **`config/security.yaml` Not Enforced at Runtime**
   - `load_config()` loads `security.yaml` into `app_config.security`, but `SQLValidator` uses hardcoded keyword sets and complexity limits, and auth/RBAC are not yet wired into the app.
7. **Workspace / Root Cleanup Needed**
   - Several scratch/test artifacts live in the repo root: `test_schema_export.json`, `test.db`, `inspect_schema.py`, `schema.json`, `test_ollama.py`, `verify_config.py`, `coverage.txt`, plus both `test/` and `tests/` directories.
8. **Static Analysis & Coverage Gaps (see `ANALYSIS.md`)**
   - `src/ui/app.py` has 0% test coverage.
   - Query-level execution timeouts (NFR-1.3: 30s) are configured in `config/database.yaml` (`query.timeout`) but not applied in `QueryExecutor` / adapters.
   - `SQLValidator` does not yet block SQL comment injection (`--`, `/* */`) or allow configurable limits via `security.yaml`.

---

## 6. Recommended Next Steps

### Priority 1 — Quick Fixes & Hygiene
- [ ] Update `config/rag.yaml` to use `${RAG_PERSIST_DIRECTORY:./data/vector_db}` so `run_demo.ps1` uses `data/vector_db_demo`.
- [ ] Fix `scripts/ingest_schema.py` to allow empty passwords for `--type sqlite`.
- [ ] Bring `src/ui/app.py` into parity with `src/main.py` (`configure_logging`, `OllamaClient.ensure_service_running`).
- [ ] Clean up `src/main.py` (remove unused `schema_loader`, refactor helpers, lazy `%` logging) and remove/relocate root scratch files (`test_schema_export.json`, `test.db`, `coverage.txt`, etc.).
- [ ] Confirm/revert `config/ollama.yaml` model choice for local-only vs. cloud demo usage.

### Priority 2 — Quality & Security Hardening
- [ ] Unify `schema.json` format between `scripts/export_schema.py` and `SQLValidator._load_from_json()`.
- [ ] Wire `config/security.yaml` into `SQLValidator` and add SQL comment injection checks (`--`, `/* */`).
- [ ] Enforce `database.sql_server.query.timeout` (30s) and `max_rows` / `default_limit` at execution time.
- [ ] Add unit tests for `src/ui/app.py`, `configure_logging`, `OllamaClient.ensure_service_running`, and `scripts/export_schema.py`.
- [ ] Run `pytest --cov=src tests/`, `pylint src tests`, and `mypy src` to bring mypy errors to 0 and keep coverage >= 80%.

### Priority 3 — SPARC Feature Completion (Production Readiness)
- [ ] **FR-8 (Conversation Context):** Persist chat history across sessions and add CLI conversation history support (currently only Streamlit passes `history` to `orchestrator.process_query()`).
- [ ] **FR-9 (Data Export):** Add CSV/Excel export button in the Streamlit UI.
- [ ] **FR-11 (Example Query Library):** Add clickable starter queries in the Streamlit sidebar.
- [ ] **NFR-2 (Security & HIPAA):** Implement authentication (SSO/local), RBAC, and structured audit logging (user, timestamp, prompt, generated SQL, row count, duration).
- [ ] **Deployment:** Add `Dockerfile` / `docker-compose.yml` per `SPARC_Documents/Completion_Document.md`.

---

## 7. Starting a New Agent Session

1. Open **`c:\Users\steve\Documents\GitHub\SQL_RAG`** as your active workspace.
2. Start the new conversation with a prompt such as:
   > "Read `HANDOFF.md` and run `pytest tests/` to verify the baseline, then let's tackle Priority 1 fixes."
