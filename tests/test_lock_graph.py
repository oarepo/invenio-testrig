from invenio_testrig.python_api import parse_lock_file_graph

LOCK = """
version = 1

[[package]]
name = "root"
version = "1.0"
source = { virtual = "." }
dependencies = [
    { name = "app", extra = ["s3"] },
    { name = "cli" },
]

[package.optional-dependencies]
tests = [{ name = "pytest" }]

[package.dev-dependencies]
dev = [{ name = "ruff" }]

[[package]]
name = "app"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "base" }]

[package.optional-dependencies]
s3 = [{ name = "boto", extra = ["crt"] }]

[[package]]
name = "boto"
version = "1.0"
source = { registry = "https://pypi.org/simple" }

[package.optional-dependencies]
crt = [{ name = "awscrt" }]

[[package]]
name = "cli"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "Binaryornot" }]
"""


def test_parse_lock_file_graph(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK)

    root, graph = parse_lock_file_graph(lock)

    assert root == "root"
    # extras are followed transitively; optional and dev deps of the root are not edges
    assert graph["root"] == ["app", "awscrt", "boto", "cli"]
    assert graph["app"] == ["base"]
    assert graph["cli"] == ["binaryornot"]
