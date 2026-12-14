/**
 * @file GraphNode.test.tsx
 * @description Comprehensive tests for GraphNode component
 *
 * Tests verify:
 * - Correct rendering of node name, resource type, and change status
 * - Selection states (checkbox in selecting/action_result modes)
 * - Hover behavior (icon swapping, context menu trigger)
 * - Action tags display (pending, running, error, results)
 * - Context integration (callbacks invoked correctly)
 * - Change analysis display
 * - Handle rendering based on parent/child relationships
 *
 * Source of truth: OSS functionality - these tests document current behavior
 */

import { type Mock, vi } from "vitest";

// ============================================================================
// Mocks - MUST be set up before imports
// ============================================================================

// Mock @xyflow/react
vi.mock("@xyflow/react", () => ({
  Handle: ({ type, position }: { type: string; position: string }) => (
    <div data-testid={`handle-${type}`} data-position={position} />
  ),
  Position: {
    Left: "left",
    Right: "right",
    Top: "top",
    Bottom: "bottom",
  },
  useViewportStore: vi.fn(),
}));

// Mock @datarecce/ui/hooks
vi.mock("@datarecce/ui/hooks", () => ({
  useThemeColors: vi.fn(),
}));

// Mock @datarecce/ui/utils
vi.mock("@datarecce/ui/utils", () => ({
  deltaPercentageString: vi.fn((base, current) => {
    if (base === current) return "=";
    const delta = ((current - base) / base) * 100;
    return `${delta > 0 ? "+" : ""}${delta.toFixed(1)}%`;
  }),
  getRowCountChangeDirection: vi.fn((base, current) => {
    if (base === null && current === null) return "unavailable";
    if (base === null) return "added";
    if (current === null) return "removed";
    if (current > base) return "increase";
    if (current < base) return "decrease";
    return "unchanged";
  }),
}));

// Mock LineageViewContext (included with other @datarecce/ui/contexts mocks)
vi.mock("@datarecce/ui/contexts", () => ({
  useRouteConfig: vi.fn(() => ({ basePath: "" })),
  useLineageGraphContext: vi.fn(),
  useLineageViewContextSafe: vi.fn(),
  useRecceServerFlag: vi.fn(() => ({ data: undefined })),
}));

// Mock @datarecce/ui/components/lineage
vi.mock("@datarecce/ui/components/lineage/nodes", () => {
  const MockLineageNodeInline = vi
    .fn()
    .mockImplementation(({ id, data, actionTag, runsAggregatedTag }) => (
      <div data-testid={`lineage-node-${id}`}>
        <span>{data.label}</span>
        {data.changeStatus && (
          <span data-testid="change-status-icon">Status</span>
        )}
        <span data-testid="resource-type-icon">Resource</span>
        {actionTag && <div data-testid="action-tag-wrapper">{actionTag}</div>}
        {runsAggregatedTag && (
          <div data-testid="runs-aggregated-wrapper">{runsAggregatedTag}</div>
        )}
      </div>
    ));
  // Mock ActionTag component for testing action display
  const MockActionTag = vi
    .fn()
    .mockImplementation(
      ({
        status,
        skipReason,
        errorMessage,
        progress,
        valueDiffResult,
        rowCountDiffResult,
        runId,
      }) => (
        <div data-testid="action-tag" data-status={status}>
          {status === "pending" && <span>Loading...</span>}
          {status === "skipped" && (
            <span>Skipped{skipReason && `: ${skipReason}`}</span>
          )}
          {status === "running" && (
            <span>
              Running
              {progress?.percentage ? ` ${progress.percentage * 100}%` : ""}
            </span>
          )}
          {status === "error" && (
            <span>Error{errorMessage && `: ${errorMessage}`}</span>
          )}
          {status === "success" && valueDiffResult && (
            <span>
              {valueDiffResult.mismatchedColumns > 0
                ? `${valueDiffResult.mismatchedColumns} columns mismatched`
                : "All columns match"}
            </span>
          )}
          {status === "success" && rowCountDiffResult && (
            <span>
              {rowCountDiffResult.base} -&gt; {rowCountDiffResult.current}
            </span>
          )}
          {status === "success" &&
            !valueDiffResult &&
            !rowCountDiffResult &&
            runId && <span>{runId}</span>}
        </div>
      ),
    );
  return {
    LineageNode: MockLineageNodeInline,
    ActionTag: MockActionTag,
  };
});

// Mock run registry
vi.mock("@datarecce/ui/components/run", () => ({
  findByRunType: vi.fn(() => ({
    icon: () => <span data-testid="run-type-icon">Icon</span>,
  })),
}));

