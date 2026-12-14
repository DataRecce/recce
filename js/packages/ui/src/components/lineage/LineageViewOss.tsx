"use client";

import type { Check } from "../../api";
import {
  type CllInput,
  type ColumnLineageData,
  cacheKeys,
  createLineageDiffCheck,
  createSchemaDiffCheck,
  type LineageDiffViewOptions,
  select,
} from "../../api";
import {
  LineageViewContext,
  useLineageGraphContext,
  useRecceActionContext,
  useRecceInstanceContext,
  useRecceServerFlag,
} from "../../contexts";
import {
  isLineageGraphColumnNode,
  isLineageGraphNode,
  type LineageGraph,
  type LineageGraphColumnNode,
  type LineageGraphEdge,
  type LineageGraphNode,
  type LineageGraphNodes,
  type LineageViewContextType,
  type NodeDetailsOpenRequest,
  type NodeDetailsView,
} from "../../contexts/lineage/types";
import {
  type NodeColumnSetMap,
  selectDownstream,
  selectUpstream,
  union,
} from "../../contexts/lineage/utils";
import {
  IGNORE_SCREENSHOT_CLASS,
  useApiConfig,
  useRun,
  useThemeColors,
} from "../../hooks";
import { useMultiNodesActionOss as useMultiNodesAction } from "../../hooks/useMultiNodesActionOss";
import {
  trackCopyToClipboard,
  trackMultiNodesAction,
} from "../../lib/api/track";
import "../../styles";
import Box from "@mui/material/Box";
import Divider from "@mui/material/Divider";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { useQueryClient } from "@tanstack/react-query";
import {
  Background,
  BackgroundVariant,
  ControlButton,
  Controls,
  getNodesBounds,
  MiniMap,
  Node,
  Panel,
  ReactFlow,
  useEdgesState,
  useNodesState,
  useReactFlow,
  useViewportStore,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import React, {
  forwardRef,
  Ref,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { FiCopy } from "react-icons/fi";
import { HttpError } from "../../lib/fetchClient";
import { colors } from "../../theme";
import { LineageViewNotification } from "../notifications";
import { HSplit, toaster } from "../ui";
import { ActionControlOss } from "./ActionControlOss";
import { ColumnLevelLineageControlOss } from "./ColumnLevelLineageControlOss";
import {
  columnClickCllInput,
  impactRadiusCllInput,
  isNodeShowingChangeAnalysis,
  nextChangeAnalysisMode,
  resolveResetCllInput,
} from "./changeAnalysisState";
import { getDisplayedColumnTransformationTypes } from "./columnTransformation";
import { computeColumnLineage } from "./computeColumnLineage";
import { computeImpactedColumns } from "./computeImpactedColumns";
import { computeIsImpacted } from "./computeIsImpacted";
import { computeWholeModelImpact } from "./computeWholeModelImpact";
import {
  CONTENT_VISIBILITY_MIN_ZOOM,
  EXPLORE_MIN_ZOOM,
  edgeTypes,
  FIT_VIEW_PADDING,
  initialNodes,
  LEGIBLE_MIN_ZOOM,
  makeGetNodeColor,
  nodeTypes,
} from "./config";
import {
  useLineageCopyToClipboard,
  useNavToCheck,
  useResizeObserver,
  useTrackLineageRender,
} from "./hooks";
import {
  LineageViewContextMenu,
  useLineageViewContextMenu,
} from "./LineageViewContextMenuOss";
import { LineageLegend } from "./legend";
import { toReactFlow } from "./lineage";
import { NodeViewOss as NodeView } from "./NodeViewOss";
import type { NodeChangeStatus } from "./nodes/LineageNode";
import {
  isNodeBoundRunResult,
  shouldCloseOrphanedRunResult,
} from "./runResultVisibility";
import SetupConnectionBanner from "./SetupConnectionBannerOss";
import { BaseEnvironmentSetupNotification } from "./SingleEnvironmentQueryView";
import {
  LineageViewError,
  LineageViewLoading,
  LineageViewNoChanges,
} from "./states";
import { LineageViewTopBarOss as LineageViewTopBar } from "./topbar/LineageViewTopBarOss";
import { useCllState } from "./useCllState";

/** Hide MiniMap when node count exceeds this threshold to reduce DOM pressure */
export const MINIMAP_NODE_THRESHOLD = 500;

export function nextFocusedNodeId(
  currentNodeId: string | undefined,
  clickedNodeId: string,
): string | undefined {
  return currentNodeId === clickedNodeId ? undefined : clickedNodeId;
}

export function createNodeDetailsOpenRequest(
  currentToken: number,
  nodeId: string,
  view: NodeDetailsView,
): NodeDetailsOpenRequest {
  return { nodeId, view, requestToken: currentToken + 1 };
}

/**
 * Compute impacted node IDs and column IDs in a single pass over the CLL data.
 *
 * The expensive part is `computeImpactedColumns` (DFS over parent_map), so we
 * run it once and thread the result into per-node checks.
 */
function computeImpactedSets(
  lineageGraph: LineageGraph,
  cll: ColumnLineageData,
): {
  nodeIds: Set<string>;
  columnIds: Set<string>;
  wholeModelImpactedNodeIds: Set<string>;
  wholeModelChangedNodeIds: Set<string>;
} {
  const columnIds = computeImpactedColumns(cll);
  const nodeIds = new Set<string>();
  for (const nodeId of Object.keys(lineageGraph.nodes)) {
    const node = lineageGraph.nodes[nodeId];
    if (
      computeIsImpacted(
        nodeId,
        cll,
        node.data.changeStatus as NodeChangeStatus,
        columnIds,
      )
    ) {
      nodeIds.add(nodeId);
    }
  }
  const { wholeModelImpactedNodeIds, wholeModelChangedNodeIds } =
    computeWholeModelImpact(lineageGraph, cll);
  return {
    nodeIds,
    columnIds,
    wholeModelImpactedNodeIds,
    wholeModelChangedNodeIds,
  };
}

/**
 * Compute column ancestry if we're in column mode with valid input.
 *
 * @param impactedColumns - Pre-computed impacted column set. Avoids a
 *   redundant DFS when the caller already has it (e.g. from computeImpactedSets).
 */
function maybeComputeLineage(
  newCllExperience: boolean,
  cll: ColumnLineageData | undefined,
  cllInput: CllInput | undefined,
  impactedColumns?: Set<string>,
) {
  return newCllExperience && cll && cllInput?.node_id && cllInput?.column
    ? computeColumnLineage(
        cll,
        cllInput.node_id,
        cllInput.column,
        impactedColumns ?? new Set<string>(),
      )
    : undefined;
}

export interface LineageViewProps {
  viewOptions?: LineageDiffViewOptions;
  interactive?: boolean;
  weight?: number;
  height?: number;

  // to be removed
  // viewMode?: "changed_models" | "all"; // deprecated
  filterNodes?: (key: string, node: LineageGraphNode) => boolean;
}

export interface LineageViewRef {
  copyToClipboard: () => void;
}

export function PrivateLineageView(
  { interactive = false, ...props }: LineageViewProps,
  ref: Ref<LineageViewRef>,
) {
  const { isDark } = useThemeColors();
  const { apiClient } = useApiConfig();
  const queryClient = useQueryClient();
  const reactFlow = useReactFlow();
  const isNodeContentVisible = useViewportStore(
    (state) => state.transform[2] > CONTENT_VISIBILITY_MIN_ZOOM,
  );
  const refResize = useRef<HTMLDivElement>(null);
  const {
    copyToClipboard,
    ImageDownloadModal,
    ref: refReactFlow,
  } = useLineageCopyToClipboard();
  const [nodes, setNodes, onNodesChange] =
    useNodesState<LineageGraphNodes>(initialNodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState<LineageGraphEdge>([]);

  const {
    lineageGraph,
    refetchLineageGraph,
    isLoading,
    error,
    refetchRunsAggregated,
  } = useLineageGraphContext();

  const { featureToggles, singleEnv } = useRecceInstanceContext();

  const { data: serverFlags } = useRecceServerFlag();
  const newCllExperience = serverFlags?.new_cll_experience ?? false;
  const { runId, showRunId, closeRunResult, runAction, isRunResultOpen } =
    useRecceActionContext();
  const { run } = useRun(runId);

  const [viewOptions, setViewOptions] = useState<LineageDiffViewOptions>({
    ...props.viewOptions,
  });

  const trackLineageRender = useTrackLineageRender();
  const {
    cll,
    action: cllAction,
    commit: commitCll,
    resolveForLayout: resolveCllForLayout,
    refresh: refreshCll,
    invalidate: invalidateCll,
    supersedeInteraction: supersedeCllInteraction,
    isInteractionCurrent: isCllInteractionCurrent,
    history: cllStateHistory,
    impactedNodeIds,
    impactedColumnIds,
    wholeModelImpactedNodeIds,
    wholeModelChangedNodeIds,
    publishImpactSets,
  } = useCllState({ apiClient, queryClient });
  const [changeAnalysisMode, setChangeAnalysisMode] = useState(false);
  // Ref mirror of changeAnalysisMode for reading inside useLayoutEffect
  // without adding it as a dependency (avoids re-running layout on toggle).
  const changeAnalysisModeRef = useRef(false);
  changeAnalysisModeRef.current = changeAnalysisMode;
  const layoutGenerationRef = useRef(0);
  const runFocusIntentRef = useRef<string | undefined>(undefined);
  const pendingRunFocusIntentRef = useRef<
    | {
        key: string;
        interactionGeneration: number;
      }
    | undefined
  >(undefined);
  // Bumped when a layout owner gives up without producing a layout, so the
  // layout effect runs again. Without it the view can be left with `nodes` still
  // at its initial identity, which the render guard below turns into an empty
  // fragment — no canvas, no top bar, nothing to retry from.
  const [layoutRetryNonce, setLayoutRetryNonce] = useState(0);
  const requestLayoutRetry = useCallback(
    () => setLayoutRetryNonce((nonce) => nonce + 1),
    [],
  );
  const [nodeColumnSetMap, setNodeColumSetMap] = useState<NodeColumnSetMap>({});

  useLayoutEffect(() => {
    return () => {
      // The layout effect's own cleanup only owns the generation it created.
      // A user-triggered refresh may own a newer one, so unmount must
      // unconditionally supersede every component-owned async continuation.
      ++layoutGenerationRef.current;
      invalidateCll();
    };
  }, [invalidateCll]);

  const findNodeByName = useCallback(
    (name: string) => {
      return nodes.filter(isLineageGraphNode).find((n) => n.data.name === name);
    },
    [nodes],
  );

  // Expose the function to the parent via the ref
  useImperativeHandle(ref, () => ({
    copyToClipboard,
  }));

  const isModelsChanged = useMemo(() => {
    return !!(lineageGraph && lineageGraph.modifiedSet.length > 0);
  }, [lineageGraph]);

  const displayedColumnTransformationTypes = useMemo(() => {
    if (!isNodeContentVisible) {
      return [];
    }

    return getDisplayedColumnTransformationTypes(nodes, (nodeId) =>
      isNodeShowingChangeAnalysis({
        nodeId,
        changeAnalysisMode,
        cllInput: viewOptions.column_level_lineage,
        lineageGraph,
      }),
    );
  }, [
    nodes,
    isNodeContentVisible,
    changeAnalysisMode,
    viewOptions.column_level_lineage,
    lineageGraph,
  ]);

  /**
   * View mode
   * - all: show all nodes
   * - changed_models: show only changed models
   */
  const viewMode = viewOptions.view_mode ?? "changed_models";
  const filteredNodeIds: string[] = useMemo(() => {
    return nodes
      .filter((node) => node.type === "lineageGraphNode")
      .map((node) => node.id);
  }, [nodes]);
  const filteredNodes = useMemo(() => {
    if (!lineageGraph) {
      return [];
    }

    return filteredNodeIds.map((nodeId) => lineageGraph.nodes[nodeId]);
  }, [lineageGraph, filteredNodeIds]);

  /**
   * Focused node: the node that is currently focused. Show the NodeView when a node is focused
   */
  const [focusedNodeId, setFocusedNodeId] = useState<string>();
  const [nodeDetailsOpenRequest, setNodeDetailsOpenRequest] =
    useState<NodeDetailsOpenRequest>();
  const nodeDetailsRequestTokenRef = useRef(0);
  const focusedNode = focusedNodeId
    ? lineageGraph?.nodes[focusedNodeId]
    : undefined;

  /**
   * Stack of previously focused node ids, used by the Lineage tab's "back"
   * button and breadcrumb. Only the panel's own navigation pushes here —
   * clicking a node on the canvas clears it (fresh context).
   */
  const [focusedHistory, setFocusedHistory] = useState<string[]>([]);

  /**
   * Select mode: the behavior of clicking on nodes
   * - (undefined): no selection
   * - selecting: selecting nodes
   * - action_result: take action on selected nodes
   */
  const [selectMode, setSelectMode] = useState<"selecting" | "action_result">();
  const [selectedNodeIds, setSelectedNodeIds] = useState<Set<string>>(
    new Set(),
  );
  const selectedNodes = useMemo(() => {
    if (!lineageGraph) {
      return [];
    }

    const nodeIds = Array.from(selectedNodeIds);
    return nodeIds.map((nodeId) => lineageGraph.nodes[nodeId]);
  }, [lineageGraph, selectedNodeIds]);
  const multiNodeAction = useMultiNodesAction(
    selectedNodes.length > 0 ? selectedNodes : filteredNodes,
    {
      onActionStarted: () => {
        supersedeCllInteraction();
        setSelectMode("action_result");
      },
      onActionNodeUpdated: (updated: LineageGraphNode) => {
        // trigger a re-render by updating the nodes
        setNodes((nodes) =>
          nodes.map((node) => {
            if (node.id === updated.id) {
              return {
                ...node,
              };
            }
            return node;
          }),
        );
      },
      onActionCompleted: () => {
        return void 0;
      },
    },
  );

  /**
   * Helper to extract node positions for preserving layout.
   *
   * IMPORTANT: We read positions from React Flow's internal store via getNodes()
   * rather than from React state. This ensures we capture the actual rendered
   * positions, which may differ from React state due to:
   * - fitView adjustments
   * - Node measuring/resizing
   * - Internal React Flow position updates
   *
   * This fixes where clicking between columns caused graph reflow
   * because React state positions were stale relative to what React Flow rendered.
   */
  const getNodePositions = useCallback(() => {
    const positions = new Map<string, { x: number; y: number }>();
    // Get nodes directly from React Flow's internal store, not React state
    const currentNodes = reactFlow.getNodes();
    for (const node of currentNodes) {
      // Only capture parent node positions, not column nodes
      if (!node.parentId && node.position) {
        positions.set(node.id, { x: node.position.x, y: node.position.y });
      }
    }
    return positions;
  }, [reactFlow]);

  /**
   * Highlighted nodes — controls which nodes are fully opaque vs dimmed.
   * "Is this node part of the current CLL response / selection at all?"
   *
   * This is distinct from impactedNodeIds, which answers a narrower question:
   * "Does this node trace upstream to a *changed* column?" A node can be
   * highlighted (it participates in the CLL graph) but not impacted (none of
   * its columns have upstream changes). impactedNodeIds drives the amber
   * border; highlighted drives the opacity.
   *
   * Behavior by mode:
   * - Default: nodes in the impact radius, or all nodes if the impact radius is not available
   * - Focus: upstream/downstream nodes of the focused node
   * - Multi-select: nodes in the impact radius, or all nodes if the impact radius is not available
   * - Action Result: selected nodes
   */
  const highlighted = useMemo<Set<string>>(() => {
    if (!lineageGraph) {
      return new Set<string>();
    }

    let highlightedModels: Set<string> = new Set<string>();
    if (cll) {
      for (const [nodeId, node] of Object.entries(cll.current.nodes)) {
        if (node.impacted !== false) {
          highlightedModels.add(nodeId);
        }
      }
      for (const columnId of Object.keys(cll.current.columns)) {
        highlightedModels.add(columnId);
      }
    } else if (selectMode === "action_result") {
      const nodeIds = Object.keys(multiNodeAction.actionState.actions);
      highlightedModels = new Set(nodeIds);
    } else if (focusedNode) {
      highlightedModels = union(
        selectUpstream(lineageGraph, [focusedNode.id]),
        selectDownstream(lineageGraph, [focusedNode.id]),
      );
    } else if (isModelsChanged) {
      highlightedModels = selectDownstream(
        lineageGraph,
        lineageGraph.modifiedSet,
      );
    } else {
      highlightedModels = new Set(filteredNodeIds);
    }

    // Add columns in the highlighted models
    return new Set<string>(highlightedModels);
  }, [
    lineageGraph,
    cll,
    selectMode,
    focusedNode,
    isModelsChanged,
    multiNodeAction.actionState.actions,
    filteredNodeIds,
  ]);

  const lineageViewContextMenu = useLineageViewContextMenu();

  const closeContextMenu = () => {
    lineageViewContextMenu.closeContextMenu();
  };

  // Guard: auto-trigger impact analysis only once per mount
  const impactAtStartupFired = useRef(false);
  // MiniMap node coloring. Mirror the canvas: in the new CLL experience,
  // impacted-but-unchanged nodes are amber, so thread the impacted set through
  // instead of coloring by change status alone (DRC-3250).
  const minimapNodeColor = useMemo(
    () => makeGetNodeColor({ impactedNodeIds, isDark, newCllExperience }),
    [impactedNodeIds, isDark, newCllExperience],
  );

  // biome-ignore lint/correctness/useExhaustiveDependencies: Intentionally only run when lineageGraph changes (initial load/refetch).
  useLayoutEffect(() => {
    const generation = ++layoutGenerationRef.current;
    const isCurrentGeneration = () =>
      layoutGenerationRef.current === generation;
    /**
     * The impact-at-startup decision is made below, after the node selection
     * resolves. If this run is superseded before it gets there, the producer that
     * won (`refreshLayout`) has no such logic and this effect will not run again
     * on its own, so the one-shot flag would be dropped silently for the whole
     * session. Ask for one more run in exactly that case.
     */
    const retryIfImpactAtStartupPending = () => {
      if (serverFlags?.impact_at_startup && !impactAtStartupFired.current) {
        requestLayoutRetry();
      }
    };

    const t = async () => {
      let filteredNodeIds: string[] | undefined = undefined;

      if (!lineageGraph) {
        void resolveCllForLayout({
          cllInput: undefined,
          changeAnalysis: changeAnalysisModeRef.current,
        });
        return;
      }

      if (viewOptions.node_ids) {
        filteredNodeIds = viewOptions.node_ids;
      } else {
        const packageName = lineageGraph.manifestMetadata.current?.project_name;
        const viewMode =
          viewOptions.view_mode ?? (isModelsChanged ? "changed_models" : "all");

        const newViewOptions: LineageDiffViewOptions = {
          view_mode: viewMode,
          packages: packageName ? [packageName] : undefined,
          ...props.viewOptions,
        };

        try {
          const result = await select(
            {
              select: newViewOptions.select,
              exclude: newViewOptions.exclude,
              packages: newViewOptions.packages,
              view_mode: newViewOptions.view_mode,
            },
            apiClient,
          );
          if (!isCurrentGeneration()) {
            retryIfImpactAtStartupPending();
            return;
          }
          filteredNodeIds = result.nodes;
        } catch (_) {
          if (!isCurrentGeneration()) {
            retryIfImpactAtStartupPending();
            return;
          }
          // fallback behavior
          newViewOptions.view_mode = "all";
          const result = await select(
            {
              select: newViewOptions.select,
              exclude: newViewOptions.exclude,
              packages: newViewOptions.packages,
              view_mode: newViewOptions.view_mode,
            },
            apiClient,
          );
          if (!isCurrentGeneration()) {
            retryIfImpactAtStartupPending();
            return;
          }
          filteredNodeIds = result.nodes;
        }

        setViewOptions(newViewOptions);
      }

      // Auto-trigger impact analysis on first load when flag is set
      let cllInput = viewOptions.column_level_lineage;
      let autoTriggered = false;
      if (
        serverFlags?.impact_at_startup &&
        !impactAtStartupFired.current &&
        !cllInput
      ) {
        impactAtStartupFired.current = true;
        autoTriggered = true;
        changeAnalysisModeRef.current = true;
        setChangeAnalysisMode(true);
        cllInput = impactRadiusCllInput();
        // Persist to viewOptions so the CLL survives effect re-fires
        // (e.g. when the lineageGraph cache is patched with change data)
        setViewOptions((prev) => ({
          ...prev,
          column_level_lineage: cllInput,
        }));
      }

      let cll: ColumnLineageData | undefined;
      try {
        // Fetch + patch for a genuine input, reuse the pending result when this
        // effect re-fired because of our own patch, disarm when CLL is off.
        const resolution = await resolveCllForLayout({
          cllInput,
          changeAnalysis: changeAnalysisModeRef.current,
        });
        if (!isCurrentGeneration() || !resolution.isCurrent()) {
          return;
        }
        cll = resolution.cll;
      } catch (e) {
        if (!isCurrentGeneration()) {
          return;
        }
        if (autoTriggered) {
          // Roll back the CLL state so the UI isn't stuck in a
          // half-initialized "CLL on, no data" state.
          changeAnalysisModeRef.current = false;
          setChangeAnalysisMode(false);
          setViewOptions((prev) => ({
            ...prev,
            column_level_lineage: undefined,
          }));
          cllInput = undefined;
        }
        if (e instanceof HttpError) {
          toaster.create({
            title: "Column Level Lineage error",
            description: (e.data as { detail?: string })?.detail ?? e.message,
            type: "error",
            closable: true,
          });
          return;
        }
      }

      // Compute impacted sets once; thread into ancestry to avoid redundant DFS.
      const impacted =
        newCllExperience && cll
          ? computeImpactedSets(lineageGraph, cll)
          : undefined;

      const [nodes, edges, nodeColumnSetMap] = await toReactFlow(lineageGraph, {
        selectedNodes: filteredNodeIds,
        cll: cll,
        newCllExperience,
        columnAncestry: maybeComputeLineage(
          newCllExperience,
          cll,
          cllInput,
          impacted?.columnIds,
        ),
      });
      if (!isCurrentGeneration()) {
        return;
      }
      setNodes(nodes);
      setEdges(edges);
      setNodeColumSetMap(nodeColumnSetMap);
      commitCll(cll);

      // Snapshot impacted sets during impact analysis so they stay stable
      // when the user clicks a column (which returns column-scoped CLL data).
      if (impacted && cllInput?.change_analysis && !cllInput?.column) {
        publishImpactSets(impacted);
      }

      // Track lineage view render
      trackLineageRender(
        nodes,
        viewOptions.view_mode ?? "changed_models",
        changeAnalysisModeRef.current,
        !!cllInput?.column,
        !!focusedNodeId || !!run,
      );
    };

    void t();
    return () => {
      if (isCurrentGeneration()) {
        layoutGenerationRef.current++;
      }
    };
    // Runs when lineageGraph changes (initial load/refetch), and also when
    // impact_at_startup flag arrives (may load after lineageGraph), or when a
    // layout owner abandoned its turn without laying anything out.
    // viewOptions changes are handled separately by handleViewOptionsChanged.
    // Other dependencies (setNodes, setEdges, resolveCllForLayout) are stable.
    // changeAnalysisModeRef is a ref to avoid stale closure issues.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lineageGraph, serverFlags?.impact_at_startup, layoutRetryNonce]);

  const onNodeViewClosed = () => {
    supersedeCllInteraction();
    setFocusedNodeId(undefined);
    setNodeDetailsOpenRequest(undefined);
    setFocusedHistory([]);
  };

  const openNodeDetails = (nodeId: string, view: NodeDetailsView) => {
    if (!lineageGraph?.nodes[nodeId]) return;
    supersedeCllInteraction();
    const request = createNodeDetailsOpenRequest(
      nodeDetailsRequestTokenRef.current,
      nodeId,
      view,
    );
    nodeDetailsRequestTokenRef.current = request.requestToken;
    setNodeDetailsOpenRequest(request);
    setFocusedNodeId(nodeId);
    setFocusedHistory([]);
  };
  const consumeNodeDetailsOpenRequest = useCallback((requestToken: number) => {
    setNodeDetailsOpenRequest((current) =>
      current?.requestToken === requestToken ? undefined : current,
    );
  }, []);

  /**
   * Navigate the Model Detail panel to a different node without touching the
   * canvas. The canvas is only re-centered on explicit request (via the
   * crosshair icon in the Lineage tab's focus card). The current focus is
   * pushed onto focusedHistory so the "back" button can return to it.
   */
  const navigateToNode = (nodeId: string) => {
    if (!lineageGraph?.nodes[nodeId]) return;
    supersedeCllInteraction();
    setNodeDetailsOpenRequest(undefined);
    if (focusedNodeId === nodeId) return;
    if (focusedNodeId && focusedNodeId !== nodeId) {
      setFocusedHistory((h) => [...h, focusedNodeId]);
    }
    setFocusedNodeId(nodeId);
  };

  const navigateBack = () => {
    if (focusedHistory.length === 0) return;
    const previous = focusedHistory[focusedHistory.length - 1];
    if (!lineageGraph?.nodes[previous]) return;
    supersedeCllInteraction();
    setNodeDetailsOpenRequest(undefined);
    setFocusedNodeId(previous);
    setFocusedHistory((h) => h.slice(0, -1));
  };

  /**
   * Jump back to a specific entry in the focused history (breadcrumb click).
   * Truncates everything after `index` and refocuses on the entry at `index`.
   */
  const navigateToHistoryIndex = (index: number) => {
    if (index < 0 || index >= focusedHistory.length) return;
    const target = focusedHistory[index];
    if (!lineageGraph?.nodes[target]) return;
    supersedeCllInteraction();
    setNodeDetailsOpenRequest(undefined);
    setFocusedNodeId(target);
    setFocusedHistory((h) => h.slice(0, index));
  };

  const centerFocusedNode = () => {
    if (!focusedNodeId) return;
    void centerNode(focusedNodeId);
  };

  const centerNode = async (nodeId: string) => {
    let node = nodes.find((n) => n.id === nodeId);
    if (!node) {
      return;
    }

    if (node.parentId) {
      const parentId = node.parentId;
      node = nodes.find((n) => n.id === parentId) ?? node;
    }

    if (node.measured != null) {
      const { width, height } = node.measured;
      if (width && height) {
        const x = node.position.x + width / 2;
        const y = node.position.y + height / 2;
        const zoom = reactFlow.getZoom();

        await reactFlow.setCenter(x, y, { zoom, duration: 200 });
      }
    }
  };

  const navToCheck = useNavToCheck();

  useResizeObserver(refResize, async () => {
    if (selectMode !== "selecting") {
      if (!focusedNodeId) {
        await reactFlow.fitView({
          nodes,
          duration: 200,
          padding: FIT_VIEW_PADDING,
          minZoom: LEGIBLE_MIN_ZOOM,
          maxZoom: 1,
        });
      } else {
        await centerNode(focusedNodeId);
      }
    }
  });

  const applyColumnLevelLineage = async (
    columnLevelLineage?: CllInput,
    previous = false,
  ): Promise<boolean> => {
    const interactionGeneration = supersedeCllInteraction();
    const previousColumnLevelLineage = viewOptions.column_level_lineage;

    const nextMode = nextChangeAnalysisMode({
      cllInput: columnLevelLineage,
      changeAnalysisMode,
      newCllExperience,
    });
    if (nextMode !== changeAnalysisMode) {
      setChangeAnalysisMode(nextMode);
    }

    // Preserve positions when:
    // 1. CLL is being turned OFF (previous exists but new one is undefined)
    // 2. Switching between columns (both previous and new have CLL)
    // This prevents jarring graph reflow when the user clicks between columns
    const shouldPreservePositions = previousColumnLevelLineage !== undefined;

    await handleViewOptionsChanged(
      {
        ...viewOptions,
        column_level_lineage: columnLevelLineage,
      },
      false,
      shouldPreservePositions, // preserve positions when CLL was previously active
      interactionGeneration,
    );

    if (!isCllInteractionCurrent(interactionGeneration)) {
      return false;
    }

    if (!previous) {
      cllStateHistory.push(previousColumnLevelLineage);
    }
    if (columnLevelLineage?.node_id) {
      setFocusedNodeId(columnLevelLineage.node_id);
    } else if (!columnLevelLineage) {
      // Only clear focus when CLL is turned off, not for Impact Radius
      setFocusedNodeId(undefined);
    }
    return true;
  };

  const showColumnLevelLineage = async (columnLevelLineage?: CllInput) => {
    await applyColumnLevelLineage(columnLevelLineage);
  };

  const resetColumnLevelLineage = async (previous?: boolean) => {
    if (previous) {
      await cllStateHistory.restore((input) =>
        applyColumnLevelLineage(input, true),
      );
    } else {
      // In the new CLL experience, reset returns to Layer 2 (global impact)
      // instead of clearing CLL entirely.
      await applyColumnLevelLineage(
        resolveResetCllInput({ changeAnalysisMode, newCllExperience }),
        true,
      );
    }
  };

  const onColumnNodeClick = (
    event: React.MouseEvent,
    node: LineageGraphColumnNode,
  ) => {
    if (selectMode) {
      return;
    }

    void showColumnLevelLineage(
      columnClickCllInput(node.data.node.id, node.data.column),
    );
  };

  const onNodeClick = (event: React.MouseEvent, node: Node) => {
    if (!interactive) return;
    if (!lineageGraph) {
      return;
    }

    if (isLineageGraphColumnNode(node as LineageGraphNodes)) {
      onColumnNodeClick(event, node as LineageGraphColumnNode);
      return;
    }

    closeContextMenu();
    supersedeCllInteraction();
    setNodeDetailsOpenRequest(undefined);
    if (!selectMode) {
      setFocusedNodeId(nextFocusedNodeId(focusedNodeId, node.id));
      setFocusedHistory([]);
    } else if (selectMode === "action_result") {
      const action = multiNodeAction.actionState.actions[node.id];
      if (action.run?.run_id) {
        showRunId(action.run.run_id);
      }
      setFocusedNodeId(node.id);
      setFocusedHistory([]);
    } else {
      const newSet = new Set(selectedNodeIds);
      if (selectedNodeIds.has(node.id)) {
        newSet.delete(node.id);
      } else {
        newSet.add(node.id);
      }
      setSelectedNodeIds(newSet);
      if (newSet.size === 0) {
        setSelectMode(undefined);
      }
    }
  };

  const refreshLayout = async (options: {
    viewOptions?: LineageDiffViewOptions;
    fitView?: boolean;
    preservePositions?: boolean;
  }) => {
    const generation = ++layoutGenerationRef.current;
    const isCurrentGeneration = () =>
      layoutGenerationRef.current === generation;
    /**
     * Give up this turn as layout owner.
     *
     * Ownership is claimed on entry, which may have aborted the layout effect
     * mid-flight — on first load that leaves this call as the only layout
     * producer. Returning from a failure without laying anything out would then
     * leave `nodes` at its initial identity and the whole view rendering an
     * empty fragment, with nothing scheduled to try again. So release the
     * generation and ask the layout effect for another run, which falls back to
     * laying out the view as it stands.
     */
    const abandonLayout = () => {
      if (isCurrentGeneration()) {
        layoutGenerationRef.current++;
        requestLayoutRetry();
      }
    };
    let { viewOptions: newViewOptions = viewOptions } = options;
    const { fitView, preservePositions = false } = options;

    let selectedNodes: string[] | undefined = undefined;

    if (!lineageGraph) {
      // Reachable before the graph loads: an open run result whose model is not
      // in the current node set asks for view_mode "all" from its own effect.
      // Nothing can be armed yet in that state — the layout effect disarms on
      // every lineageGraph transition — so this is defence in depth for a future
      // caller that reaches refreshLayout without owning that transition.
      void refreshCll({
        cllInput: undefined,
        changeAnalysis: changeAnalysisMode,
      });
      return;
    }

    const reselect =
      viewOptions.select !== newViewOptions.select ||
      viewOptions.exclude !== newViewOptions.exclude ||
      viewOptions.packages !== newViewOptions.packages ||
      viewOptions.view_mode !== newViewOptions.view_mode;

    if (reselect) {
      try {
        const result = await select(
          {
            select: newViewOptions.select,
            exclude: newViewOptions.exclude,
            packages: newViewOptions.packages,
            view_mode: newViewOptions.view_mode,
          },
          apiClient,
        );
        if (!isCurrentGeneration()) {
          return;
        }
        // focus to unfocus the model or column node
        newViewOptions = { ...newViewOptions, column_level_lineage: undefined };
        selectedNodes = result.nodes;
      } catch (e) {
        if (!isCurrentGeneration()) {
          return;
        }
        if (e instanceof HttpError) {
          toaster.create({
            title: "Select node error",
            description: (e.data as { detail?: string })?.detail ?? e.message,
            type: "error",
            closable: true,
          });
        }
        abandonLayout();
        return;
      }
      setFocusedNodeId(undefined);
    } else {
      selectedNodes = nodes.map((n) => n.id);
    }

    let cll: ColumnLineageData | undefined;
    // Unconditional: a genuine input fetches and patches, and no input disarms
    // the lifecycle. This runs on view-option changes, which do not necessarily
    // re-run the layout effect, so this is the only place a cleared CLL is
    // guaranteed to drop whatever the last patch left pending.
    try {
      const resolution = await refreshCll({
        cllInput: newViewOptions.column_level_lineage,
        changeAnalysis: changeAnalysisMode,
      });
      if (!isCurrentGeneration() || !resolution.isCurrent()) {
        return;
      }
      cll = resolution.cll;
    } catch (e) {
      if (!isCurrentGeneration()) {
        return;
      }
      if (e instanceof HttpError) {
        toaster.create({
          title: "Column Level Lineage error",
          description: (e.data as { detail?: string })?.detail ?? e.message,
          type: "error",
          closable: true,
        });
        // No abandonLayout here on purpose: a CLL failure only reaches this
        // point from a user CLL interaction, which never changes the node
        // selection — so a layout already exists and releasing the generation
        // would refit the canvas the user did not ask to move.
        return;
      }
    }
    if (!newViewOptions.column_level_lineage) {
      // Clear change analysis mode when CLL is cleared by any path
      // (reselect, selectParentNodes, selectChildNodes, etc.)
      // In new CLL experience, impact is a one-way ratchet.
      const nextMode = nextChangeAnalysisMode({
        cllInput: undefined,
        changeAnalysisMode,
        newCllExperience,
      });
      if (nextMode !== changeAnalysisMode) {
        setChangeAnalysisMode(nextMode);
      }
    }

    // Capture positions if preservePositions is true
    let existingPositions: Map<string, { x: number; y: number }> | undefined;
    if (preservePositions || newCllExperience) {
      existingPositions = getNodePositions();
    }

    const cllInput2 = newViewOptions.column_level_lineage;

    const impacted =
      newCllExperience && cll
        ? computeImpactedSets(lineageGraph, cll)
        : undefined;

    const [newNodes, newEdges, newNodeColumnSetMap] = await toReactFlow(
      lineageGraph,
      {
        selectedNodes,
        cll,
        existingPositions,
        newCllExperience,
        columnAncestry: maybeComputeLineage(
          newCllExperience,
          cll,
          cllInput2,
          impacted?.columnIds,
        ),
      },
    );
    if (!isCurrentGeneration()) {
      return;
    }
    setNodes(newNodes);
    setEdges(newEdges);
    setNodeColumSetMap(newNodeColumnSetMap);
    commitCll(cll);

    // Snapshot impacted node and column IDs during impact analysis (see layout effect).
    if (impacted && !cllInput2?.column) {
      publishImpactSets(impacted);
    }

    // Track lineage view render
    trackLineageRender(
      newNodes,
      newViewOptions.view_mode ?? "changed_models",
      changeAnalysisMode,
      !!newViewOptions.column_level_lineage?.column,
      !!focusedNodeId || !!run,
    );

    // Close the run result view if its model node is not in the new nodes —
    // but NOT while the graph is still building (empty node set), so a run
    // result deep-linked open before the first layout is not slammed shut
    // (DRC-3532 race). See shouldCloseOrphanedRunResult.
    if (shouldCloseOrphanedRunResult(run, nodes)) {
      closeRunResult();
    }

    if (fitView) {
      await new Promise((resolve) => setTimeout(resolve, 1));
      if (!isCurrentGeneration()) {
        return;
      }
      (() => {
        void reactFlow.fitView({
          nodes: newNodes,
          duration: 200,
          padding: FIT_VIEW_PADDING,
          minZoom: LEGIBLE_MIN_ZOOM,
          maxZoom: 1,
        });
      })();
    }
  };

  const handleViewOptionsChanged = async (
    newViewOptions: LineageDiffViewOptions,
    fitView = true,
    preservePositions = false,
    interactionGeneration?: number,
  ) => {
    if (interactionGeneration === undefined) {
      supersedeCllInteraction();
    }
    setViewOptions(newViewOptions);
    await refreshLayout({
      viewOptions: newViewOptions,
      fitView,
      preservePositions,
    });
  };

  // biome-ignore lint/correctness/useExhaustiveDependencies: run-result synchronization is keyed explicitly below
  useEffect(() => {
    const runResultType = run?.type;
    if (!interactive) {
      // Skip the following logic if the view is not interactive
      runFocusIntentRef.current = undefined;
      pendingRunFocusIntentRef.current = undefined;
      return;
    }
    if (!isRunResultOpen) {
      // Skip the following logic if the run result is not open
      runFocusIntentRef.current = undefined;
      pendingRunFocusIntentRef.current = undefined;
      return;
    }
    if (
      !runResultType ||
      ["query_diff", "query", "row_count", "row_count_diff"].includes(
        runResultType,
      )
    ) {
      // Skip the following logic if the run result type is not related to a node
      runFocusIntentRef.current = undefined;
      pendingRunFocusIntentRef.current = undefined;
      return;
    }

    if (selectMode) {
      // Skip the following logic if the select mode is not single.
      runFocusIntentRef.current = undefined;
      pendingRunFocusIntentRef.current = undefined;
      return;
    }

    const selectedRunModel = isNodeBoundRunResult(run)
      ? run.params?.model
      : undefined;

    const intentKey = JSON.stringify([
      runId ?? run.run_id,
      runResultType,
      selectedRunModel,
    ]);
    const isNewIntent = runFocusIntentRef.current !== intentKey;
    const pendingIntent = pendingRunFocusIntentRef.current;
    const isCurrentPendingIntent =
      pendingIntent?.key === intentKey &&
      isCllInteractionCurrent(pendingIntent.interactionGeneration);

    if (!isNewIntent && !isCurrentPendingIntent) {
      pendingRunFocusIntentRef.current = undefined;
      return;
    }

    let interactionGeneration = pendingIntent?.interactionGeneration;
    if (isNewIntent) {
      interactionGeneration = supersedeCllInteraction();
      runFocusIntentRef.current = intentKey;
      pendingRunFocusIntentRef.current = undefined;
    }

    if (selectedRunModel) {
      // If the run result is related to a node, select the node to show NodeView.
      const node = findNodeByName(selectedRunModel);
      if (!node) {
        if (isNewIntent && interactionGeneration !== undefined) {
          // The model may be hidden by the current view. Keep this run intent
          // pending until the refreshed node set arrives, unless a newer user
          // interaction supersedes it first.
          pendingRunFocusIntentRef.current = {
            key: intentKey,
            interactionGeneration,
          };
          void handleViewOptionsChanged(
            {
              ...viewOptions,
              view_mode: "all",
            },
            true,
            false,
            interactionGeneration,
          );
        }
        return;
      }

      pendingRunFocusIntentRef.current = undefined;
      if (isLineageGraphNode(node) && focusedNode?.id !== node.id) {
        closeContextMenu();
        setFocusedNodeId(node.id);
        setFocusedHistory([]);
      }
    } else {
      // A genuine non-model run intent closes the NodeView once. Rerenders from
      // unrelated view changes must not repeatedly supersede newer CLL work.
      pendingRunFocusIntentRef.current = undefined;
      setFocusedNodeId(undefined);
      setFocusedHistory([]);
    }
  }, [
    run,
    runId,
    viewOptions,
    isRunResultOpen,
    selectMode,
    findNodeByName,
    focusedNode,
    interactive,
  ]);

  const selectParentNodes = (nodeId: string, degree = 1000) => {
    if (
      selectMode === "action_result" ||
      lineageGraph === undefined ||
      !lineageGraph.nodes[nodeId]
    ) {
      return;
    }

    const upstream = selectUpstream(lineageGraph, [nodeId], degree);
    supersedeCllInteraction();
    if (
      selectMode === "selecting" &&
      Array.from(upstream).every((nodeId) => selectedNodeIds.has(nodeId))
    ) {
      return;
    }

    if (!selectMode) {
      setSelectMode("selecting");
      multiNodeAction.reset();
      if (viewOptions.column_level_lineage) {
        void handleViewOptionsChanged({
          ...viewOptions,
          column_level_lineage: undefined,
        });
      }
    }

    setSelectedNodeIds(union(selectedNodeIds, upstream));
  };

  const selectChildNodes = (nodeId: string, degree = 1000) => {
    if (
      selectMode === "action_result" ||
      lineageGraph === undefined ||
      !lineageGraph.nodes[nodeId]
    ) {
      return;
    }

    const downstream = selectDownstream(lineageGraph, [nodeId], degree);
    supersedeCllInteraction();
    if (
      selectMode === "selecting" &&
      Array.from(downstream).every((nodeId) => selectedNodeIds.has(nodeId))
    ) {
      return;
    }

    if (!selectMode) {
      setSelectMode("selecting");
      multiNodeAction.reset();
      if (viewOptions.column_level_lineage) {
        void handleViewOptionsChanged({
          ...viewOptions,
          column_level_lineage: undefined,
        });
      }
    }

    setSelectedNodeIds(union(selectedNodeIds, downstream));
  };

  const onNodeContextMenu = (
    event: React.MouseEvent,
    node: LineageGraphNodes,
  ) => {
    if (!interactive) {
      return;
    }
    if (selectMode === "action_result") {
      return;
    }
    // Only show context menu when selectMode is action
    // Prevent native context menu from showing
    event.preventDefault();
    const reactFlowDiv = refReactFlow.current as unknown as HTMLDivElement;
    const pane = reactFlowDiv.getBoundingClientRect();
    const x = event.clientX - pane.left;
    const y = event.clientY - pane.top + reactFlowDiv.offsetTop;
    lineageViewContextMenu.showContextMenu(x, y, node);
  };

  const selectNode = (nodeId: string) => {
    if (!selectMode) {
      if (!lineageGraph?.nodes[nodeId]) {
        return;
      }

      supersedeCllInteraction();
      setSelectedNodeIds(new Set([nodeId]));
      setSelectMode("selecting");
      setFocusedNodeId(undefined);
      multiNodeAction.reset();
    } else if (selectMode === "selecting") {
      if (!lineageGraph?.nodes[nodeId]) {
        return;
      }
      supersedeCllInteraction();
      const newSelectedNodeIds = new Set(selectedNodeIds);
      if (selectedNodeIds.has(nodeId)) {
        newSelectedNodeIds.delete(nodeId);
      } else {
        newSelectedNodeIds.add(nodeId);
      }

      setSelectedNodeIds(newSelectedNodeIds);
      if (newSelectedNodeIds.size === 0) {
        setSelectMode(undefined);
      }
    }
  };
  const deselect = () => {
    supersedeCllInteraction();
    setSelectMode(undefined);
    setSelectedNodeIds(new Set());
    setFocusedNodeId(undefined);
    closeRunResult();
    refetchRunsAggregated?.();
  };

  const contextValue: LineageViewContextType = {
    interactive,
    nodes,
    focusedNode,
    selectedNodes,
    viewOptions,
    showContextMenu: onNodeContextMenu,
    onViewOptionsChanged: handleViewOptionsChanged,
    selectMode,
    selectNode,
    openNodeDetails,
    selectParentNodes,
    selectChildNodes,
    deselect,
    impactedNodeIds,
    impactedColumnIds,
    wholeModelChangedNodeIds,
    wholeModelImpactedNodeIds,
    isNodeHighlighted: (nodeId: string) => highlighted.has(nodeId),
    isNodeSelected: (nodeId: string) => selectedNodeIds.has(nodeId),
    isEdgeHighlighted: (source, target) => {
      if (!cll) {
        return highlighted.has(source) && highlighted.has(target);
      } else {
        if (!(source in cll.current.parent_map)) {
          return false;
        }
        return target in cll.current.parent_map[source];
      }
    },
    isNodeShowingChangeAnalysis: (nodeId: string) =>
      isNodeShowingChangeAnalysis({
        nodeId,
        changeAnalysisMode,
        cllInput: viewOptions.column_level_lineage,
        lineageGraph,
      }),
    changeAnalysisMode,
    newCllExperience,
    setChangeAnalysisMode,
    getNodeAction: (nodeId: string) => {
      return multiNodeAction.actionState.actions[nodeId];
    },
    getNodeColumnSet: (nodeId: string) => {
      if (!(nodeId in nodeColumnSetMap)) {
        return new Set<string>();
      }

      return new Set(nodeColumnSetMap[nodeId]);
    },
    runRowCount: async () => {
      if (selectMode === "selecting") {
        await multiNodeAction.runRowCount();
        trackMultiNodesAction({ type: "row_count", selected: "multi" });
      } else if (focusedNode) {
        runAction(
          "row_count",
          { node_names: [focusedNode.data.name] },
          { showForm: false, showLast: false },
        );
        trackMultiNodesAction({ type: "row_count", selected: "single" });
      } else {
        runAction("row_count", {
          select: viewOptions.select,
          exclude: viewOptions.exclude,
          packages: viewOptions.packages,
          view_mode: viewOptions.view_mode,
        });
        trackMultiNodesAction({ type: "row_count", selected: "none" });
      }
    },
    runRowCountDiff: async () => {
      if (selectMode === "selecting") {
        await multiNodeAction.runRowCountDiff();
        trackMultiNodesAction({ type: "row_count_diff", selected: "multi" });
      } else if (focusedNode) {
        runAction(
          "row_count_diff",
          { node_names: [focusedNode.data.name] },
          { showForm: false, showLast: false },
        );
        trackMultiNodesAction({ type: "row_count_diff", selected: "single" });
      } else {
        runAction("row_count_diff", {
          select: viewOptions.select,
          exclude: viewOptions.exclude,
          packages: viewOptions.packages,
          view_mode: viewOptions.view_mode,
        });
        trackMultiNodesAction({ type: "row_count_diff", selected: "none" });
      }
    },
    runValueDiff: async () => {
      if (focusedNode) {
        runAction(
          "value_diff",
          {
            model: focusedNode.data.name,
          },
          { showForm: true, showLast: false },
        );
        trackMultiNodesAction({ type: "value_diff", selected: "single" });
      } else {
        await multiNodeAction.runValueDiff();
        trackMultiNodesAction({
          type: "value_diff",
          selected: selectMode === "selecting" ? "multi" : "none",
        });
      }
    },
    addLineageDiffCheck: async () => {
      // create lineage diff check based on the current lineage view (ignoring focus/selection).
      const check = await createLineageDiffCheck(viewOptions, apiClient);
      // the mode is tracked for analytics purposes.
      let selectedMode: "multi" | "single" | "none";
      if (selectMode === "selecting") {
        selectedMode = "multi";
      } else if (focusedNode) {
        selectedMode = "single";
      } else {
        selectedMode = "none";
      }
      trackMultiNodesAction({ type: "lineage_diff", selected: selectedMode });

      if (check) {
        await queryClient.invalidateQueries({ queryKey: cacheKeys.checks() });
        navToCheck(check);
      }
    },
    addSchemaDiffCheck: async () => {
      let check: Check | undefined = undefined;

      if (selectMode === "selecting") {
        if (selectedNodes.length > 0) {
          check = await multiNodeAction.addSchemaDiffCheck();
          deselect();
          trackMultiNodesAction({ type: "schema_diff", selected: "multi" });
        }
      } else if (focusedNode) {
        check = await createSchemaDiffCheck(
          {
            node_id: focusedNode.id,
          },
          apiClient,
        );
        trackMultiNodesAction({ type: "schema_diff", selected: "single" });
      } else {
        check = await createSchemaDiffCheck(
          {
            select: viewOptions.select,
            exclude: viewOptions.exclude,
            packages: viewOptions.packages,
            view_mode: viewOptions.view_mode,
          },
          apiClient,
        );
        trackMultiNodesAction({ type: "schema_diff", selected: "none" });
      }

      if (check) {
        await queryClient.invalidateQueries({ queryKey: cacheKeys.checks() });
        navToCheck(check);
      }
    },
    cancel: multiNodeAction.cancel,
    actionState: multiNodeAction.actionState,

    // Column Level Lineage
    centerNode,
    cll,
    showColumnLevelLineage,
    resetColumnLevelLineage,
  };

  if (isLoading) {
    return <LineageViewLoading />;
  }

  if (error) {
    return <LineageViewError error={error} onRetry={refetchLineageGraph} />;
  }

  if (!lineageGraph || nodes == initialNodes) {
    return <></>;
  }

  if (viewMode === "changed_models" && !lineageGraph.modifiedSet.length) {
    return (
      <LineageViewNoChanges
        viewOptions={viewOptions}
        onViewOptionsChanged={handleViewOptionsChanged}
      />
    );
  }
  return (
    <LineageViewContext.Provider value={contextValue}>
      {/* Constant props to avoid react-split destroy/recreate.
           minSize={0} (was 400) lets users drag the panel smaller; the default
           snapOffset (30px) prevents it from reaching 0px in practice. */}
      <HSplit
        sizes={focusedNode ? [70, 30] : [100, 0]}
        minSize={0}
        gutterSize={5}
        className={focusedNode ? undefined : "split-gutter-hidden"}
        style={{ height: "100%", width: "100%" }}
      >
        <Stack
          ref={refResize}
          divider={<Divider sx={{ borderColor: "grey.200" }} />}
          spacing={0}
          sx={{ contain: "strict", position: "relative" }}
        >
          {interactive && (
            <>
              <LineageViewTopBar />
              {featureToggles.mode === "metadata only" && (
                <SetupConnectionBanner />
              )}
            </>
          )}
          <ReactFlow
            elevateEdgesOnSelect={false}
            proOptions={{
              hideAttribution: true,
            }}
            nodeTypes={nodeTypes}
            edgeTypes={edgeTypes}
            nodes={nodes}
            edges={edges}
            onNodesChange={onNodesChange}
            onEdgesChange={onEdgesChange}
            onNodeClick={onNodeClick}
            onNodeContextMenu={onNodeContextMenu}
            onClick={closeContextMenu}
            onInit={async () => {
              if (isModelsChanged) {
                const changedNodes = nodes.filter(
                  (n) =>
                    isLineageGraphNode(n) && n.data.changeStatus !== undefined,
                );
                const fitTarget =
                  changedNodes.length > 0 ? changedNodes : nodes;
                await reactFlow.fitView({
                  nodes: fitTarget,
                  duration: 200,
                  padding: FIT_VIEW_PADDING,
                  minZoom: LEGIBLE_MIN_ZOOM,
                  maxZoom: 1,
                });
              } else {
                const bounds = getNodesBounds(nodes, {});
                await reactFlow.setCenter(
                  bounds.x + bounds.width / 2,
                  bounds.y + bounds.height / 2,
                  {
                    zoom: 1,
                  },
                );
              }
            }}
            maxZoom={1}
            minZoom={EXPLORE_MIN_ZOOM}
            nodesDraggable={interactive}
            ref={refReactFlow as unknown as Ref<HTMLDivElement>}
            forceColorMode={isDark ? "dark" : "light"}
          >
            <Background
              id="lineage-bg"
              variant={BackgroundVariant.Dots}
              color={isDark ? colors.neutral[700] : colors.neutral[300]}
              gap={20}
              size={2}
            />
            <Controls
              showInteractive={false}
              position="top-right"
              className={IGNORE_SCREENSHOT_CLASS}
              style={{
                backgroundColor: isDark ? colors.neutral[700] : undefined,
                borderColor: isDark ? colors.neutral[600] : undefined,
              }}
            >
              <ControlButton
                title="copy image"
                onClick={async () => {
                  await copyToClipboard();
                  trackCopyToClipboard({
                    type: viewMode,
                    from: "lineage_view",
                  });
                }}
                style={{
                  backgroundColor: isDark ? colors.neutral[700] : undefined,
                  color: isDark ? colors.neutral[200] : undefined,
                }}
              >
                <Box component={FiCopy} />
              </ControlButton>
            </Controls>
            <ImageDownloadModal />
            <Panel position="bottom-left">
              <Stack spacing="5px">
                {isModelsChanged && (
                  <LineageLegend
                    variant="changeStatus"
                    newCllExperience={newCllExperience}
                  />
                )}
                {displayedColumnTransformationTypes.length > 0 && (
                  <LineageLegend
                    variant="transformation"
                    title="Column transformations"
                    transformationTypes={displayedColumnTransformationTypes}
                  />
                )}
              </Stack>
            </Panel>
            <Panel position="top-center">
              <LineageViewNotification
                notification={
                  singleEnv ? <BaseEnvironmentSetupNotification /> : null
                }
                type={"info"}
              />
            </Panel>
            <Panel position="top-left">
              <Stack spacing="5px">
                <ColumnLevelLineageControlOss action={cllAction} />
                {nodes.length == 0 && (
                  <Typography
                    sx={{ fontSize: "1.25rem", color: "grey", opacity: 0.5 }}
                  >
                    No nodes
                  </Typography>
                )}
              </Stack>
            </Panel>
            {nodes.length <= MINIMAP_NODE_THRESHOLD && (
              <MiniMap
                nodeColor={minimapNodeColor}
                nodeStrokeWidth={3}
                zoomable
                pannable
                bgColor={isDark ? colors.neutral[800] : undefined}
                maskColor={
                  isDark
                    ? `${colors.neutral[900]}99`
                    : `${colors.neutral[100]}99`
                }
              />
            )}
            {selectMode === "action_result" && (
              <Panel
                position="bottom-center"
                className={IGNORE_SCREENSHOT_CLASS}
              >
                <ActionControlOss
                  onClose={() => {
                    deselect();
                  }}
                />
              </Panel>
            )}
          </ReactFlow>
          <LineageViewContextMenu {...lineageViewContextMenu.props} />
        </Stack>
        {focusedNode ? (
          <Box
            sx={{
              borderLeft: "solid 1px",
              borderColor: "divider",
              height: "100%",
            }}
          >
            <NodeView
              node={focusedNode}
              onCloseNode={onNodeViewClosed}
              openRequest={nodeDetailsOpenRequest}
              onOpenRequestConsumed={consumeNodeDetailsOpenRequest}
              onNavigateToNode={navigateToNode}
              onBack={focusedHistory.length > 0 ? navigateBack : undefined}
              onCenterFocused={centerFocusedNode}
              historyTrail={focusedHistory}
              onJumpToHistory={navigateToHistoryIndex}
            />
          </Box>
        ) : (
          <Box></Box>
        )}
      </HSplit>
    </LineageViewContext.Provider>
  );
}

export const LineageViewOss = forwardRef<LineageViewRef, LineageViewProps>(
  PrivateLineageView,
);
