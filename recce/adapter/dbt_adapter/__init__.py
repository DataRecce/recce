import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, fields
from errno import ENOENT
from functools import lru_cache
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
)

from recce.event import log_performance
from recce.exceptions import (
    DbtUnavailableError,
    DuckDBExternalAccessBlocked,
    RecceException,
    UnsupportedDbtSchemaError,
    is_duckdb_external_access_blocked,
)
from recce.util.cll import CLLPerformanceTracking, cll, get_cll_cache
from recce.util.lineage import (
    build_column_key,
    filter_dependency_maps,
    find_downstream,
    find_upstream,
)
from recce.util.perf_tracking import LineagePerfTracker
from recce.util.startup_perf import track_timing

from ...tasks.profile import ProfileTask
from ...util.change_classifier import BreakingPerformanceTracking, parse_change_category

try:
    import agate
    import dbt.adapters.factory
    from dbt.contracts.state import PreviousState
except ImportError as e:
    import importlib.util

    if importlib.util.find_spec("dbt") is None:
        raise DbtUnavailableError(
            "dbt module not found. Please install it by running:\n  pip install dbt-core dbt-<adapter>"
        ) from e
    # dbt v2 (Fusion) has a dbt._core module and no dbt.adapters module.
    if importlib.util.find_spec("dbt._core") is not None:
        raise DbtUnavailableError("Recce supports dbt-core 1.x. dbt v2 (Fusion) is not supported yet.") from e
    raise

try:
    from dbt.artifacts.exceptions import IncompatibleSchemaError
except ImportError:  # dbt < 1.8 kept it under dbt.exceptions
    from dbt.exceptions import IncompatibleSchemaError
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from recce.adapter.base import BaseAdapter
from recce.artifact_health import artifact_health_payload, classify_artifact_health
from recce.state import ArtifactsRoot

from ...models import RunType
from ...models.lineage import build_merged_lineage
from ...models.types import (
    CllColumn,
    CllData,
    CllNode,
    LineageDiff,
    MergedLineage,
    NodeChange,
    NodeDiff,
)
from ...tasks import (
    HistogramDiffTask,
    ProfileDiffTask,
    ProfileDistributionTask,
    QueryBaseTask,
    QueryDiffTask,
    QueryTask,
    RowCountDiffTask,
    RowCountTask,
    Task,
    TopKDiffTask,
    ValueDiffDetailTask,
    ValueDiffTask,
)
from .dbt_version import DbtVersion

dbt_supported_registry: Dict[RunType, Type[Task]] = {
    RunType.QUERY: QueryTask,
    RunType.QUERY_BASE: QueryBaseTask,
    RunType.QUERY_DIFF: QueryDiffTask,
    RunType.VALUE_DIFF: ValueDiffTask,
    RunType.VALUE_DIFF_DETAIL: ValueDiffDetailTask,
    RunType.PROFILE: ProfileTask,
    RunType.PROFILE_DIFF: ProfileDiffTask,
    RunType.ROW_COUNT: RowCountTask,
    RunType.ROW_COUNT_DIFF: RowCountDiffTask,
    RunType.TOP_K_DIFF: TopKDiffTask,
    RunType.HISTOGRAM_DIFF: HistogramDiffTask,
    # Stage B (DRC-3390). DuckDB-only backend; the strategy router returns
    # a ``{status: "unsupported"}`` envelope for every other adapter. The
    # frontend gates the task call on the ``inline_profile`` server flag.
    RunType.PROFILE_DISTRIBUTION: ProfileDistributionTask,
}

# Reference: https://github.com/AltimateAI/vscode-dbt-power-user/blob/master/dbt_core_integration.py

get_adapter_orig = dbt.adapters.factory.get_adapter


def get_adapter(config):
    if hasattr(config, "adapter"):
        return config.adapter
    else:
        return get_adapter_orig(config)


dbt.adapters.factory.get_adapter = get_adapter

# All dbt import should after overwriting the get_adapter
from dbt.adapters.base import Column  # noqa: E402
from dbt.adapters.factory import get_adapter_class_by_name  # noqa: E402
from dbt.adapters.sql import SQLAdapter  # noqa: E402
from dbt.config.runtime import RuntimeConfig  # noqa: E402
from dbt.contracts.graph.manifest import (  # noqa: E402
    MacroManifest,
    Manifest,
    ManifestMetadata,
    WritableManifest,
)
from dbt.contracts.graph.nodes import ManifestNode  # noqa: E402
from dbt.contracts.results import CatalogArtifact  # noqa: E402
from dbt.flags import set_from_args  # noqa: E402
from dbt.parser.manifest import process_node  # noqa: E402
from dbt.parser.sql import SqlBlockParser  # noqa: E402

dbt_version = DbtVersion()

if dbt_version < "v1.8":
    from dbt.contracts.connection import Connection
else:
    from dbt.adapters.contracts.connection import Connection


@contextmanager
def silence_no_nodes_warning():
    if dbt_version >= "v1.8":
        from dbt.events.types import NoNodesForSelectionCriteria
        from dbt_common.events.functions import WARN_ERROR_OPTIONS

        WARN_ERROR_OPTIONS.silence.append(NoNodesForSelectionCriteria.__name__)
    try:
        yield
    finally:
        if dbt_version >= "v1.8":
            from dbt_common.events.functions import WARN_ERROR_OPTIONS

            WARN_ERROR_OPTIONS.silence.pop()


logger = logging.getLogger("uvicorn")
MIN_DBT_NODE_COMPOSITION = 3

# Trusted no-op stand-ins for the dbt context members imported raw_code most often
# calls, so sandboxed rendering (DRC-5335) does not reject ordinary models.
_IMPORTED_NODE_NOOP_CONTEXT = {
    "config": lambda *args, **kwargs: "",
    "is_incremental": lambda: False,
}


class ArtifactsEventHandler(FileSystemEventHandler):
    def __init__(self, watch_files: List[str], callback: Callable = None):
        super().__init__()
        self.watch_files = watch_files
        self.callback = callback

    def on_modified(self, event):
        if event.is_directory:
            return None

        if event.src_path in self.watch_files:
            if callable(self.callback):
                self.callback(event)

    def on_created(self, event):
        if event.is_directory:
            return None

        if event.src_path in self.watch_files:
            if callable(self.callback):
                self.callback(event)


class EnvironmentEventHandler(FileSystemEventHandler):
    def __init__(self, observer, watch_files: set[str], callback: Callable = None):
        super().__init__()
        self.observer = observer
        self.watch_files = watch_files
        self.detected_files = set()
        self.callback = callback

    def on_created(self, event):
        if event.is_directory:
            return

        if event.src_path in self.watch_files:
            self.detected_files.add(event.src_path)

        # Check if all target-base files are created
        if self.detected_files == self.watch_files:
            if callable(self.callback):
                self.callback()
            self.observer.stop()


def merge_tables(tables: List[agate.Table]) -> agate.Table:
    if dbt_version < "v1.8":
        from dbt.clients.agate_helper import merge_tables

        return merge_tables(tables)
    else:
        from dbt_common.clients.agate_helper import merge_tables

        return merge_tables(tables)


def as_manifest(m: WritableManifest) -> Manifest:
    if dbt_version < "v1.8":
        data = m.__dict__
        all_fields = set([x.name for x in fields(Manifest)])
        new_data = {k: v for k, v in data.items() if k in all_fields}
        return Manifest(**new_data)
    else:
        result = Manifest.from_writable_manifest(m)
        result.metadata = ManifestMetadata(**m.metadata.__dict__)
        return result


# dbt-core 1.x and dbt v2 both write manifest v12 and catalog v1.
# Keep these limits fixed. Do not set them from the installed dbt: an old dbt,
# such as dbt 1.7, cannot read a v12 manifest, and that case must raise dbt's
# own IncompatibleSchemaError, not UnsupportedDbtSchemaError.
_DBT1X_MAX_SCHEMA = {"manifest": 12, "catalog": 1}


def _guard_unsupported_schema(artifact: str, found_version_url):
    # dbt_schema_version looks like "https://schemas.getdbt.com/dbt/manifest/v12.json"
    match = re.search(r"/v(\d+)\.json", str(found_version_url))
    found = int(match.group(1)) if match else None
    if found is not None and found > _DBT1X_MAX_SCHEMA[artifact]:
        raise UnsupportedDbtSchemaError(artifact, found)


@track_timing(record_size=True)
def load_manifest(path: str = None, data: dict = None):
    if path is not None:
        if not os.path.isfile(path):
            return None
        try:
            return WritableManifest.read_and_check_versions(path)
        except IncompatibleSchemaError as e:
            _guard_unsupported_schema("manifest", e.found)
            raise
    if data is not None:
        _guard_unsupported_schema("manifest", (data.get("metadata") or {}).get("dbt_schema_version"))
        return WritableManifest.upgrade_schema_version(data)


@track_timing(record_size=True)
def load_catalog(path: str = None, data: dict = None):
    if path is not None:
        if not os.path.isfile(path):
            return None
        try:
            return CatalogArtifact.read_and_check_versions(path)
        except IncompatibleSchemaError as e:
            _guard_unsupported_schema("catalog", e.found)
            raise
    if data is not None:
        _guard_unsupported_schema("catalog", (data.get("metadata") or {}).get("dbt_schema_version"))
        return CatalogArtifact.upgrade_schema_version(data)


def previous_state(state_path: Path, target_path: Path, project_root: Path) -> PreviousState:
    if dbt_version < "v1.5.2":
        return PreviousState(state_path, target_path)
    else:
        try:
            # Overwrite the level_tag method temporarily to avoid the warning message
            from dbt.events.types import EventLevel, WarnStateTargetEqual

            original_level_tag_func = WarnStateTargetEqual.level_tag
            WarnStateTargetEqual.level_tag = lambda x: EventLevel.DEBUG
        except ImportError:
            # Skip overwriting the level_tag method if the dbt version not support
            original_level_tag_func = None
            pass

        state = PreviousState(state_path, target_path, project_root)

        if original_level_tag_func is not None:
            # Restore the original level_tag method
            WarnStateTargetEqual.level_tag = original_level_tag_func

        return state


def default_profiles_dir():
    # Precedence: DBT_PROFILES_DIR > current working directory > ~/.dbt/
    # https://docs.getdbt.com/docs/core/connect-data-platform/connection-profiles#advanced-customizing-a-profile-directory
    if os.getenv("DBT_PROFILES_DIR"):
        return os.getenv("DBT_PROFILES_DIR")
    elif os.path.exists(os.path.join(os.getcwd(), "profiles.yml")):
        return os.getcwd()
    else:
        return os.path.expanduser("~/.dbt/")


@dataclass()
class DbtArgs:
    """
    Used for RuntimeConfig.from_args
    """

    threads: Optional[int] = (1,)
    target: Optional[str] = (None,)
    profiles_dir: Optional[str] = (None,)
    project_dir: Optional[str] = (None,)
    profile: Optional[str] = (None,)
    target_path: Optional[str] = (None,)
    project_only_flags: Optional[Dict[str, Any]] = None
    which: Optional[str] = None
    # Behavior flags - need to be present on args object for set_from_args
    state_modified_compare_more_unrendered_values: Optional[bool] = True  # dbt v1.9
    require_unique_project_resource_names: Optional[bool] = False  # dbt v1.11
    require_ref_searches_node_package_before_root: Optional[bool] = False  # dbt v1.11