// Mock @datarecce/ui. COLUMN_HEIGHT is a deliberately unreal fixture value:
// GraphNode must forward the shared constant, and a fixture that could never be
// the production number is what proves it is forwarded rather than hardcoded.
// The real value's own contract (it must equal COLUMN_NODE_HEIGHT) is pinned in
// packages/ui/src/contexts/lineage/__tests__/columnHeight.test.ts.
const COLUMN_HEIGHT_FIXTURE = 1234;
vi.mock("@datarecce/ui", () => ({
  isSchemaChanged: vi.fn(() => false),
  COLUMN_HEIGHT: 1234,
}));

// Mock MUI theme token
vi.mock("@datarecce/ui/components/ui/mui-theme", () => ({
  token: vi.fn((path: string) => {
    const tokens: Record<string, string> = {
      "colors.gray.400": "#9ca3af",
      "colors.gray.700": "#374151",
      "colors.gray.100": "#f3f4f6",
    };
    return tokens[path] || "#000000";
  }),
}));

// ============================================================================
// Imports
// ============================================================================

import type { LineageGraphNode } from "@datarecce/ui";
import {
  GraphNode,
  type GraphNodeProps,
} from "@datarecce/ui/components/lineage/GraphNodeOss";
import { LineageNode } from "@datarecce/ui/components/lineage/nodes";
import {
  useLineageGraphContext,
  useLineageViewContextSafe,
} from "@datarecce/ui/contexts";
import { useThemeColors } from "@datarecce/ui/hooks";
import { render, screen } from "@testing-library/react";
import { useViewportStore } from "@xyflow/react";
import React from "react";

// Cast the mocked LineageNode for assertions
const mockedLineageNode = LineageNode as unknown as Mock;

// ============================================================================
// Test Fixtures
// ============================================================================

const mockThemeColors = {
  background: {
    paper: "#ffffff",
    default: "#f5f5f5",
    subtle: "#fafafa",
  },
  text: {
    primary: "#000000",
    secondary: "#666666",
    inverted: "#ffffff",
  },
  isDark: false,
};

const createMockNode = (
  overrides: Partial<LineageGraphNode["data"]> = {},
): LineageGraphNode => ({
  id: "test-node-1",
  type: "lineageGraphNode",
  position: { x: 0, y: 0 },
  data: {
    id: "test-node-1",
    name: "test_model",
    resourceType: "model",
    packageName: "test_package",
    parents: {},
    children: {},
    ...overrides,
  },
});

const createMockNodeProps = (
  nodeOverrides: Partial<LineageGraphNode["data"]> = {},
): GraphNodeProps => {
  const node = createMockNode(nodeOverrides);
  return {
    ...node,
    data: node.data,
    id: node.id,
    type: "lineageGraphNode",
    selected: false,
    isConnectable: false,
    zIndex: 0,
    draggable: false,
    dragging: false,
    dragHandle: undefined,
    sourcePosition: undefined,
    targetPosition: undefined,
    deletable: false,
    selectable: false,
    parentId: undefined,
    positionAbsoluteX: 0,
    positionAbsoluteY: 0,
    width: 300,
    height: 60,
  };
};

const createMockContext = (
  overrides: Partial<ReturnType<typeof useLineageViewContextSafe>> = {},
) => ({
  interactive: true,
  selectNode: vi.fn(),
  selectMode: undefined,
  focusedNode: undefined,
  getNodeAction: vi.fn(() => undefined),
  getNodeColumnSet: vi.fn(() => new Set<string>()),
  isNodeHighlighted: vi.fn(() => true),
  isNodeSelected: vi.fn(() => false),
  isNodeShowingChangeAnalysis: vi.fn(() => false),
  showContextMenu: vi.fn(),
  viewOptions: {},
  cll: undefined,
  showColumnLevelLineage: vi.fn(),
  impactedNodeIds: new Set<string>(),
  wholeModelImpactedNodeIds: new Set<string>(),
  wholeModelChangedNodeIds: new Set<string>(),
  ...overrides,
});

const createMockLineageGraphContext = (overrides = {}) => ({
  lineageGraph: { nodes: {} },
  runsAggregated: undefined,
  isActionAvailable: () => true,
  ...overrides,
});

// ============================================================================
// Test Setup
// ============================================================================

