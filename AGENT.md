# Engineering Guardrails

- Stack: Python, Pydantic v2, asyncio, FastAPI, pytest, pytest-asyncio, httpx
- Typing: Strict Type hints on all functions and methods (including the async ones)
- Testing: never mock internal business rules, us in-memory implementation for external dependencies, avoid MagicMock
- Patterns: keep a contract layer to reduce conflicts when subagents are working on common dependencies
- Spec sync: always review the SPEC.md, when you find gaps or inconsistences, report and ask for confirmation before change it
