#!/usr/bin/env python3
"""The build and test commands a try-kura run may use without asking, from the files a commit tracks.

    git ls-tree -r --name-only <commit> | build_tools.py

Prints one --allowedTools spec per line, such as `Bash(dotnet test:*)`: a
command prefix, never plain `Bash`. A full run that cannot build or test its
change stops on a permission prompt nobody may be watching, so prepare passes
these to both runs alike. Only the repository's own build counts: its files at
the top level (a .NET solution or project anywhere), never under a vendored
directory.
"""
import sys

VENDORED = ("node_modules", "vendor", "third_party", ".git")
NODE_MANAGERS = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"))
# (top-level files, commands), in the order printed.
ROOT_BUILDS = (
    (("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini"),
     ("pytest", "python -m pytest", "python3 -m pytest")),
    (("go.mod",), ("go build", "go test", "go vet")),
    (("Cargo.toml",), ("cargo build", "cargo test", "cargo check")),
    (("pom.xml",), ("mvn test", "mvn compile", "mvn package", "./mvnw test", "./mvnw compile", "./mvnw package")),
    (("build.gradle", "build.gradle.kts"), ("gradle build", "gradle test", "./gradlew build", "./gradlew test")),
    (("Gemfile",), ("bundle exec rspec", "bundle exec rake test")),
    (("Makefile", "makefile", "GNUmakefile"), ("make",)),
)
DOTNET = (".sln", ".csproj", ".fsproj", ".vbproj")


def detect(paths):
    paths = [p.strip() for p in paths if p.strip()]
    owned = [p for p in paths if not any(part in VENDORED for part in p.split("/")[:-1])]
    root = {p for p in owned if "/" not in p}
    commands = []
    if any(p.endswith(DOTNET) for p in owned):
        commands += ["dotnet build", "dotnet test"]
    if "package.json" in root:
        manager = next((name for lock, name in NODE_MANAGERS if lock in root), "npm")
        commands += [manager + " test", manager + " run"]
    for files, cmds in ROOT_BUILDS:
        if root.intersection(files):
            commands += list(cmds)
    specs = []
    for command in commands:
        spec = "Bash(%s:*)" % command
        if spec not in specs:
            specs.append(spec)
    return specs


def main():
    for spec in detect(sys.stdin.read().splitlines()):
        print(spec)
    return 0


if __name__ == "__main__":
    sys.exit(main())
