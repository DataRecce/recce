import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Skip all tests in this module if mcp is not available
pytest.importorskip("mcp")

from recce.core import RecceContext  # noqa: E402
from recce.mcp_server import RecceMCPServer, run_mcp_server  # noqa: E402
from recce.models.types import Check, LineageDiff, RunStatus, RunType  # noqa: E402
from recce.server import RecceServerMode  # noqa: E402
from recce.tasks.histogram import HistogramDiffTask  # noqa: E402
from recce.tasks.profile import ProfileDiffTask  # noqa: E402
from recce.tasks.query import QueryDiffTask, QueryTask  # noqa: E402
from recce.tasks.rowcount import RowCountDiffTask  # noqa: E402
from recce.tasks.top_k import TopKDiffTask  # noqa: E402
from recce.tasks.valuediff import ValueDiffDetailTask, ValueDiffTask  # noqa: E402
from tests.mcp_compat import (  # noqa: E402
    input_schema,
    invoke_call_tool,
    invoke_list_tools,
)


@pytest.fixture
def mcp_server():
    """Fixture to create a RecceMCPServer instance for testing"""
    mock_context = MagicMock(spec=RecceContext)
    return RecceMCPServer(mock_context), mock_context


def _schema_result(
    coverage_status=None,
    data=None,
    *,
    unchecked_nodes=None,
    unchecked_node_count=None,
    coverage_more=False,
    frame_more=False,
    total_row_count=0,
):
    result = {
        "columns": [
            {"key": "node_id", "name": "node_id", "type": "text"},
            {"key": "column", "name": "column", "type": "text"},
            {"key": "change_status", "name": "change_status", "type": "text"},
        ],
        "data": [] if data is None else data,
        "limit": 100,
        "more": frame_more,
        "total_row_count": total_row_count,
    }
    if coverage_status is not None:
        if unchecked_nodes is None:
            unchecked_nodes = ["model.project.unchecked"] if coverage_status == "partial" else []
        if unchecked_node_count is None:
            unchecked_node_count = len(unchecked_nodes)
        result["schema_coverage"] = {
            "status": coverage_status,
            "unchecked_nodes": unchecked_nodes,
            "unchecked_node_count": unchecked_node_count,
            "more": coverage_more,
        }
    return result


