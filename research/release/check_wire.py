"""Check that the documented closed API matches the actual dispatcher."""
import ast
from pathlib import Path
import re

root = Path(__file__).resolve().parents[2]
src = ast.parse((root/"custom_components/rak_ha/protocol.py").read_text(encoding="utf-8"))
mapping = None
for node in src.body:
    if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id=="_OPERATIONS" for t in node.targets):
        mapping = ast.literal_eval(node.value)
assert isinstance(mapping, dict)
doc = (root/"docs/API_V1_WIRE.md").read_text(encoding="utf-8")
rows = re.findall(r"^\| ([a-z]+(?:\.[a-z_]+)?) \| (.*?) \|", doc, re.M)
documented = {}
for op, columns in rows:
    if op == "op" and columns == "Поля кроме id, op":
        continue  # Table header, not a wire operation.
    assert op not in documented
    fields = set()
    if columns != "—":
        for cell in columns.split(", "):
            fields.add(cell.split(" ", 1)[0])
    documented[op] = fields
assert documented == mapping, (set(mapping)-set(documented), set(documented)-set(mapping))
print("PASS: documented operations and exact argument fields match dispatcher")
