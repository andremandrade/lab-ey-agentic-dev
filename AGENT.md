# Engineering Guardrails

- Stack: Python, Pydantic v2, asyncio, FastAPI, pytest, pytest-asyncio, httpx
- Typing: Strict Type hints on all functions and methods (including the async ones)
- Testing: never mock internal business rules, us in-memory implementation for external dependencies, avoid MagicMock
- Patterns: keep a contract layer to reduce conflicts when subagents are working on common dependencies
- Contracts: contracts are code structures only (models, protocols, API schemas, errors, settings). Never write contract documents in Markdown; behavior belongs in SPEC.md, docstrings and tests
- Task files: `tasks/` is local only. Never commit or push task files, and never reference them from the spec, docs, code or tests
- Spec sync: always review the SPEC.md, when you find gaps or inconsistences, report and ask for confirmation before change it