class TestRecceMCPServer:
    """Test cases for the RecceMCPServer class"""

    def test_server_initialization(self, mcp_server):
        """Test that the MCP server initializes correctly"""
        server, mock_context = mcp_server
        assert server.context == mock_context
        assert server.server is not None
        assert server.server.name == "recce"

    @pytest.mark.asyncio
    async def test_tool_lineage_diff(self, mcp_server):
        """Test the lineage_diff tool"""
        server, mock_context = mcp_server
        # Mock the lineage diff response
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "config": {"materialized": "view"},
                    },
                    "model.project.model_b": {
                        "name": "model_b",
                        "resource_type": "model",
                    },
                },
                "parent_map": {
                    "model.project.model_a": [],
                    "model.project.model_b": ["model.project.model_a"],
                },
            },
            "current": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "config": {"materialized": "view"},
                    },
                    "model.project.model_b": {
                        "name": "model_b",
                        "resource_type": "model",
                    },
                },
                "parent_map": {
                    "model.project.model_a": [],
                    "model.project.model_b": ["model.project.model_a"],
                },
            },
            "diff": {
                "model.project.model_a": {"change_status": "modified"},
            },
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = {
            "model.project.model_a",
            "model.project.model_b",
        }

        # Execute the method
        result = await server._tool_lineage_diff({})

        # Verify the result structure
        assert "nodes" in result
        assert "edges" in result

        # Verify nodes is a DataFrame dict with columns and data
        nodes = result["nodes"]
        assert "columns" in nodes
        assert "data" in nodes

        # Verify data is a list with 2 rows
        assert isinstance(nodes["data"], list)
        assert len(nodes["data"]) == 2

        # Verify edges is a DataFrame dict with columns and data
        edges = result["edges"]
        assert "columns" in edges
        assert "data" in edges
        assert isinstance(edges["data"], list)
        # Verify edges contains the parent-child relationship (model_a -> model_b)
        assert len(edges["data"]) == 1

        mock_context.get_lineage_diff.assert_called_once()
        mock_context.adapter.select_nodes.assert_called()

    @pytest.mark.asyncio
    async def test_tool_lineage_diff_view_all_truncates(self, mcp_server, monkeypatch):
        """DRC-3758: view_mode='all' caps node count, keeping changed + impacted first."""
        monkeypatch.setattr("recce.mcp_server.VIEW_ALL_MAX_NODES", 2)

        server, mock_context = mcp_server
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "current": {
                "nodes": {
                    "model.p.a": {"name": "a", "resource_type": "model"},
                    "model.p.b": {"name": "b", "resource_type": "model"},
                    "model.p.c": {"name": "c", "resource_type": "model"},
                },
                "parent_map": {"model.p.a": [], "model.p.b": [], "model.p.c": []},
            },
            "diff": {"model.p.a": {"change_status": "modified"}},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        # First call selects all nodes (view_mode="all"); second call returns impacted.
        mock_context.adapter.select_nodes.side_effect = [
            {"model.p.a", "model.p.b", "model.p.c"},
            {"model.p.b"},
        ]

        result = await server._tool_lineage_diff({"view_mode": "all"})

        # Truncated to the cap, with provenance markers
        assert result["truncated"] is True
        assert result["total_nodes"] == 3
        assert result["returned_nodes"] == 2

        # The changed (a) and impacted (b) nodes are kept; the unrelated node (c) is dropped
        kept_ids = {row[1] for row in result["nodes"]["data"]}
        assert kept_ids == {"model.p.a", "model.p.b"}

    @pytest.mark.asyncio
    async def test_tool_lineage_diff_changed_models_not_truncated(self, mcp_server, monkeypatch):
        """DRC-3758: the cap applies only to view_mode='all', never changed_models."""
        monkeypatch.setattr("recce.mcp_server.VIEW_ALL_MAX_NODES", 1)

        server, mock_context = mcp_server
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "current": {
                "nodes": {
                    "model.p.a": {"name": "a", "resource_type": "model"},
                    "model.p.b": {"name": "b", "resource_type": "model"},
                },
                "parent_map": {"model.p.a": [], "model.p.b": []},
            },
            "diff": {},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.side_effect = [
            {"model.p.a", "model.p.b"},
            set(),
        ]

        result = await server._tool_lineage_diff({"view_mode": "changed_models"})

        # No truncation markers even though count (2) exceeds the patched cap (1)
        assert "truncated" not in result
        assert len(result["nodes"]["data"]) == 2

    @pytest.mark.asyncio
    async def test_tool_schema_diff(self, mcp_server):
        """Test the schema_diff tool"""
        server, mock_context = mcp_server
        # Mock the lineage diff response with schema information
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "catalog_status": "covered",
                        "columns": {
                            "id": {"name": "id", "type": "integer"},
                            "name": {"name": "name", "type": "text"},
                        },
                    },
                },
            },
            "current": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "catalog_status": "covered",
                        "columns": {
                            "id": {"name": "id", "type": "integer"},
                            "name": {"name": "name", "type": "text"},
                            "age": {"name": "age", "type": "integer"},
                        },
                    },
                },
            },
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = {"model.project.model_a"}

        # Execute the method
        result = await server._tool_schema_diff({})

        # Verify the result is a DataFrame dict with columns and data
        assert "columns" in result
        assert "data" in result
        assert "limit" in result
        assert "more" in result

        # Verify limit and more fields
        assert result["limit"] == 100
        assert isinstance(result["more"], bool)
        assert isinstance(result["data"], list)
        # Verify the data contains the added column
        assert len(result["data"]) > 0

        mock_context.get_lineage_diff.assert_called_once()

    @pytest.mark.asyncio
    async def test_tool_schema_diff_does_not_report_an_unbuilt_model_as_removed(self, mcp_server):
        """A model the run did not rebuild must not read as a column drop.

        `_build_lineage` marks exact catalog membership with `catalog_status`.
        Retained columns can still be present after state merging, so column-map
        truthiness must not overrule an unchecked evidence marker and turn "we
        never looked" into "columns were dropped".
        """
        server, mock_context = mcp_server

        def node(name, *, columns=None):
            n = {
                "id": f"model.project.{name}",
                "name": name,
                "resource_type": "model",
                "package_name": "project",
                "schema": "analytics",
                "config": {"materialized": "view"},
                "checksum": {"name": "sha256", "checksum": "abc"},
                "raw_code": "select 1",
            }
            if columns is not None:
                n["columns"] = {c: {"name": c, "type": "text"} for c in columns}
            return n

        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {
                "nodes": {
                    "model.project.not_rebuilt": node("not_rebuilt", columns=["a", "b", "c"]),
                    "model.project.rebuilt": node("rebuilt", columns=["kept", "dropped"]),
                },
            },
            "current": {
                "nodes": {
                    # Absent from this run's catalog, so the builder never set
                    # the status to covered. Retained columns are deliberately
                    # present to prove exact catalog membership, rather than a
                    # truthiness check, decides whether comparison is safe.
                    "model.project.not_rebuilt": {
                        **node("not_rebuilt", columns=["a"]),
                        "catalog_status": "unchecked",
                    },
                    "model.project.rebuilt": node("rebuilt", columns=["kept"]),
                },
            },
        }
        for side in ("base", "current"):
            for node_data in mock_lineage_diff.model_dump.return_value[side]["nodes"].values():
                node_data.setdefault("catalog_status", "covered")
        mock_context.get_lineage_diff.return_value = mock_lineage_diff

        result = await server._tool_schema_diff({})

        removed = [row for row in result["data"] if row[2] == "removed"]

        assert not [
            row for row in removed if row[0] == "model.project.not_rebuilt"
        ], "columns of a model that was not rebuilt were reported as removed"
        # A real drop on a model that WAS rebuilt still reports, so the guard
        # cannot be satisfied by suppressing everything.
        assert ["model.project.rebuilt", "dropped", "removed"] in result["data"]

        # A reduced `data` has to stay distinguishable from a verified zero,
        # otherwise the false positive is traded for a false negative.
        coverage = result["schema_coverage"]
        assert coverage["status"] == "partial"
        assert "model.project.not_rebuilt" in coverage["unchecked_nodes"]
        assert coverage["unchecked_node_count"] == 1

    @pytest.mark.asyncio
    async def test_tool_schema_diff_reports_a_dropped_model_as_removed_columns(self, mcp_server):
        """AC5: a model present on only one manifest side is a real removal.

        It carries no two-sided column comparison, so it is neither `checked`
        nor `unchecked` — and if the tool reports only checked nodes, the agent
        is handed `data: []` with `status: "complete"`, an affirmative "no
        schema changes" for a model that was dropped.
        """
        server, mock_context = mcp_server
        mock_context.adapter.select_nodes.return_value = {
            "model.project.dropped",
            "model.project.kept",
        }

        def node(name, columns):
            return {
                "name": name,
                "resource_type": "model",
                "config": {"materialized": "table"},
                "catalog_status": "covered",
                "columns": {c: {"name": c, "type": "text"} for c in columns},
            }

        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {
                "nodes": {
                    "model.project.dropped": node("dropped", ["id", "gone"]),
                    "model.project.kept": node("kept", ["id"]),
                },
            },
            "current": {
                "nodes": {
                    "model.project.kept": node("kept", ["id"]),
                },
            },
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff

        result = await server._tool_schema_diff({"select": "state:modified"})

        assert ["model.project.dropped", "id", "removed"] in result["data"]
        assert ["model.project.dropped", "gone", "removed"] in result["data"]

        # The removal is verified structural evidence, not an unchecked node:
        # coverage stays complete and the dropped model is not listed as a gap.
        coverage = result["schema_coverage"]
        assert coverage["status"] == "complete"
        assert coverage["unchecked_nodes"] == []

    @pytest.mark.asyncio
    async def test_tool_schema_diff_coverage_ignores_nodes_the_catalog_never_describes(self, mcp_server):
        """A node dbt never catalogues is not a coverage gap.

        `catalog.json` describes warehouse relations. Exposures, metrics and
        semantic models are not relations — the dbt adapter builds them with no
        `columns` key at all — and an ephemeral model is inlined as a CTE, so it
        is excluded from the catalog too. Counting them as unchecked would pin
        `status` to "partial" on any project that owns one, so a genuinely clean
        schema_diff could never be reported as verified, and the capped
        `unchecked_nodes` list would fill with nodes that were never comparable.
        """
        server, mock_context = mcp_server

        both_sides = {
            "model.project.clean": {
                "id": "model.project.clean",
                "name": "clean",
                "resource_type": "model",
                "config": {"materialized": "table"},
                "catalog_status": "covered",
                "columns": {"id": {"name": "id", "type": "text"}},
            },
            "exposure.project.dash": {
                "id": "exposure.project.dash",
                "name": "dash",
                "resource_type": "exposure",
                "config": {},
                "catalog_status": "not_applicable",
            },
            "metric.project.revenue": {
                "id": "metric.project.revenue",
                "name": "revenue",
                "resource_type": "metric",
                "config": {},
                "catalog_status": "not_applicable",
            },
            "semantic_model.project.orders_sm": {
                "id": "semantic_model.project.orders_sm",
                "name": "orders_sm",
                "resource_type": "semantic_model",
                "config": {},
                "catalog_status": "not_applicable",
            },
            "model.project.inlined": {
                "id": "model.project.inlined",
                "name": "inlined",
                "resource_type": "model",
                "config": {"materialized": "ephemeral"},
                "catalog_status": "not_applicable",
            },
        }

        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": both_sides},
            "current": {"nodes": both_sides},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff

        result = await server._tool_schema_diff({})

        assert result["data"] == []
        coverage = result["schema_coverage"]
        assert coverage["unchecked_nodes"] == []
        assert coverage["unchecked_node_count"] == 0
        assert coverage["status"] == "complete", "a clean project was reported as only partially checked"

    @pytest.mark.asyncio
    async def test_tool_schema_diff_coverage_truncates_at_the_node_limit(self, mcp_server):
        """Past the cap, `unchecked_nodes` truncates and `more` says so.

        The full count still reports, so a consumer can tell a truncated list
        from an exhaustive one.
        """
        server, mock_context = mcp_server

        unchecked_node_limit = 50
        node_ids = [f"model.project.m{i:03d}" for i in range(unchecked_node_limit + 5)]

        def node(node_id, *, catalogued):
            n = {
                "id": node_id,
                "name": node_id.rsplit(".", 1)[-1],
                "resource_type": "model",
                "config": {"materialized": "table"},
                "catalog_status": "covered" if catalogued else "unchecked",
            }
            if catalogued:
                n["columns"] = {"id": {"name": "id", "type": "text"}}
            return n

        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {nid: node(nid, catalogued=True) for nid in node_ids}},
            # Nothing was rebuilt, so no node has a current catalog entry.
            "current": {"nodes": {nid: node(nid, catalogued=False) for nid in node_ids}},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff

        result = await server._tool_schema_diff({})

        coverage = result["schema_coverage"]
        assert coverage["status"] == "partial"
        assert coverage["unchecked_node_count"] == len(node_ids)
        assert len(coverage["unchecked_nodes"]) == unchecked_node_limit
        assert coverage["more"] is True
        # Sorted, so the truncation is a stable prefix rather than dict order.
        assert coverage["unchecked_nodes"] == sorted(node_ids)[:unchecked_node_limit]

    @pytest.mark.asyncio
    async def test_tool_schema_diff_fails_closed_for_stale_selected_id(self, mcp_server):
        server, mock_context = mcp_server
        stale_id = "model.project.misspelled_orders"
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {}},
            "current": {"nodes": {}},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = {stale_id}

        result = await server._tool_schema_diff({"select": "misspelled_orders"})

        assert result["data"] == []
        assert result["schema_coverage"] == {
            "status": "partial",
            "unchecked_nodes": [stale_id],
            "unchecked_node_count": 1,
            "more": False,
        }

    @pytest.mark.asyncio
    async def test_tool_query(self, mcp_server):
        """Test the query tool"""
        server, _ = mcp_server
        # Mock the task execution
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {
            "columns": ["id", "name"],
            "data": [[1, "Alice"], [2, "Bob"]],
        }

        with patch.object(QueryTask, "execute", return_value=mock_result):
            result = await server._tool_query({"sql_template": "SELECT * FROM {{ ref('my_model') }}", "base": False})

        # Verify the result
        assert "columns" in result
        assert "data" in result
        mock_result.model_dump.assert_called_once_with(mode="json")

    @pytest.mark.parametrize(
        ("base", "expected_run_type"),
        [
            pytest.param(True, "query_base", id="base"),
            pytest.param(False, "query", id="current"),
        ],
    )
    @pytest.mark.asyncio
    async def test_tool_query_dispatches_environment_and_forwards_params(
        self,
        mcp_server,
        base,
        expected_run_type,
    ):
        """The base flag selects the run type without entering task params."""
        server, _ = mcp_server
        mock_result = {"columns": ["id"], "data": [[1]]}
        sql_template = "SELECT account_id FROM {{ ref('accounts') }}"

        with patch.object(
            server,
            "_tool_run_backed_local",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as run_backed:
            result = await server._tool_query({"sql_template": sql_template, "base": base})

        assert result == mock_result
        run_backed.assert_awaited_once_with(
            expected_run_type,
            {"sql_template": sql_template},
        )

    @pytest.mark.asyncio
    async def test_tool_query_diff(self, mcp_server):
        """Test the query_diff tool"""
        server, _ = mcp_server
        # Mock the task execution
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {
            "diff": {
                "added": [[3, "Charlie"]],
                "removed": [[1, "Alice"]],
                "modified": [],
            }
        }

        with patch.object(QueryDiffTask, "execute", return_value=mock_result):
            result = await server._tool_query_diff(
                {
                    "sql_template": "SELECT * FROM {{ ref('my_model') }}",
                    "primary_keys": ["id"],
                }
            )

        # Verify the result
        assert "diff" in result
        mock_result.model_dump.assert_called_once_with(mode="json")

    @pytest.mark.asyncio
    async def test_tool_profile_diff(self, mcp_server):
        """Test the profile_diff tool"""
        server, _ = mcp_server
        # Mock the task execution
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {
            "columns": {
                "id": {
                    "base": {"min": 1, "max": 100, "avg": 50.5},
                    "current": {"min": 1, "max": 105, "avg": 53.0},
                }
            }
        }

        with patch.object(ProfileDiffTask, "execute", return_value=mock_result):
            result = await server._tool_profile_diff({"model": "my_model", "columns": ["id"]})

        # Verify the result
        assert "columns" in result
        mock_result.model_dump.assert_called_once_with(mode="json")

    @pytest.mark.asyncio
    async def test_tool_list_checks(self, mcp_server):
        """Test the list_checks tool"""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunType

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.name = "Test Check"
        mock_check.type = RunType.SCHEMA_DIFF
        mock_check.description = "Test description"
        mock_check.params = {"select": "model_a"}
        mock_check.is_checked = True
        mock_check.is_preset = False

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = [mock_check]
        mock_check_dao.status.return_value = {"total": 1, "approved": 1}

        with patch("recce.models.CheckDAO", return_value=mock_check_dao):
            result = await server._tool_list_checks({})

        # Verify the result structure
        assert "checks" in result
        assert "total" in result
        assert "approved" in result
        assert len(result["checks"]) == 1
        assert result["checks"][0]["check_id"] == str(check_id)
        assert result["checks"][0]["name"] == "Test Check"
        assert result["checks"][0]["type"] == "schema_diff"
        assert result["total"] == 1
        assert result["approved"] == 1

    @pytest.mark.asyncio
    async def test_tool_create_check_basic(self, mcp_server):
        """create_check creates a new check and auto-runs it."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import Check, RunStatus, RunType

        check_id = uuid4()
        mock_check = MagicMock(spec=Check)
        mock_check.check_id = check_id

        mock_run = MagicMock()
        mock_run.status = RunStatus.FINISHED
        mock_run.error = None

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []  # No existing checks

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.create_check_without_run", return_value=mock_check) as mock_create,
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))) as mock_submit,
            patch("recce.apis.check_func.export_persistent_state"),
        ):

            result = await server._tool_create_check(
                {
                    "type": "row_count_diff",
                    "params": {"node_names": ["orders"]},
                    "name": "Row Count Diff of orders",
                    "description": "15% increase",
                }
            )

        assert result["check_id"] == str(check_id)
        assert result["created"] is True
        assert result["run_executed"] is True
        assert "run_error" not in result
        mock_create.assert_called_once()
        mock_submit.assert_called_once_with(
            RunType.ROW_COUNT_DIFF,
            params={"node_names": ["orders"]},
            check_id=check_id,
            triggered_by="user",
        )
        # A non-schema check keeps the standing rule: a successful run is a
        # reviewed check. The coverage contract binds schema comparisons only.
        mock_check_dao.update_check_by_id.assert_called_once()
        approve_call = mock_check_dao.update_check_by_id.call_args
        assert approve_call[0][0] == check_id
        assert approve_call[0][1].is_checked is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "expected_checked"),
        [
            ({}, True),
            ({"approve": True}, True),
            ({"approve": False}, False),
        ],
        ids=["default", "approve-true", "approve-false"],
    )
    async def test_tool_create_check_honours_the_callers_approve_gate(self, mcp_server, arguments, expected_checked):
        """The caller's gate must be load-bearing on its own.

        The evidence here is approvable — complete coverage, verified empty
        diff — so `approve` is the only thing standing between the call and an
        approved check. A fixture that is unapprovable anyway would pass with
        the gate deleted.
        """
        server, context = mcp_server
        context.checks = []
        context.runs = []
        context.state_loader = None

        with (
            patch("recce.core.default_context", return_value=context),
            patch.object(server, "_tool_schema_diff", new=AsyncMock(return_value=_schema_result("complete"))),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            await server._tool_create_check(
                {
                    "type": "schema_diff",
                    "params": {"select": "orders"},
                    "name": "Schema Diff of orders",
                    **arguments,
                }
            )

        assert len(context.checks) == 1
        assert context.checks[0].is_checked is expected_checked

    @pytest.mark.asyncio
    async def test_tool_update_check_unapproves_and_persists(self, mcp_server):
        """update_check patches only the given fields and exports the state."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import Check

        check_id = uuid4()
        existing = MagicMock(spec=Check)
        existing.check_id = check_id
        existing.is_checked = False

        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = existing
        mock_check_dao.update_check_by_id.return_value = existing

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.export_persistent_state") as mock_export,
        ):
            result = await server._tool_update_check(
                {"check_id": str(check_id), "is_checked": False, "description": "still open"}
            )

        patch_in = mock_check_dao.update_check_by_id.call_args[0][1]
        assert patch_in.is_checked is False
        assert patch_in.description == "still open"
        assert patch_in.name is None
        assert result == {
            "check_id": str(check_id),
            "updated": ["description", "is_checked"],
            "is_checked": False,
        }
        mock_export.assert_called_once()

    @pytest.mark.asyncio
    async def test_tool_update_check_unknown_check_id(self, mcp_server):
        """update_check raises when the check does not exist."""
        server, _ = mcp_server

        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = None

        with patch("recce.models.CheckDAO", return_value=mock_check_dao):
            with pytest.raises(ValueError, match="not found"):
                await server._tool_update_check({"check_id": "missing", "is_checked": True})

        mock_check_dao.update_check_by_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_delete_check_removes_and_persists(self, mcp_server):
        server, _ = mcp_server

        mock_check_dao = MagicMock()
        mock_check_dao.delete.return_value = True

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.export_persistent_state") as mock_export,
        ):
            result = await server._tool_delete_check({"check_id": "check-1"})

        mock_check_dao.delete.assert_called_once_with("check-1")
        mock_export.assert_called_once()
        assert result == {"check_id": "check-1", "deleted": True}

    @pytest.mark.asyncio
    async def test_tool_delete_check_unknown_check_id(self, mcp_server):
        server, _ = mcp_server

        mock_check_dao = MagicMock()
        mock_check_dao.delete.return_value = False

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.export_persistent_state") as mock_export,
        ):
            with pytest.raises(ValueError, match="not found"):
                await server._tool_delete_check({"check_id": "missing"})

        mock_export.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_check_is_listed_only_in_server_mode(self):
        server_tools = await invoke_list_tools(RecceMCPServer(MagicMock(spec=RecceContext)))
        preview = RecceMCPServer(MagicMock(spec=RecceContext), mode=RecceServerMode.preview)
        preview_tools = await invoke_list_tools(preview)

        result = await TestCallToolHandler._invoke_call_tool(preview, "delete_check", {"check_id": "check-1"})

        assert "delete_check" in {t.name for t in server_tools}
        assert "delete_check" not in {t.name for t in preview_tools}
        assert result.isError is True

    @pytest.mark.asyncio
    async def test_tool_create_check_idempotent_update(self, mcp_server):
        """create_check with same (type, params) updates instead of creating."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunStatus, RunType

        check_id = uuid4()
        existing_check = MagicMock()
        existing_check.check_id = check_id
        existing_check.type = RunType.ROW_COUNT_DIFF
        existing_check.params = {"node_names": ["orders"]}
        existing_check.is_checked = True  # Already approved

        mock_run = MagicMock()
        mock_run.status = RunStatus.FINISHED
        mock_run.error = None

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = [existing_check]

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_create_check(
                {
                    "type": "row_count_diff",
                    "params": {"node_names": ["orders"]},
                    "name": "Updated name",
                    "description": "Updated description",
                }
            )

        assert result["check_id"] == str(check_id)
        assert result["created"] is False
        # Two calls: (1) name/desc update, (2) auto-approve after successful run
        assert mock_check_dao.update_check_by_id.call_count == 2
        first_call = mock_check_dao.update_check_by_id.call_args_list[0]
        assert first_call[0][0] == check_id
        patch_in = first_call[0][1]
        assert patch_in.name == "Updated name"
        assert patch_in.description == "Updated description"
        # Second call: auto-approve (is_checked=True) after a non-schema run
        # succeeded. Only schema comparisons owe complete coverage.
        second_call = mock_check_dao.update_check_by_id.call_args_list[1]
        assert second_call[0][0] == check_id
        assert second_call[0][1].is_checked is True

    @pytest.mark.asyncio
    async def test_tool_create_check_metadata_run_for_schema_diff(self, mcp_server):
        """create_check with schema_diff creates a metadata run (no submit_run)."""
        server, mock_context = mcp_server
        from uuid import uuid4

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []

        # Mock lineage diff for schema_diff tool
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {}, "parent_map": {}},
            "current": {"nodes": {}, "parent_map": {}},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = set()

        # Mock RunDAO to avoid default_context() call in _create_metadata_run
        mock_run_dao = MagicMock()

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.create_check_without_run", return_value=mock_check),
            patch("recce.apis.run_func.submit_run") as mock_submit,
            patch("recce.apis.check_func.export_persistent_state"),
            patch("recce.models.RunDAO", return_value=mock_run_dao),
        ):
            result = await server._tool_create_check(
                {
                    "type": "schema_diff",
                    "params": {"node_id": "model.proj.customers"},
                    "name": "Schema Diff of customers",
                }
            )

        assert result["run_executed"] is True
        mock_submit.assert_not_called()
        # Verify a metadata run was created via RunDAO
        mock_run_dao.create.assert_called_once()
        # Approval behavior is covered against real check state below.

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("schema_result", "expected_checked"),
        [
            (_schema_result("partial"), False),
            (_schema_result("unknown"), False),
            (_schema_result(), False),
            (_schema_result("complete", [["model.project.orders", "customer_id", "added"]]), False),
            ({**_schema_result("complete"), "schema_coverage": {"status": "complete"}}, False),
            (
                _schema_result(
                    "complete",
                    unchecked_nodes=["model.project.orders"],
                    unchecked_node_count=1,
                ),
                False,
            ),
            (_schema_result("complete", coverage_more=True), False),
            (_schema_result("complete", total_row_count=1), False),
            ({"data": [], "schema_coverage": _schema_result("complete")["schema_coverage"]}, False),
            (_schema_result("complete"), True),
        ],
    )
    async def test_tool_create_schema_check_approves_only_complete_empty_results(
        self,
        mcp_server,
        schema_result,
        expected_checked,
    ):
        server, context = mcp_server
        context.checks = []
        context.runs = []
        context.state_loader = None

        with (
            patch("recce.core.default_context", return_value=context),
            patch.object(server, "_tool_schema_diff", new=AsyncMock(return_value=schema_result)),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            await server._tool_create_check(
                {
                    "type": "schema_diff",
                    "params": {"select": "orders"},
                    "name": "Schema Diff of orders",
                }
            )

        assert len(context.checks) == 1
        assert context.checks[0].is_checked is expected_checked

    @pytest.mark.asyncio
    async def test_tool_create_check_run_failure(self, mcp_server):
        """create_check returns run_error when the auto-run fails."""
        server, _ = mcp_server
        from recce.models.types import RunStatus

        mock_check = MagicMock()
        mock_check.check_id = MagicMock()

        mock_run = MagicMock()
        mock_run.status = RunStatus.FAILED
        mock_run.error = "Table not found: orders"

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.create_check_without_run", return_value=mock_check),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_create_check(
                {
                    "type": "row_count_diff",
                    "params": {"node_names": ["orders"]},
                    "name": "Row Count Diff of orders",
                }
            )

        assert result["run_executed"] is False
        assert result["run_error"] == "Table not found: orders"
        mock_check_dao.update_check_by_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_create_check_idempotent_update_with_run_failure(self, mcp_server):
        """Idempotent update path also reports run_error when re-run fails."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunStatus, RunType

        check_id = uuid4()
        existing_check = MagicMock()
        existing_check.check_id = check_id
        existing_check.type = RunType.ROW_COUNT_DIFF
        existing_check.params = {"node_names": ["orders"]}

        mock_run = MagicMock()
        mock_run.status = RunStatus.FAILED
        mock_run.error = "Permission denied"

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = [existing_check]

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_create_check(
                {
                    "type": "row_count_diff",
                    "params": {"node_names": ["orders"]},
                    "name": "Updated name",
                }
            )

        assert result["created"] is False
        assert result["run_executed"] is False
        assert result["run_error"] == "Permission denied"
        assert all(
            update_call.args[1].is_checked is not True
            for update_call in mock_check_dao.update_check_by_id.call_args_list
        )

    @pytest.mark.asyncio
    async def test_tool_run_check_row_count_diff(self, mcp_server):
        """Test running a row_count_diff check"""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunType

        check_id = uuid4()
        run_id = uuid4()

        # Create mock check with row_count_diff type
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.name = "Row Count Check"
        mock_check.type = RunType.ROW_COUNT_DIFF
        mock_check.params = {"node_names": ["model_a"]}

        # Create a successful run without schema evidence; it must not approve.
        from recce.models.types import RunStatus

        mock_run = MagicMock()
        mock_run.run_id = run_id
        mock_run.type = RunType.ROW_COUNT_DIFF
        mock_run.status = RunStatus.FINISHED
        mock_run.result = {"results": [{"node_id": "model.project.model_a", "base": 100, "current": 105, "diff": 5}]}
        mock_run.error = None
        mock_run.check_id = check_id
        mock_run.model_dump.return_value = {
            "run_id": str(run_id),
            "check_id": str(check_id),
            "type": "row_count_diff",
            "result": mock_run.result,
            "error": None,
        }

        # Mock CheckDAO and submit_run
        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.run_func.submit_run") as mock_submit_run,
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            mock_submit_run.return_value = (mock_run, asyncio.sleep(0))
            result = await server._tool_run_check({"check_id": str(check_id)})

        # Verify the result
        assert "run_id" in result
        assert result["run_id"] == str(run_id)
        assert "type" in result
        assert result["type"] == "row_count_diff"
        assert "check_id" in result
        assert result["check_id"] == str(check_id)

        # Regression: a successful task-branch run must auto-approve. If this
        # fails, the auto-approve gate has been widened to non-schema types and
        # preset checks will silently stay Unapproved.
        from recce.apis.check_api import PatchCheckIn

        mock_check_dao.update_check_by_id.assert_called_once_with(str(check_id), PatchCheckIn(is_checked=True))

    @pytest.mark.asyncio
    async def test_tool_run_check_with_lineage_diff(self, mcp_server):
        """Test running a lineage_diff check delegates to _tool_lineage_diff"""
        server, mock_context = mcp_server
        from uuid import uuid4

        from recce.models.types import LineageDiff, RunType

        check_id = uuid4()

        # Create mock check with lineage_diff type
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.name = "Lineage Check"
        mock_check.type = RunType.LINEAGE_DIFF
        mock_check.params = {"select": "model_a"}

        # Mock lineage diff response
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {}, "parent_map": {}},
            "current": {"nodes": {}, "parent_map": {}},
            "diff": {},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = set()

        # Mock CheckDAO and RunDAO (for _create_metadata_run)
        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check
        mock_run_dao = MagicMock()

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.models.RunDAO", return_value=mock_run_dao),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_run_check({"check_id": str(check_id)})

        # Result is now a Run.model_dump() dict (not raw lineage_diff result)
        assert "type" in result
        assert "check_id" in result
        # Verify a metadata run was persisted
        mock_run_dao.create.assert_called_once()
        # Regression: metadata-branch (lineage_diff) success must auto-approve.
        # A lineage result makes no schema-coverage claim, so it is judged on
        # the standing rule that an empty result IS evidence of zero changes.
        from recce.apis.check_api import PatchCheckIn

        mock_check_dao.update_check_by_id.assert_called_once_with(str(check_id), PatchCheckIn(is_checked=True))

    @pytest.mark.asyncio
    async def test_tool_run_check_with_schema_diff(self, mcp_server):
        """Test running a schema_diff check delegates to _tool_schema_diff.

        The selector here matches no nodes, which is the vacuous case: the run
        succeeds and the frame is empty because there was nothing to compare.
        That is absence of evidence, so the check must NOT be auto-approved.
        """
        server, mock_context = mcp_server
        from uuid import uuid4

        from recce.models.types import LineageDiff, RunType

        check_id = uuid4()

        # Create mock check with schema_diff type
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.name = "Schema Check"
        mock_check.type = RunType.SCHEMA_DIFF
        mock_check.params = {"select": "model_a"}

        # Mock lineage diff response
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {}, "parent_map": {}},
            "current": {"nodes": {}, "parent_map": {}},
            "diff": {},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = set()

        # Mock CheckDAO and RunDAO (for _create_metadata_run)
        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check
        mock_run_dao = MagicMock()

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.models.RunDAO", return_value=mock_run_dao),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_run_check({"check_id": str(check_id)})

        # Result is now a Run.model_dump() dict (not raw schema_diff result)
        assert "type" in result
        assert "check_id" in result
        # Verify a metadata run was persisted
        mock_run_dao.create.assert_called_once()
        # An empty diff over an empty selection is not approval evidence.
        mock_check_dao.update_check_by_id.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("schema_result", "expected_checked"),
        [
            (_schema_result("partial"), False),
            (_schema_result("unknown"), False),
            (_schema_result(), False),
            (_schema_result("complete", [["model.project.orders", "customer_id", "added"]]), False),
            ({**_schema_result("complete"), "schema_coverage": {"status": "complete"}}, False),
            (
                _schema_result(
                    "complete",
                    unchecked_nodes=["model.project.orders"],
                    unchecked_node_count=1,
                ),
                False,
            ),
            (_schema_result("complete", coverage_more=True), False),
            (_schema_result("complete", total_row_count=1), False),
            ({"data": [], "schema_coverage": _schema_result("complete")["schema_coverage"]}, False),
            (_schema_result("complete"), True),
        ],
    )
    async def test_tool_run_schema_check_approves_only_complete_empty_results(
        self,
        mcp_server,
        schema_result,
        expected_checked,
    ):
        server, context = mcp_server
        check = Check(name="Schema Check", type=RunType.SCHEMA_DIFF, params={"select": "orders"})
        context.checks = [check]
        context.runs = []
        context.state_loader = None

        with (
            patch("recce.core.default_context", return_value=context),
            patch.object(server, "_tool_schema_diff", new=AsyncMock(return_value=schema_result)),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            await server._tool_run_check({"check_id": str(check.check_id)})

        assert check.is_checked is expected_checked

    @pytest.mark.asyncio
    async def test_tool_run_check_persists_successful_unapproved_run(self, mcp_server):
        server, context = mcp_server
        check = Check(name="Partial Schema Check", type=RunType.SCHEMA_DIFF, params={"select": "orders"})
        context.checks = [check]
        context.runs = []
        context.state_loader = None

        with (
            patch("recce.core.default_context", return_value=context),
            patch.object(server, "_tool_schema_diff", new=AsyncMock(return_value=_schema_result("partial"))),
            patch("recce.apis.check_func.export_persistent_state") as mock_export,
        ):
            result = await server._tool_run_check({"check_id": str(check.check_id)})

        assert check.is_checked is False
        assert len(context.runs) == 1
        mock_export.assert_called_once_with()
        # The agent calling the tool must be able to tell the answer is
        # incomplete. Approving-side state is not enough: without coverage in
        # the returned payload, an empty frame reads as "no schema changes".
        assert result["result"]["schema_coverage"] == {
            "status": "partial",
            "unchecked_nodes": ["model.project.unchecked"],
            "unchecked_node_count": 1,
            "more": False,
        }

    @pytest.mark.asyncio
    async def test_tool_run_check_reports_a_real_producers_coverage_and_row_count(self, mcp_server):
        """The producer -> gate contract, with no mocked schema_diff.

        Both approval suites hand the gate a hand-built dict, and the one
        real-producer test selects zero nodes — so nothing pins what
        _tool_schema_diff actually computes for a covered, unchanged project.
        total_row_count is the load-bearing assertion: if it counted compared
        nodes instead of changes, no clean schema check could ever approve.
        """
        server, context = mcp_server
        check = Check(name="Schema Check", type=RunType.SCHEMA_DIFF, params={})
        context.checks = [check]
        context.runs = []
        context.state_loader = None

        def node(name, columns):
            return {
                "name": name,
                "resource_type": "model",
                "config": {"materialized": "table"},
                "catalog_status": "covered",
                "columns": {c: {"name": c, "type": "text"} for c in columns},
            }

        nodes = {
            "model.project.orders": node("orders", ["id", "amount"]),
            "model.project.customers": node("customers", ["id"]),
        }
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": nodes},
            "current": {"nodes": nodes},
        }
        context.get_lineage_diff.return_value = mock_lineage_diff

        with (
            patch("recce.core.default_context", return_value=context),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_run_check({"check_id": str(check.check_id)})

        assert result["result"]["schema_coverage"]["status"] == "complete"
        assert result["result"]["total_row_count"] == 0
        assert result["result"]["data"] == []
        assert check.is_checked is True

    @pytest.mark.asyncio
    async def test_tool_run_check_keeps_a_covered_removal_and_withholds_approval(self, mcp_server):
        """The mirror half: the same real producer, one genuinely dropped
        column. Complete coverage is necessary for approval, never sufficient."""
        server, context = mcp_server
        check = Check(name="Schema Check", type=RunType.SCHEMA_DIFF, params={})
        context.checks = [check]
        context.runs = []
        context.state_loader = None

        def node(name, columns):
            return {
                "name": name,
                "resource_type": "model",
                "config": {"materialized": "table"},
                "catalog_status": "covered",
                "columns": {c: {"name": c, "type": "text"} for c in columns},
            }

        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {"model.project.orders": node("orders", ["id", "amount"])}},
            "current": {"nodes": {"model.project.orders": node("orders", ["id"])}},
        }
        context.get_lineage_diff.return_value = mock_lineage_diff

        with (
            patch("recce.core.default_context", return_value=context),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_run_check({"check_id": str(check.check_id)})

        assert ["model.project.orders", "amount", "removed"] in result["result"]["data"]
        assert result["result"]["total_row_count"] == 1
        assert result["result"]["schema_coverage"]["status"] == "complete"
        assert check.is_checked is False

    @pytest.mark.asyncio
    async def test_tool_run_check_metadata_branch_recce_exception_no_auto_approve(self, mcp_server):
        """Negative-path coverage: when _tool_lineage_diff raises RecceException,
        control jumps to `raise ValueError(str(e))` and update_check_by_id MUST
        NOT be called. Without this guard, a future regression that moves
        auto-approve before the result computation would silently pass."""
        server, mock_context = mcp_server
        from uuid import uuid4

        from recce.exceptions import RecceException
        from recce.models.types import RunType

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.name = "Lineage Check"
        mock_check.type = RunType.LINEAGE_DIFF
        mock_check.params = {"select": "model_a"}

        # Force _tool_lineage_diff to raise — get_lineage_diff is the path it
        # delegates through, raising RecceException simulates an upstream failure.
        mock_context.get_lineage_diff.side_effect = RecceException("simulated lineage failure")

        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.export_persistent_state") as mock_export,
        ):
            with pytest.raises(ValueError, match="simulated lineage failure"):
                await server._tool_run_check({"check_id": str(check_id)})

        # Auto-approve must NOT fire on the failure path
        mock_check_dao.update_check_by_id.assert_not_called()
        # Persistence must NOT fire when run did not succeed
        mock_export.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_value_diff(self, mcp_server):
        """Test the value_diff tool"""
        server, _ = mcp_server
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {
            "summary": {"total": 100, "added": 5, "removed": 2},
            "data": {"columns": ["column", "matched", "matched_p"], "data": [["id", 93, 93.0]]},
        }

        with patch.object(ValueDiffTask, "execute", return_value=mock_result):
            result = await server._tool_value_diff({"model": "my_model", "primary_key": "id"})

        assert "summary" in result
        assert "data" in result
        mock_result.model_dump.assert_called_once_with(mode="json")

    @pytest.mark.asyncio
    async def test_tool_value_diff_detail(self, mcp_server):
        """Test the value_diff_detail tool"""
        server, _ = mcp_server
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {
            "columns": ["id", "name__base", "name__curr"],
            "data": [[1, "Alice", "Alicia"]],
        }

        with patch.object(ValueDiffDetailTask, "execute", return_value=mock_result):
            result = await server._tool_value_diff_detail({"model": "my_model", "primary_key": "id"})

        assert "columns" in result
        assert "data" in result
        mock_result.model_dump.assert_called_once_with(mode="json")

    @pytest.mark.asyncio
    async def test_tool_top_k_diff(self, mcp_server):
        """Test the top_k_diff tool"""
        server, _ = mcp_server
        mock_result = {
            "base": {"values": ["a", "b"], "counts": [10, 5], "valids": 15, "total": 15},
            "current": {"values": ["a", "b", "c"], "counts": [10, 5, 3], "valids": 18, "total": 18},
        }

        with patch.object(TopKDiffTask, "execute", return_value=mock_result):
            result = await server._tool_top_k_diff({"model": "my_model", "column_name": "status"})

        assert "base" in result
        assert "current" in result

    @pytest.mark.asyncio
    async def test_tool_histogram_diff(self, mcp_server):
        """Test the histogram_diff tool with auto-detected column type"""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"my_model": "model.project.my_model"}
        mock_context.get_model.return_value = {
            "columns": {"age": {"name": "age", "type": "INTEGER"}},
        }

        mock_result = {
            "base": {"counts": [5, 10], "total": 15},
            "current": {"counts": [5, 12], "total": 17},
            "min": 0,
            "max": 100,
            "bin_edges": [0, 50, 100],
            "labels": ["0-50", "50-100"],
        }

        with patch.object(HistogramDiffTask, "execute", return_value=mock_result):
            result = await server._tool_histogram_diff({"model": "my_model", "column_name": "age"})

        assert "base" in result
        assert "current" in result
        mock_context.get_model.assert_called_once_with("model.project.my_model", base=False)

    @pytest.mark.asyncio
    async def test_tool_histogram_diff_forwards_unbounded_num_bins(self, mcp_server):
        """Catch the MCP surface imposing a cap absent from direct histogram requests."""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"my_model": "model.project.my_model"}
        mock_context.get_model.return_value = {
            "columns": {"age": {"name": "age", "type": "INTEGER"}},
        }
        mock_result = {
            "base": {"counts": [], "total": 0},
            "current": {"counts": [], "total": 0},
            "min": None,
            "max": None,
            "bin_edges": [],
            "labels": [],
        }

        with patch("recce.mcp_server.HistogramDiffTask") as task_type:
            task_type.return_value.execute.return_value = mock_result
            await server._tool_histogram_diff({"model": "my_model", "column_name": "age", "num_bins": 1_000_000})

        task_type.assert_called_once_with(
            params={
                "model": "my_model",
                "column_name": "age",
                "num_bins": 1_000_000,
                "column_type": "INTEGER",
            }
        )

    @pytest.mark.asyncio
    async def test_tool_histogram_diff_missing_model(self, mcp_server):
        """Test histogram_diff raises when model is missing"""
        server, _ = mcp_server
        with pytest.raises(ValueError, match="model is required"):
            await server._tool_histogram_diff({"column_name": "age"})

    @pytest.mark.asyncio
    async def test_tool_histogram_diff_missing_column_name(self, mcp_server):
        """Test histogram_diff raises when column_name is missing"""
        server, _ = mcp_server
        with pytest.raises(ValueError, match="column_name is required"):
            await server._tool_histogram_diff({"model": "my_model"})

    @pytest.mark.asyncio
    async def test_tool_histogram_diff_unknown_column(self, mcp_server):
        """Test histogram_diff raises when column type cannot be determined"""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {}
        mock_context.get_model.return_value = {"columns": {}}

        with pytest.raises(ValueError, match="Cannot determine column type"):
            await server._tool_histogram_diff({"model": "my_model", "column_name": "unknown"})

    @pytest.mark.asyncio
    async def test_tool_histogram_diff_rejects_time_alias_before_sql(self, mcp_server):
        """Catch MCP direct histogram analysis sending a time-only alias to SQL."""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"my_model": "model.project.my_model"}
        mock_context.get_model.return_value = {
            "columns": {"event_time": {"name": "event_time", "type": "TIME(6) WITH TIME ZONE"}},
        }

        task_context = MagicMock()
        task_context.adapter = MagicMock()
        with (
            patch("recce.tasks.histogram.default_context", return_value=task_context),
            patch.object(
                HistogramDiffTask,
                "execute_sql",
                side_effect=AssertionError("time-only type reached SQL"),
            ),
        ):
            with pytest.raises(ValueError, match="supports numeric columns only"):
                await server._tool_histogram_diff({"model": "my_model", "column_name": "event_time"})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("caller_column_type", [None, "VARCHAR"])
    async def test_tool_create_check_saves_a_histogram_with_the_looked_up_column_type(
        self, mcp_server, caller_column_type
    ):
        """Catch create_check saving a histogram check with no column_type, or a type the tool would not use."""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"orders": "model.p.orders"}
        mock_context.get_model.return_value = {"columns": {"amount": {"name": "amount", "type": "INTEGER"}}}
        params = {"model": "orders", "column_name": "amount", "num_bins": 10}
        if caller_column_type:
            params["column_type"] = caller_column_type
        check_dao = MagicMock()
        check_dao.list.return_value = []
        run = MagicMock(status=RunStatus.FINISHED, error=None, result={})

        with (
            patch("recce.models.CheckDAO", return_value=check_dao),
            patch("recce.apis.check_func.CheckDAO", return_value=check_dao),
            patch("recce.apis.check_func.get_current_cloud_user", return_value=None),
            patch("recce.apis.run_func.submit_run", return_value=(run, asyncio.sleep(0))) as submit_run,
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            result = await server._tool_create_check({"type": "histogram_diff", "name": "amount", "params": params})

        expected = {"model": "orders", "column_name": "amount", "num_bins": 10, "column_type": "INTEGER"}
        assert check_dao.create.call_args.args[0].params == expected
        assert submit_run.call_args.kwargs["params"] == expected
        assert result["created"] is True
        mock_context.get_model.assert_called_once_with("model.p.orders", base=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("column_name", "message"),
        [
            ("event_time", "^histogram_diff supports numeric columns only"),
            ("no_such_col", "^Cannot determine column type for 'no_such_col'"),
        ],
    )
    async def test_tool_create_check_rejects_a_histogram_column_before_persistence(
        self, mcp_server, column_name, message
    ):
        """Catch MCP create_check saving or running a histogram on a missing or non-numeric column."""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"my_model": "model.p.my_model"}
        mock_context.get_model.return_value = {
            "columns": {"event_time": {"name": "event_time", "type": "TIME(6) WITH TIME ZONE"}}
        }
        check_dao = MagicMock()
        check_dao.list.return_value = []

        with (
            patch("recce.models.CheckDAO", return_value=check_dao),
            patch("recce.apis.check_func.CheckDAO", return_value=check_dao),
        ):
            with pytest.raises(ValueError, match=message):
                await server._tool_create_check(
                    {
                        "type": "histogram_diff",
                        "name": "time histogram",
                        "params": {"model": "my_model", "column_name": column_name},
                    }
                )

        check_dao.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_create_check_validates_existing_time_histogram_before_update(self, mcp_server):
        """Catch idempotent MCP create mutating metadata before legacy params are rejected."""
        server, mock_context = mcp_server
        params = {
            "model": "my_model",
            "column_name": "event_time",
            "column_type": "TIME(6) WITH TIME ZONE",
        }
        existing_check = Check(
            name="original name",
            description="original description",
            type=RunType.HISTOGRAM_DIFF,
            params=params,
        )
        check_dao = MagicMock()
        check_dao.list.return_value = [existing_check]
        mock_context.build_name_to_unique_id_index.return_value = {"my_model": "model.p.my_model"}
        mock_context.get_model.return_value = {"columns": {"event_time": {"type": "TIME(6) WITH TIME ZONE"}}}

        with patch("recce.models.CheckDAO", return_value=check_dao):
            with pytest.raises(ValueError, match="^histogram_diff supports numeric columns only"):
                await server._tool_create_check(
                    {
                        "type": "histogram_diff",
                        "name": "mutated name",
                        "description": "mutated description",
                        "params": params,
                    }
                )

        check_dao.update_check_by_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_run_check_rejects_time_histogram_before_submission(self, mcp_server):
        """Catch MCP run_check queuing a legacy time-only histogram."""
        server, _ = mcp_server
        check = Check(
            name="time histogram",
            type=RunType.HISTOGRAM_DIFF,
            params={
                "model": "my_model",
                "column_name": "event_time",
                "column_type": "TIME(6) WITH TIME ZONE",
            },
        )
        check_dao = MagicMock()
        check_dao.find_check_by_id.return_value = check

        run_context = MagicMock()
        run_context.adapter_type = "dbt"
        run_context.review_mode = False
        with (
            patch("recce.models.CheckDAO", return_value=check_dao),
            patch("recce.apis.run_func.default_context", return_value=run_context),
            patch("recce.apis.run_func.RunDAO", return_value=MagicMock()),
        ):
            with pytest.raises(ValueError, match="not supported for histogram analysis"):
                await server._tool_run_check({"check_id": str(check.check_id)})

    @pytest.mark.asyncio
    async def test_tool_get_model(self, mcp_server):
        """Test the get_model tool"""
        server, mock_context = mcp_server
        mock_context.get_model.side_effect = [
            {"columns": {"id": {"name": "id", "type": "integer"}}},
            {"columns": {"id": {"name": "id", "type": "integer"}, "age": {"name": "age", "type": "integer"}}},
        ]

        result = await server._tool_get_model({"model_id": "model.project.my_model"})

        assert "model" in result
        assert "base" in result["model"]
        assert "current" in result["model"]
        assert mock_context.get_model.call_count == 2

    @pytest.mark.asyncio
    async def test_tool_get_model_missing_id(self, mcp_server):
        """Test get_model raises when model_id is missing"""
        server, _ = mcp_server
        with pytest.raises(ValueError, match="model_id is required"):
            await server._tool_get_model({})

    @pytest.mark.asyncio
    async def test_tool_get_model_not_found(self, mcp_server):
        """Test get_model raises when model not found in either environment"""
        server, mock_context = mcp_server
        mock_context.get_model.return_value = {}

        with pytest.raises(ValueError, match="not found in either environment"):
            await server._tool_get_model({"model_id": "model.project.nonexistent"})

    @pytest.mark.asyncio
    async def test_tool_get_cll(self, mcp_server):
        """Test the get_cll tool"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"

        mock_cll = MagicMock()
        mock_cll.model_dump.return_value = {
            "nodes": {"model.project.a": {"name": "a"}},
            "columns": {},
            "parent_map": {},
            "child_map": {},
        }
        mock_context.adapter.get_cll.return_value = mock_cll

        result = await server._tool_get_cll({"node_id": "model.project.a"})

        assert "nodes" in result
        mock_context.adapter.get_cll.assert_called_once_with(
            node_id="model.project.a",
            column=None,
            change_analysis=False,
        )

    @pytest.mark.asyncio
    async def test_tool_get_cll_non_dbt(self, mcp_server):
        """Test get_cll raises for non-dbt adapter"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "sqlmesh"

        with pytest.raises(ValueError, match="only available with dbt"):
            await server._tool_get_cll({})

    @pytest.mark.asyncio
    async def test_tool_analyze_model(self, mcp_server):
        """Test the analyze_model tool returns structure + downstream"""
        from types import SimpleNamespace

        from recce.models.types import CllColumn, CllData, CllNode

        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"

        node_a = SimpleNamespace(
            compiled_code="SELECT id, status FROM customers WHERE status = 'active'",
            raw_code="",
        )
        mock_context.adapter.manifest = SimpleNamespace(
            nodes={"model.proj.a": node_a},
            metadata=SimpleNamespace(adapter_type="postgres"),
        )
        # Shape mirrors what DbtAdapter.build_full_cll_map produces:
        # child_map drives downstream, CllColumn.table_id resolves ownership.
        mock_context.adapter.build_full_cll_map.return_value = CllData(
            nodes={
                "model.proj.a": CllNode(
                    id="model.proj.a",
                    name="a",
                    package_name="proj",
                    resource_type="model",
                    columns={"id": CllColumn(name="id")},
                ),
                "model.proj.b": CllNode(
                    id="model.proj.b",
                    name="b",
                    package_name="proj",
                    resource_type="model",
                    columns={"x": CllColumn(name="x")},
                ),
            },
            columns={
                "model.proj.a_id": CllColumn(id="model.proj.a_id", table_id="model.proj.a", name="id"),
                "model.proj.b_x": CllColumn(id="model.proj.b_x", table_id="model.proj.b", name="x"),
            },
            child_map={
                "model.proj.a": {"model.proj.b"},
                "model.proj.a_id": {"model.proj.b_x"},
            },
        )

        result = await server._tool_analyze_model({"model_id": "model.proj.a"})

        assert result["model_id"] == "model.proj.a"
        assert result["structure"]["refs"] == ["customers"]
        assert len(result["structure"]["filters"]) == 1
        assert result["downstream"]["models"] == ["model.proj.b"]
        assert result["downstream"]["columns"] == [{"node": "model.proj.b", "column": "x"}]

    @pytest.mark.asyncio
    async def test_tool_analyze_model_missing_id(self, mcp_server):
        """Test analyze_model raises when model_id is missing"""
        server, _ = mcp_server
        with pytest.raises(ValueError, match="model_id is required"):
            await server._tool_analyze_model({})

    @pytest.mark.asyncio
    async def test_tool_analyze_model_non_dbt(self, mcp_server):
        """Test analyze_model raises for non-dbt adapter"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "sqlmesh"
        with pytest.raises(ValueError, match="only available with dbt"):
            await server._tool_analyze_model({"model_id": "model.proj.a"})

    @pytest.mark.asyncio
    async def test_tool_analyze_model_missing_compiled_sql(self, mcp_server):
        """Test analyze_model raises when compiled SQL is not available"""
        from types import SimpleNamespace

        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"
        mock_context.adapter.manifest = SimpleNamespace(nodes={})
        with pytest.raises(ValueError, match="compiled SQL"):
            await server._tool_analyze_model({"model_id": "model.proj.missing"})

    @pytest.mark.asyncio
    async def test_tool_analyze_model_forwards_dialect_from_manifest(self, mcp_server):
        """Dialect must be sourced from manifest metadata so BigQuery-specific
        syntax (backticked qualified identifier) parses instead of silently
        falling through to unparseable=true."""
        from types import SimpleNamespace

        from recce.models.types import CllData

        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"

        # Only parses with dialect=bigquery; default sqlglot rejects this.
        node = SimpleNamespace(
            compiled_code="SELECT user.name FROM `my-project.dataset.users` AS user",
            raw_code="",
        )
        mock_context.adapter.manifest = SimpleNamespace(
            nodes={"model.proj.a": node},
            metadata=SimpleNamespace(adapter_type="bigquery"),
        )
        mock_context.adapter.build_full_cll_map.return_value = CllData()

        result = await server._tool_analyze_model({"model_id": "model.proj.a"})

        assert result["structure"]["unparseable"] is False
        assert result["structure"]["refs"] == ["users"]

    @pytest.mark.asyncio
    async def test_tool_analyze_model_falls_back_to_adapter_type(self, mcp_server):
        """When manifest.metadata.adapter_type is absent, fall back to adapter.type()."""
        from types import SimpleNamespace

        from recce.models.types import CllData

        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"

        node = SimpleNamespace(
            compiled_code="SELECT user.name FROM `my-project.dataset.users` AS user",
            raw_code="",
        )
        mock_context.adapter.manifest = SimpleNamespace(
            nodes={"model.proj.a": node},
            metadata=SimpleNamespace(),  # no adapter_type attr -> getattr returns None
        )
        mock_context.adapter.adapter.type.return_value = "bigquery"
        mock_context.adapter.build_full_cll_map.return_value = CllData()

        result = await server._tool_analyze_model({"model_id": "model.proj.a"})

        assert result["structure"]["unparseable"] is False
        mock_context.adapter.adapter.type.assert_called_once()

    @pytest.mark.asyncio
    async def test_tool_analyze_model_rejects_test_resource_type(self, mcp_server):
        """analyze_model must refuse non-{model,seed,snapshot} nodes so an agent
        doesn't accidentally analyze a dbt test's compiled SQL as if it were a model."""
        from types import SimpleNamespace

        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"

        test_node = SimpleNamespace(
            compiled_code="SELECT * FROM model_a WHERE id IS NULL",
            raw_code="",
            resource_type="test",
        )
        mock_context.adapter.manifest = SimpleNamespace(
            nodes={"test.proj.not_null_model_a_id": test_node},
            metadata=SimpleNamespace(adapter_type="postgres"),
        )

        with pytest.raises(ValueError, match="resource_type"):
            await server._tool_analyze_model({"model_id": "test.proj.not_null_model_a_id"})

    @pytest.mark.asyncio
    async def test_analyze_model_advertised_in_local_mode_only(self):
        """analyze_model is local-only; advertising it in cloud mode would surface
        a 'Unknown tool' error because RecceMCPCloudBackend doesn't implement it."""
        local_server = RecceMCPServer(MagicMock(spec=RecceContext), backend=None)
        cloud_server = RecceMCPServer(MagicMock(spec=RecceContext), backend=MagicMock())
        local_tools = await invoke_list_tools(local_server)
        cloud_tools = await invoke_list_tools(cloud_server)

        assert any(t.name == "analyze_model" for t in local_tools)
        assert not any(t.name == "analyze_model" for t in cloud_tools)

    @pytest.mark.asyncio
    async def test_tool_get_server_info(self, mcp_server):
        """Test the get_server_info tool"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"
        mock_context.review_mode = False
        mock_context.support_tasks.return_value = {"row_count_diff": True, "query_diff": True}
        mock_context.state_loader = None

        result = await server._tool_get_server_info({})

        assert result["adapter_type"] == "dbt"
        assert result["review_mode"] is False
        assert result["support_tasks"] == {"row_count_diff": True, "query_diff": True}

    @pytest.mark.asyncio
    async def test_tool_select_nodes(self, mcp_server):
        """Test the select_nodes tool"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"
        mock_context.adapter.select_nodes.return_value = {
            "model.project.model_a",
            "model.project.model_b",
            "test.project.test_a",
        }

        result = await server._tool_select_nodes({"select": "state:modified"})

        assert "nodes" in result
        # Test nodes should be filtered out
        assert "test.project.test_a" not in result["nodes"]
        assert "model.project.model_a" in result["nodes"]
        assert result["nodes"] == sorted(result["nodes"])

    @pytest.mark.asyncio
    async def test_tool_select_nodes_non_dbt(self, mcp_server):
        """Test select_nodes raises for non-dbt adapter"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "sqlmesh"

        with pytest.raises(ValueError, match="only available with dbt"):
            await server._tool_select_nodes({})

    @pytest.mark.asyncio
    async def test_tool_top_k_diff_with_model_dump(self, mcp_server):
        """Test top_k_diff when task returns a Pydantic model (has model_dump)"""
        server, _ = mcp_server
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {"base": {"values": ["a"]}, "current": {"values": ["a"]}}

        with patch.object(TopKDiffTask, "execute", return_value=mock_result):
            result = await server._tool_top_k_diff({"model": "m", "column_name": "c"})

        assert "base" in result
        mock_result.model_dump.assert_called_once_with(mode="json")

    @pytest.mark.asyncio
    async def test_tool_histogram_diff_with_model_dump(self, mcp_server):
        """Test histogram_diff when task returns a Pydantic model (has model_dump)"""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"m": "model.p.m"}
        mock_context.get_model.return_value = {"columns": {"c": {"name": "c", "type": "INTEGER"}}}

        mock_result = MagicMock()
        mock_result.model_dump.return_value = {"base": {"counts": [1]}, "current": {"counts": [2]}}

        with patch.object(HistogramDiffTask, "execute", return_value=mock_result):
            result = await server._tool_histogram_diff({"model": "m", "column_name": "c"})

        assert "base" in result
        mock_result.model_dump.assert_called_once_with(mode="json")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("column_type", ["DATE", "TIMESTAMP", "VARCHAR"])
    async def test_tool_histogram_diff_rejects_a_non_numeric_column_before_any_run(self, mcp_server, column_type):
        """Catch the MCP tool running a histogram on a column type that the web UI does not offer."""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"orders": "model.p.orders"}
        mock_context.get_model.return_value = {"columns": {"order_date": {"name": "order_date", "type": column_type}}}

        with patch.object(HistogramDiffTask, "execute") as execute:
            with pytest.raises(
                ValueError,
                match=(
                    "^histogram_diff supports numeric columns only. "
                    f"Column 'order_date' in model 'orders' has type {column_type}.$"
                ),
            ):
                await server._tool_histogram_diff({"model": "orders", "column_name": "order_date"})

        execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_tool_histogram_diff_case_insensitive_column(self, mcp_server):
        """Test histogram_diff resolves column name case-insensitively"""
        server, mock_context = mcp_server
        mock_context.build_name_to_unique_id_index.return_value = {"m": "model.p.m"}
        # Column stored as uppercase in catalog
        mock_context.get_model.return_value = {"columns": {"AGE": {"name": "AGE", "type": "INTEGER"}}}

        mock_result = {"base": {}, "current": {}}
        with patch.object(HistogramDiffTask, "execute", return_value=mock_result):
            result = await server._tool_histogram_diff({"model": "m", "column_name": "age"})

        assert "base" in result

    @pytest.mark.asyncio
    async def test_tool_get_server_info_with_state_loader(self, mcp_server):
        """Test get_server_info includes git and PR info when state_loader is available"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"
        mock_context.review_mode = False
        mock_context.support_tasks.return_value = {"row_count_diff": True}

        mock_git = MagicMock()
        mock_git.model_dump.return_value = {"branch": "feature/test"}
        mock_pr = MagicMock()
        mock_pr.model_dump.return_value = {"url": "https://github.com/org/repo/pull/1"}

        mock_state = MagicMock()
        mock_state.git = mock_git
        mock_state.pull_request = mock_pr
        mock_context.export_state.return_value = mock_state
        mock_context.state_loader = MagicMock()  # non-None to trigger the branch

        result = await server._tool_get_server_info({})

        assert result["git"] == {"branch": "feature/test"}
        assert result["pull_request"] == {"url": "https://github.com/org/repo/pull/1"}

    @pytest.mark.asyncio
    async def test_tool_get_server_info_state_loader_error(self, mcp_server):
        """Test get_server_info handles export_state errors gracefully"""
        server, mock_context = mcp_server
        mock_context.adapter_type = "dbt"
        mock_context.review_mode = False
        mock_context.support_tasks.return_value = {}
        mock_context.state_loader = MagicMock()
        mock_context.export_state.side_effect = Exception("git error")

        result = await server._tool_get_server_info({})

        # Should still return basic info without git/PR
        assert result["adapter_type"] == "dbt"
        assert "git" not in result

    @pytest.mark.asyncio
    async def test_error_handling(self, mcp_server):
        """Test error handling in tool execution"""
        server, mock_context = mcp_server
        # Make get_lineage_diff raise an exception
        mock_context.get_lineage_diff.side_effect = Exception("Test error")

        # The method should raise the exception
        with pytest.raises(Exception, match="Test error"):
            await server._tool_lineage_diff({})


