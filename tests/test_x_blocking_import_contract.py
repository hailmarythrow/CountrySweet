import ast
import importlib
from pathlib import Path
import unittest


class XBlockingImportContractTests(unittest.TestCase):
    def test_app_x_blocking_imports_exist_and_are_callable(self):
        app_path = Path(__file__).resolve().parents[1] / "app.py"
        tree = ast.parse(app_path.read_text(encoding="utf-8"))
        imported_names = [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "utils.x_blocking"
            for alias in node.names
            if alias.name != "*"
        ]
        module = importlib.import_module("utils.x_blocking")
        missing = [name for name in imported_names if not hasattr(module, name)]
        self.assertEqual(missing, [], f"Missing utils.x_blocking imports: {missing}")
        noncallable = [name for name in imported_names if not callable(getattr(module, name))]
        self.assertEqual(noncallable, [], f"Non-callable utils.x_blocking imports: {noncallable}")


if __name__ == "__main__":
    unittest.main()
