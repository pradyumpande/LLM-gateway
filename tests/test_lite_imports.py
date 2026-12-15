import pathlib, subprocess, sys, textwrap

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_app_imports_without_heavy_dependencies():
    code = textwrap.dedent("""
        import sys
        for m in ("presidio_analyzer", "presidio_anonymizer", "spacy", "fastembed"):
            sys.modules[m] = None        # `import m` now raises ImportError
        import app.main
        print("ok")
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stderr