@dataclass
class DbtAdapter(BaseAdapter):
    runtime_config: RuntimeConfig = None
    adapter: SQLAdapter = None
    manifest: Manifest = None
    # True once artifacts came from an imported (untrusted) state: their macros are never used.
    _artifacts_imported: bool = False
    previous_state: PreviousState = None
    target_path: str = None
    _full_cll_map: Optional["CllData"] = None
    curr_manifest: WritableManifest = None
    curr_catalog: CatalogArtifact = None
    base_path: str = None
    base_manifest: WritableManifest = None
    base_catalog: CatalogArtifact = None

    # Review mode
    review_mode: bool = False

    duckdb_external_access: bool = False

    # Watch the artifact change
    artifacts_observer = Observer()
    artifacts_files = []

    # Watch the base environment ready
    base_env_observer = Observer()

    def support_tasks(self):
        support_map = {run_type.value: True for run_type in dbt_supported_registry}
        support_map["change_analysis"] = True
        return support_map

    @classmethod
    def load(cls, no_artifacts=False, review=False, **kwargs):
        target = kwargs.get("target")
        target_path = kwargs.get("target_path", "target")
        target_base_path = kwargs.get("target_base_path", "target-base")

        profile_name = kwargs.get("profile")
        project_dir = kwargs.get("project_dir")
        profiles_dir = kwargs.get("profiles_dir")

        if profiles_dir is None:
            profiles_dir = default_profiles_dir()

        # runtime_config
        args = DbtArgs(
            threads=1,
            target=target,
            target_path=target_path,
            project_dir=project_dir,
            profiles_dir=profiles_dir,
            profile=profile_name,
            project_only_flags={},
            which="list",
        )
        set_from_args(args, args)

        from dbt.exceptions import DbtProjectError

        try:
            # adapter
            if dbt_version < "v1.8":
                runtime_config = RuntimeConfig.from_args(args)
                adapter_name = runtime_config.credentials.type
                adapter_cls = get_adapter_class_by_name(adapter_name)
                adapter: SQLAdapter = adapter_cls(runtime_config)
            else:
                from dbt.mp_context import get_mp_context
                from dbt_common.context import (
                    get_invocation_context,
                    set_invocation_context,
                )

                set_invocation_context({})
                get_invocation_context()._env = dict(os.environ)
                runtime_config = RuntimeConfig.from_args(args)
                adapter_name = runtime_config.credentials.type
                adapter_cls = get_adapter_class_by_name(adapter_name)
                adapter: SQLAdapter = adapter_cls(runtime_config, get_mp_context())
                from dbt.adapters.factory import FACTORY

                FACTORY.adapters[adapter_name] = adapter

            adapter.connections.set_connection_name()
            runtime_config.adapter = adapter

            dbt_adapter = cls(
                runtime_config=runtime_config,
                adapter=adapter,
                review_mode=review,
                base_path=target_base_path,
                duckdb_external_access=kwargs.get("duckdb_external_access", False),
            )
        except DbtProjectError as e:
            raise e

        # Load the artifacts from the state file or dbt target and dbt base directory
        if not no_artifacts and not review:
            dbt_adapter.load_artifacts()

        # Must run after load_artifacts so dbt-duckdb finishes its own
        # connection setup (incl. profiles.yml `attach:` blocks) first.
        dbt_adapter._disable_duckdb_external_access()

        return dbt_adapter

    def print_lineage_info(self):
        print("Base:")
        print(f"    Manifest: {self.base_manifest.metadata.generated_at}")
        print(f"    Catalog:  {self.base_catalog.metadata.generated_at if self.base_catalog else 'N/A'}")

        print("Current:")
        print(f"    Manifest: {self.curr_manifest.metadata.generated_at}")
        print(f"    Catalog:  {self.curr_catalog.metadata.generated_at if self.curr_catalog else 'N/A'}")

    def get_columns(self, model: str, base=False) -> List[Column]:
        relation = self.create_relation(model, base)
        if relation is None:
            env = "base" if base else "current"
            raise RecceException(
                f"Model '{model}' does not exist in {env} environment. "
                f"Check that the model is in the manifest and catalog."
            )
        get_columns_macro = "get_columns_in_relation"
        if self.adapter.connections.TYPE == "databricks":
            get_columns_macro = "get_columns_comments"

        if dbt_version < "v1.8":
            columns = self.adapter.execute_macro(
                get_columns_macro, kwargs={"relation": relation}, manifest=self.manifest
            )
        else:
            from dbt.context.providers import generate_runtime_macro_context

            macro_manifest = MacroManifest(self.manifest.macros)
            self.adapter.set_macro_resolver(macro_manifest)
            self.adapter.set_macro_context_generator(generate_runtime_macro_context)
            columns = self.adapter.execute_macro(get_columns_macro, kwargs={"relation": relation})

        if self.adapter.connections.TYPE == "databricks":
            # reference: get_columns_in_relation (dbt/adapters/databricks/impl.py)
            from dbt.adapters.databricks.column import DatabricksColumn

            rows = columns
            columns = []
            for row in rows:
                if row["col_name"].startswith("#"):
                    break
                columns.append(
                    DatabricksColumn(
                        column=row["col_name"],
                        dtype=row["data_type"],
                        comment=row["comment"],
                    )
                )
            return columns
        else:
            return columns

    def get_model(self, model_id: str, base=False):
        manifest = self.curr_manifest if base is False else self.base_manifest
        manifest_dict = manifest.to_dict()

        node = manifest_dict["nodes"].get(model_id)
        if node is None:
            return {}

        node_name = node["name"]
        with self.adapter.connection_named("model"):
            columns = [column for column in self.get_columns(node_name, base=base)]

        child_map: List[str] = manifest_dict["child_map"][model_id]
        cols_not_null = []
        cols_unique = []

        for child in child_map:
            comps = child.split(".")
            child_type = comps[0]
            child_name = comps[2]

            not_null_prefix = f"not_null_{node_name}_"
            if child_type == "test" and child_name.startswith(not_null_prefix):
                cols_not_null.append(child_name[len(not_null_prefix) :])
            unique_prefix = f"unique_{node_name}_"
            if child_type == "test" and child_name.startswith(unique_prefix):
                cols_unique.append(child_name[len(unique_prefix) :])

        columns_info = {}
        primary_key = None
        for c in columns:
            col_name = c.column
            col = dict(name=col_name, type=c.dtype)
            if col_name in cols_not_null:
                col["not_null"] = True
            if col_name in cols_unique:
                col["unique"] = True
                if not primary_key:
                    primary_key = col_name
            columns_info[col_name] = col

        result = dict(columns=columns_info)
        if primary_key:
            result["primary_key"] = primary_key

        # DRC-3263: include raw_code so the frontend can fetch it on demand
        # when it is stripped from the bulk /info lineage payload.
        raw_code = node.get("raw_code")
        if raw_code is not None:
            result["raw_code"] = raw_code

        return result

    @track_timing("artifact_load")
    def load_artifacts(self):
        """
        Load the artifacts from the 'target' and 'target-base' directory.
        Artifacts are loaded in parallel using ThreadPoolExecutor.
        """
        from concurrent.futures import ThreadPoolExecutor

        if self.runtime_config is None:
            raise Exception("Cannot find the dbt project configuration")

        project_root = self.runtime_config.project_root
        target_path = self.runtime_config.target_path
        target_base_path = self.base_path
        self.target_path = os.path.join(project_root, target_path)
        self.base_path = os.path.join(project_root, target_base_path)

        # Prepare paths
        curr_manifest_path = os.path.join(project_root, target_path, "manifest.json")
        base_manifest_path = os.path.join(project_root, target_base_path, "manifest.json")
        curr_catalog_path = os.path.join(project_root, target_path, "catalog.json")
        base_catalog_path = os.path.join(project_root, target_base_path, "catalog.json")

        # Load all 4 artifacts in parallel
        with ThreadPoolExecutor(max_workers=4) as executor:
            curr_manifest_future = executor.submit(load_manifest, path=curr_manifest_path, timing_name="curr_manifest")
            base_manifest_future = executor.submit(load_manifest, path=base_manifest_path, timing_name="base_manifest")
            curr_catalog_future = executor.submit(load_catalog, path=curr_catalog_path, timing_name="curr_catalog")
            base_catalog_future = executor.submit(load_catalog, path=base_catalog_path, timing_name="base_catalog")

            # Collect results (raises if any future failed)
            curr_manifest = curr_manifest_future.result()
            if curr_manifest is None:
                raise FileNotFoundError(ENOENT, os.strerror(ENOENT), curr_manifest_path)
            base_manifest = base_manifest_future.result()
            if base_manifest is None:
                raise FileNotFoundError(ENOENT, os.strerror(ENOENT), base_manifest_path)
            curr_catalog = curr_catalog_future.result()
            base_catalog = base_catalog_future.result()

        # set the value if all the artifacts are loaded successfully
        self.curr_manifest = curr_manifest
        self.curr_catalog = curr_catalog
        self.base_manifest = base_manifest
        self.base_catalog = base_catalog

        # clear cached CLL data
        self._full_cll_map = None

        # set the manifest
        self.manifest = as_manifest(curr_manifest)
        self.previous_state = previous_state(
            Path(target_base_path),
            Path(self.runtime_config.target_path),
            Path(self.runtime_config.project_root),
        )
        self._use_manifest_project(curr_manifest, base_manifest)

        # set the file paths to watch
        self.artifacts_files = [
            curr_manifest_path,
            curr_catalog_path,
            base_manifest_path,
            base_catalog_path,
        ]

    def is_python_model(self, node_id: str, base: Optional[bool] = False):
        manifest = self.curr_manifest if base is False else self.base_manifest
        model = manifest.nodes.get(node_id)
        if hasattr(model, "language"):
            return model.language == "python"

        return False

    def find_node_by_name(self, node_name, base=False) -> Optional[ManifestNode]:
        manifest = self.curr_manifest if base is False else self.base_manifest

        for key, node in manifest.nodes.items():
            if node.name == node_name:
                return node

        return None

    def catalog_column_types(self, model: str, base: bool = False) -> Dict[str, str]:
        """Resolve each column's true DB type for a model from the loaded catalog.

        Reads the same `catalog.nodes[*].columns[*].type` that lineage uses (see
        the read in `_build_lineage`), so it needs no new I/O and works offline
        across adapters. Returns `{column_name: db_type_string}` (e.g.
        `{"total_revenue": "DOUBLE", "discount_value": "DECIMAL(18,3)"}`).

        Returns `{}` when the catalog is absent or the model is not catalogued —
        the caller then leaves every column at its `from_agate` type (exact
        fallback, AC9). This is the authoritative exact-vs-approximate signal that
        the query-result value path (which flattens DECIMAL and DOUBLE alike to
        strings) cannot provide.
        """
        catalog = self.curr_catalog if base is False else self.base_catalog
        if catalog is None:
            return {}

        node = self.find_node_by_name(model, base=base)
        if node is None:
            return {}

        catalog_node = catalog.nodes.get(node.unique_id)
        if catalog_node is None:
            return {}

        return {col_name: col_metadata.type for col_name, col_metadata in catalog_node.columns.items()}

    def get_node_name_by_id(self, unique_id):
        if unique_id.startswith("source."):
            if unique_id in self.curr_manifest.sources:
                return self.curr_manifest.sources[unique_id].name
            elif unique_id in self.base_manifest.sources:
                return self.base_manifest.sources[unique_id].name
        elif unique_id.startswith("metric."):
            if unique_id in self.curr_manifest.metrics:
                return self.curr_manifest.metrics[unique_id].name
            elif unique_id in self.base_manifest.metrics:
                return self.base_manifest.metrics[unique_id].name
        elif unique_id.startswith("exposure."):
            if unique_id in self.curr_manifest.exposures:
                return self.curr_manifest.exposures[unique_id].name
            elif unique_id in self.base_manifest.exposures:
                return self.base_manifest.exposures[unique_id].name
        elif unique_id.startswith("semantic_model."):
            if unique_id in self.curr_manifest.semantic_models:
                return self.curr_manifest.semantic_models[unique_id].name
            elif unique_id in self.base_manifest.semantic_models:
                return self.base_manifest.semantic_models[unique_id].name
        else:
            if unique_id in self.curr_manifest.nodes:
                return self.curr_manifest.nodes[unique_id].name
            elif unique_id in self.base_manifest.nodes:
                return self.base_manifest.nodes[unique_id].name
            return None

    def get_manifest(self, base: bool):
        return self.curr_manifest if base is False else self.base_manifest

    def generate_sql(
        self,
        sql_template: str,
        base: bool = False,
        context=None,
        provided_manifest=None,
        safe_template: bool = False,
    ):
        if context is None:
            context = {}
        if provided_manifest is not None:
            manifest = provided_manifest
        else:
            manifest = as_manifest(self.get_manifest(base))
            if self._artifacts_imported and self.manifest is not None:
                manifest.macros = self.manifest.macros
        parser = SqlBlockParser(self.runtime_config, manifest, self.runtime_config)

        if dbt_version >= dbt_version.parse("v1.8"):
            from dbt_common.context import (
                get_invocation_context,
                set_invocation_context,
            )

            set_invocation_context({})
            get_invocation_context()._env = dict(os.environ)

        if safe_template:
            from jinja2 import nodes
            from jinja2.sandbox import SandboxedEnvironment

            # Validate before dbt parses the template. Ad-hoc SQL needs only
            # relation lookup and project vars, never dbt's execution macros.
            safe_env = SandboxedEnvironment(extensions=["jinja2.ext.do"])
            # Callables supplied by Recce itself in ``context`` (e.g. the CLL ref/source
            # resolvers) are trusted and may be called too; they override dbt's.
            allowed_calls = {"ref", "source", "var"} | {name for name, value in context.items() if callable(value)}
            for call in safe_env.parse(sql_template).find_all(nodes.Call):
                if not isinstance(call.node, nodes.Name) or call.node.name not in allowed_calls:
                    raise RecceException("Only ref(), source(), and var() calls are allowed in query templates")

            return self._render_safe_template(sql_template, manifest, context)

        node_id = str("generated_" + uuid.uuid4().hex)
        node = parser.parse_remote(sql_template, node_id)
        process_node(self.runtime_config, manifest, node)

        if dbt_version < dbt_version.parse("v1.8"):
            compiler = self.adapter.get_compiler()
            compiler.compile_node(node, manifest, context)
            return node.compiled_code
        else:
            from dbt.clients import jinja
            from dbt.context.providers import (
                generate_runtime_macro_context,
                generate_runtime_model_context,
            )

            # Set up macro resolver for dbt >= 1.8
            macro_manifest = MacroManifest(manifest.macros)
            self.adapter.set_macro_resolver(macro_manifest)
            self.adapter.set_macro_context_generator(generate_runtime_macro_context)

            jinja_ctx = generate_runtime_model_context(node, self.runtime_config, manifest)
            jinja_ctx.update(context)
            compiled_code = jinja.get_rendered(sql_template, jinja_ctx, node)
            return compiled_code

    def _generate_node_sql(self, raw_code: str, base: bool, context: Dict) -> str:
        """Render a manifest node's ``raw_code`` for lineage/change analysis.

        Imported artifacts are untrusted (DRC-5335): their ``raw_code`` renders in the
        ``safe_template`` sandbox, which only allows ref()/source()/var() plus the
        caller's own resolvers, so it can never reach env_var(), run_query(),
        adapter.* or any other dbt context member. config() and is_incremental() are
        no-ops there (they render to "" and False at runtime anyway). A template that
        needs anything else raises RecceException and the caller degrades to "unknown".
        """
        if not self._artifacts_imported:
            return self.generate_sql(raw_code, base=base, context=context)
        sandbox_context = {**_IMPORTED_NODE_NOOP_CONTEXT, **context}
        return self.generate_sql(raw_code, base=base, context=sandbox_context, safe_template=True)

    def _render_safe_template(self, sql_template: str, manifest, context: Optional[Dict] = None) -> str:
        """Render an ad-hoc template in a standalone sandbox.

        ref/source resolve from the compiled manifest's relation metadata and var from the
        static project vars. dbt's parser/runtime context (parse_remote, RuntimeVar) is never
        used, so no project macro, hook or var re-render runs.

        Callables in ``context`` are supplied by Recce itself (the CLL/change-analysis
        ref/source resolvers, the imported-node no-ops), so they are trusted: they are
        callable in the sandbox and override the defaults above.
        """
        from jinja2 import StrictUndefined
        from jinja2.sandbox import SandboxedEnvironment

        def make_relation(node):
            return str(self.adapter.Relation.create_from(self.runtime_config, node))

        def safe_ref(*args, **kwargs):
            if not 1 <= len(args) <= 2:
                raise RecceException("ref() takes a model name, optionally preceded by a package name")
            package, name = (args[0], args[1]) if len(args) == 2 else (None, args[0])
            version = kwargs.get("version", kwargs.get("v"))
            candidates = [
                n
                for n in manifest.nodes.values()
                if n.resource_type in ("model", "seed", "snapshot")
                and n.name == name
                and (package is None or n.package_name == package)
                and (version is None or str(getattr(n, "version", None)) == str(version))
            ]
            if package is None and len(candidates) > 1:
                root = [n for n in candidates if n.package_name == self.runtime_config.project_name]
                candidates = root or candidates
            if not candidates:
                raise RecceException(f"Unknown model referenced in ref(): {name}")
            if len(candidates) > 1:
                versioned = [n for n in candidates if getattr(n, "version", None) is not None]
                latest = getattr(candidates[0], "latest_version", None)
                candidates = [n for n in versioned if n.version == latest] or candidates
            return make_relation(candidates[0])

        def safe_source(source_name, table_name):
            for src in manifest.sources.values():
                if src.source_name == source_name and src.name == table_name:
                    return make_relation(src)
            raise RecceException(f"Unknown source referenced in source(): {source_name}.{table_name}")

        all_vars = self.runtime_config.vars.to_dict()
        # dbt merges global vars with the root project's scoped block (VarProvider.vars_for).
        project_vars = {**all_vars, **(all_vars.get(self.runtime_config.project_name) or {})}
        _missing = object()

        def safe_var(name, default=_missing):
            if name in project_vars:
                return project_vars[name]
            if default is not _missing:
                return default
            raise RecceException("Undefined dbt variable")

        safe_context = {"ref": safe_ref, "source": safe_source, "var": safe_var}
        safe_context.update(context or {})
        allowed_functions = tuple(value for value in safe_context.values() if callable(value))
        safe_env = SandboxedEnvironment(undefined=StrictUndefined)
        safe_env.is_safe_callable = lambda value: any(value is fn for fn in allowed_functions)
        return safe_env.from_string(sql_template).render(safe_context)

    def execute(
        self,
        sql: str,
        auto_begin: bool = False,
        fetch: bool = False,
        limit: Optional[int] = None,
    ) -> Tuple[any, agate.Table]:
        try:
            if dbt_version < dbt_version.parse("v1.6"):
                return self.adapter.execute(sql, auto_begin=auto_begin, fetch=fetch)

            return self.adapter.execute(sql, auto_begin=auto_begin, fetch=fetch, limit=limit)
        except Exception as e:
            if self.adapter.type() == "duckdb" and is_duckdb_external_access_blocked(e):
                raise DuckDBExternalAccessBlocked() from e
            raise

    def build_parent_map(self, nodes: Dict, base: Optional[bool] = False) -> Dict[str, List[str]]:
        manifest = self.curr_manifest if base is False else self.base_manifest
        manifest_dict = manifest.to_dict()

        node_ids = nodes.keys()
        parent_map = {}
        for k, parents in manifest_dict["parent_map"].items():
            if k not in node_ids:
                continue
            parent_map[k] = [parent for parent in parents if parent in node_ids]

        return parent_map

    def build_parent_list_per_node(self, node_id: str, base: Optional[bool] = False) -> List[str]:
        manifest = self.curr_manifest if base is False else self.base_manifest
        manifest_dict = manifest.to_dict()

        if node_id in manifest_dict["parent_map"]:
            return manifest_dict["parent_map"][node_id]

    def get_lineage(self, base: Optional[bool] = False):
        manifest = self.curr_manifest if base is False else self.base_manifest
        catalog = self.curr_catalog if base is False else self.base_catalog
        cache_key = hash((id(manifest), id(catalog)))
        return self.get_lineage_cached(base, cache_key)

    def get_lineage_diff(self) -> LineageDiff:
        cache_key = hash(
            (
                id(self.base_manifest),
                id(self.base_catalog),
                id(self.curr_manifest),
                id(self.curr_catalog),
            )
        )
        return self._get_lineage_diff_cached(cache_key)

    def get_merged_lineage(self) -> MergedLineage:
        cache_key = hash(
            (
                id(self.base_manifest),
                id(self.base_catalog),
                id(self.curr_manifest),
                id(self.curr_catalog),
            )
        )
        return self._get_merged_lineage_cached(cache_key)

    @lru_cache(maxsize=1)
    def _get_merged_lineage_cached(self, cache_key) -> MergedLineage:
        return build_merged_lineage(self.get_lineage_diff())

    @lru_cache(maxsize=2)
    def get_lineage_cached(self, base: Optional[bool] = False, cache_key=0):
        if base is False:
            perf_tracker = LineagePerfTracker()
            perf_tracker.start_lineage()

        manifest = self.curr_manifest if base is False else self.base_manifest
        catalog = self.curr_catalog if base is False else self.base_catalog

        manifest_metadata = manifest.metadata if manifest is not None else None
        catalog_metadata = catalog.metadata if catalog is not None else None

        manifest_dict = manifest.to_dict()
        catalog_dict = catalog.to_dict() if catalog is not None else None
        artifact_health = artifact_health_payload(classify_artifact_health(manifest_dict, catalog_dict))

        nodes = {}

        for node in manifest_dict["nodes"].values():
            unique_id = node["unique_id"]
            resource_type = node["resource_type"]

            if resource_type not in ["model", "seed", "exposure", "snapshot"]:
                continue

            materialized = node["config"].get("materialized")
            is_catalogable = resource_type in {"model", "seed", "snapshot"} and materialized not in {
                "ephemeral",
                "semantic_view",
            }

            nodes[unique_id] = {
                "id": node["unique_id"],
                "name": node["name"],
                "resource_type": node["resource_type"],
                "package_name": node["package_name"],
                "schema": node["schema"],
                "config": node["config"],
                "checksum": node["checksum"],
                "raw_code": node["raw_code"],
                "catalog_status": (
                    "covered"
                    if is_catalogable and catalog is not None and unique_id in catalog.nodes
                    else "unchecked" if is_catalogable else "not_applicable"
                ),
            }

            # List of <type>.<package_name>.<node_name>.<hash>
            # model.jaffle_shop.customer_segments
            # test.jaffle_shop.not_null_customers_customer_id.5c9bf9911d
            # test.jaffle_shop.unique_customers_customer_id.c5af1ff4b1
            child_map: List[str] = manifest_dict["child_map"][unique_id]
            cols_not_null = []
            cols_unique = []

            for child in child_map:
                node_name = node["name"]
                comps = child.split(".")
                if len(comps) < MIN_DBT_NODE_COMPOSITION:
                    # only happens in unittest
                    continue

                child_type = comps[0]
                child_name = comps[2]

                not_null_prefix = f"not_null_{node_name}_"
                if child_type == "test" and child_name.startswith(not_null_prefix):
                    cols_not_null.append(child_name[len(not_null_prefix) :])
                unique_prefix = f"unique_{node_name}_"
                if child_type == "test" and child_name.startswith(unique_prefix):
                    cols_unique.append(child_name[len(unique_prefix) :])

            if catalog is not None and unique_id in catalog.nodes:
                columns = {}
                primary_key = None
                for col_name, col_metadata in catalog.nodes[unique_id].columns.items():
                    col = dict(name=col_name, type=col_metadata.type)
                    if col_name in cols_not_null:
                        col["not_null"] = True
                    if col_name in cols_unique:
                        col["unique"] = True
                        if not primary_key:
                            primary_key = col_name
                    columns[col_name] = col
                nodes[unique_id]["columns"] = columns
                if primary_key:
                    nodes[unique_id]["primary_key"] = primary_key

        for source in manifest_dict["sources"].values():
            unique_id = source["unique_id"]

            nodes[unique_id] = {
                "id": source["unique_id"],
                "name": source["name"],
                "source_name": source["source_name"],
                "resource_type": source["resource_type"],
                "package_name": source["package_name"],
                "config": source["config"],
                "catalog_status": "covered" if catalog is not None and unique_id in catalog.sources else "unchecked",
            }

            if catalog is not None and unique_id in catalog.sources:
                nodes[unique_id]["columns"] = {
                    col_name: {"name": col_name, "type": col_metadata.type}
                    for col_name, col_metadata in catalog.sources[unique_id].columns.items()
                }

        for exposure in manifest_dict["exposures"].values():
            nodes[exposure["unique_id"]] = {
                "id": exposure["unique_id"],
                "name": exposure["name"],
                "resource_type": exposure["resource_type"],
                "package_name": exposure["package_name"],
                "config": exposure["config"],
                "catalog_status": "not_applicable",
            }
        for metric in manifest_dict["metrics"].values():
            nodes[metric["unique_id"]] = {
                "id": metric["unique_id"],
                "name": metric["name"],
                "resource_type": metric["resource_type"],
                "package_name": metric["package_name"],
                "config": metric["config"],
                "catalog_status": "not_applicable",
            }

        if "semantic_models" in manifest_dict:
            for semantic_models in manifest_dict["semantic_models"].values():
                nodes[semantic_models["unique_id"]] = {
                    "id": semantic_models["unique_id"],
                    "name": semantic_models["name"],
                    "resource_type": semantic_models["resource_type"],
                    "package_name": semantic_models["package_name"],
                    "config": semantic_models["config"],
                    "catalog_status": "not_applicable",
                }

        parent_map = self.build_parent_map(nodes, base)

        if base is False:
            perf_tracker.end_lineage()
            perf_tracker.set_total_nodes(len(nodes))
            log_performance("model lineage", perf_tracker.to_dict())
            perf_tracker.reset()

        return dict(
            parent_map=parent_map,
            nodes=nodes,
            manifest_metadata=manifest_metadata,
            catalog_metadata=catalog_metadata,
            artifact_health=artifact_health,
        )

    @lru_cache(maxsize=1)
    def _get_lineage_diff_cached(self, cache_key) -> LineageDiff:
        start_time = time.perf_counter_ns()

        base = self.get_lineage(base=True)
        current = self.get_lineage(base=False)

        select_start = time.perf_counter_ns()
        modified_nodes = self.select_nodes(select="state:modified")
        select_elapsed_ms = (time.perf_counter_ns() - select_start) / 1_000_000

        diff = {}
        for node_id in modified_nodes:
            base_node = base.get("nodes", {}).get(node_id)
            curr_node = current.get("nodes", {}).get(node_id)
            if base_node and curr_node:
                diff[node_id] = NodeDiff(change_status="modified")
            elif base_node:
                diff[node_id] = NodeDiff(change_status="removed")
            elif curr_node:
                diff[node_id] = NodeDiff(change_status="added")

        total_elapsed_ms = (time.perf_counter_ns() - start_time) / 1_000_000
        log_performance(
            "lineage diff",
            {
                "total_elapsed_ms": total_elapsed_ms,
                "select_modified_elapsed_ms": select_elapsed_ms,
                "modified_nodes": len(modified_nodes),
            },
        )

        return LineageDiff(
            base=base,
            current=current,
            diff=diff,
        )

    @lru_cache(maxsize=128)
    def get_change_analysis_cached(self, node_id: str):
        breaking_perf_tracker = BreakingPerformanceTracking()
        lineage_diff = self.get_lineage_diff()
        diff = lineage_diff.diff

        if node_id not in diff or diff[node_id].change_status != "modified":
            return diff.get(node_id)

        breaking_perf_tracker.increment_modified_nodes()
        breaking_perf_tracker.start_lineage_diff()

        base = lineage_diff.base
        current = lineage_diff.current

        curr_manifest = self.manifest
        breaking_perf_tracker.record_checkpoint("manifest")

        def ref_func(*args):
            if len(args) == 1:
                node = args[0]
            elif len(args) > 1:
                node = args[1]
            else:
                return None
            return node

        def source_func(source_name, table_name):
            source_name = source_name.replace("-", "_")
            return f"__{source_name}__{table_name}"

        jinja_context = dict(
            ref=ref_func,
            source=source_func,
        )

        base_node = base.get("nodes", {}).get(node_id)
        curr_node = current.get("nodes", {}).get(node_id)
        change = NodeChange(category="unknown")
        if (
            curr_node.get("resource_type") in ["model", "snapshot"]
            and curr_node.get("raw_code") is not None
            and base_node.get("raw_code") is not None
        ):
            try:

                def _get_schema(lineage):
                    schema = {}
                    nodes = lineage["nodes"]
                    parent_list = lineage["parent_map"].get(node_id, [])
                    for parent_id in parent_list:
                        parent_node = nodes.get(parent_id)
                        if parent_node is None:
                            continue
                        columns = parent_node.get("columns") or {}
                        name = parent_node.get("name")
                        if parent_node.get("resource_type") == "source":
                            parts = parent_id.split(".")
                            source = parts[2]
                            table = parts[3]
                            source = source.replace("-", "_")
                            name = f"__{source}__{table}"
                        # Same as the CLL schema builders: an empty table makes sqlglot
                        # skip qualify() for the whole statement (DRC-4918).
                        if not columns:
                            continue
                        schema[name] = {name: column.get("type") for name, column in columns.items()}
                    return schema

                base_sql = self._generate_node_sql(
                    base_node.get("raw_code"),
                    base=True,
                    context=jinja_context,
                )
                curr_sql = self._generate_node_sql(
                    curr_node.get("raw_code"),
                    base=False,
                    context=jinja_context,
                )
                base_schema = _get_schema(base)
                curr_schema = _get_schema(current)
                dialect = self.adapter.connections.TYPE
                if curr_manifest.metadata.adapter_type is not None:
                    dialect = curr_manifest.metadata.adapter_type

                change = parse_change_category(
                    base_sql,
                    curr_sql,
                    old_schema=base_schema,
                    new_schema=curr_schema,
                    dialect=dialect,
                    perf_tracking=breaking_perf_tracker,
                )

                # Make sure that the case of the column names are the same
                changed_columns = {
                    column.lower(): change_status for column, change_status in (change.columns or {}).items()
                }
                changed_columns_names = set(changed_columns)
                changed_columns_final = {}

                base_columns = base_node.get("columns") or {}
                curr_columns = curr_node.get("columns") or {}
                columns_names = set(base_columns) | set(curr_columns)

                for column_name in columns_names:
                    if column_name.lower() in changed_columns_names:
                        changed_columns_final[column_name] = changed_columns[column_name.lower()]

                change.columns = changed_columns_final
            except Exception as e:
                logger.warning("[change analysis] %s: category is unknown, %s", node_id, type(e).__name__)

        breaking_perf_tracker.end_lineage_diff()
        log_performance("change analysis per node", breaking_perf_tracker.to_dict())
        breaking_perf_tracker.reset()
        node_diff = diff.get(node_id)
        node_diff.change = change
        return node_diff

    @staticmethod
    def _has_compiled_code(manifest, node_id: str) -> bool:
        manifest_node = manifest.nodes[node_id] if node_id in manifest.nodes else None
        return bool(getattr(manifest_node, "compiled_code", None))

    @staticmethod
    def _should_recompute_cached(cached: Union[str, dict], manifest, node_id: str) -> bool:
        # The per-node cache key has no environment, so base and current share one entry
        # for an unchanged model. An all-unknown entry written by a side that had to render
        # raw_code must not hide the result this side gets from compiled_code.
        if not DbtAdapter._has_compiled_code(manifest, node_id):
            return False
        try:
            data = json.loads(cached) if isinstance(cached, str) else cached
        except ValueError:
            return False
        if data.get("from_compiled_code"):
            return False
        node = (data.get("nodes") or {}).get(node_id) or {}
        columns = list((node.get("columns") or {}).values())
        return bool(columns) and all(col.get("transformation_type") == "unknown" for col in columns)

    @staticmethod
    def _make_node_content_key(
        checksum: str,
        parent_checksums: List[str],
        column_names: List[str],
        adapter_type: str = "",
    ) -> str:
        """Content-based cache key for per-node CllData.

        Uses null byte separators between fields to prevent hash collisions
        from concatenation ambiguity.

        - ``checksum``: dbt-computed sha256 of raw_code (from manifest).
        - ``parent_checksums``: checksums of parent nodes (sorted). Cascading
          invalidation — if any parent's SQL changes, the child recomputes.
          Sources (no SQL) use their node ID as a stable placeholder.
        - ``column_names``: output columns from catalog (sorted).
        - ``adapter_type``: e.g. "duckdb", "snowflake" — ensures lineage
          computed under one dialect is never returned for another.

        ``node_id`` is intentionally omitted here because
        ``CllCache.make_node_key`` already includes it in the DB lookup key.
        """
        h = hashlib.sha256()
        h.update(adapter_type.encode("utf-8"))
        h.update(b"\x00")
        h.update(checksum.encode("utf-8"))
        h.update(b"\x00")
        for p in sorted(parent_checksums):
            h.update(p.encode("utf-8"))
            h.update(b"\x00")
        h.update(b"\x01")  # sentinel between parent_checksums and column_names lists
        for c in sorted(column_names):
            h.update(c.encode("utf-8"))
            h.update(b"\x00")
        return h.hexdigest()

    @staticmethod
    def _get_node_checksum(manifest, nid: str) -> str:
        """Get dbt checksum for a node. Sources/exposures/metrics have no SQL, so use their node ID."""
        if nid in manifest.nodes:
            cs = getattr(manifest.nodes[nid], "checksum", None)
            if cs and getattr(cs, "checksum", None):
                return str(cs.checksum)
        return nid

    @staticmethod
    def _serialize_cll_data(cll_data: CllData, from_compiled_code: bool = False) -> str:
        """Serialize a per-node CllData to JSON, excluding change analysis fields (change_status, change_category)."""
        return json.dumps(
            {
                "from_compiled_code": from_compiled_code,
                "nodes": {
                    nid: n.model_dump(exclude={"change_status", "change_category"}) for nid, n in cll_data.nodes.items()
                },
                "columns": {cid: c.model_dump(exclude={"change_status"}) for cid, c in cll_data.columns.items()},
                "parent_map": {pid: list(parents) for pid, parents in cll_data.parent_map.items()},
            }
        )

    @staticmethod
    def _deserialize_cll_data(data_str: Union[str, dict]) -> CllData:
        """Deserialize a per-node CllData from JSON."""
        data = json.loads(data_str) if isinstance(data_str, str) else data_str
        return CllData(
            nodes={nid: CllNode(**n) for nid, n in data["nodes"].items()},
            columns={cid: CllColumn(**c) for cid, c in data["columns"].items()},
            parent_map={pid: set(parents) for pid, parents in data["parent_map"].items()},
        )

    def build_full_cll_map(self) -> CllData:
        """Build the full CLL map for every node in the manifest. Result is cached."""
        if self._full_cll_map is not None:
            return self._full_cll_map

        manifest = self.curr_manifest
        catalog = self.curr_catalog
        cache = get_cll_cache()
        cache.evict_stale()

        # Include adapter type in cache keys so different dialects never collide
        adapter_type = getattr(manifest.metadata, "adapter_type", None) or self.adapter.type()

        # Collect all node IDs from all resource types
        all_node_ids = set()
        for key in ["sources", "nodes", "exposures", "metrics"]:
            attr = getattr(manifest, key)
            all_node_ids.update(set(attr.keys()))
        if hasattr(manifest, "semantic_models"):
            attr = getattr(manifest, "semantic_models")
            all_node_ids.update(set(attr.keys()))

        nodes = {}
        columns = {}
        parent_map = {}
        node_cache_hits = 0
        node_cache_misses = 0
        batch_to_store = []

        for node_id in all_node_ids:
            checksum = self._get_node_checksum(manifest, node_id)
            p_list: List[str] = []
            col_names: List[str] = []

            if node_id in manifest.nodes:
                n = manifest.nodes[node_id]
                if hasattr(n.depends_on, "nodes"):
                    p_list = n.depends_on.nodes
                if catalog and node_id in catalog.nodes:
                    col_names = list(catalog.nodes[node_id].columns.keys())
            elif node_id in manifest.sources:
                n = manifest.sources[node_id]
                if catalog and node_id in catalog.sources:
                    col_names = list(catalog.sources[node_id].columns.keys())
            elif node_id in manifest.exposures:
                n = manifest.exposures[node_id]
                if hasattr(n.depends_on, "nodes"):
                    p_list = n.depends_on.nodes
            elif hasattr(manifest, "semantic_models") and node_id in manifest.semantic_models:
                n = manifest.semantic_models[node_id]
                if hasattr(n.depends_on, "nodes"):
                    p_list = n.depends_on.nodes
            elif node_id in manifest.metrics:
                n = manifest.metrics[node_id]
                if hasattr(n.depends_on, "nodes"):
                    p_list = n.depends_on.nodes

            parent_checksums = [self._get_node_checksum(manifest, pid) for pid in p_list]
            content_key = self._make_node_content_key(checksum, parent_checksums, col_names, adapter_type)

            cached_json = cache.get_node(node_id, content_key)
            if cached_json:
                try:
                    cached_data = json.loads(cached_json)
                    if self._should_recompute_cached(cached_data, manifest, node_id):
                        cached_json = None
                    else:
                        cll_data_one = self._deserialize_cll_data(cached_data)
                        node_cache_hits += 1
                except Exception as e:
                    logger.debug(
                        "[cll cache] corrupted entry for %s, recomputing: %s",
                        node_id,
                        e,
                    )
                    cached_json = None

            if not cached_json:
                node_cache_misses += 1
                try:
                    cll_data_one = deepcopy(self.get_cll_cached(node_id, base=False))
                except Exception as e:
                    logger.debug(
                        "[cll cache] computation failed for %s, skipping: %s",
                        node_id,
                        e,
                    )
                    continue
                if cll_data_one is None:
                    continue
                try:
                    from_compiled_code = self._has_compiled_code(manifest, node_id)
                    batch_to_store.append(
                        (node_id, content_key, self._serialize_cll_data(cll_data_one, from_compiled_code))
                    )
                except Exception as e:
                    logger.debug("[cll cache] failed to serialize %s: %s", node_id, e)

            # Merge per-node data into accumulators
            nodes[node_id] = cll_data_one.nodes.get(node_id)
            for c_id, c in cll_data_one.columns.items():
                columns[c_id] = c
            for p_id, parents in cll_data_one.parent_map.items():
                parent_map[p_id] = parents

        # Batch-write newly computed entries
        batch_write_ok = cache.put_nodes_batch(batch_to_store) if batch_to_store else True

        total_processed = node_cache_hits + node_cache_misses
        hit_pct = round(node_cache_hits / total_processed * 100, 1) if total_processed else 0
        log_performance(
            "cll node cache",
            {
                "node_cache_hits": node_cache_hits,
                "node_cache_misses": node_cache_misses,
                "hit_pct": hit_pct,
                "batch_stored": len(batch_to_store) if batch_write_ok else 0,
            },
        )

        # Build the child map from parent_map
        child_map = {}
        for parent_id, parents in parent_map.items():
            for parent in parents:
                if parent not in child_map:
                    child_map[parent] = set()
                child_map[parent].add(parent_id)

        # Add change analysis for all nodes
        for node_id, node in nodes.items():
            node_diff = self.get_change_analysis_cached(node_id)
            if node_diff is not None:
                node.change_status = node_diff.change_status
                if node_diff.change is not None:
                    node.change_category = node_diff.change.category
                # Annotate columns with change status
                for c_name, col in node.columns.items():
                    col_id = f"{node_id}_{c_name}"
                    col_obj = columns.get(col_id)
                    if col_obj is None:
                        continue
                    if node_diff.change_status == "added":
                        col_obj.change_status = "added"
                    elif node_diff.change_status == "removed":
                        col_obj.change_status = "removed"
                    elif node_diff.change is not None and node_diff.change.columns is not None:
                        column_diff = node_diff.change.columns.get(c_name)
                        if column_diff:
                            col_obj.change_status = column_diff

        self._full_cll_map = CllData(
            nodes=nodes,
            columns=columns,
            parent_map=parent_map,
            child_map=child_map,
        )
        return self._full_cll_map

    def get_cll(
        self,
        node_id: Optional[str] = None,
        column: Optional[str] = None,
        change_analysis: Optional[bool] = False,
        no_cll: Optional[bool] = False,
        no_upstream: Optional[bool] = False,
        no_downstream: Optional[bool] = False,
        no_filter: Optional[bool] = False,
        full_map: Optional[bool] = False,
        disable_cll_cache: Optional[bool] = False,
    ) -> CllData:
        cll_tracker = LineagePerfTracker()
        cll_tracker.set_params(
            has_node=node_id is not None,
            has_column=column is not None,
            change_analysis=change_analysis,
            no_cll=no_cll,
            no_upstream=no_upstream,
            no_downstream=no_downstream,
        )
        cll_tracker.start_column_lineage()

        # Full map mode: return the complete pre-computed CLL map.
        # Note: change_analysis flag is ignored — full map always includes
        # change metadata since build_full_cll_map() computes it unconditionally.
        # No deepcopy needed — the caller (FastAPI) only serializes the result.
        if full_map:
            result = self.build_full_cll_map()
            cll_tracker.end_column_lineage()
            cll_tracker.set_total_nodes(len(result.nodes) + len(result.columns))
            log_performance("column level lineage [full_map]", cll_tracker.to_dict())
            cll_tracker.reset()
            return result

        manifest = self.curr_manifest
        manifest_dict = manifest.to_dict()

        # Find related model nodes
        if node_id is not None:
            cll_node_ids = {node_id}
        else:
            lineage_diff = self.get_lineage_diff()
            cll_node_ids = set(lineage_diff.diff.keys())

        cll_tracker.set_init_nodes(len(cll_node_ids))

        nodes = {}
        columns = {}
        parent_map = {}
        child_map = {}

        if not no_upstream:
            cll_node_ids = cll_node_ids.union(find_upstream(cll_node_ids, manifest_dict.get("parent_map")))
        if not no_downstream:
            cll_node_ids = cll_node_ids.union(find_downstream(cll_node_ids, manifest_dict.get("child_map")))

        if not no_cll:
            if not disable_cll_cache:
                # Full map path: build entire CLL map once (cached), then slice
                full_map_data = self.build_full_cll_map()

                for cll_node_id in cll_node_ids:
                    if cll_node_id not in full_map_data.nodes:
                        continue
                    cll_tracker.increment_cll_nodes()
                    nodes[cll_node_id] = deepcopy(full_map_data.nodes[cll_node_id])

                    for c_name in nodes[cll_node_id].columns:
                        col_id = f"{cll_node_id}_{c_name}"
                        if col_id in full_map_data.columns:
                            columns[col_id] = deepcopy(full_map_data.columns[col_id])

                for key in list(nodes.keys()) + list(columns.keys()):
                    if key in full_map_data.parent_map:
                        parent_map[key] = set(full_map_data.parent_map[key])

                if not change_analysis:
                    for node in nodes.values():
                        node.change_status = None
                        node.change_category = None
                        node.impacted = None
                    for col in columns.values():
                        col.change_status = None
                else:
                    for _ in nodes:
                        cll_tracker.increment_change_analysis_nodes()
            else:
                # Per-node path: compute CLL individually per node (original behavior)
                allowed_related_nodes = set()
                for key in ["sources", "nodes", "exposures", "metrics"]:
                    attr = getattr(manifest, key)
                    allowed_related_nodes.update(set(attr.keys()))
                if hasattr(manifest, "semantic_models"):
                    attr = getattr(manifest, "semantic_models")
                    allowed_related_nodes.update(set(attr.keys()))
                for cll_node_id in cll_node_ids:
                    if cll_node_id not in allowed_related_nodes:
                        continue
                    cll_data_one = deepcopy(self.get_cll_cached(cll_node_id, base=False))
                    cll_tracker.increment_cll_nodes()
                    if cll_data_one is None:
                        continue

                    nodes[cll_node_id] = cll_data_one.nodes.get(cll_node_id)
                    node_diff = None
                    if change_analysis:
                        node_diff = self.get_change_analysis_cached(cll_node_id)
                        cll_tracker.increment_change_analysis_nodes()
                    if node_diff is not None:
                        nodes[cll_node_id].change_status = node_diff.change_status
                        if node_diff.change is not None:
                            nodes[cll_node_id].change_category = node_diff.change.category
                    for c_id, c in cll_data_one.columns.items():
                        columns[c_id] = c
                        if node_diff is not None:
                            if node_diff.change_status == "added":
                                c.change_status = "added"
                            elif node_diff.change_status == "removed":
                                c.change_status = "removed"
                            elif node_diff.change is not None and node_diff.change.columns is not None:
                                column_diff = node_diff.change.columns.get(c.name)
                                if column_diff:
                                    c.change_status = column_diff

                    for p_id, parents in cll_data_one.parent_map.items():
                        parent_map[p_id] = parents
        else:
            for cll_node_id in cll_node_ids:
                cll_node = None
                cll_node_columns: Dict[str, CllColumn] = {}

                if cll_node_id in manifest.sources:
                    cll_node = CllNode.build_cll_node(manifest, "sources", cll_node_id)
                    if self.curr_catalog and cll_node_id in self.curr_catalog.sources:
                        cll_node_columns = {
                            column.name: CllColumn(
                                id=f"{cll_node_id}_{column.name}",
                                table_id=cll_node_id,
                                name=column.name,
                                type=column.type,
                            )
                            for column in self.curr_catalog.sources[cll_node_id].columns.values()
                        }
                elif cll_node_id in manifest.nodes:
                    cll_node = CllNode.build_cll_node(manifest, "nodes", cll_node_id)
                    if self.curr_catalog and cll_node_id in self.curr_catalog.nodes:
                        cll_node_columns = {
                            column.name: CllColumn(
                                id=f"{cll_node_id}_{column.name}",
                                table_id=cll_node_id,
                                name=column.name,
                                type=column.type,
                            )
                            for column in self.curr_catalog.nodes[cll_node_id].columns.values()
                        }
                elif cll_node_id in manifest.exposures:
                    cll_node = CllNode.build_cll_node(manifest, "exposures", cll_node_id)
                elif hasattr(manifest, "semantic_models") and cll_node_id in manifest.semantic_models:
                    cll_node = CllNode.build_cll_node(manifest, "semantic_models", cll_node_id)
                elif cll_node_id in manifest.metrics:
                    cll_node = CllNode.build_cll_node(manifest, "metrics", cll_node_id)

                if not cll_node:
                    continue
                nodes[cll_node_id] = cll_node

                node_diff = None
                if change_analysis:
                    node_diff = self.get_change_analysis_cached(cll_node_id)
                    cll_tracker.increment_change_analysis_nodes()
                if node_diff is not None:
                    cll_node.change_status = node_diff.change_status
                    if node_diff.change is not None:
                        cll_node.change_category = node_diff.change.category
                        for c, cll_column in cll_node_columns.items():
                            cll_node.columns[c] = cll_column
                            columns[cll_column.id] = cll_column
                            if node_diff.change.columns and c in node_diff.change.columns:
                                cll_column.change_status = node_diff.change.columns[c]

                parent_map[cll_node_id] = manifest.parent_map.get(cll_node_id, [])

        # build the child map
        for parent_id, parents in parent_map.items():
            for parent in parents:
                if parent not in child_map:
                    child_map[parent] = set()
                child_map[parent].add(parent_id)

        # Find the anchor nodes
        anchor_node_ids = set()
        extra_node_ids = set()
        if node_id is None and column is None:
            if change_analysis:
                # If change analysis is requested, we need to find the nodes that have changes
                lineage_diff = self.get_lineage_diff()
                for nid, nd in lineage_diff.diff.items():
                    if nd.change_status == "added":
                        anchor_node_ids.add(nid)
                        n = lineage_diff.current["nodes"].get(nid)
                        n_columns = n.get("columns", {})
                        for c in n_columns:
                            anchor_node_ids.add(build_column_key(nid, c))
                        continue
                    if nd.change_status == "removed":
                        extra_node_ids.add(nid)
                        continue

                    node_diff = self.get_change_analysis_cached(nid)
                    if node_diff is not None and node_diff.change is not None:
                        extra_node_ids.add(nid)
                        if no_cll:
                            if node_diff.change.category in [
                                "breaking",
                                "partial_breaking",
                                "unknown",
                            ]:
                                anchor_node_ids.add(nid)
                        else:
                            if node_diff.change.category in ["breaking", "unknown"]:
                                anchor_node_ids.add(nid)
                        if node_diff.change.columns is not None:
                            for column_name in node_diff.change.columns:
                                anchor_node_ids.add(f"{nid}_{column_name}")
            else:
                lineage_diff = self.get_lineage_diff()
                anchor_node_ids = lineage_diff.diff.keys()
        elif node_id is not None and column is None:
            if change_analysis:
                # If change analysis is requested, we need to find the nodes that have changes
                node_diff = self.get_change_analysis_cached(node_id)
                if node_diff is not None and node_diff.change is not None:
                    extra_node_ids.add(node_id)
                    if no_cll:
                        if node_diff.change.category in [
                            "breaking",
                            "partial_breaking",
                            "unknown",
                        ]:
                            anchor_node_ids.add(node_id)
                    else:
                        if node_diff.change.category in ["breaking", "unknown"]:
                            anchor_node_ids.add(node_id)
                    if node_diff.change.columns is not None:
                        for column_name in node_diff.change.columns:
                            anchor_node_ids.add(f"{node_id}_{column_name}")
                else:
                    anchor_node_ids.add(node_id)
            else:
                anchor_node_ids.add(node_id)
                if not no_cll:
                    node = nodes.get(node_id)
                    if node:
                        for column_name in node.columns:
                            column_key = build_column_key(node_id, column_name)
                            anchor_node_ids.add(column_key)
        else:
            anchor_node_ids.add(f"{node_id}_{column}")

        cll_tracker.set_anchor_nodes(len(anchor_node_ids))
        result_node_ids = set(anchor_node_ids)
        if not no_upstream:
            result_node_ids = result_node_ids.union(find_upstream(anchor_node_ids, parent_map))
        if not no_downstream:
            result_node_ids = result_node_ids.union(find_downstream(anchor_node_ids, child_map))

        # Filter the nodes and columns based on the anchor nodes
        if not no_filter:
            nodes = {k: v for k, v in nodes.items() if k in result_node_ids or k in extra_node_ids}
            columns = {k: v for k, v in columns.items() if k in result_node_ids or k in extra_node_ids}

            for node in nodes.values():
                node.columns = {
                    k: v for k, v in node.columns.items() if v.id in result_node_ids or v.id in extra_node_ids
                }

                if change_analysis:
                    node.impacted = node.id in result_node_ids

            parent_map, child_map = filter_dependency_maps(parent_map, child_map, result_node_ids)

        cll_tracker.end_column_lineage()
        cll_tracker.set_total_nodes(len(nodes) + len(columns))
        if not disable_cll_cache:
            log_performance("column level lineage [cached_full_map]", cll_tracker.to_dict())
        else:
            log_performance("column level lineage", cll_tracker.to_dict())
        cll_tracker.reset()

        return CllData(
            nodes=nodes,
            columns=columns,
            parent_map=parent_map,
            child_map=child_map,
        )

    @staticmethod
    def _get_parent_table_name(manifest, parent_id: str) -> Optional[str]:
        """Get the table name (alias) for a parent node as it appears in compiled SQL."""
        if parent_id in manifest.nodes:
            parent_node = manifest.nodes[parent_id]
            return getattr(parent_node, "alias", None) or parent_node.name
        if parent_id in manifest.sources:
            parent_src = manifest.sources[parent_id]
            return getattr(parent_src, "identifier", None) or parent_src.name
        return None

    def _build_schema_from_aliases(self, manifest, catalog, parent_list) -> dict:
        """Build sqlglot schema dict keyed by parent aliases (for pre-compiled SQL)."""
        schema = {}
        if catalog is None:
            return schema
        for parent_id in parent_list:
            table_name = self._get_parent_table_name(manifest, parent_id)
            if table_name is None:
                continue
            columns = {}
            if parent_id in catalog.nodes:
                for col_name, col_metadata in catalog.nodes[parent_id].columns.items():
                    columns[col_name] = col_metadata.type
            if parent_id in catalog.sources:
                for col_name, col_metadata in catalog.sources[parent_id].columns.items():
                    columns[col_name] = col_metadata.type
            # DRC-5073: leave a parent missing from the catalog out entirely. sqlglot rejects an
            # empty column map ("Table X must have at least one column"); left out, the parent is
            # an unknown source that cll() can still attribute columns to.
            if columns:
                schema[table_name] = columns
        return schema

    # Resource types that produce database relations (and can therefore be
    # legitimate parents in compiled SQL). Excludes test/analysis nodes whose
    # `name` could otherwise alias-collide with a real model.
    _RELATION_RESOURCE_TYPES = frozenset({"model", "seed", "snapshot"})

    @staticmethod
    def _resolve_compiled_table(table_id_map: Dict[str, Optional[str]], manifest, table_name: str) -> Optional[str]:
        """Resolve a table name from compiled SQL to a parent unique_id.

        Tries the pre-built map (from depends_on.nodes) first, then falls back
        to a project-wide alias/identifier scan over relation-producing nodes
        (model/seed/snapshot) and sources, so models referenced via raw SQL or
        stale compiled_code still resolve. Returns None when no match OR when
        more than one node/source matches — picking arbitrarily on ambiguity
        would silently produce incorrect lineage, mirroring the existing
        ``has_alias_collision`` safeguard on the depends_on-derived map.

        Both successful and negative results are memoized into ``table_id_map``
        (negatives stored as ``None``) so repeated lookups for the same name
        within a single ``get_cll_cached`` call are O(1) instead of O(N) per
        scan. This bounds the cold path for nodes whose compiled SQL repeats
        the same unresolved reference across many column dependencies.
        """
        key = table_name.lower()
        if key in table_id_map:
            return table_id_map[key]

        matches: List[str] = []
        for unique_id, manifest_node in manifest.nodes.items():
            if getattr(manifest_node, "resource_type", None) not in DbtAdapter._RELATION_RESOURCE_TYPES:
                continue
            candidate = getattr(manifest_node, "alias", None) or manifest_node.name
            if candidate and candidate.lower() == key:
                matches.append(unique_id)
                if len(matches) > 1:
                    table_id_map[key] = None  # ambiguous — cache and bail
                    return None

        for unique_id, manifest_src in manifest.sources.items():
            candidate = getattr(manifest_src, "identifier", None) or manifest_src.name
            if candidate and candidate.lower() == key:
                matches.append(unique_id)
                if len(matches) > 1:
                    table_id_map[key] = None
                    return None

        result = matches[0] if len(matches) == 1 else None
        table_id_map[key] = result
        return result

    @lru_cache(maxsize=128)
    def get_cll_cached(self, node_id: str, base: Optional[bool] = False) -> Optional[CllData]:
        cll_tracker = CLLPerformanceTracking()

        node, parent_list = self.get_cll_node(node_id, base=base)
        if node is None:
            return None

        cll_tracker.set_total_nodes(1)
        cll_tracker.start_column_lineage()

        def _apply_all_columns(node: CllNode, transformation_type):
            cll_data = CllData()
            cll_data.nodes[node.id] = node
            cll_data.parent_map[node.id] = set(parent_list)
            for col in node.columns.values():
                column_id = f"{node.id}_{col.name}"
                col.transformation_type = transformation_type
                cll_data.columns[column_id] = col
                cll_data.parent_map[column_id] = set()
            return cll_data

        manifest = self.manifest if base is False else self.previous_state.manifest
        catalog = self.curr_catalog if base is False else self.base_catalog
        resource_type = node.resource_type
        if resource_type not in {"model", "seed", "source", "snapshot"}:
            return _apply_all_columns(node, "unknown")

        if resource_type == "source" or resource_type == "seed":
            return _apply_all_columns(node, "source")

        if node.raw_code is None or self.is_python_model(node.id, base=base):
            return _apply_all_columns(node, "unknown")

        if node.name == "metricflow_time_spine":
            return _apply_all_columns(node, "source")

        if not node.columns:
            return _apply_all_columns(node, "unknown")

        table_id_map = {}

        # Check if the manifest node already has compiled SQL
        manifest_node = manifest.nodes.get(node_id)
        pre_compiled = getattr(manifest_node, "compiled_code", None) if manifest_node else None

        if pre_compiled:
            # Use pre-compiled SQL directly — build table_id_map from parent aliases.
            # sqlglot strips database/schema qualifiers, so d.node will be just the table
            # name (alias). If two parents share the same alias (rare: cross-project refs),
            # fall back to Jinja rendering to avoid incorrect mappings.
            has_alias_collision = False
            for parent_id in parent_list:
                table_name = self._get_parent_table_name(manifest, parent_id)
                if table_name is None:
                    continue
                key = table_name.lower()
                if key in table_id_map:
                    has_alias_collision = True
                    break
                table_id_map[key] = parent_id

            if has_alias_collision:
                # Reset and fall through to Jinja path
                table_id_map.clear()
                pre_compiled = None

        if pre_compiled:
            schema = self._build_schema_from_aliases(manifest, catalog, parent_list)

        if not pre_compiled:
            # Fall back to Jinja rendering with custom ref/source functions.
            # This path is fragile: the Jinja context only provides ref() and source(),
            # so models using config(), is_incremental(), etc. will fail silently.
            logger.warning(
                "[cll] node %s: falling back to Jinja rendering " "(lineage may be incomplete)",
                node_id,
            )

            def ref_func(*args):
                node_name: str = None
                project_or_package: str = None

                if len(args) == 1:
                    node_name = args[0]
                else:
                    project_or_package = args[0]
                    node_name = args[1]

                for key, n in manifest.nodes.items():
                    if n.name != node_name:
                        continue
                    if project_or_package is not None and n.package_name != project_or_package:
                        continue

                    # replace id "." to "_"
                    unique_id = n.unique_id
                    table_name = unique_id.replace(".", "_")
                    table_id_map[table_name.lower()] = unique_id
                    return table_name

                raise ValueError(f"Cannot find node {node_name} in the manifest")

            def source_func(source_name, name):
                for key, n in manifest.sources.items():
                    if n.source_name != source_name:
                        continue
                    if n.name != name:
                        continue

                    # replace id "." to "_"
                    unique_id = n.unique_id
                    table_name = unique_id.replace(".", "_")
                    table_id_map[table_name.lower()] = unique_id
                    return table_name

                raise ValueError(f"Cannot find source {source_name}.{name} in the manifest")

            raw_code = node.raw_code
            jinja_context = dict(
                ref=ref_func,
                source=source_func,
            )

            schema = {}
            if catalog is not None:
                for parent_id in parent_list:
                    table_name = parent_id.replace(".", "_")
                    columns = {}
                    if parent_id in catalog.nodes:
                        for col_name, col_metadata in catalog.nodes[parent_id].columns.items():
                            columns[col_name] = col_metadata.type
                    if parent_id in catalog.sources:
                        for col_name, col_metadata in catalog.sources[parent_id].columns.items():
                            columns[col_name] = col_metadata.type
                    if columns:  # DRC-5073: see _build_schema_from_aliases
                        schema[table_name] = columns

        try:
            if pre_compiled:
                compiled_sql = pre_compiled
            else:
                compiled_sql = self._generate_node_sql(raw_code, base=base, context=jinja_context)
            dialect = self.adapter.type()
            if self.get_manifest(base).metadata.adapter_type is not None:
                dialect = self.get_manifest(base).metadata.adapter_type
            m2c, c2c_map = cll(compiled_sql, schema=schema, dialect=dialect)
        except RecceException:
            cll_tracker.increment_sqlglot_error_nodes()
            return _apply_all_columns(node, "unknown")
        except Exception:
            cll_tracker.increment_other_error_nodes()
            return _apply_all_columns(node, "unknown")

        # Add cll dependency to the node.
        cll_data = CllData()
        cll_data.nodes[node.id] = node
        cll_data.columns = {f"{node.id}_{col.name}": col for col in node.columns.values()}

        # Collect unresolved parent names across both node-level and column-
        # level dependency loops, then log once per node. Compiled SQL may
        # reference tables that aren't in depends_on.nodes and don't match any
        # model/source in the project (raw SQL with a hard-coded relation,
        # stale compiled_code, or a macro emitting direct table names). Skip
        # those rather than 500. Dedup avoids log spam when the same unresolved
        # name appears across many column dependencies.
        unresolved: Set[str] = set()

        # parent map for node
        depends_on = set(parent_list)
        for d in m2c:
            parent_id = self._resolve_compiled_table(table_id_map, manifest, d.node)
            if parent_id is None:
                unresolved.add(d.node)
                continue
            depends_on.add(f"{parent_id}_{d.column}")
        cll_data.parent_map[node_id] = depends_on

        # parent map for columns
        for name, column in node.columns.items():
            depends_on = set()
            column_id = f"{node.id}_{name}"
            if name in c2c_map:
                for d in c2c_map[name].depends_on:
                    parent_id = self._resolve_compiled_table(table_id_map, manifest, d.node)
                    if parent_id is None:
                        unresolved.add(d.node)
                        continue
                    depends_on.add(f"{parent_id}_{d.column}")
                column.transformation_type = c2c_map[name].transformation_type
            cll_data.parent_map[column_id] = set(depends_on)

        if unresolved:
            logger.warning(
                "[cll] %s: skipping unresolved parents %s in compiled SQL",
                node_id,
                sorted(unresolved),
            )

        cll_tracker.end_column_lineage()
        log_performance("column level lineage per node", cll_tracker.to_dict())
        cll_tracker.reset()
        return cll_data

    def get_cll_node(self, node_id: str, base: Optional[bool] = False) -> Tuple[Optional[CllNode], list[str]]:
        manifest = self.curr_manifest if base is False else self.base_manifest
        catalog = self.curr_catalog if base is False else self.base_catalog
        parent_list = []
        node = None

        # model, seed, snapshot
        if node_id in manifest.nodes:
            found = manifest.nodes[node_id]
            unique_id = found.unique_id
            node = CllNode.build_cll_node(manifest, "nodes", node_id)
            if hasattr(found.depends_on, "nodes"):
                parent_list = found.depends_on.nodes

            if catalog is not None and node is not None and unique_id in catalog.nodes:
                columns = {}
                for col_name, col_metadata in catalog.nodes[unique_id].columns.items():
                    column_id = f"{unique_id}_{col_name}"
                    col = CllColumn(
                        id=column_id,
                        name=col_name,
                        table_id=unique_id,
                        type=col_metadata.type,
                    )
                    columns[col_name] = col
                node.columns = columns

        # source
        if node_id in manifest.sources:
            found = manifest.sources[node_id]
            unique_id = found.unique_id
            node = CllNode.build_cll_node(manifest, "sources", node_id)
            parent_list = []

            if catalog is not None and node is not None and unique_id in catalog.sources:
                columns = {}
                for col_name, col_metadata in catalog.sources[unique_id].columns.items():
                    column_id = f"{unique_id}_{col_name}"
                    col = CllColumn(
                        id=column_id,
                        name=col_name,
                        table_id=unique_id,
                        type=col_metadata.type,
                    )
                    columns[col_name] = col
                node.columns = columns

        # exposure
        if node_id in manifest.exposures:
            found = manifest.exposures[node_id]
            node = CllNode.build_cll_node(manifest, "exposures", node_id)
            if hasattr(found.depends_on, "nodes"):
                parent_list = found.depends_on.nodes

        if hasattr(manifest, "semantic_models") and node_id in manifest.semantic_models:
            found = manifest.semantic_models[node_id]
            node = CllNode.build_cll_node(manifest, "semantic_models", node_id)
            if hasattr(found.depends_on, "nodes"):
                parent_list = found.depends_on.nodes

        if node_id in manifest.metrics:
            found = manifest.metrics[node_id]
            node = CllNode.build_cll_node(manifest, "metrics", node_id)
            if hasattr(found.depends_on, "nodes"):
                parent_list = found.depends_on.nodes

        return node, parent_list

    def get_manifests_by_id(self, unique_id: str):
        curr_manifest = self.get_manifest(base=False)
        base_manifest = self.get_manifest(base=True)
        if unique_id in curr_manifest.nodes.keys() or unique_id in base_manifest.nodes.keys():
            return {
                "current": curr_manifest.nodes.get(unique_id),
                "base": base_manifest.nodes.get(unique_id),
            }
        return None

    def build_name_to_unique_id_index(self) -> Dict[str, str]:
        name_to_unique_id = {}
        curr_manifest = self.get_manifest(base=False)
        base_manifest = self.get_manifest(base=True)

        for unique_id, node in base_manifest.nodes.items():
            name_to_unique_id[node.name] = unique_id
        for unique_id, node in curr_manifest.nodes.items():
            name_to_unique_id[node.name] = unique_id
        return name_to_unique_id

    def start_monitor_artifacts(self, callback: Callable = None):
        if self.artifacts_files:
            event_handler = ArtifactsEventHandler(self.artifacts_files, callback=callback)
            if self.target_path:
                self.artifacts_observer.schedule(event_handler, self.target_path, recursive=False)
            if self.base_path:
                self.artifacts_observer.schedule(event_handler, self.base_path, recursive=False)
            self.artifacts_observer.start()
            logger.info("Start monitoring dbt artifacts")

    def stop_monitor_artifacts(self):
        if self.artifacts_files:
            self.artifacts_observer.stop()
            self.artifacts_observer.join()
            logger.info("Stop monitoring artifacts")

    def start_monitor_base_env(self, callback: Callable = None):
        target_base_dir = os.path.join(self.runtime_config.project_root, "target-base")
        base_env_files = {
            os.path.join(target_base_dir, "manifest.json"),
            os.path.join(target_base_dir, "catalog.json"),
        }
        event_handler = EnvironmentEventHandler(self.base_env_observer, base_env_files, callback=callback)
        self.base_env_observer.schedule(event_handler, self.runtime_config.project_root, recursive=True)
        self.base_env_observer.start()
        logger.info("Start monitoring base environment")

    def stop_monitor_base_env(self):
        if self.base_env_observer.is_alive():
            self.base_env_observer.stop()
        self.base_env_observer.join()
        logger.info("Stop monitoring base environment")

    def set_artifacts(
        self,
        base_manifest: WritableManifest,
        curr_manifest: WritableManifest,
        manifest: Manifest,
        previous_manifest: Manifest,
        base_catalog: CatalogArtifact,
        curr_catalog: CatalogArtifact,
    ):
        self.curr_manifest = curr_manifest
        self.base_manifest = base_manifest
        self.manifest = manifest
        self.curr_catalog = curr_catalog
        self.base_catalog = base_catalog
        self.previous_state = previous_state(
            Path(self.base_path),
            Path(self.runtime_config.target_path),
            Path(self.runtime_config.project_root),
        )
        self.previous_state.manifest = previous_manifest
        self._use_manifest_project(self.manifest, previous_manifest)

    def _use_manifest_project(self, *manifests, adopt_project_name: bool = True):
        # recce can run from a dbt project other than the one that built the manifest
        # (for example, the Recce Cloud placeholder project). dbt makes only the root
        # project's macros global, and adapter.dispatch() searches only packages listed
        # in the dependencies. Take both from the manifest so its macros resolve.
        manifests = [m for m in manifests if m is not None]
        if not manifests:
            return
        project_name = getattr(manifests[0].metadata, "project_name", None) if adopt_project_name else None
        if project_name:
            self.runtime_config.project_name = project_name
        dependencies = dict(self.runtime_config.dependencies or {})
        for manifest in manifests:
            for macro in manifest.macros.values():
                dependencies.setdefault(macro.package_name, self.runtime_config)
        self.runtime_config.dependencies = dependencies

    def refresh(self, refresh_file_path: str = None):
        # Refresh the artifacts
        if refresh_file_path is None:
            return self.load_artifacts()

        # In single environment mode (target_path is equal to base_path),
        # we capture the original manifest as base and only update the current
        target_type = os.path.basename(os.path.dirname(refresh_file_path))
        is_curr = self.target_path and target_type == os.path.basename(self.target_path)
        is_base = self.base_path and target_type == os.path.basename(self.base_path)

        if not is_curr and not is_base:
            return

        if is_curr:
            if refresh_file_path.endswith("manifest.json"):
                self.curr_manifest = load_manifest(path=refresh_file_path)
                self.manifest = as_manifest(self.curr_manifest)
            elif refresh_file_path.endswith("catalog.json"):
                self.curr_catalog = load_catalog(path=refresh_file_path)
            # Current artifact changes invalidate per-node CLL cache
            self.get_cll_cached.cache_clear()
        elif is_base:
            if refresh_file_path.endswith("manifest.json"):
                self.base_manifest = load_manifest(path=refresh_file_path)
            elif refresh_file_path.endswith("catalog.json"):
                self.base_catalog = load_catalog(path=refresh_file_path)

        # Any artifact change invalidates change analysis and full map
        self.get_change_analysis_cached.cache_clear()
        self._get_merged_lineage_cached.cache_clear()
        self._full_cll_map = None

    def create_relation(self, model, base=False):
        node = self.find_node_by_name(model, base)
        if node is None:
            return None

        return self.adapter.Relation.create_from(self.runtime_config, node)

    def select_nodes(
        self,
        select: Optional[str] = None,
        exclude: Optional[str] = None,
        packages: Optional[list[str]] = None,
        view_mode: Optional[Literal["all", "changed_models"]] = None,
    ) -> Set[str]:
        import dbt.compilation
        from dbt.compilation import Compiler
        from dbt.graph import (
            NodeSelector,
            SelectionIntersection,
            SelectionUnion,
            parse_difference,
        )

        select_list = [select] if select else None
        exclude_list = [exclude] if exclude else None

        def _parse_difference(include, exclude):
            if dbt_version < "v1.8":
                return parse_difference(include, exclude, "eager")
            else:
                return parse_difference(include, exclude)

        specs = [_parse_difference(select_list, exclude_list)]

        # If packages is not provided, use the project name from manifest metadata as default
        if packages is None:
            if (
                self.manifest.metadata
                and hasattr(self.manifest.metadata, "project_name")
                and self.manifest.metadata.project_name
            ):
                packages = [self.manifest.metadata.project_name]

        if packages is not None:
            package_spec = SelectionUnion([_parse_difference([f"package:{p}"], None) for p in packages])
            specs.append(package_spec)
        if view_mode and view_mode == "changed_models":
            specs.append(_parse_difference(["1+state:modified+"], None))
        spec = SelectionIntersection(specs)

        manifest = Manifest()
        manifest.metadata.adapter_type = self.adapter.type()
        manifest_prev = self.previous_state.manifest
        manifest_curr = self.manifest

        manifest.nodes = {**manifest_curr.nodes}
        # # mark a node is removed if the node id is no in the curr nodes
        for node_id, node in manifest_prev.nodes.items():
            if node_id not in manifest.nodes:
                node_dict = node.to_dict()
                if "raw_code" in node_dict:
                    node_dict["raw_code"] = "__removed__"
                node_class = type(node)
                removed_node = node_class.from_dict(node_dict)
                manifest.nodes[node_id] = removed_node

        manifest.macros = {**manifest_prev.macros, **manifest_curr.macros}
        manifest.sources = {**manifest_prev.sources, **manifest_curr.sources}
        manifest.exposures = {**manifest_prev.exposures, **manifest_curr.exposures}
        manifest.metrics = {**manifest_prev.metrics, **manifest_curr.metrics}
        if hasattr(manifest_prev, "semantic_models"):
            manifest.semantic_models = {
                **manifest_prev.semantic_models,
                **manifest_curr.semantic_models,
            }

        compiler = Compiler(self.runtime_config)
        # disable to print compile states
        tmp_func = dbt.compilation.print_compile_stats
        dbt.compilation.print_compile_stats = lambda x: None
        graph = compiler.compile(manifest, write=False)
        dbt.compilation.print_compile_stats = tmp_func
        selector = NodeSelector(graph, manifest, previous_state=self.previous_state)

        # disable "The selection criterion does not match"
        with silence_no_nodes_warning():
            return selector.get_selected(spec)

    def export_artifacts(self) -> ArtifactsRoot:
        """
        Export the artifacts from the current state
        """
        artifacts = ArtifactsRoot()

        def _load_artifact(artifact):
            return artifact.to_dict() if artifact else None

        artifacts.base = {
            "manifest": _load_artifact(self.base_manifest),
            "catalog": _load_artifact(self.base_catalog),
        }
        artifacts.current = {
            "manifest": _load_artifact(self.curr_manifest),
            "catalog": _load_artifact(self.curr_catalog),
        }
        return artifacts

    def export_artifacts_from_file(self) -> ArtifactsRoot:
        """
        Export the artifacts from the state file. This is the old implementation
        """
        artifacts = ArtifactsRoot()
        target_path = self.runtime_config.target_path
        target_base_path = self.base_path

        def _load_artifact(path):
            if not os.path.isfile(path):
                return None

            with open(path, "r", encoding="utf-8") as f:
                json_content = f.read()
                return json.loads(json_content)

        project_root = self.runtime_config.project_root
        artifacts.base = {
            "manifest": _load_artifact(os.path.join(project_root, target_base_path, "manifest.json")),
            "catalog": _load_artifact(os.path.join(project_root, target_base_path, "catalog.json")),
        }
        artifacts.current = {
            "manifest": _load_artifact(os.path.join(project_root, target_path, "manifest.json")),
            "catalog": _load_artifact(os.path.join(project_root, target_path, "catalog.json")),
        }
        return artifacts

    def _get_local_macros(self) -> dict:
        """Macros that come from the local dbt project, never from imported state."""
        if self.manifest is not None:
            return dict(self.manifest.macros)
        try:
            from dbt.parser.manifest import ManifestLoader

            return dict(ManifestLoader.load_macros(self.runtime_config, lambda macro: None).macros)
        except Exception as e:
            logger.warning("Unable to load local dbt macros; imported models will not be rendered: %s", e)
            return {}

    def import_artifacts(self, artifacts: ArtifactsRoot, merge=True):
        # Merge the artifacts from the state file or cloud
        def _select_artifact(
            original: Union[WritableManifest, CatalogArtifact],
            new: Union[WritableManifest, CatalogArtifact],
        ):
            if merge:
                if not original:
                    return new
                if not new:
                    return original
                return original if original.metadata.generated_at > new.metadata.generated_at else new
            else:
                return new

        self.base_manifest = _select_artifact(self.base_manifest, load_manifest(data=artifacts.base.get("manifest")))
        self.curr_manifest = _select_artifact(self.curr_manifest, load_manifest(data=artifacts.current.get("manifest")))
        self.base_catalog = _select_artifact(self.base_catalog, load_catalog(data=artifacts.base.get("catalog")))
        self.curr_catalog = _select_artifact(self.curr_catalog, load_catalog(data=artifacts.current.get("catalog")))

        # Imported artifacts are untrusted data: never take macros from them (DRC-5335).
        # Rendering imported models must only execute macros loaded from the local project.
        local_macros = self._get_local_macros()
        self._artifacts_imported = True
        self.manifest = as_manifest(self.curr_manifest)
        self.manifest.macros = local_macros
        self.previous_state = previous_state(
            Path(self.base_path),
            Path(self.runtime_config.target_path),
            Path(self.runtime_config.project_root),
        )
        self.previous_state.manifest = as_manifest(self.base_manifest)
        self.previous_state.manifest.macros = local_macros
        # Both manifests now carry only local macros, so register their packages for
        # dispatch but keep the local project name: adopting the imported (untrusted)
        # manifest's name would stop the local root-project macros from being global.
        self._use_manifest_project(self.manifest, self.previous_state.manifest, adopt_project_name=False)

        if not self.curr_manifest or not self.base_manifest:
            raise Exception(
                "No enough dbt artifacts in the state file. Please use the latest recce to generate the recce state"
            )

    def _disable_duckdb_external_access(self) -> None:
        # Inject into credentials.settings (not a one-time SET): dbt-duckdb
        # applies settings on every new cursor, so per-thread connections in
        # the FastAPI worker pool stay restricted.
        if self.duckdb_external_access:
            return
        target_type = self.runtime_config.credentials.type if self.runtime_config else None
        if target_type != "duckdb":
            return
        creds = self.runtime_config.credentials
        if creds.settings is None:
            creds.settings = {}
        from recce.adapter.duckdb_security import duckdb_external_access_settings

        creds.settings.update(duckdb_external_access_settings())

    @contextmanager
    def connection_named(self, name: str) -> Iterator[None]:
        with self.adapter.connection_named(name):
            yield

    def get_thread_connection(self) -> Connection:
        return self.adapter.connections.get_thread_connection()

    def cancel(self, connection: Connection):
        self.adapter.connections.cancel(connection)

    def __hash__(self):
        return id(self)

    def __eq__(self, other):
        return self.__hash__() == other.__hash__()