class TestCreateMetadataRun:
    """Test cases for the _create_metadata_run helper method."""

    @pytest.fixture
    def mcp_server(self):
        mock_context = MagicMock(spec=RecceContext)
        return RecceMCPServer(mock_context), mock_context

    @pytest.mark.asyncio
    async def test_creates_run_with_correct_fields(self, mcp_server):
        """_create_metadata_run creates a Run with correct type, params, check_id, and result."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunStatus, RunType

        check_id = uuid4()
        params = {"select": "model_a"}
        result_data = {"columns": ["col1"], "data": [["val1"]]}

        mock_run_dao = MagicMock()
        with patch("recce.models.RunDAO", return_value=mock_run_dao):
            run = server._create_metadata_run(
                check_type=RunType.SCHEMA_DIFF,
                params=params,
                check_id=check_id,
                result=result_data,
                triggered_by="recce_ai",
            )

        assert run.type == RunType.SCHEMA_DIFF
        assert run.params == params
        assert run.check_id == check_id
        assert run.result == result_data
        assert run.status == RunStatus.FINISHED
        assert run.triggered_by == "recce_ai"
        assert run.name is not None  # generate_run_name should set it
        mock_run_dao.create.assert_called_once_with(run)

    @pytest.mark.asyncio
    async def test_creates_run_for_lineage_diff(self, mcp_server):
        """_create_metadata_run works for lineage_diff type."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunType

        check_id = uuid4()
        result_data = {"nodes": {}, "edges": {}}

        mock_run_dao = MagicMock()
        with patch("recce.models.RunDAO", return_value=mock_run_dao):
            run = server._create_metadata_run(
                check_type=RunType.LINEAGE_DIFF,
                params={},
                check_id=check_id,
                result=result_data,
                triggered_by="user",
            )

        assert run.type == RunType.LINEAGE_DIFF
        assert run.triggered_by == "user"
        assert run.name == "Lineage diff"
        mock_run_dao.create.assert_called_once()

    @pytest.mark.asyncio
    async def test_triggered_by_none_allowed(self, mcp_server):
        """_create_metadata_run accepts triggered_by=None."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunType

        check_id = uuid4()

        mock_run_dao = MagicMock()
        with patch("recce.models.RunDAO", return_value=mock_run_dao):
            run = server._create_metadata_run(
                check_type=RunType.LINEAGE_DIFF,
                params={},
                check_id=check_id,
                result={},
                triggered_by=None,
            )

        assert run.triggered_by is None


class TestCreateCheckTriggeredBy:
    """Test cases for triggered_by propagation in create_check and run_check."""

    @pytest.fixture
    def mcp_server(self):
        mock_context = MagicMock(spec=RecceContext)
        return RecceMCPServer(mock_context), mock_context

    @pytest.mark.asyncio
    async def test_create_check_passes_triggered_by_to_submit_run(self, mcp_server):
        """create_check passes triggered_by from arguments to submit_run."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import Check, RunStatus, RunType

        check_id = uuid4()
        mock_check = MagicMock(spec=Check)
        mock_check.check_id = check_id

        mock_run = MagicMock()
        mock_run.status = RunStatus.FINISHED
        mock_run.error = None

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.create_check_without_run", return_value=mock_check),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))) as mock_submit,
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            await server._tool_create_check(
                {
                    "type": "row_count_diff",
                    "params": {"node_names": ["orders"]},
                    "name": "Row Count Diff",
                    "triggered_by": "recce_ai",
                }
            )

        mock_submit.assert_called_once_with(
            RunType.ROW_COUNT_DIFF,
            params={"node_names": ["orders"]},
            check_id=check_id,
            triggered_by="recce_ai",
        )

    @pytest.mark.asyncio
    async def test_create_check_triggered_by_defaults_to_user(self, mcp_server):
        """create_check defaults triggered_by to 'user' when not specified."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import Check, RunStatus, RunType

        check_id = uuid4()
        mock_check = MagicMock(spec=Check)
        mock_check.check_id = check_id

        mock_run = MagicMock()
        mock_run.status = RunStatus.FINISHED
        mock_run.error = None

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.create_check_without_run", return_value=mock_check),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))) as mock_submit,
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            await server._tool_create_check(
                {
                    "type": "row_count_diff",
                    "params": {"node_names": ["orders"]},
                    "name": "Row Count Diff",
                }
            )

        mock_submit.assert_called_once_with(
            RunType.ROW_COUNT_DIFF,
            params={"node_names": ["orders"]},
            check_id=check_id,
            triggered_by="user",
        )

    @pytest.mark.asyncio
    async def test_create_check_metadata_run_passes_triggered_by(self, mcp_server):
        """create_check passes triggered_by to _create_metadata_run for schema_diff."""
        server, mock_context = mcp_server
        from uuid import uuid4

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []

        # Mock schema_diff dependencies
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {}, "parent_map": {}},
            "current": {"nodes": {}, "parent_map": {}},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = set()

        mock_run_dao = MagicMock()

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.create_check_without_run", return_value=mock_check),
            patch("recce.apis.check_func.export_persistent_state"),
            patch("recce.models.RunDAO", return_value=mock_run_dao),
        ):
            await server._tool_create_check(
                {
                    "type": "schema_diff",
                    "params": {},
                    "name": "Schema Diff",
                    "triggered_by": "recce_ai",
                }
            )

        # Verify the Run created via RunDAO has triggered_by="recce_ai"
        created_run = mock_run_dao.create.call_args[0][0]
        assert created_run.triggered_by == "recce_ai"

    @pytest.mark.asyncio
    async def test_run_check_passes_triggered_by(self, mcp_server):
        """run_check passes triggered_by from arguments to submit_run."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunStatus, RunType

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.type = RunType.ROW_COUNT_DIFF
        mock_check.params = {"node_names": ["orders"]}

        mock_run = MagicMock()
        mock_run.status = RunStatus.FINISHED
        mock_run.model_dump.return_value = {"run_id": "fake", "type": "row_count_diff"}

        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))) as mock_submit,
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            await server._tool_run_check({"check_id": str(check_id), "triggered_by": "recce_ai"})

        mock_submit.assert_called_once_with(
            RunType.ROW_COUNT_DIFF,
            params={"node_names": ["orders"]},
            check_id=str(check_id),
            triggered_by="recce_ai",
        )

    @pytest.mark.asyncio
    async def test_run_check_triggered_by_defaults_to_user(self, mcp_server):
        """run_check defaults triggered_by to 'user' when not specified."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.models.types import RunStatus, RunType

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.type = RunType.ROW_COUNT_DIFF
        mock_check.params = {"node_names": ["orders"]}

        mock_run = MagicMock()
        mock_run.status = RunStatus.FINISHED
        mock_run.model_dump.return_value = {"run_id": "fake", "type": "row_count_diff"}

        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))) as mock_submit,
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            await server._tool_run_check({"check_id": str(check_id)})

        mock_submit.assert_called_once_with(
            RunType.ROW_COUNT_DIFF,
            params={"node_names": ["orders"]},
            check_id=str(check_id),
            triggered_by="user",
        )


class TestRunMCPServer:
    """Test cases for the run_mcp_server function"""

    @pytest.mark.asyncio
    async def test_deferred_local_loading(self, tmp_path, monkeypatch):
        from recce import core

        monkeypatch.setattr(core, "recce_context", None)
        (tmp_path / "target").mkdir()
        context = MagicMock(spec=RecceContext)
        context.adapter_type = "dbt"

        async def run(server):
            await server._handle_list_tools(None, None)
            info = await invoke_call_tool(server, "get_server_info")
            assert '"context_loaded":false' in info.content[0].text
            assert (await invoke_call_tool(server, "get_model")).isError
            invalid_model = await invoke_call_tool(server, "get_model", {"model_id": ""})
            assert invalid_model.isError
            assert "Input validation error" in invalid_model.content[0].text
            invalid_update = await invoke_call_tool(server, "update_check", {"check_id": "existing"})
            assert invalid_update.isError
            assert "Input validation error" in invalid_update.content[0].text
            load.assert_not_called()
            with patch.object(server, "_tool_get_model", return_value={"model": "orders"}):
                results = await asyncio.gather(
                    *(invoke_call_tool(server, "get_model", {"model_id": "model.pkg.orders"}) for _ in range(2))
                )
            assert all(not result.isError for result in results)
            assert load.call_count == 1
            assert load.call_args.kwargs["target_base_path"] == "target"

        with (
            patch.object(RecceMCPServer, "run", run),
            patch.object(RecceContext, "load", return_value=context) as load,
        ):
            await run_mcp_server(project_dir=str(tmp_path), api_token=None)

    @pytest.mark.asyncio
    async def test_cloud_switch_and_recovery_do_not_load_local_artifacts(self, monkeypatch):
        from recce import core

        monkeypatch.setattr(core, "recce_context", None)
        backend = AsyncMock()
        backend.instance_status = "ready"
        backend.call_tool.return_value = {"mode": "cloud"}
        creating = asyncio.Event()
        ready = asyncio.Event()

        async def create(**kwargs):
            creating.set()
            await ready.wait()
            return backend

        async def run(server):
            cloud_args = {"mode": "cloud", "session_id": "session"}
            swap = asyncio.create_task(invoke_call_tool(server, "set_backend", cloud_args))
            await creating.wait()
            diff = asyncio.create_task(invoke_call_tool(server, "lineage_diff"))
            await asyncio.sleep(0)
            assert not diff.done()
            ready.set()
            assert not (await swap).isError
            assert not (await diff).isError
            load.assert_not_called()
            attached = await invoke_call_tool(server, "set_backend", {"mode": "local"})
            assert attached.isError
            assert "manifest.json not found" in attached.content[0].text
            info = await invoke_call_tool(server, "get_server_info")
            assert '"mode":"cloud"' in info.content[0].text

        with (
            patch.object(RecceMCPServer, "run", run),
            patch("recce.mcp_server.CloudBackend.create", side_effect=create),
            patch.object(RecceContext, "load", side_effect=FileNotFoundError("manifest.json not found")) as load,
        ):
            await run_mcp_server(api_token="test-token")

    @pytest.mark.asyncio
    async def test_first_local_call_reports_missing_artifacts_without_disconnect(self, monkeypatch):
        from recce import core

        monkeypatch.setattr(core, "recce_context", None)
        context = MagicMock(spec=RecceContext)
        context.adapter_type = "dbt"

        async def run(server):
            failure = await invoke_call_tool(server, "lineage_diff")
            assert failure.isError
            assert "manifest.json not found" in failure.content[0].text
            assert "set_backend" in failure.content[0].text
            info = await invoke_call_tool(server, "get_server_info")
            assert '"mode":"none"' in info.content[0].text
            assert not (await invoke_call_tool(server, "set_backend", {"mode": "local"})).isError
            assert load.call_args.kwargs["target"] == "custom"

        with (
            patch.object(RecceMCPServer, "run", run),
            patch.object(
                RecceContext, "load", side_effect=[FileNotFoundError("manifest.json not found"), context]
            ) as load,
        ):
            await run_mcp_server(target="custom", api_token=None)

    @pytest.mark.asyncio
    async def test_local_reattach_picks_up_base_created_after_first_diff(self, tmp_path, monkeypatch):
        from recce import core
        from recce.models import Run, RunDAO

        monkeypatch.setattr(core, "recce_context", None)
        (tmp_path / "target").mkdir()
        initial = RecceContext(adapter_type="dbt")
        replacement = RecceContext(adapter_type="dbt")
        saved_run = Run(type=RunType.QUERY)
        saved_check = Check(name="Customer count", type=RunType.QUERY)
        state_loader = MagicMock(session_id=None)
        initial.state_loader = state_loader

        async def run(server):
            with patch.object(server, "_tool_schema_diff", return_value={"data": []}):
                diff = await invoke_call_tool(server, "schema_diff")
            assert not diff.isError
            assert '"_warning"' in diff.content[0].text
            RunDAO().create(saved_run)
            initial.checks.append(saved_check)
            (tmp_path / "target-base").mkdir()
            result = await invoke_call_tool(server, "set_backend", {"mode": "local"})
            assert not result.isError
            assert '"single_env":false' in result.content[0].text
            assert [call.kwargs["target_base_path"] for call in load.call_args_list] == ["target", "target-base"]
            assert load.call_args_list[0].kwargs["state_loader"] is state_loader
            assert "state_loader" not in load.call_args_list[1].kwargs
            assert replacement.state_loader is state_loader
            assert RunDAO().find_run_by_id(saved_run.run_id) == saved_run
            assert str(saved_check.check_id) in (await invoke_call_tool(server, "list_checks")).content[0].text

        with (
            patch.object(RecceMCPServer, "run", run),
            patch.object(RecceContext, "load", side_effect=[initial, replacement]) as load,
        ):
            await run_mcp_server(project_dir=str(tmp_path), state_loader=state_loader, api_token=None)

    @pytest.mark.asyncio
    async def test_attach_different_project_does_not_reuse_startup_state(self, tmp_path, monkeypatch):
        from recce import core

        monkeypatch.setattr(core, "recce_context", None)
        startup_loader = MagicMock()
        context = MagicMock(spec=RecceContext, adapter_type="dbt")

        async def run(server):
            result = await invoke_call_tool(
                server, "set_backend", {"mode": "local", "project_dir": str(tmp_path / "new")}
            )
            assert not result.isError
            assert "state_loader" not in load.call_args.kwargs
            assert server.state_loader is None
            startup_loader.export.assert_not_called()

        with (
            patch.object(RecceMCPServer, "run", run),
            patch.object(RecceContext, "load", return_value=context) as load,
        ):
            await run_mcp_server(project_dir=str(tmp_path), state_loader=startup_loader, api_token=None)

    @pytest.mark.asyncio
    async def test_changed_base_detaches_state_even_when_both_paths_fall_back(self, tmp_path, monkeypatch):
        from recce import core

        monkeypatch.setattr(core, "recce_context", None)
        (tmp_path / "target").mkdir()
        state_loader = MagicMock(session_id=None)
        initial = MagicMock(spec=RecceContext, adapter_type="dbt", state_loader=state_loader, checks=[])
        replacement = RecceContext(adapter_type="dbt")

        async def run(server):
            assert not (await invoke_call_tool(server, "list_checks")).isError
            attached = await invoke_call_tool(server, "set_backend", {"mode": "local", "target_base_path": "other"})
            assert not attached.isError
            assert "state_loader" not in load.call_args.kwargs
            assert server.context is replacement
            assert server.state_loader is None
            state_loader.export.assert_called_once()

        with (
            patch.object(RecceMCPServer, "run", run),
            patch.object(RecceContext, "load", side_effect=[initial, replacement]) as load,
        ):
            await run_mcp_server(project_dir=str(tmp_path), state_loader=state_loader, api_token=None)


def test_mcp_cli_command_exists():
    """Test that the mcp-server CLI command is registered"""
    from recce.cli import cli

    # Check that mcp_server is in the CLI commands
    commands = [cmd.name for cmd in cli.commands.values()]
    assert "mcp_server" in commands or "mcp-server" in commands


class TestMCPServerModes:
    """Test cases for MCP server mode functionality"""

    def test_server_mode_default(self):
        """Test that server mode is the default when not specified"""
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context)

        # Default mode should be server
        assert server.mode == RecceServerMode.server

    def test_non_server_mode_restricts_tools(self):
        """Test that non-server mode (preview, read-only) restricts diff tools"""
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context, mode=RecceServerMode.preview)

        # Verify mode is set correctly
        assert server.mode == RecceServerMode.preview
        # Verify it's not server mode
        assert server.mode != RecceServerMode.server

    @pytest.mark.asyncio
    async def test_non_server_mode_blocks_new_diff_tools(self):
        """Test that preview mode blocks new diff tools but allows metadata tools"""
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context, mode=RecceServerMode.preview)

        blocked_tools = ["value_diff", "value_diff_detail", "top_k_diff", "histogram_diff"]
        for tool_name in blocked_tools:
            result = await TestCallToolHandler._invoke_call_tool(server, tool_name, {})
            assert result.isError is True

    @pytest.mark.asyncio
    async def test_create_check_in_server_mode_tools(self):
        """create_check tool is available in server mode."""
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context, mode=RecceServerMode.server)
        tools = await invoke_list_tools(server)
        tool_names = [t.name for t in tools]
        assert "create_check" in tool_names

    @pytest.mark.asyncio
    async def test_create_check_blocked_in_non_server_mode(self):
        """create_check is blocked in preview/read-only mode."""
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context, mode=RecceServerMode.preview)
        r = await TestCallToolHandler._invoke_call_tool(
            server,
            "create_check",
            {"type": "row_count_diff", "params": {}, "name": "test"},
        )
        assert r.isError is True


@pytest.fixture
def mcp_server_single_env():
    """Fixture for single-env mode MCP server"""
    mock_context = MagicMock(spec=RecceContext)
    return RecceMCPServer(mock_context, single_env=True), mock_context


class TestMCPServerSingleEnv:
    """Test cases for single-env onboarding mode"""

    def test_single_env_flag_stored(self):
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context, single_env=True)
        assert server.single_env is True

    def test_single_env_flag_default_false(self):
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context)
        assert server.single_env is False

    def test_instructions_set_in_single_env(self):
        """Server instructions should inform agent about single-env mode"""
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context, single_env=True)
        assert server.server.instructions is not None
        assert "single-environment mode" in server.server.instructions
        assert "target-base" in server.server.instructions

    def test_instructions_none_in_normal_mode(self):
        """Server instructions should be None in normal mode"""
        mock_context = MagicMock(spec=RecceContext)
        server = RecceMCPServer(mock_context)
        assert server.server.instructions is None

    @pytest.mark.asyncio
    async def test_row_count_diff_has_warning_in_single_env(self, mcp_server_single_env):
        server, _ = mcp_server_single_env
        mock_result = {"model_a": {"base": 100, "curr": 100}}
        with patch.object(RowCountDiffTask, "execute", return_value=mock_result):
            result = await server._tool_row_count_diff({"node_names": ["model_a"]})
        assert "_warning" in result
        assert "target-path target-base" in result["_warning"]

    @pytest.mark.asyncio
    async def test_row_count_diff_no_warning_in_normal_mode(self, mcp_server):
        server, _ = mcp_server
        mock_result = {"model_a": {"base": 100, "curr": 105}}
        with patch.object(RowCountDiffTask, "execute", return_value=mock_result):
            result = await server._tool_row_count_diff({"node_names": ["model_a"]})
        assert "_warning" not in result

    @pytest.mark.asyncio
    async def test_query_diff_has_warning_in_single_env(self, mcp_server_single_env):
        server, _ = mcp_server_single_env
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {"diff": {"added": [], "removed": [], "modified": []}}
        with patch.object(QueryDiffTask, "execute", return_value=mock_result):
            result = await server._tool_query_diff({"sql_template": "SELECT 1"})
        assert "_warning" in result

    @pytest.mark.asyncio
    async def test_profile_diff_has_warning_in_single_env(self, mcp_server_single_env):
        server, _ = mcp_server_single_env
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {"columns": {}}
        with patch.object(ProfileDiffTask, "execute", return_value=mock_result):
            result = await server._tool_profile_diff({"model": "my_model"})
        assert "_warning" in result

    @pytest.mark.asyncio
    async def test_value_diff_has_warning_in_single_env(self, mcp_server_single_env):
        server, _ = mcp_server_single_env
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {"summary": {"total": 10, "added": 0, "removed": 0}, "data": {}}
        with patch.object(ValueDiffTask, "execute", return_value=mock_result):
            result = await server._tool_value_diff({"model": "m", "primary_key": "id"})
        assert "_warning" in result

    @pytest.mark.asyncio
    async def test_value_diff_detail_has_warning_in_single_env(self, mcp_server_single_env):
        server, _ = mcp_server_single_env
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {"columns": [], "data": []}
        with patch.object(ValueDiffDetailTask, "execute", return_value=mock_result):
            result = await server._tool_value_diff_detail({"model": "m", "primary_key": "id"})
        assert "_warning" in result

    @pytest.mark.asyncio
    async def test_top_k_diff_has_warning_in_single_env(self, mcp_server_single_env):
        server, _ = mcp_server_single_env
        mock_result = {"base": {}, "current": {}}
        with patch.object(TopKDiffTask, "execute", return_value=mock_result):
            result = await server._tool_top_k_diff({"model": "m", "column_name": "c"})
        assert "_warning" in result

    @pytest.mark.asyncio
    async def test_histogram_diff_has_warning_in_single_env(self, mcp_server_single_env):
        server, mock_context = mcp_server_single_env
        mock_context.build_name_to_unique_id_index.return_value = {"m": "model.p.m"}
        mock_context.get_model.return_value = {"columns": {"c": {"name": "c", "type": "INTEGER"}}}
        mock_result = {"base": {}, "current": {}}
        with patch.object(HistogramDiffTask, "execute", return_value=mock_result):
            result = await server._tool_histogram_diff({"model": "m", "column_name": "c"})
        assert "_warning" in result

    @pytest.mark.asyncio
    async def test_query_no_warning_in_single_env(self, mcp_server_single_env):
        """query (single-env) is NOT a diff tool, should have no warning"""
        server, _ = mcp_server_single_env
        mock_result = MagicMock()
        mock_result.model_dump.return_value = {"columns": ["id"], "data": [[1]]}
        with patch.object(QueryTask, "execute", return_value=mock_result):
            result = await server._tool_query({"sql_template": "SELECT 1"})
        assert "_warning" not in result

    @pytest.mark.asyncio
    async def test_diff_tool_descriptions_have_single_env_note(self, mcp_server_single_env):
        """Diff tool descriptions should include single-env note when in single-env mode"""
        server, _ = mcp_server_single_env
        tools = await invoke_list_tools(server)

        diff_tool_names = {
            "row_count_diff",
            "query_diff",
            "profile_diff",
            "value_diff",
            "value_diff_detail",
            "top_k_diff",
            "histogram_diff",
        }
        note_text = "base environment is not configured"

        for tool in tools:
            if tool.name in diff_tool_names:
                assert note_text in tool.description, f"Tool '{tool.name}' description should contain single-env note"

    @pytest.mark.asyncio
    async def test_diff_tool_descriptions_no_note_in_normal_mode(self, mcp_server):
        """Diff tool descriptions should NOT include single-env note in normal mode"""
        server, _ = mcp_server
        tools = await invoke_list_tools(server)

        note_text = "base environment is not configured"

        for tool in tools:
            assert (
                note_text not in tool.description
            ), f"Tool '{tool.name}' should not have single-env note in normal mode"

    @pytest.mark.asyncio
    async def test_select_param_descriptions_warn_selector_grammar(self, mcp_server):
        """Every tool exposing a `select` param must warn about dbt selector grammar:
        a comma is intersection, so comma-joining distinct model names silently returns empty."""
        server, _ = mcp_server
        tools = await invoke_list_tools(server)

        checked = 0
        for tool in tools:
            select = input_schema(tool).get("properties", {}).get("select")
            if select is None:
                continue
            checked += 1
            assert (
                "intersection (AND)" in select["description"]
            ), f"Tool '{tool.name}' select description must warn about comma=intersection"

        assert checked >= 5, f"expected >=5 tools with a select param, found {checked}"


class TestErrorClassification:
    """Test the _classify_db_error method and call_tool error handling"""

    def test_classify_table_not_found(self, mcp_server):
        server, _ = mcp_server
        assert server._classify_db_error("Object 'MY_TABLE' does not exist") == "table_not_found"
        assert server._classify_db_error("42S02: table not found") == "table_not_found"
        assert server._classify_db_error("42P01: relation does not exist") == "table_not_found"
        assert server._classify_db_error("Catalog Error: Table with name foo does not exist!") == "table_not_found"

    def test_classify_permission_denied(self, mcp_server):
        server, _ = mcp_server
        assert server._classify_db_error("SQL access control error: Insufficient privileges") == "permission_denied"
        assert server._classify_db_error("Permission denied for table users") == "permission_denied"
        assert server._classify_db_error("Not authorized to access object") == "permission_denied"

    def test_classify_syntax_error(self, mcp_server):
        server, _ = mcp_server
        assert server._classify_db_error("SQL compilation error: syntax error") == "syntax_error"
        assert server._classify_db_error("Parser Error: blah blah") == "syntax_error"

    def test_classify_permission_denied_takes_priority(self, mcp_server):
        """When error matches both permission_denied and table_not_found, permission_denied wins."""
        server, _ = mcp_server
        # "access denied" (permission) + "does not exist" (table_not_found) in same message
        assert server._classify_db_error("Access denied: object does not exist") == "permission_denied"

    def test_classify_unknown_error(self, mcp_server):
        server, _ = mcp_server
        assert server._classify_db_error("Connection refused") is None
        assert server._classify_db_error("Internal server error") is None

    def test_classify_snowflake_table_does_not_exist_or_not_authorized(self, mcp_server):
        """DRC-3052 / RECCE-746: Snowflake 'does not exist or not authorized' matches permission_denied first."""
        server, _ = mcp_server
        assert (
            server._classify_db_error(
                "Database Error: Table 'FCT_GHA_AUCTION_COMBINED_SPEND' does not exist or not authorized."
            )
            == "permission_denied"
        )

    def test_classify_snowflake_schema_does_not_exist_or_not_authorized(self, mcp_server):
        """DRC-3052 / RECCE-7A7: Schema variant also matches permission_denied first."""
        server, _ = mcp_server
        assert (
            server._classify_db_error(
                "Database Error: Schema 'PARADIME_TURBO_CI_PR_628_BASE' does not exist or not authorized."
            )
            == "permission_denied"
        )

    def test_classify_snowflake_object_does_not_exist_or_not_authorized(self, mcp_server):
        """DRC-3052 / RECCE-73P: Object variant also matches permission_denied first."""
        server, _ = mcp_server
        assert (
            server._classify_db_error(
                "Database Error: Object 'STG_PRODUCT_ANALYTICS_EVENTS' does not exist or not authorized."
            )
            == "permission_denied"
        )

    def test_classify_snowflake_invalid_query_block(self, mcp_server):
        """DRC-3054 / RECCE-72T: Snowflake 002076 (42601) SQL compilation error."""
        server, _ = mcp_server
        assert server._classify_db_error("SQL compilation error: Invalid query block 'db_staging'") == "syntax_error"

    def test_classify_snowflake_column_count_mismatch(self, mcp_server):
        """DRC-3054 / RECCE-73R: Snowflake 002057 (42601) view definition mismatch."""
        server, _ = mcp_server
        assert (
            server._classify_db_error("SQL compilation error: View definition column count mismatch in MART_VISITS")
            == "syntax_error"
        )

    def test_classify_snowflake_invalid_identifier(self, mcp_server):
        """DRC-3053 / RECCE-8BZ: Snowflake 000904 (42000) invalid column reference."""
        server, _ = mcp_server
        assert server._classify_db_error("SQL compilation error: invalid identifier 'DBT_VALID_FROM'") == "syntax_error"

    def test_classify_recce_exception_model_not_found(self, mcp_server):
        """DRC-3051: RecceException from get_columns None guard should classify as table_not_found."""
        server, _ = mcp_server
        msg = "Model 'stg_orders' does not exist in base environment. Check that the model is in the manifest and catalog."
        assert server._classify_db_error(msg) == "table_not_found"

    @pytest.mark.asyncio
    async def test_classified_error_propagates(self, mcp_server):
        """Classified DB errors should still raise (SDK sets isError=True)"""
        server, mock_context = mcp_server
        mock_context.get_lineage_diff.side_effect = Exception("Object 'MY_TABLE' does not exist")

        with pytest.raises(Exception, match="does not exist"):
            await server._tool_lineage_diff({})

    @pytest.mark.asyncio
    async def test_unclassified_error_still_raises(self, mcp_server):
        """Unclassified errors should propagate (SDK sets isError=True)"""
        server, mock_context = mcp_server
        mock_context.get_lineage_diff.side_effect = Exception("Connection refused")

        with pytest.raises(Exception, match="Connection refused"):
            await server._tool_lineage_diff({})


class TestCallToolHandler:
    """Test the call_tool handler's error classification, logging, and metrics."""

    @staticmethod
    async def _invoke_call_tool(server, tool_name, arguments=None):
        """Invoke the registered call_tool handler directly via MCP Server internals."""
        return await invoke_call_tool(server, tool_name, arguments)

    @pytest.mark.asyncio
    async def test_classified_error_logs_warning(self, mcp_server, caplog):
        """Classified DB errors should log warning (not error) through call_tool handler."""
        import logging

        server, mock_context = mcp_server
        mock_context.get_lineage_diff.side_effect = Exception("Object 'MY_TABLE' does not exist")

        with caplog.at_level(logging.WARNING, logger="recce.mcp_server"):
            result = await self._invoke_call_tool(server, "lineage_diff")

        assert result.isError is True
        assert "Expected table_not_found error" in caplog.text

    @pytest.mark.asyncio
    async def test_unclassified_error_logs_error(self, mcp_server, caplog):
        """Unclassified errors should log error through call_tool handler."""
        import logging

        server, mock_context = mcp_server
        mock_context.get_lineage_diff.side_effect = Exception("Connection refused")

        with caplog.at_level(logging.ERROR, logger="recce.mcp_server"):
            result = await self._invoke_call_tool(server, "lineage_diff")

        assert result.isError is True
        assert "Error executing tool lineage_diff" in caplog.text

    @pytest.mark.asyncio
    async def test_classified_error_emits_sentry_metric(self, mcp_server):
        """Classified errors should emit sentry_metrics.count when sentry_sdk is available."""
        server, mock_context = mcp_server
        mock_context.get_lineage_diff.side_effect = Exception("Object 'MY_TABLE' does not exist")

        with patch("recce.mcp_server.sentry_metrics") as mock_metrics:
            await self._invoke_call_tool(server, "lineage_diff")
            mock_metrics.count.assert_called_once_with(
                "mcp.expected_error",
                1,
                attributes={"tool": "lineage_diff", "error_type": "table_not_found"},
            )

    @pytest.mark.asyncio
    async def test_classified_error_skips_metric_when_sentry_unavailable(self, mcp_server):
        """When sentry_metrics is None, no metric is emitted (no crash)."""
        server, mock_context = mcp_server
        mock_context.get_lineage_diff.side_effect = Exception("Object 'MY_TABLE' does not exist")

        with patch("recce.mcp_server.sentry_metrics", None):
            result = await self._invoke_call_tool(server, "lineage_diff")

        assert result.isError is True

    @pytest.mark.asyncio
    async def test_existing_tools_dispatch_via_call_tool(self, mcp_server):
        """Pre-existing tools dispatch correctly through the call_tool handler."""
        server, mock_context = mcp_server

        # schema_diff
        mock_lineage_diff = MagicMock()
        mock_lineage_diff.model_dump.return_value = {
            "base": {"nodes": {}, "parent_map": {}},
            "current": {"nodes": {}, "parent_map": {}},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        r = await self._invoke_call_tool(server, "schema_diff", {})
        assert r.isError is not True

        # row_count_diff
        with patch.object(RowCountDiffTask, "execute", return_value={"m": {"base": 1, "curr": 1}}):
            r = await self._invoke_call_tool(server, "row_count_diff", {"node_names": ["m"]})
        assert r.isError is not True

        # query
        mock_qr = MagicMock()
        mock_qr.model_dump.return_value = {"columns": ["c"], "data": [[1]]}
        with patch.object(QueryTask, "execute", return_value=mock_qr):
            r = await self._invoke_call_tool(server, "query", {"sql_template": "SELECT 1"})
        assert r.isError is not True

        # query_diff
        mock_qdr = MagicMock()
        mock_qdr.model_dump.return_value = {"diff": {"added": [], "removed": [], "modified": []}}
        with patch.object(QueryDiffTask, "execute", return_value=mock_qdr):
            r = await self._invoke_call_tool(server, "query_diff", {"sql_template": "SELECT 1"})
        assert r.isError is not True

        # profile_diff
        mock_pdr = MagicMock()
        mock_pdr.model_dump.return_value = {"columns": {}}
        with patch.object(ProfileDiffTask, "execute", return_value=mock_pdr):
            r = await self._invoke_call_tool(server, "profile_diff", {"model": "m"})
        assert r.isError is not True

        # list_checks
        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []
        mock_check_dao.status.return_value = {"total": 0, "approved": 0}
        with patch("recce.models.CheckDAO", return_value=mock_check_dao):
            r = await self._invoke_call_tool(server, "list_checks", {})
        assert r.isError is not True

        # run_check (successful dispatch via lineage_diff path)
        from uuid import uuid4

        from recce.models.types import LineageDiff, RunType

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.type = RunType.LINEAGE_DIFF
        mock_check.params = {}

        mock_ld = MagicMock(spec=LineageDiff)
        mock_ld.model_dump.return_value = {
            "base": {"nodes": {}, "parent_map": {}},
            "current": {"nodes": {}, "parent_map": {}},
            "diff": {},
        }
        mock_context.get_lineage_diff.return_value = mock_ld
        mock_context.adapter.select_nodes.return_value = set()

        mock_check_dao2 = MagicMock()
        mock_check_dao2.find_check_by_id.return_value = mock_check
        mock_run_dao = MagicMock()
        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao2),
            patch("recce.models.RunDAO", return_value=mock_run_dao),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            r = await self._invoke_call_tool(server, "run_check", {"check_id": str(check_id)})
        assert r.isError is not True

        # unknown tool
        r = await self._invoke_call_tool(server, "nonexistent_tool", {})
        assert r.isError is True

    @pytest.mark.asyncio
    async def test_create_check_dispatches_via_call_tool(self, mcp_server):
        """create_check dispatches correctly through call_tool handler."""
        server, mock_context = mcp_server
        from recce.models.types import RunStatus

        mock_check = MagicMock()
        mock_check.check_id = MagicMock()

        mock_run = MagicMock()
        mock_run.status = RunStatus.FINISHED
        mock_run.error = None

        mock_check_dao = MagicMock()
        mock_check_dao.list.return_value = []

        with (
            patch("recce.models.CheckDAO", return_value=mock_check_dao),
            patch("recce.apis.check_func.create_check_without_run", return_value=mock_check),
            patch("recce.apis.run_func.submit_run", return_value=(mock_run, asyncio.sleep(0))),
            patch("recce.apis.check_func.export_persistent_state"),
        ):
            r = await self._invoke_call_tool(
                server,
                "create_check",
                {
                    "type": "row_count_diff",
                    "params": {"node_names": ["m"]},
                    "name": "test",
                },
            )
        assert r.isError is not True

    @pytest.mark.asyncio
    async def test_new_syntax_error_logs_warning(self, mcp_server, caplog):
        """DRC-3053/3054: New SYNTAX_ERROR indicators should log warning through call_tool."""
        import logging

        server, mock_context = mcp_server
        mock_context.get_lineage_diff.side_effect = Exception(
            "SQL compilation error: invalid identifier 'DBT_VALID_FROM'"
        )
        with caplog.at_level(logging.WARNING, logger="recce.mcp_server"):
            result = await self._invoke_call_tool(server, "lineage_diff")
        assert result.isError is True
        assert "Expected syntax_error error" in caplog.text

    @pytest.mark.asyncio
    async def test_large_response_truncates_log(self, mcp_server):
        """Large tool responses are truncated in the debug log."""
        server, mock_context = mcp_server
        # Return a large result that serializes to >1000 chars
        large_result = {"data": "x" * 2000}
        with patch.object(RowCountDiffTask, "execute", return_value=large_result):
            r = await self._invoke_call_tool(server, "row_count_diff", {"node_names": ["m"]})
        assert r.isError is not True

    @pytest.mark.asyncio
    async def test_new_tools_dispatch_via_call_tool(self, mcp_server):
        """New tools dispatch correctly through the call_tool handler."""
        server, mock_context = mcp_server

        # value_diff
        mock_vd = MagicMock()
        mock_vd.model_dump.return_value = {"summary": {}, "data": {}}
        with patch.object(ValueDiffTask, "execute", return_value=mock_vd):
            r = await self._invoke_call_tool(server, "value_diff", {"model": "m", "primary_key": "id"})
        assert r.isError is not True

        # value_diff_detail
        mock_vdd = MagicMock()
        mock_vdd.model_dump.return_value = {"columns": [], "data": []}
        with patch.object(ValueDiffDetailTask, "execute", return_value=mock_vdd):
            r = await self._invoke_call_tool(server, "value_diff_detail", {"model": "m", "primary_key": "id"})
        assert r.isError is not True

        # top_k_diff
        with patch.object(TopKDiffTask, "execute", return_value={"base": {}, "current": {}}):
            r = await self._invoke_call_tool(server, "top_k_diff", {"model": "m", "column_name": "c"})
        assert r.isError is not True

        # histogram_diff
        mock_context.build_name_to_unique_id_index.return_value = {"m": "model.p.m"}
        mock_context.get_model.return_value = {"columns": {"c": {"name": "c", "type": "INTEGER"}}}
        with patch.object(HistogramDiffTask, "execute", return_value={"base": {}, "current": {}}):
            r = await self._invoke_call_tool(server, "histogram_diff", {"model": "m", "column_name": "c"})
        assert r.isError is not True

        # get_model
        mock_context.get_model.side_effect = [{"columns": {}}, {"columns": {}}]
        r = await self._invoke_call_tool(server, "get_model", {"model_id": "model.p.m"})
        assert r.isError is not True

        # get_cll
        mock_context.adapter_type = "dbt"
        mock_cll = MagicMock()
        mock_cll.model_dump.return_value = {"nodes": {}, "columns": {}, "parent_map": {}, "child_map": {}}
        mock_context.adapter.get_cll.return_value = mock_cll
        r = await self._invoke_call_tool(server, "get_cll", {})
        assert r.isError is not True

        # get_server_info
        mock_context.adapter_type = "dbt"
        mock_context.review_mode = False
        mock_context.support_tasks.return_value = {}
        mock_context.state_loader = None
        r = await self._invoke_call_tool(server, "get_server_info", {})
        assert r.isError is not True

        # select_nodes
        mock_context.adapter_type = "dbt"
        mock_context.adapter.select_nodes.return_value = {"model.p.m"}
        r = await self._invoke_call_tool(server, "select_nodes", {})
        assert r.isError is not True


