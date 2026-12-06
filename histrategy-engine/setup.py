"""Package generated scenario resources without a second editable rule source."""

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

ROOT = Path(__file__).resolve().parent


def scenario_sources():
    source = ROOT.parent / "scenarios"
    return source if source.is_dir() else ROOT / "_scenario_sources"


def copy_rules(destination):
    source = scenario_sources()
    if not (source / "three-kingdoms" / "rules" / "economy.yaml").is_file():
        raise FileNotFoundError("Canonical scenario rules are required to build the engine")
    for scenario in source.iterdir():
        if not scenario.is_dir():
            continue
        target = destination / scenario.name
        target.mkdir(parents=True, exist_ok=True)
        for file in [scenario / "scenario.toml", *sorted((scenario / "rules").glob("*.yaml"))]:
            if file.is_file():
                relative = file.relative_to(source)
                (destination / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, destination / relative)


class BuildPy(build_py):
    def run(self):
        super().run()
        copy_rules(Path(self.build_lib) / "histrategy_engine" / "_scenario_data")


class Sdist(sdist):
    def make_release_tree(self, base_dir, files):
        super().make_release_tree(base_dir, files)
        copy_rules(Path(base_dir) / "_scenario_sources")


setup(cmdclass={"build_py": BuildPy, "sdist": Sdist})
