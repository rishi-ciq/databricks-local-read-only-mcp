"""Tests for the --list-warehouses and --pick-warehouse CLI modes."""

from __future__ import annotations

from pathlib import Path

import pytest

from databricks_mcp import server


@pytest.fixture
def yaml_path(tmp_path: Path) -> Path:
    p = tmp_path / "cfg.yaml"
    p.write_text(
        """
default_profile: beta
profiles:
  beta:
    host: https://x.cloud.databricks.com
    auth:
      method: token
      token_env: BETA_TOKEN
"""
    )
    return p


@pytest.fixture
def fake_warehouses(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    data = [
        {"id": "w-stopped", "name": "alpha_wh", "state": "STOPPED", "warehouse_type": "PRO"},
        {"id": "w-run-1", "name": "beta_wh", "state": "RUNNING", "warehouse_type": "PRO"},
        {"id": "w-run-2", "name": "Aardvark", "state": "RUNNING", "warehouse_type": "PRO"},
    ]
    monkeypatch.setattr(server, "list_warehouses", lambda host, auth: data)
    return data


def test_list_warehouses_mode(
    yaml_path: Path,
    fake_warehouses: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BETA_TOKEN", "tok")
    monkeypatch.setattr(
        "sys.argv",
        ["databricks-readonly-mcp", "--config", str(yaml_path), "--list-warehouses"],
    )
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 0

    err = capsys.readouterr().err
    # RUNNING comes before STOPPED; within RUNNING, alphabetical (case-insensitive).
    a = err.index("Aardvark")
    b = err.index("beta_wh")
    s = err.index("alpha_wh")
    assert a < b < s, f"expected RUNNING-then-STOPPED ordering; got err=\n{err}"


def test_pick_warehouse_requires_tty(
    yaml_path: Path,
    fake_warehouses: list[dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When stdin is not a TTY (e.g. running under pytest), pick-warehouse exits."""
    monkeypatch.setenv("BETA_TOKEN", "tok")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(
        "sys.argv",
        ["databricks-readonly-mcp", "--config", str(yaml_path), "--pick-warehouse"],
    )
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 2


def test_pick_warehouse_interactive(
    yaml_path: Path,
    fake_warehouses: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With a faked TTY and pre-supplied input, prints the YAML snippet."""
    monkeypatch.setenv("BETA_TOKEN", "tok")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_args: "2")  # pick #2 in the sorted list
    monkeypatch.setattr(
        "sys.argv",
        ["databricks-readonly-mcp", "--config", str(yaml_path), "--pick-warehouse"],
    )

    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 0

    captured = capsys.readouterr()
    # The snippet goes to stdout.
    assert "warehouse_id: w-run-1" in captured.out or "warehouse_id: w-run-2" in captured.out
    assert "config.yaml" in captured.out