class TestLineageDiffEdgeCases:
    """Test edge cases in _tool_lineage_diff"""

    @pytest.mark.asyncio
    async def test_lineage_diff_missing_base_env(self, mcp_server):
        """When lineage_diff has no 'base' key, the loop should skip it (line 549)."""
        server, mock_context = mcp_server
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            # Only "current", no "base"
            "current": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "config": {"materialized": "table"},
                    },
                },
                "parent_map": {"model.project.model_a": []},
            },
            "diff": {},
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff
        mock_context.adapter.select_nodes.return_value = {"model.project.model_a"}

        result = await server._tool_lineage_diff({})

        assert "nodes" in result
        assert len(result["nodes"]["data"]) == 1


class TestSchemaDiffEdgeCases:
    """Test edge cases in _tool_schema_diff for removed and modified columns."""

    @pytest.mark.asyncio
    async def test_schema_diff_removed_column(self, mcp_server):
        """Column in base but not in current should be reported as 'removed' (line 673)."""
        server, mock_context = mcp_server
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "config": {"materialized": "table"},
                        "catalog_status": "covered",
                        "columns": {
                            "id": {"name": "id", "type": "integer"},
                            "legacy_col": {"name": "legacy_col", "type": "text"},
                        },
                    },
                },
            },
            "current": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "config": {"materialized": "table"},
                        "catalog_status": "covered",
                        "columns": {
                            "id": {"name": "id", "type": "integer"},
                        },
                    },
                },
            },
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff

        result = await server._tool_schema_diff({})

        changes = result["data"]
        assert len(changes) == 1
        # data tuple: (node_id, column, change_status)
        assert changes[0][1] == "legacy_col"
        assert changes[0][2] == "removed"

    @pytest.mark.asyncio
    async def test_schema_diff_modified_column_type(self, mcp_server):
        """Column with different type should be reported as 'modified' (line 680)."""
        server, mock_context = mcp_server
        mock_lineage_diff = MagicMock(spec=LineageDiff)
        mock_lineage_diff.model_dump.return_value = {
            "base": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "config": {"materialized": "table"},
                        "catalog_status": "covered",
                        "columns": {
                            "id": {"name": "id", "type": "integer"},
                            "amount": {"name": "amount", "type": "integer"},
                        },
                    },
                },
            },
            "current": {
                "nodes": {
                    "model.project.model_a": {
                        "name": "model_a",
                        "resource_type": "model",
                        "config": {"materialized": "table"},
                        "catalog_status": "covered",
                        "columns": {
                            "id": {"name": "id", "type": "integer"},
                            "amount": {"name": "amount", "type": "float"},
                        },
                    },
                },
            },
        }
        mock_context.get_lineage_diff.return_value = mock_lineage_diff

        result = await server._tool_schema_diff({})

        changes = result["data"]
        assert len(changes) == 1
        assert changes[0][1] == "amount"
        assert changes[0][2] == "modified"


