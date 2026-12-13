import json
from collections.abc import Callable
from pathlib import Path

import pytest

EXAMPLES_DIRECTORY = Path(__file__).parents[2] / "examples"

WriteProject = Callable[[object], Path]


@pytest.fixture
def examples_project_file() -> Path:
    """The example openedge-project.json with the sports2020 database and its relationship catalog."""
    return EXAMPLES_DIRECTORY / "openedge-project.json"


@pytest.fixture
def sports_schema_file() -> Path:
    return EXAMPLES_DIRECTORY / "sports2020.df"


@pytest.fixture
def write_project(tmp_path: Path) -> WriteProject:
    """Write an openedge-project.json with the given contents to tmp_path and return its path."""

    def write(project: object) -> Path:
        project_file = tmp_path / "openedge-project.json"
        project_file.write_text(json.dumps(project), encoding="utf-8")
        return project_file

    return write


@pytest.fixture
def sports_project(write_project: WriteProject, sports_schema_file: Path) -> Path:
    """A project in tmp_path with the sports2020 schema and no relationship catalog."""
    return write_project({"dbConnections": [{"name": "sports2020", "schemaFile": str(sports_schema_file)}]})
