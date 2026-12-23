"""Tests for scripts/build_tools.py: the build and test commands a run may use without asking,
detected from the files the base commit tracks. Never plain Bash."""
import os
import subprocess
import sys
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)

import build_tools  # noqa: E402


class DetectTest(unittest.TestCase):
    def test_dotnet_from_a_solution_or_project_anywhere(self):
        for paths in (["App.sln"], ["src/App/App.csproj"], ["tests/T/T.fsproj"]):
            with self.subTest(paths=paths):
                self.assertEqual(build_tools.detect(paths), ["Bash(dotnet build:*)", "Bash(dotnet test:*)"])

    def test_node_uses_the_lockfiles_package_manager(self):
        self.assertEqual(build_tools.detect(["package.json"]), ["Bash(npm test:*)", "Bash(npm run:*)"])
        self.assertEqual(build_tools.detect(["package.json", "yarn.lock"]), ["Bash(yarn test:*)", "Bash(yarn run:*)"])
        self.assertEqual(build_tools.detect(["package.json", "pnpm-lock.yaml"]), ["Bash(pnpm test:*)", "Bash(pnpm run:*)"])

    def test_python_go_rust_java_and_make(self):
        self.assertIn("Bash(pytest:*)", build_tools.detect(["pyproject.toml"]))
        self.assertIn("Bash(python3 -m pytest:*)", build_tools.detect(["setup.py"]))
        self.assertEqual(build_tools.detect(["go.mod"]), ["Bash(go build:*)", "Bash(go test:*)", "Bash(go vet:*)"])
        self.assertEqual(build_tools.detect(["Cargo.toml"]), ["Bash(cargo build:*)", "Bash(cargo test:*)", "Bash(cargo check:*)"])
        self.assertIn("Bash(./mvnw test:*)", build_tools.detect(["pom.xml"]))
        self.assertIn("Bash(./gradlew test:*)", build_tools.detect(["build.gradle.kts"]))
        self.assertEqual(build_tools.detect(["Makefile"]), ["Bash(make:*)"])

    def test_vendored_and_nested_files_do_not_count(self):
        # A dependency's package.json, or a Makefile deep in the tree, is not the repo's build.
        self.assertEqual(build_tools.detect(["node_modules/x/package.json", "vendor/y/go.mod", "docs/x/Makefile"]), [])

    def test_a_repo_without_a_build_gets_nothing_and_never_plain_bash(self):
        self.assertEqual(build_tools.detect(["README.md", "src/a.txt"]), [])
        everything = build_tools.detect(["App.sln", "package.json", "pyproject.toml", "go.mod", "Cargo.toml",
                                         "pom.xml", "build.gradle", "Makefile", "Gemfile"])
        self.assertNotIn("Bash", everything)
        self.assertTrue(all(spec.startswith("Bash(") and spec.endswith(":*)") for spec in everything))
        self.assertEqual(len(everything), len(set(everything)))

    def test_main_prints_one_spec_per_line_from_stdin(self):
        result = subprocess.run([sys.executable, os.path.join(SCRIPTS, "build_tools.py")],
                                input=b"package.json\ngo.mod\n", stdout=subprocess.PIPE, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.decode().splitlines(),
                         ["Bash(npm test:*)", "Bash(npm run:*)", "Bash(go build:*)", "Bash(go test:*)", "Bash(go vet:*)"])


if __name__ == "__main__":
    unittest.main()