class TestRunCheckEdgeCases:
    """Test edge cases in _tool_run_check."""

    @pytest.mark.asyncio
    async def test_run_check_missing_check_id(self, mcp_server):
        """run_check without check_id should raise ValueError (line 792)."""
        server, _ = mcp_server
        with pytest.raises(ValueError, match="check_id is required"):
            await server._tool_run_check({})

    @pytest.mark.asyncio
    async def test_run_check_recce_exception(self, mcp_server):
        """RecceException from submit_run should be wrapped in ValueError (lines 808-809)."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.exceptions import RecceException
        from recce.models.types import RunType

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.type = RunType.ROW_COUNT_DIFF
        mock_check.params = {"node_names": ["model_a"]}

        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check

        with patch("recce.models.CheckDAO", return_value=mock_check_dao):
            with patch("recce.apis.run_func.submit_run", side_effect=RecceException("Task execution failed")):
                with pytest.raises(ValueError, match="Task execution failed"):
                    await server._tool_run_check({"check_id": str(check_id)})

    @pytest.mark.asyncio
    async def test_run_check_metadata_branch_recce_exception(self, mcp_server):
        """RecceException from _tool_lineage_diff in metadata branch should be wrapped in ValueError."""
        server, _ = mcp_server
        from uuid import uuid4

        from recce.exceptions import RecceException
        from recce.models.types import RunType

        check_id = uuid4()
        mock_check = MagicMock()
        mock_check.check_id = check_id
        mock_check.type = RunType.LINEAGE_DIFF
        mock_check.params = {}

        mock_check_dao = MagicMock()
        mock_check_dao.find_check_by_id.return_value = mock_check

        with patch("recce.models.CheckDAO", return_value=mock_check_dao):
            with patch.object(server, "_tool_lineage_diff", side_effect=RecceException("Lineage data unavailable")):
                with pytest.raises(ValueError, match="Lineage data unavailable"):
                    await server._tool_run_check({"check_id": str(check_id)})


class TestQueryRowCountDbtErrors:
    """Test _query_row_count error classification in the dbt path (lines 141, 154)."""

    @staticmethod
    def _make_mock_adapter(execute_side_effect=None):
        """Create a mock dbt adapter that passes through to execute()."""
        adapter = MagicMock()
        node = MagicMock()
        node.resource_type = "model"
        node.config.materialized = "table"
        adapter.find_node_by_name.return_value = node
        adapter.create_relation.return_value = "test_schema.test_model"
        adapter.generate_sql.return_value = "SELECT count(*) FROM test_schema.test_model"
        if execute_side_effect:
            adapter.execute.side_effect = execute_side_effect
        return adapter

    def test_permission_denied_error(self):
        """PERMISSION_DENIED error returns permission_denied status (line 141)."""
        from recce.tasks.rowcount import RowCountStatus, _query_row_count

        adapter = self._make_mock_adapter(
            execute_side_effect=Exception("SQL access control error: Insufficient privileges to operate on table")
        )
        result = _query_row_count(adapter, "test_model")
        assert result["status"] == RowCountStatus.PERMISSION_DENIED
        assert result["count"] is None
        assert "Permission denied" in result["message"]

    def test_table_not_found_error(self):
        """TABLE_NOT_FOUND error returns table_not_found status (line 154)."""
        from recce.tasks.rowcount import RowCountStatus, _query_row_count

        adapter = self._make_mock_adapter(execute_side_effect=Exception("Object 'ANALYTICS.ORDERS' does not exist"))
        result = _query_row_count(adapter, "test_model")
        assert result["status"] == RowCountStatus.TABLE_NOT_FOUND
        assert result["count"] is None
        assert "not found" in result["message"]


class TestImpactAnalysisRegistration:
    """Test impact_analysis tool registration."""

    @pytest.mark.asyncio
    async def test_impact_analysis_in_tool_list(self, mcp_server):
        server, mock_context = mcp_server
        tool_names = [t.name for t in await invoke_list_tools(server)]
        assert "impact_analysis" in tool_names

    @pytest.mark.asyncio
    async def test_impact_analysis_schema_has_select(self, mcp_server):
        server, mock_context = mcp_server
        tool = next(t for t in await invoke_list_tools(server) if t.name == "impact_analysis")
        assert "select" in input_schema(tool)["properties"]
        assert "skip_value_diff" in input_schema(tool)["properties"]
        assert "skip_downstream_value_diff" in input_schema(tool)["properties"]


class TestImpactAnalysisBehavior:
    """Test impact_analysis behavioral logic: data_impact, downstream value_diff."""

    # ---------------------------------------------------------------------------
    # Mock setup helpers
    # ---------------------------------------------------------------------------

    LINEAGE_DIFF_DATA = {
        "base": {
            "nodes": {
                "model.project.modified_model": {
                    "name": "modified_model",
                    "config": {"materialized": "table"},
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "amount": {"type": "DECIMAL"},
                    },
                },
                "model.project.downstream_model": {
                    "name": "downstream_model",
                    "config": {"materialized": "table"},
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "total": {"type": "DECIMAL"},
                    },
                },
                "model.project.view_model": {
                    "name": "view_model",
                    "config": {"materialized": "view"},
                    "columns": {},
                },
            },
            "parent_map": {},
        },
        "current": {
            "nodes": {
                "model.project.modified_model": {
                    "name": "modified_model",
                    "config": {"materialized": "table"},
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "amount": {"type": "DECIMAL"},
                    },
                },
                "model.project.downstream_model": {
                    "name": "downstream_model",
                    "config": {"materialized": "table"},
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "total": {"type": "DECIMAL"},
                    },
                },
                "model.project.view_model": {
                    "name": "view_model",
                    "config": {"materialized": "view"},
                    "columns": {},
                },
            },
            "parent_map": {},
        },
        "diff": {
            "model.project.modified_model": {"change_status": "modified"},
        },
    }

    @staticmethod
    def _make_mock_adapter():
        """Return a mock adapter with all value_diff and row_count hooks wired up."""
        adapter = MagicMock()

        def mock_select_nodes(select=""):
            if any(
                s in select
                for s in [
                    "state:modified.body+",
                    "state:modified.macros+",
                    "state:modified.contract+",
                ]
            ):
                return {
                    "model.project.modified_model",
                    "model.project.downstream_model",
                    "model.project.view_model",
                }
            elif select == "state:modified":
                return {"model.project.modified_model"}
            return set()

        adapter.select_nodes.side_effect = mock_select_nodes

        def mock_get_model(node_id):
            models = {
                "model.project.modified_model": {
                    "primary_key": "id",
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "amount": {"type": "DECIMAL"},
                    },
                },
                "model.project.downstream_model": {
                    "primary_key": "id",
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "total": {"type": "DECIMAL"},
                    },
                },
            }
            return models.get(node_id, {})

        adapter.get_model.side_effect = mock_get_model
        adapter.create_relation.return_value = "some_relation"
        # connection_named is used as a context manager — MagicMock supports this natively
        return adapter

    @staticmethod
    def _make_execute_side_effect(modified_has_changes=True):
        """
        Return a side_effect callable for adapter.execute(query, fetch=True).

        Dispatches on query content (model name in SQL) rather than call order,
        because impacted_models iteration order depends on dict/set ordering.

        Row layout per model:
        - modified_model (non-pk col: amount): [rows_added, rows_removed, rows_changed, amount__changed, amount__base_mean, amount__curr_mean]
        - downstream_model (non-pk col: total): [rows_added, rows_removed, rows_changed, total__changed, total__base_mean, total__curr_mean]
        """

        def side_effect(query, fetch=False):
            # Dispatch on column names in the SQL (create_relation returns a
            # generic mock, so model name won't appear in query).
            # modified_model has column "amount"; downstream_model has "total".
            q = str(query)
            if '"amount"' in q:
                # modified_model
                if modified_has_changes:
                    row = [0, 0, 5, 5, 10.0, 15.0]  # 5 rows changed
                else:
                    row = [0, 0, 0, 0, 10.0, 10.0]
            else:
                # downstream_model (column "total") — zero changes
                row = [0, 0, 0, 0, 5.0, 5.0]
            table = MagicMock()
            table.__len__ = MagicMock(return_value=1)
            table.__getitem__ = MagicMock(side_effect=lambda i: row if i == 0 else None)
            return (None, table)

        return side_effect

    @pytest.fixture
    def setup_impact_mocks(self, mcp_server):
        """Fixture that yields (server, mock_context) with all impact_analysis mocks wired."""
        server, mock_context = mcp_server

        mock_context.get_lineage_diff.return_value = MagicMock(
            model_dump=MagicMock(return_value=self.LINEAGE_DIFF_DATA)
        )

        adapter = self._make_mock_adapter()
        adapter.execute.side_effect = self._make_execute_side_effect(modified_has_changes=True)
        mock_context.adapter = adapter

        return server, mock_context

    @staticmethod
    async def _call_impact_analysis(server, **extra_args):
        """Invoke impact_analysis via the MCP call_tool handler."""
        result = await invoke_call_tool(server, "impact_analysis", extra_args)
        import json

        return json.loads(result.content[0].text)

    # ---------------------------------------------------------------------------
    # Tests
    # ---------------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_all_models_have_data_impact(self, setup_impact_mocks):
        """Every model in confirmed_impacted_models must have a data_impact field."""
        server, mock_context = setup_impact_mocks
        valid_values = {"confirmed", "none", "potential"}

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        assert "confirmed_impacted_models" in result
        assert len(result["confirmed_impacted_models"]) > 0
        for model in result["confirmed_impacted_models"]:
            assert "data_impact" in model, f"model {model['name']} missing data_impact"
            assert (
                model["data_impact"] in valid_values
            ), f"model {model['name']} has invalid data_impact: {model['data_impact']}"

    @pytest.mark.asyncio
    async def test_data_impact_confirmed_when_value_changes_exist(self, setup_impact_mocks):
        """Modified model with rows_changed > 0 → data_impact='confirmed'."""
        server, mock_context = setup_impact_mocks
        # adapter.execute already set to return 5 rows_changed for modified_model

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        models_by_name = {m["name"]: m for m in result["confirmed_impacted_models"]}
        assert "modified_model" in models_by_name
        modified = models_by_name["modified_model"]
        assert modified["data_impact"] == "confirmed"
        assert modified["value_diff"] is not None
        assert modified["value_diff"]["affected_row_count"] == 5
        # confirmed models with low change ratio → next_action is None
        # (next_action only set for potential, or confirmed with high change ratio)

    @pytest.mark.asyncio
    async def test_data_impact_none_when_zero_changes(self, setup_impact_mocks):
        """Downstream model with all-zero value_diff → data_impact='none'."""
        server, mock_context = setup_impact_mocks

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        models_by_name = {m["name"]: m for m in result["confirmed_impacted_models"]}
        assert "downstream_model" in models_by_name
        downstream = models_by_name["downstream_model"]
        assert downstream["data_impact"] == "none"
        assert downstream["value_diff"] is not None
        assert downstream["value_diff"]["affected_row_count"] == 0

    @pytest.mark.asyncio
    async def test_potential_has_null_affected_row_count(self, setup_impact_mocks):
        """Views (no value_diff) → data_impact='potential', affected_row_count=None.

        Even if row_count.delta exists, affected_row_count should remain None for
        potential models to avoid misleading callers.
        """
        server, mock_context = setup_impact_mocks
        # Give view_model a non-zero row_count delta to confirm the override to null
        row_count_data = {
            "view_model": {"base": 100, "curr": 110},
            "modified_model": {"base": 50, "curr": 50},
            "downstream_model": {"base": 50, "curr": 50},
        }

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value=row_count_data),
        ):
            result = await self._call_impact_analysis(server)

        models_by_name = {m["name"]: m for m in result["confirmed_impacted_models"]}
        assert "view_model" in models_by_name
        view = models_by_name["view_model"]
        assert view["data_impact"] == "potential"
        assert view["affected_row_count"] is None
        # Potential models always get next_action
        assert view["next_action"] is not None
        assert view["next_action"]["tool"] == "profile_diff"

    @pytest.mark.asyncio
    async def test_guidance_is_descriptive(self, setup_impact_mocks):
        """_guidance must describe data_impact without containing forbidden control text."""
        server, mock_context = setup_impact_mocks

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        assert "_guidance" in result
        guidance = result["_guidance"]
        assert "data_impact" in guidance
        assert "next_action" in guidance
        assert "DO NOT OVERRIDE" not in guidance

    @pytest.mark.asyncio
    async def test_skip_downstream_value_diff(self, mcp_server):
        """skip_downstream_value_diff=True: downstream tables get value_diff=None, data_impact='potential'."""
        server, mock_context = mcp_server

        mock_context.get_lineage_diff.return_value = MagicMock(
            model_dump=MagicMock(return_value=self.LINEAGE_DIFF_DATA)
        )

        adapter = self._make_mock_adapter()
        # Only ONE call expected — for modified_model only
        execute_side_effect = self._make_execute_side_effect(modified_has_changes=True)
        adapter.execute.side_effect = execute_side_effect
        mock_context.adapter = adapter

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server, skip_downstream_value_diff=True)

        models_by_name = {m["name"]: m for m in result["confirmed_impacted_models"]}

        # Modified model still gets value_diff
        assert models_by_name["modified_model"]["value_diff"] is not None
        assert models_by_name["modified_model"]["data_impact"] == "confirmed"

        # Downstream table: skipped → potential with next_action
        assert models_by_name["downstream_model"]["value_diff"] is None
        assert models_by_name["downstream_model"]["data_impact"] == "potential"
        assert models_by_name["downstream_model"]["next_action"] is not None
        assert models_by_name["downstream_model"]["next_action"]["priority"] == "medium"

    @pytest.mark.asyncio
    async def test_skip_value_diff_takes_precedence(self, mcp_server):
        """skip_value_diff=True: ALL models get value_diff=None, data_impact='potential'."""
        server, mock_context = mcp_server

        mock_context.get_lineage_diff.return_value = MagicMock(
            model_dump=MagicMock(return_value=self.LINEAGE_DIFF_DATA)
        )

        adapter = self._make_mock_adapter()
        mock_context.adapter = adapter

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server, skip_value_diff=True, skip_downstream_value_diff=False)

        # adapter.execute should NOT have been called at all
        adapter.execute.assert_not_called()

        for model in result["confirmed_impacted_models"]:
            assert (
                model["value_diff"] is None
            ), f"model {model['name']} should have value_diff=None when skip_value_diff=True"
            assert (
                model["data_impact"] == "potential"
            ), f"model {model['name']} should have data_impact='potential' when skip_value_diff=True"

    @pytest.mark.asyncio
    async def test_confirmed_low_change_ratio_has_null_next_action(self, setup_impact_mocks):
        """Confirmed model with low change ratio → next_action=None."""
        server, mock_context = setup_impact_mocks

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        models_by_name = {m["name"]: m for m in result["confirmed_impacted_models"]}
        modified = models_by_name["modified_model"]
        assert modified["data_impact"] == "confirmed"
        # Mock has 5 rows_changed out of many — not high ratio → null next_action
        assert modified["next_action"] is None

    @pytest.mark.asyncio
    async def test_none_data_impact_has_null_next_action(self, setup_impact_mocks):
        """data_impact='none' (zero changes) → next_action=None."""
        server, mock_context = setup_impact_mocks

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        models_by_name = {m["name"]: m for m in result["confirmed_impacted_models"]}
        downstream = models_by_name["downstream_model"]
        assert downstream["data_impact"] == "none"
        assert downstream["next_action"] is None

    @pytest.mark.asyncio
    async def test_next_action_has_all_required_fields(self, setup_impact_mocks):
        """next_action when present must have tool, columns, reason, priority."""
        server, mock_context = setup_impact_mocks

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        for model in result["confirmed_impacted_models"]:
            if model["next_action"] is not None:
                na = model["next_action"]
                assert "tool" in na, f"{model['name']}: missing tool"
                assert "reason" in na, f"{model['name']}: missing reason"
                assert "priority" in na, f"{model['name']}: missing priority"
                assert na["priority"] in ("high", "medium", "low"), f"{model['name']}: invalid priority"
                assert "columns" in na, f"{model['name']}: missing columns key"

    @pytest.mark.asyncio
    async def test_response_uses_new_field_names(self, setup_impact_mocks):
        """Response must use max_affected_row_count, not total_affected or suggested_deep_dives."""
        server, mock_context = setup_impact_mocks

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await self._call_impact_analysis(server)

        assert "max_affected_row_count" in result
        assert "total_affected_row_count" not in result
        assert "suggested_deep_dives" not in result

    ONE_SIDED_LINEAGE_DIFF_DATA = {
        "base": {
            "nodes": {
                "model.project.deleted_model": {
                    "name": "deleted_model",
                    "resource_type": "model",
                    "config": {"materialized": "table"},
                    "catalog_status": "covered",
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "gone": {"type": "TEXT"},
                    },
                },
            },
            "parent_map": {},
        },
        "current": {
            "nodes": {
                "model.project.new_model": {
                    "name": "new_model",
                    "resource_type": "model",
                    "config": {"materialized": "table"},
                    "catalog_status": "covered",
                    "columns": {
                        "id": {"type": "INTEGER"},
                        "new_col": {"type": "TEXT"},
                    },
                },
            },
            "parent_map": {},
        },
        "diff": {
            "model.project.new_model": {"change_status": "added"},
            "model.project.deleted_model": {"change_status": "removed"},
        },
    }

    @pytest.mark.asyncio
    async def test_one_sided_models_keep_their_column_changes(self, mcp_server):
        """An added or removed model is an observation, not a coverage gap.

        schema_diff pre-filters to nodes present in BOTH lineages, so a one-sided
        node never reaches its absence guard. impact_analysis has no such filter:
        an added model has no base side and a removed model has no current side,
        which looks exactly like a model the run did not build. But a new model's
        columns really are all added and a deleted model's really are all removed
        — reporting those as unchecked discards real findings.
        """
        server, mock_context = mcp_server

        mock_context.get_lineage_diff.return_value = MagicMock(
            model_dump=MagicMock(return_value=self.ONE_SIDED_LINEAGE_DIFF_DATA)
        )

        adapter = MagicMock()

        def mock_select_nodes(select=""):
            if select == "state:modified":
                return set()
            return {"model.project.new_model", "model.project.deleted_model"}

        adapter.select_nodes.side_effect = mock_select_nodes
        adapter.get_model.return_value = {}
        mock_context.adapter = adapter

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await server._tool_impact_analysis({"skip_value_diff": True})

        assert result["errors"] == []
        by_name = {model["name"]: model for model in result["confirmed_impacted_models"]}
        assert set(by_name) == {"new_model", "deleted_model"}

        added = by_name["new_model"]["schema_changes"]
        assert added is not None, "an added model's columns were reported as unchecked"
        assert sorted(change["column"] for change in added) == ["id", "new_col"]
        assert {change["change_status"] for change in added} == {"added"}

        removed = by_name["deleted_model"]["schema_changes"]
        assert removed is not None, "a removed model's columns were reported as unchecked"
        assert sorted(change["column"] for change in removed) == ["gone", "id"]
        assert {change["change_status"] for change in removed} == {"removed"}

        coverage = result["schema_coverage"]
        assert coverage["unchecked_nodes"] == []
        assert coverage["status"] == "complete", "one-sided models were counted as a coverage gap"

    @pytest.mark.asyncio
    async def test_impact_analysis_keeps_verified_schema_changes_and_nulls_unchecked_models(self, mcp_server):
        server, mock_context = mcp_server
        verified_id = "model.project.verified"
        unchecked_id = "model.project.not_rebuilt"

        def node(name, status, columns):
            return {
                "name": name,
                "resource_type": "model",
                "config": {"materialized": "table"},
                "catalog_status": status,
                "columns": {column: {"type": "TEXT"} for column in columns},
            }

        mock_context.get_lineage_diff.return_value = MagicMock(
            model_dump=MagicMock(
                return_value={
                    "base": {
                        "nodes": {
                            verified_id: node("verified", "covered", ["id", "removed"]),
                            unchecked_id: node("not_rebuilt", "covered", ["id", "not_removed"]),
                        },
                        "parent_map": {},
                    },
                    "current": {
                        "nodes": {
                            verified_id: node("verified", "covered", ["id"]),
                            unchecked_id: node("not_rebuilt", "unchecked", ["id"]),
                        },
                        "parent_map": {},
                    },
                    "diff": {
                        verified_id: {"change_status": "modified"},
                        unchecked_id: {"change_status": "modified"},
                    },
                }
            )
        )

        adapter = MagicMock()
        adapter.select_nodes.return_value = {verified_id, unchecked_id}
        adapter.get_model.return_value = {}
        mock_context.adapter = adapter

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await server._tool_impact_analysis({"skip_value_diff": True})

        assert result["errors"] == []
        by_name = {model["name"]: model for model in result["confirmed_impacted_models"]}
        assert by_name["verified"]["schema_changes"] == [{"column": "removed", "change_status": "removed"}]
        assert by_name["not_rebuilt"]["schema_changes"] is None
        assert result["schema_coverage"] == {
            "status": "partial",
            "unchecked_nodes": [unchecked_id],
            "unchecked_node_count": 1,
            "more": False,
        }

    @pytest.mark.asyncio
    async def test_ephemeral_model_is_not_a_coverage_gap(self, mcp_server):
        """An ephemeral model is inlined as a CTE, so it never enters the catalog.

        It reaches impact_analysis like any other model, but "no columns on
        either side" is its normal state rather than something the run skipped.
        So it must not be named in `unchecked_nodes`, which would pin any
        project owning one to "partial" forever.

        It is the only model here, so nothing in this run was comparable and
        the coverage as a whole is unknown — not "complete", which would be a
        clean bill of health for a comparison that looked at nothing. That an
        ephemeral model does not drag a real selection off "complete" is pinned
        in tests/test_artifact_health.py.
        """
        server, mock_context = mcp_server

        ephemeral_node = {
            "name": "inlined",
            "resource_type": "model",
            "config": {"materialized": "ephemeral"},
            "catalog_status": "not_applicable",
        }
        mock_context.get_lineage_diff.return_value = MagicMock(
            model_dump=MagicMock(
                return_value={
                    "base": {"nodes": {"model.project.inlined": ephemeral_node}, "parent_map": {}},
                    "current": {"nodes": {"model.project.inlined": ephemeral_node}, "parent_map": {}},
                    "diff": {},
                }
            )
        )

        adapter = MagicMock()
        adapter.select_nodes.side_effect = lambda select="": (
            set() if select == "state:modified" else {"model.project.inlined"}
        )
        adapter.get_model.return_value = {}
        mock_context.adapter = adapter

        with (
            patch("recce.mcp_server.sentry_metrics", None),
            patch.object(RowCountDiffTask, "execute", return_value={}),
        ):
            result = await server._tool_impact_analysis({"skip_value_diff": True})

        assert result["errors"] == []
        coverage = result["schema_coverage"]
        assert coverage["unchecked_nodes"] == [], "an ephemeral model was counted as a coverage gap"
        assert coverage["unchecked_node_count"] == 0
        assert coverage["status"] == "unknown", "a comparison that covered nothing claimed a clean result"


class TestLocalModeRunBacked:
    """DRC-3634: local-mode ad-hoc diff tools must persist Runs to the in-process
    RecceContext and surface run_id in the tool result — matching the shape of
    CloudBackend._tool_run_backed (commit 98670f9e)."""

    @pytest.fixture(autouse=True)
    def _setup_default_context(self, request):
        """Set a minimal RecceContext as the default_context for RunDAO access,
        then tear it down after each test to avoid cross-test pollution."""
        from recce.core import set_default_context

        mock_adapter = MagicMock()
        mock_adapter.adapter_type = "dbt"
        context = RecceContext(adapter_type="dbt", adapter=mock_adapter, runs=[])
        set_default_context(context)
        # Expose context on the test instance so individual tests can inspect runs.
        request.instance._test_context = context
        yield
        set_default_context(None)

    @property
    def _context(self):
        return self._test_context

    @pytest.fixture
    def server(self):
        """RecceMCPServer backed by the context set up in _setup_default_context."""
        # _setup_default_context runs before server fixture because autouse=True.
        context = self._test_context
        return RecceMCPServer(context)

    # ------------------------------------------------------------------
    # row_count_diff
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_row_count_diff_returns_model_rows_alongside_run_id(self, server):
        """row_count_diff adds run_id *next to* the model-keyed rows (DRC-3634).

        The task returns one entry per model, keyed by model name, each carrying
        independent base/curr counts. The citation run_id is an extra key — an
        agent still has to see every model's own numbers, so the whole payload is
        asserted rather than just the presence of run_id.
        """
        from uuid import UUID

        mock_raw = {
            "orders": {"base": 100, "curr": 105, "base_meta": None, "curr_meta": None},
            "customers": {"base": 7, "curr": 0, "base_meta": None, "curr_meta": None},
        }
        with patch.object(RowCountDiffTask, "execute", return_value=mock_raw):
            result = await server._tool_row_count_diff({"node_names": ["orders", "customers"]})

        persisted_run_id = str(self._context.runs[0].run_id)
        assert result == {
            "orders": {"base": 100, "curr": 105, "base_meta": None, "curr_meta": None},
            "customers": {"base": 7, "curr": 0, "base_meta": None, "curr_meta": None},
            "run_id": persisted_run_id,
        }
        # The citation id must resolve to the persisted Run, not be a fresh uuid.
        assert UUID(result["run_id"]) == self._context.runs[0].run_id

    @pytest.mark.asyncio
    async def test_row_count_diff_persists_run_in_context(self, server):
        """row_count_diff must create a Run in context.runs (DRC-3634)."""
        mock_raw = {"results": []}
        with patch.object(RowCountDiffTask, "execute", return_value=mock_raw):
            result = await server._tool_row_count_diff({"node_names": ["orders"]})
        assert len(self._context.runs) == 1, "exactly one Run must be persisted"
        assert str(self._context.runs[0].run_id) == result["run_id"]

    # ------------------------------------------------------------------
    # query (current env — run_type "query")
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_query_returns_run_id(self, server):
        """query in local mode surfaces run_id in the result (DRC-3634)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"columns": ["id"], "data": [[1]]}
        with patch("recce.tasks.query.QueryTask.execute", return_value=mock_model):
            result = await server._tool_query({"sql_template": "SELECT 1", "base": False})
        assert "run_id" in result

    @pytest.mark.asyncio
    async def test_query_persists_run_type_query(self, server):
        """query (base=False) must persist a run with type 'query' (DRC-3634)."""
        from recce.models.types import RunType

        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"columns": ["id"], "data": [[1]]}
        with patch("recce.tasks.query.QueryTask.execute", return_value=mock_model):
            await server._tool_query({"sql_template": "SELECT 1", "base": False})
        assert len(self._context.runs) == 1
        assert self._context.runs[0].type == RunType.QUERY

    @pytest.mark.asyncio
    async def test_query_base_persists_run_type_query_base(self, server):
        """query (base=True) must persist a run with type 'query_base' (DRC-3634)."""
        from recce.models.types import RunType

        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"columns": ["id"], "data": [[1]]}
        with patch("recce.tasks.query.QueryBaseTask.execute", return_value=mock_model):
            result = await server._tool_query({"sql_template": "SELECT 1", "base": True})
        assert "run_id" in result
        assert len(self._context.runs) == 1
        assert self._context.runs[0].type == RunType.QUERY_BASE

    # ------------------------------------------------------------------
    # query_diff
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_query_diff_returns_run_id(self, server):
        """query_diff in local mode surfaces run_id in the result (DRC-3634)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"diff": {"added": [], "removed": [], "modified": []}}
        with patch.object(QueryDiffTask, "execute", return_value=mock_model):
            result = await server._tool_query_diff(
                {"sql_template": "SELECT * FROM {{ ref('m') }}", "primary_keys": ["id"]}
            )
        assert "run_id" in result

    @pytest.mark.asyncio
    async def test_query_diff_persists_run_in_context(self, server):
        """query_diff must create a Run in context.runs (DRC-3634)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"diff": {}}
        with patch.object(QueryDiffTask, "execute", return_value=mock_model):
            result = await server._tool_query_diff(
                {"sql_template": "SELECT id FROM {{ ref('m') }}", "primary_keys": ["id"]}
            )
        assert len(self._context.runs) == 1
        assert str(self._context.runs[0].run_id) == result["run_id"]

    # ------------------------------------------------------------------
    # profile_diff
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_profile_diff_returns_run_id(self, server):
        """profile_diff in local mode surfaces run_id in the result (DRC-3634)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"columns": {"id": {"base": {}, "current": {}}}}
        with patch.object(ProfileDiffTask, "execute", return_value=mock_model):
            result = await server._tool_profile_diff({"model": "orders"})
        assert "run_id" in result

    @pytest.mark.asyncio
    async def test_profile_diff_persists_run_in_context(self, server):
        """profile_diff must create a Run in context.runs (DRC-3634)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"columns": {}}
        with patch.object(ProfileDiffTask, "execute", return_value=mock_model):
            result = await server._tool_profile_diff({"model": "orders"})
        assert len(self._context.runs) == 1
        assert str(self._context.runs[0].run_id) == result["run_id"]

    # ------------------------------------------------------------------
    # value_diff
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_value_diff_returns_run_id(self, server):
        """value_diff in local mode surfaces run_id in the result (DRC-3634)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"summary": {"total": 10}, "data": {}}
        with patch.object(ValueDiffTask, "execute", return_value=mock_model):
            result = await server._tool_value_diff({"model": "orders", "primary_key": "id"})
        assert "run_id" in result

    @pytest.mark.asyncio
    async def test_value_diff_persists_run_in_context(self, server):
        """value_diff must create a Run in context.runs (DRC-3634)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"summary": {}, "data": {}}
        with patch.object(ValueDiffTask, "execute", return_value=mock_model):
            result = await server._tool_value_diff({"model": "orders", "primary_key": "id"})
        assert len(self._context.runs) == 1
        assert str(self._context.runs[0].run_id) == result["run_id"]

    # ------------------------------------------------------------------
    # Isolation: existing tools without run-backed behavior unchanged
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        "tool_method, task_cls, args",
        [
            ("_tool_value_diff_detail", ValueDiffDetailTask, {"model": "orders", "primary_key": "id"}),
            ("_tool_top_k_diff", TopKDiffTask, {"model": "orders", "column_name": "status"}),
            ("_tool_histogram_diff", HistogramDiffTask, {"model": "orders", "column_name": "status"}),
        ],
    )
    @pytest.mark.asyncio
    async def test_non_run_backed_tools_have_no_run_id(self, server, tool_method, task_cls, args):
        """Tools outside the 5 rerouted run-backed locals must NOT carry run_id — the
        tool descriptions only promise run_id for those five (DRC-3532/3634 scope boundary)."""
        mock_model = MagicMock()
        mock_model.model_dump.return_value = {"columns": ["id"], "data": [[1]]}
        # histogram_diff resolves column type from model metadata before running the task;
        # patch those lookups so the boundary assertion is the only thing under test.
        with (
            patch.object(task_cls, "execute", return_value=mock_model),
            patch.object(RecceContext, "build_name_to_unique_id_index", return_value={"orders": "model.p.orders"}),
            patch.object(
                RecceContext,
                "get_model",
                return_value={"columns": {"status": {"name": "status", "type": "INTEGER"}}},
            ),
        ):
            result = await getattr(server, tool_method)(args)
        assert "run_id" not in result, f"{tool_method} is outside the run-backed scope"

    @pytest.mark.asyncio
    async def test_run_id_does_not_clobber_model_named_run_id(self, server):
        """Collision guard (DRC-3532): row_count_diff returns a model-name-keyed dict, so a
        dbt model literally named ``run_id`` collides with the citation key. The model's
        real row-count data must be preserved, NOT overwritten by the citation UUID."""
        model_named_run_id = {"run_id": {"base": 100, "curr": 105, "base_meta": None, "curr_meta": None}}
        with patch.object(RowCountDiffTask, "execute", return_value=model_named_run_id):
            result = await server._tool_row_count_diff({"node_names": ["run_id"]})
        assert result["run_id"] == {"base": 100, "curr": 105, "base_meta": None, "curr_meta": None}

    # ------------------------------------------------------------------
    # Error surfacing: a failing run must raise, not return a success-shaped {run_id}
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_failing_run_surfaces_error_not_run_id(self, server):
        """A raising task must surface the error, NOT collapse into a success-shaped
        ``{"run_id": ...}`` dict (DRC-3634 regression).

        ``submit_run.fn`` catches non-DuckDBExternalAccessBlocked exceptions, records
        ``run.status=FAILED`` / ``run.error``, and returns None — so the awaited future
        resolves cleanly. ``_tool_run_backed_local`` must inspect ``run.status`` and
        re-raise; otherwise a failed query (bad SQL / missing model / permission denied)
        returns an empty *success* and a citation agent reports "no diff" for a run that
        actually errored.
        """
        with patch.object(
            QueryDiffTask,
            "execute",
            side_effect=Exception('Referenced column "bad_col" not found'),
        ):
            with pytest.raises(Exception) as exc_info:
                await server._tool_query_diff(
                    {"sql_template": "SELECT bad_col FROM {{ ref('orders') }}", "primary_keys": ["id"]}
                )
        # Query errors must not disclose raw exception text through MCP.
        assert str(exc_info.value) == "Query failed. Check the query and try again."

    @pytest.mark.asyncio
    async def test_failing_run_still_persists_failed_run_for_citation(self, server):
        """Even when the run fails, the Run is persisted to context.runs with
        status FAILED — submit_run records it before executing, and the error
        guard must surface the failure without dropping the persisted Run."""
        from recce.models.types import RunStatus

        with patch.object(RowCountDiffTask, "execute", side_effect=ValueError("missing model 'orders'")):
            with pytest.raises(Exception):
                await server._tool_row_count_diff({"node_names": ["orders"]})
        assert len(self._context.runs) == 1, "the failed Run must still be persisted for citation"
        assert self._context.runs[0].status == RunStatus.FAILED

    @pytest.mark.asyncio
    async def test_handler_surfaces_failed_run_as_iserror_and_persists(self, server):
        """End-to-end through the registered MCP call_tool handler: a failing run-backed
        tool returns an error response (isError=True) — not a success-shaped {run_id} — and
        the FAILED Run is still persisted to context.runs for citation (DRC-3532/3634).

        This covers the full handler path (_tool_run_backed_local raises -> call_tool
        re-raises -> SDK sets isError) that the _tool_*-level tests above exercise only
        up to the raise."""
        from recce.models.types import RunStatus

        with patch.object(QueryDiffTask, "execute", side_effect=Exception('Referenced column "bad_col" not found')):
            result = await TestCallToolHandler._invoke_call_tool(
                server, "query_diff", {"sql_template": "SELECT bad_col", "primary_keys": ["id"]}
            )
        assert result.isError is True
        assert result.content[0].text == "Query failed. Check the query and try again."
        # The FAILED Run is still persisted for citation, not dropped.
        assert len(self._context.runs) == 1
        assert self._context.runs[0].status == RunStatus.FAILED


