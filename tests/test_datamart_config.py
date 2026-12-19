"""``ingestion.datamart_config``: where the datamart's connection comes from.

The datamart can live on a server other than the ``[postgres]`` host. An
optional ``[postgres_datamart]`` section names it; without the section nothing
changes. No database and no config file on disk are involved: each test hands
the function a parsed ``config.ini`` of its own.
"""

from __future__ import annotations

import configparser

import pytest

from givingtuesday_datamart import ingestion


SHARED = """
[postgres]
host = shared.example
port = 5432
user = pipeline
password = secret
database = vdl
"""


def _use(monkeypatch: pytest.MonkeyPatch, ini: str) -> None:
    config = configparser.ConfigParser()
    config.read_string(ini)
    monkeypatch.setattr(ingestion, "get_configuration", lambda: config)


def test_without_the_section_only_the_database_changes(monkeypatch):
    _use(monkeypatch, SHARED)
    assert ingestion.datamart_config()["postgres"] == {
        "host": "shared.example",
        "port": "5432",
        "user": "pipeline",
        "password": "secret",
        "database": "gt_datamart",
    }


def test_the_section_names_the_datamarts_own_host(monkeypatch):
    _use(monkeypatch, SHARED + "\n[postgres_datamart]\nhost = datamart.example\n")
    pg = ingestion.datamart_config()["postgres"]
    assert pg["host"] == "datamart.example"
    # what the section leaves out is inherited from [postgres]
    assert (pg["port"], pg["user"], pg["password"]) == ("5432", "pipeline", "secret")
    assert pg["database"] == "gt_datamart"


def test_the_section_can_carry_its_own_credentials(monkeypatch):
    _use(monkeypatch, SHARED + "\n[postgres_datamart]\nhost = datamart.example\nport = 6543\n"
                               "user = loader\npassword = other\n")
    pg = ingestion.datamart_config()["postgres"]
    assert (pg["host"], pg["port"], pg["user"], pg["password"]) == (
        "datamart.example", "6543", "loader", "other")


def test_an_empty_value_in_the_section_is_inherited_not_used(monkeypatch):
    _use(monkeypatch, SHARED + "\n[postgres_datamart]\nhost =\nuser =   \n")
    pg = ingestion.datamart_config()["postgres"]
    assert (pg["host"], pg["user"]) == ("shared.example", "pipeline")


def test_the_section_cannot_change_the_database(monkeypatch):
    _use(monkeypatch, SHARED + "\n[postgres_datamart]\nhost = datamart.example\ndatabase = vdl\n")
    assert ingestion.datamart_config()["postgres"]["database"] == "gt_datamart"


def test_the_other_sections_and_the_file_itself_are_left_alone(monkeypatch):
    _use(monkeypatch, SHARED + "\n[postgres_datamart]\nhost = datamart.example\n\n[aws]\nregion = us-east-1\n")
    config = ingestion.datamart_config()
    assert config["aws"]["region"] == "us-east-1"
    # the parsed file still says what the operator wrote
    assert ingestion.get_configuration()["postgres"]["host"] == "shared.example"
    assert ingestion.get_configuration()["postgres"]["database"] == "vdl"