describe("GraphNode", () => {
  const mockUseViewportStore = useViewportStore as Mock;
  const mockUseThemeColors = useThemeColors as Mock;
  const mockUseLineageViewContextSafe = useLineageViewContextSafe as Mock;
  const mockUseLineageGraphContext = useLineageGraphContext as Mock;

  // The canvas zoom the fake React Flow store reports. GraphNode's own selector
  // is what turns it into `showContent`, so the 30% threshold is production's,
  // not the test's.
  let canvasZoom = 1;

  beforeEach(() => {
    vi.clearAllMocks();

    canvasZoom = 1;
    mockUseViewportStore.mockImplementation(
      (selector: (state: { transform: [number, number, number] }) => unknown) =>
        selector({ transform: [0, 0, canvasZoom] }),
    );
    mockUseThemeColors.mockReturnValue(mockThemeColors);
    mockUseLineageViewContextSafe.mockReturnValue(createMockContext());
    mockUseLineageGraphContext.mockReturnValue(createMockLineageGraphContext());
    mockedLineageNode.mockClear();
  });

  // ==========================================================================
  // Rendering Tests
  // ==========================================================================

  describe("rendering", () => {
    it("renders node name correctly", () => {
      const props = createMockNodeProps({ name: "my_test_model" });

      render(<GraphNode {...props} />);

      expect(screen.getByText("my_test_model")).toBeInTheDocument();
    });

    it("shows resource type icon when not hovered", () => {
      const props = createMockNodeProps({ resourceType: "model" });

      render(<GraphNode {...props} />);

      expect(screen.getByTestId("resource-type-icon")).toBeInTheDocument();
    });

    it("shows change status icon when changeStatus is set", () => {
      const props = createMockNodeProps({ changeStatus: "added" });

      render(<GraphNode {...props} />);

      expect(screen.getByTestId("change-status-icon")).toBeInTheDocument();
    });

    it("does not show change status icon when changeStatus is undefined", () => {
      const props = createMockNodeProps({ changeStatus: undefined });

      render(<GraphNode {...props} />);

      expect(
        screen.queryByTestId("change-status-icon"),
      ).not.toBeInTheDocument();
    });

    it("hides content once the canvas is zoomed below 30%", () => {
      canvasZoom = 0.29;
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].showContent).toBe(false);
    });

    it("shows content again just above 30%", () => {
      canvasZoom = 0.31;
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].showContent).toBe(true);
    });

    it("passes different resourceType values to LineageNode", () => {
      const resourceTypes = [
        "model",
        "source",
        "metric",
        "seed",
        "snapshot",
        "exposure",
      ];

      for (const resourceType of resourceTypes) {
        vi.clearAllMocks();
        mockUseViewportStore.mockImplementation(
          (
            selector: (state: {
              transform: [number, number, number];
            }) => unknown,
          ) => selector({ transform: [0, 0, canvasZoom] }),
        );
        mockUseThemeColors.mockReturnValue(mockThemeColors);
        mockUseLineageViewContextSafe.mockReturnValue(createMockContext());
        mockUseLineageGraphContext.mockReturnValue(
          createMockLineageGraphContext(),
        );

        const props = createMockNodeProps({ resourceType });
        const { unmount } = render(<GraphNode {...props} />);

        const callProps = mockedLineageNode.mock.calls[0][0];
        expect(callProps.data.resourceType).toBe(resourceType);
        unmount();
      }
    });
  });

  // ==========================================================================
  // Selection States Tests
  // ==========================================================================

  describe("selection states", () => {
    it("passes interactive=true to LineageNode when interactive is true", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({ interactive: true }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.interactive).toBe(true);
    });

    it("checkbox toggles selection in selecting mode", () => {
      const mockSelectNode = vi.fn();
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          interactive: true,
          selectMode: "selecting",
          selectNode: mockSelectNode,
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      mockedLineageNode.mock.calls[0][0].onSelect("test-node-1");

      expect(mockSelectNode).toHaveBeenCalledWith("test-node-1");
    });

    it("shows checked checkbox when node is selected", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          interactive: true,
          selectMode: "selecting",
          isNodeSelected: vi.fn(() => true),
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].isNodeSelected).toBe(true);
    });

    it("applies highlighted styling when node is highlighted", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          isNodeHighlighted: vi.fn(() => true),
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].isHighlighted).toBe(true);
    });

    it("applies dim filter when node is not highlighted", () => {
      const mockIsNodeHighlighted = vi.fn(() => false);
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          isNodeHighlighted: mockIsNodeHighlighted,
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].isHighlighted).toBe(false);
    });
  });

  // ==========================================================================
  // Action Tags Tests
  // ==========================================================================

  describe("action tags", () => {
    it("renders action tag when action exists in action_result mode", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          selectMode: "action_result",
          getNodeAction: vi.fn(() => ({
            status: "running" as const,
            mode: "multi_nodes" as const,
          })),
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      // The LineageNode mock receives actionTag prop and renders it in action-tag-wrapper
      expect(screen.getByTestId("action-tag-wrapper")).toBeInTheDocument();
    });

    it("does not render action tag when no action exists", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          selectMode: "action_result",
          getNodeAction: vi.fn(() => undefined) as any,
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(
        screen.queryByTestId("action-tag-wrapper"),
      ).not.toBeInTheDocument();
    });
  });

  // ==========================================================================
  // Context Integration Tests
  // ==========================================================================

  describe("context integration", () => {
    it("forwards context menu requests with the graph node", () => {
      const mockShowContextMenu = vi.fn();
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          showContextMenu: mockShowContextMenu,
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const event = {
        preventDefault: vi.fn(),
      } as unknown as React.MouseEvent;
      mockedLineageNode.mock.calls[0][0].onContextMenu(event, "test-node-1");

      expect(mockShowContextMenu).toHaveBeenCalledWith(
        event,
        expect.objectContaining({
          id: "test-node-1",
          data: expect.objectContaining({ name: "test_model" }),
        }),
      );
    });
  });

  // ==========================================================================
  // Change Analysis Tests
  // ==========================================================================

  describe("change analysis", () => {
    type ChangeCategory =
      | "unknown"
      | "breaking"
      | "non_breaking"
      | "partial_breaking";

    const createMockCllNode = (changeCategory: ChangeCategory) => ({
      id: "test-node-1",
      name: "test_model",
      source_name: "test_source",
      resource_type: "model" as const,
      change_category: changeCategory,
    });

    const createMockCllCurrent = (changeCategory: ChangeCategory) => ({
      nodes: {
        "test-node-1": createMockCllNode(changeCategory),
      },
      columns: {},
      parent_map: {},
      child_map: {},
    });

    it("passes showChangeAnalysis=true and changeCategory to LineageNode", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          isNodeShowingChangeAnalysis: vi.fn(() => true),
          cll: {
            current: createMockCllCurrent("breaking"),
          },
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.showChangeAnalysis).toBe(true);
      expect(callProps.changeCategory).toBe("breaking");
    });

    it("passes non_breaking changeCategory to LineageNode", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          isNodeShowingChangeAnalysis: vi.fn(() => true),
          cll: {
            current: createMockCllCurrent("non_breaking"),
          },
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.changeCategory).toBe("non_breaking");
    });

    it("passes partial_breaking changeCategory to LineageNode", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          isNodeShowingChangeAnalysis: vi.fn(() => true),
          cll: {
            current: createMockCllCurrent("partial_breaking"),
          },
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.changeCategory).toBe("partial_breaking");
    });

    it("passes unknown changeCategory to LineageNode", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          isNodeShowingChangeAnalysis: vi.fn(() => true),
          cll: {
            current: createMockCllCurrent("unknown"),
          },
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.changeCategory).toBe("unknown");
    });

    it("passes showChangeAnalysis=false when not showing change analysis", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          isNodeShowingChangeAnalysis: vi.fn(() => false),
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.showChangeAnalysis).toBe(false);
    });
  });

  // ==========================================================================
  // Handle Tests
  // ==========================================================================

  describe("handles", () => {
    it("passes hasParents=true to LineageNode when node has parents", () => {
      const props = createMockNodeProps({
        parents: {
          "parent-1": {
            id: "edge-1",
            source: "parent-1",
            target: "test-node-1",
            type: "lineageGraphEdge",
            data: {},
          },
        },
      });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.hasParents).toBe(true);
    });

    it("passes hasChildren=true to LineageNode when node has children", () => {
      const props = createMockNodeProps({
        children: {
          "child-1": {
            id: "edge-2",
            source: "test-node-1",
            target: "child-1",
            type: "lineageGraphEdge",
            data: {},
          },
        },
      });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.hasChildren).toBe(true);
    });

    it("passes hasParents=false when node has no parents", () => {
      const props = createMockNodeProps({ parents: {} });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.hasParents).toBe(false);
    });

    it("passes hasChildren=false when node has no children", () => {
      const props = createMockNodeProps({ children: {} });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.hasChildren).toBe(false);
    });

    it("passes both hasParents=true and hasChildren=true when node has both", () => {
      const props = createMockNodeProps({
        parents: {
          "parent-1": {
            id: "edge-1",
            source: "parent-1",
            target: "test-node-1",
            type: "lineageGraphEdge",
            data: {},
          },
        },
        children: {
          "child-1": {
            id: "edge-2",
            source: "test-node-1",
            target: "child-1",
            type: "lineageGraphEdge",
            data: {},
          },
        },
      });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.hasParents).toBe(true);
      expect(callProps.hasChildren).toBe(true);
    });
  });

  // ==========================================================================
  // Node Runs Aggregated Tests
  // ==========================================================================

  describe("node runs aggregated", () => {
    it("renders NodeRunsAggregated for model type in normal mode", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          selectMode: undefined,
          isNodeShowingChangeAnalysis: vi.fn(() => false),
        }),
      );
      mockUseLineageGraphContext.mockReturnValue(
        createMockLineageGraphContext({
          runsAggregated: {
            "test-node-1": {
              row_count_diff: {
                result: { base: 100, curr: 110 },
              },
            },
          },
        }),
      );
      const props = createMockNodeProps({ resourceType: "model" });

      render(<GraphNode {...props} />);

      expect(
        mockedLineageNode.mock.calls[0][0].runsAggregatedTag,
      ).toBeDefined();
    });

    it("does not render NodeRunsAggregated for non-model types", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          selectMode: undefined,
        }),
      );
      const props = createMockNodeProps({ resourceType: "source" });

      render(<GraphNode {...props} />);

      expect(
        mockedLineageNode.mock.calls[0][0].runsAggregatedTag,
      ).toBeUndefined();
    });

    it("does not render NodeRunsAggregated in action_result mode", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          selectMode: "action_result",
        }),
      );
      const props = createMockNodeProps({ resourceType: "model" });

      render(<GraphNode {...props} />);

      expect(
        mockedLineageNode.mock.calls[0][0].runsAggregatedTag,
      ).toBeUndefined();
    });
  });

  // ==========================================================================
  // Column Display Tests
  // ==========================================================================

  describe("column display", () => {
    it("renders column container when columns exist", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          getNodeColumnSet: vi.fn(() => new Set(["col1", "col2", "col3"])),
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].columnCount).toBe(3);
      expect(mockedLineageNode.mock.calls[0][0].columnHeight).toBe(
        COLUMN_HEIGHT_FIXTURE,
      );
    });

    it("does not render column container when no columns", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          getNodeColumnSet: vi.fn(() => new Set<string>()),
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].columnCount).toBe(0);
    });
  });

  // ==========================================================================
  // Focus States Tests
  // ==========================================================================

  describe("focus states", () => {
    it("applies focused styling when node is the focused node", () => {
      const focusedNode = createMockNode();
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          focusedNode,
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].isFocused).toBe(true);
    });

    it("applies focused styling when node is focused by impact radius", () => {
      mockUseLineageViewContextSafe.mockReturnValue(
        createMockContext({
          viewOptions: {
            column_level_lineage: {
              node_id: "test-node-1",
              column: undefined, // No column selected, just the node
            },
          },
        }),
      );
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      expect(mockedLineageNode.mock.calls[0][0].isFocused).toBe(true);
    });
  });

  // ==========================================================================
  // Change Status Styling Tests
  // ==========================================================================

  describe("change status styling", () => {
    it("passes added changeStatus to LineageNode", () => {
      const props = createMockNodeProps({ changeStatus: "added" });

      render(<GraphNode {...props} />);

      // Access the first call's first argument
      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.data.changeStatus).toBe("added");
    });

    it("passes removed changeStatus to LineageNode", () => {
      const props = createMockNodeProps({ changeStatus: "removed" });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.data.changeStatus).toBe("removed");
    });

    it("passes modified changeStatus to LineageNode", () => {
      const props = createMockNodeProps({ changeStatus: "modified" });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.data.changeStatus).toBe("modified");
    });

    it("passes undefined changeStatus when not set", () => {
      const props = createMockNodeProps({ changeStatus: undefined });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.data.changeStatus).toBeUndefined();
    });
  });

  // ==========================================================================
  // Dark Mode Tests
  // ==========================================================================

  describe("dark mode", () => {
    it("passes isDark=true to LineageNode", () => {
      mockUseThemeColors.mockReturnValue({
        ...mockThemeColors,
        isDark: true,
      });
      const props = createMockNodeProps({ changeStatus: "added" });

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.isDark).toBe(true);
    });

    it("passes isDark=false to LineageNode in light mode", () => {
      mockUseThemeColors.mockReturnValue({
        ...mockThemeColors,
        isDark: false,
      });
      const props = createMockNodeProps();

      render(<GraphNode {...props} />);

      const callProps = mockedLineageNode.mock.calls[0][0];
      expect(callProps.isDark).toBe(false);
    });
  });
});