class TestHandlerRegistration:
    """Both mcp SDK registration paths, whichever version is installed.

    `MCP_V2` is patched so each branch of `_build_server` is exercised on any
    install: the constructor kwargs are 2.0-only and the decorators are 1.x-only,
    so neither path can be reached natively by the other version's SDK.
    """

    def test_mcp2_registers_handlers_via_constructor(self):
        with patch("recce.mcp_server.MCP_V2", True), patch("recce.mcp_server.Server") as mock_server:
            server = RecceMCPServer(MagicMock(spec=RecceContext))

        kwargs = mock_server.call_args.kwargs
        assert kwargs["on_list_tools"] == server._handle_list_tools
        assert kwargs["on_call_tool"] == server._handle_call_tool
        # The decorators no longer exist on 2.0, so they must not be touched.
        mock_server.return_value.list_tools.assert_not_called()
        mock_server.return_value.call_tool.assert_not_called()

    def test_mcp1_registers_handlers_via_decorators(self):
        with patch("recce.mcp_server.MCP_V2", False), patch("recce.mcp_server.Server") as mock_server:
            server = RecceMCPServer(MagicMock(spec=RecceContext))

        instance = mock_server.return_value
        # The 1.x SDK consumes the handlers in their native shapes, undecorated.
        instance.list_tools.return_value.assert_called_once_with(server._list_tools)
        instance.call_tool.return_value.assert_called_once_with(server._call_tool_v1)
        assert "on_list_tools" not in mock_server.call_args.kwargs


