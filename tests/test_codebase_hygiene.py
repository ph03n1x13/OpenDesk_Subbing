"""tests/test_codebase_hygiene.py — Zero-dependency AST & architectural guardrails."""

from __future__ import annotations

import ast
import unittest

from pipeline.config import Secrets
from pipeline.utils import PROJECT_ROOT
from tests.harness import DeskHarness, make_docx_bytes

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class CodebaseHygieneTests(unittest.TestCase):
    def test_secrets_repr_redacts_sensitive_values(self) -> None:
        sec = Secrets(
            imap_host="imap.newsroom.org",
            imap_port=993,
            email_address="desk@newsroom.org",
            email_password="super_secret_password",
            imap_ssl_verify=True,
            gemini_api_key="AIza_secret_gemini",
            openrouter_api_key="sk-or-secret",
            desk_pin="918273",
        )
        rendered = repr(sec)
        for secret_val in ("super_secret_password", "AIza_secret_gemini", "sk-or-secret", "918273"):
            self.assertNotIn(secret_val, rendered)

    def test_python_ast_invariants_and_module_boundaries(self) -> None:
        py_files = [PROJECT_ROOT / "run_pipeline.py", *sorted((PROJECT_ROOT / "pipeline").glob("*.py"))]
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            dunder_all: set[str] = set()
            imported: dict[str, int] = {}
            used: set[str] = set()

            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "__all__" and isinstance(
                            node.value, (ast.List, ast.Tuple)
                        ):
                            dunder_all.update(
                                elt.value
                                for elt in node.value.elts
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                            )

            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name in ("console", "_console"):
                    continue
                if isinstance(node, ast.ImportFrom) and node.module != "__future__":
                    is_internal = node.level > 0 or (node.module or "").startswith("pipeline")
                    if path.name == "store.py":
                        self.assertNotIn(node.module, ("extractor", "docx", "pymupdf"))
                    for alias in node.names:
                        if is_internal and alias.name != "__version__":
                            self.assertFalse(
                                alias.name.startswith("_"),
                                f"{path.name}:{node.lineno} imports private symbol '{alias.name}'",
                            )
                        imported[alias.asname or alias.name] = node.lineno
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        imported[alias.asname or alias.name.split(".")[0]] = node.lineno
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    used.add(node.id)
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Attribute) and node.func.attr in ("read_text", "write_text"):
                        kw_names = {kw.arg for kw in node.keywords}
                        self.assertIn(
                            "encoding",
                            kw_names,
                            f"{path.name}:{node.lineno} .{node.func.attr}() missing explicit encoding=",
                        )

            if path.parent.name == "pipeline":
                unused = {k for k in imported if k not in used and k not in dunder_all}
                self.assertEqual(unused, set(), f"Unused imports in {path.name}: {unused}")

            # Check top-level/nested functions other than console/_console do not call raw print()
            for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                if fn.name in ("console", "_console"):
                    continue
                for sub in ast.walk(fn):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                        self.assertNotEqual(
                            sub.func.id,
                            "print",
                            f"{path.name}:{sub.lineno} calls raw print() instead of ASCII-safe console()",
                        )

    def test_frontend_forbids_unsafe_html_sinks(self) -> None:
        banned = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write(")
        for asset in [PROJECT_ROOT / "web" / "index.html", *sorted((PROJECT_ROOT / "web" / "js").glob("*.js"))]:
            content = asset.read_text(encoding="utf-8")
            for sink in banned:
                self.assertNotIn(sink, content, f"Unsafe HTML sink '{sink}' found in {asset.name}")

    def test_reedit_preserves_concurrent_manual_edits_with_409(self) -> None:
        with DeskHarness() as h:
            client = h.make_client()
            doc = make_docx_bytes(
                ["DHAKA: Apex Footwear invested Tk260 crore in automated leather finishing lines at Kaliakoir on Monday."]
            )
            sid = client.post("/api/stories/upload", files=[("files", ("apex.docx", doc, DOCX_MIME))]).json()["story_id"]
            client.post("/api/actions/flush")

            orig_responder = h.llm._default_responder

            def concurrent_edit_during_llm(provider, model, prs, req):
                # Simulate another tab modifying the story while LLM call is in flight
                client.patch(f"/api/stories/{sid}", json={"headline": "Manual tab edit"})
                return orig_responder(provider, model, prs, req)

            h.llm._responder = concurrent_edit_during_llm
            resp = client.post(f"/api/stories/{sid}/reedit", json={"instruction": "Shorten lead."})
            self.assertEqual(resp.status_code, 409)
            self.assertEqual(client.get(f"/api/stories/{sid}").json()["headline"], "Manual tab edit")


if __name__ == "__main__":
    unittest.main()