class TestCallToolInputValidation:
    """`tools/call` argument validation, which only one SDK major performs for us.

    mcp 1.x validates arguments against `inputSchema` inside
    `Server.call_tool(validate_input=True)`; mcp 2.0's low-level server dropped that
    entirely. Without an equivalent in the adapter a wrongly-typed argument reaches the
    tool and is silently coerced — `"false"` is a truthy string, so a skip flag flips on
    and the comparison it guards is quietly not run.
    """

    @pytest.mark.asyncio
    async def test_wrong_type_is_rejected(self, mcp_server):
        server, _ = mcp_server
        result = await invoke_call_tool(server, "impact_analysis", {"skip_value_diff": "false"})
        assert result.isError is True
        assert "Input validation error" in result.content[0].text

    @pytest.mark.asyncio
    async def test_missing_required_argument_is_rejected(self, mcp_server):
        server, _ = mcp_server
        result = await invoke_call_tool(server, "value_diff", {"model": "customers"})
        assert result.isError is True
        assert "Input validation error" in result.content[0].text

    @pytest.mark.asyncio
    async def test_well_typed_arguments_are_not_blocked(self, mcp_server):
        """A correctly shaped call must reach the tool, whatever the tool then does."""
        server, _ = mcp_server
        result = await invoke_call_tool(server, "impact_analysis", {"skip_value_diff": True})
        assert "Input validation error" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_unknown_tool_is_not_reported_as_a_validation_error(self, mcp_server):
        """Having no schema to validate against is not the same as failing validation."""
        server, _ = mcp_server
        result = await invoke_call_tool(server, "nonexistent_tool", {})
        assert result.isError is True
        assert "Input validation error" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_schema_lookup_does_not_re_announce_the_tool_list(self, mcp_server, caplog):
        """Validation must not make every tool call look like a `tools/list`.

        `_list_tools` logs its result and writes an MCPLogger entry, so rebuilding the
        list per call would forge a `Returning N tools` line on every `tools/call`.
        An unknown name is the case that matters: it misses the cache every time, so
        "refresh on a miss" would re-announce the list on every bad call — and a
        hallucinated tool name is the normal way an agent produces one.
        """
        import logging

        server, _ = mcp_server
        with caplog.at_level(logging.INFO, logger="recce.mcp_server"):
            await invoke_call_tool(server, "value_diff", {"model": "customers"})
            caplog.clear()
            await invoke_call_tool(server, "value_diff", {"model": "customers"})
            await invoke_call_tool(server, "nonexistent_tool", {})
            await invoke_call_tool(server, "nonexistent_tool", {})

        assert "Returning" not in caplog.text

    @pytest.mark.asyncio
    async def test_set_backend_invalidates_the_schema_cache(self, mcp_server):
        """The cache is built once, so the only thing that moves the advertised surface
        has to clear it — otherwise validation keeps checking against the old schemas."""
        server, _ = mcp_server
        await invoke_call_tool(server, "value_diff", {"model": "customers"})
        assert server._tool_schema_cache

        with patch("recce.mcp_server.CloudBackend.create", return_value=AsyncMock()):
            await server._tool_set_backend({"mode": "cloud", "session_id": "sess-1", "api_token": "tok"})

        assert server._tool_schema_cache == {}
