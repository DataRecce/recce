"use client";

/**
 * @file LineageNode.tsx
 * @description Pure presentation component for displaying nodes in a lineage graph
 *
 * This component is designed to work with @xyflow/react and receives all data via props.
 * It does not perform any data fetching or state management - it is purely presentational.
 *
 * Features:
 * - Change status visualization (added, removed, modified, unchanged)
 * - Selection modes (normal, selecting, action_result)
 * - Actionable checkbox for multi-select and action results
 * - Action tag display for run status
 * - Resource type and change status icons
 * - Hover menu with context actions
 * - Column container support
 *
 * Source: Enhanced from UI package primitive + OSS js/src/components/lineage/GraphNode.tsx
 */

import Box from "@mui/material/Box";
import Checkbox from "@mui/material/Checkbox";
import Stack from "@mui/material/Stack";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { Handle, NodeToolbar, Position } from "@xyflow/react";
import {
  type MouseEvent,
  memo,
  type ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { colors } from "../../../theme/colors";
import { StructuralChangeIndicator } from "../../ui/StructuralChangeIndicator";
import { getChangeCategoryLabel } from "../changeCategory";
import { DIM_FILTER } from "../config/zoomConstants";
import {
  getIconForMaterialization,
  getIconForResourceType,
  getNodeChangeStyle,
} from "../styles";
import { TreatmentChip } from "../TreatmentChip";
import { getTitleRowTooltip, pickGraphBadge } from "../wholeModelTreatment";

// =============================================================================
// TYPES
// =============================================================================

/**
 * Change status for node visualization
 */
export type NodeChangeStatus = "added" | "removed" | "modified" | "unchanged";

/**
 * Selection mode for the node
 */
export type SelectMode = "normal" | "selecting" | "action_result";

/**
 * Change category from column-level lineage analysis
 */
export type ChangeCategory =
  "breaking" | "non_breaking" | "partial_breaking" | "unknown"; // wire-enum-ok

/**
 * Data structure for lineage node
 */
export interface LineageNodeData extends Record<string, unknown> {
  /** Display label for the node */
  label: string;
  /** Node type (model, source, seed, etc.) */
  nodeType?: string;
  /** Change status for diff visualization */
  changeStatus?: NodeChangeStatus;
  /** Whether this node is currently selected */
  isSelected?: boolean;
  /** Resource type for icon display */
  resourceType?: string;
  /** Materialization strategy (table, view, incremental, etc.) */
  materialized?: string;
  /** Package name */
  packageName?: string;
  /** Whether new CLL experience is active (data-level, for ReactFlow passthrough) */
  newCllExperience?: boolean;
  /** Whether this node is impacted by CLL analysis (data-level, for ReactFlow passthrough) */
  isImpacted?: boolean;
  /** Whether to show column-level details */
  showColumns?: boolean;
  /** Column data if showing columns */
  columns?: Array<{
    name: string;
    type?: string;
    changeStatus?: NodeChangeStatus;
  }>;
}

/**
 * Props for LineageNode component
 */
export interface LineageNodeProps {
  /** Node ID */
  id: string;
  /** Node data */
  data: LineageNodeData;
  /** Whether the node is selected (from React Flow) */
  selected?: boolean;

  // === Interactive Mode Props ===
  /** Enable interactive selection controls */
  interactive?: boolean;
  /** Selection mode */
  selectMode?: SelectMode;
  /** Whether the node is selected (checkbox state) */
  isNodeSelected?: boolean;
  /** Whether the node is focused */
  isFocused?: boolean;
  /** Whether the node is highlighted */
  isHighlighted?: boolean;
  /** Whether to show content (zoom level visibility) */
  showContent?: boolean;

  // === Action Display Props ===
  /** Action tag to display (for action_result mode) */
  actionTag?: ReactNode;
  /** Whether to show change analysis mode */
  showChangeAnalysis?: boolean;
  /** Change category text */
  changeCategory?: ChangeCategory;
  /** Runs aggregated display component */
  runsAggregatedTag?: ReactNode;

  // === Layout Props ===
  /** Whether node has parent nodes (show left handle) */
  hasParents?: boolean;
  /** Whether node has child nodes (show right handle) */
  hasChildren?: boolean;
  /** Number of columns for column container height */
  columnCount?: number;
  /** Height per column in pixels */
  columnHeight?: number;

  // === Theme Props ===
  /** Whether dark mode is active */
  isDark?: boolean;

  // === New CLL Experience Props ===
  /** Whether new CLL experience is active */
  newCllExperience?: boolean;
  /** Whether this node is impacted by CLL analysis */
  isImpacted?: boolean;
  /** This model itself has a whole-model change. Suppresses the graph badge (the signal lives on NodeView's title chip + stripe) and the change-category text label. */
  isWholeModelChanged?: boolean;
  /** This model is downstream of (impacted by) a whole-model change. Suppresses the graph badge (the signal lives on NodeView's title chip + stripe) and the change-category text label. Precedence is enforced internally: `isWholeModelChanged` outranks this flag. */
  isWholeModelImpacted?: boolean;

  // === Callbacks ===
  /** Callback when node is clicked */
  onNodeClick?: (nodeId: string) => void;
  /** Callback when node is double-clicked */
  onNodeDoubleClick?: (nodeId: string) => void;
  /** Callback when checkbox is clicked */
  onSelect?: (nodeId: string) => void;
  /** Callback when context menu is requested */
  onContextMenu?: (event: MouseEvent, nodeId: string) => void;
}

// =============================================================================
// CONSTANTS
// =============================================================================

const DEFAULT_COLUMN_HEIGHT = 28;

// =============================================================================
// ICONS
// =============================================================================

/**
 * Kebab menu icon
 */
const KebabIcon = () => (
  <svg
    stroke="currentColor"
    fill="currentColor"
    strokeWidth="0"
    viewBox="0 0 16 16"
    height="1em"
    width="1em"
    xmlns="http://www.w3.org/2000/svg"
  >
    <path d="M8 3a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zm0 6.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zm0 6.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3z" />
  </svg>
);

// =============================================================================
// HELPER COMPONENTS
// =============================================================================

/**
 * Node title (name) — tooltip lives on the parent title row, not here.
 */
function NodeTitle({ name, color }: { name: string; color: string }) {
  return (
    <Box
      sx={{
        flex: 1,
        color,
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
      }}
    >
      <span>{name}</span>
    </Box>
  );
}

// =============================================================================
// MAIN COMPONENT
// =============================================================================

/**
 * LineageNode - Pure presentation component for displaying nodes in a lineage graph
 *
 * This component is designed to be used with @xyflow/react and receives all data via props.
 * It does not perform any data fetching or state management - it is purely presentational.
 *
 * @example Basic usage
 * ```tsx
 * <LineageNode
 *   id="model.my_model"
 *   data={{
 *     label: "my_model",
 *     nodeType: "model",
 *     changeStatus: "modified",
 *     resourceType: "model"
 *   }}
 *   selected={false}
 *   onNodeClick={(nodeId) => console.log("Clicked:", nodeId)}
 * />
 * ```
 *
 * @example Interactive mode with selection
 * ```tsx
 * <LineageNode
 *   id="model.my_model"
 *   data={{ label: "my_model", changeStatus: "added" }}
 *   interactive
 *   selectMode="selecting"
 *   isNodeSelected={selectedNodes.has("model.my_model")}
 *   onSelect={(nodeId) => toggleSelection(nodeId)}
 * />
 * ```
 *
 * @example Action result mode
 * ```tsx
 * <LineageNode
 *   id="model.my_model"
 *   data={{ label: "my_model", changeStatus: "modified" }}
 *   selectMode="action_result"
 *   actionTag={<ActionTag status="running" progress={{ percentage: 0.5 }} />}
 * />
 * ```
 */
function LineageNodeComponent({
  id,
  data,
  selected,
  // Interactive props
  interactive = false,
  selectMode = "normal",
  isNodeSelected = false,
  isFocused = false,
  isHighlighted = true,
  showContent = true,
  // Action display props
  actionTag,
  showChangeAnalysis = false,
  changeCategory,
  runsAggregatedTag,
  // Layout props
  hasParents = true,
  hasChildren = true,
  columnCount = 0,
  columnHeight = DEFAULT_COLUMN_HEIGHT,
  // Theme props
  isDark = false,
  // New CLL experience props (fall back to data for ReactFlow passthrough)
  newCllExperience: newCllExperienceProp,
  isImpacted: isImpactedProp,
  isWholeModelChanged = false,
  isWholeModelImpacted = false,
  // Callbacks
  onNodeClick,
  onNodeDoubleClick,
  onSelect,
  onContextMenu,
}: LineageNodeProps) {
  const [isHovered, setIsHovered] = useState(false);
  const [isSelectionFocused, setIsSelectionFocused] = useState(false);

  // Bridge the hover gap between the card and the floating toolbar:
  // the toolbar is portaled outside the card, so moving from card -> toolbar
  // fires mouseleave on the card. A short grace period lets the cursor land
  // on the toolbar (which clears the timer) before the toolbar hides.
  const hoverHideTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const cancelHoverHide = useCallback(() => {
    if (hoverHideTimer.current) {
      clearTimeout(hoverHideTimer.current);
      hoverHideTimer.current = null;
    }
  }, []);
  const beginHover = useCallback(() => {
    cancelHoverHide();
    setIsHovered(true);
  }, [cancelHoverHide]);
  const scheduleHoverHide = useCallback(() => {
    cancelHoverHide();
    hoverHideTimer.current = setTimeout(() => setIsHovered(false), 500);
  }, [cancelHoverHide]);
  useEffect(() => () => cancelHoverHide(), [cancelHoverHide]);

  const {
    label,
    changeStatus = "unchanged",
    isSelected: dataIsSelected,
    resourceType,
    materialized,
  } = data;

  // Fall back to data-level values for ReactFlow passthrough
  const newCllExperience =
    newCllExperienceProp ?? data.newCllExperience ?? false;
  const isImpacted = isImpactedProp ?? data.isImpacted ?? false;

  // Use isNodeSelected prop, fall back to data.isSelected, then to selected
  const isSelected = isNodeSelected || dataIsSelected || selected || false;
  const showColumns = columnCount > 0;
  const hasAction = selectMode === "action_result" && actionTag;
  const isSelectionMode = selectMode !== "normal";
  const isSelectionControlVisible =
    isSelectionMode || isHovered || isSelectionFocused;

  // Structural presentation wins over impact when the node itself changed.
  // The MiniMap resolves the same neutral structural channel through this
  // helper, while CLL impact remains in its separate amber namespace.
  const {
    backgroundColor: backgroundColorChangeStatus,
    borderColor: neutralBorderColor,
    secondaryAccent,
  } = getNodeChangeStyle(
    { changeStatus, isImpacted, newCllExperience },
    isDark,
  );
  const { icon: ResourceIcon } =
    resourceType === "model" && materialized
      ? getIconForMaterialization(materialized)
      : getIconForResourceType(resourceType);

  // Calculate styles based on state
  const borderWidth = "2px";
  const hasStructuralChange = changeStatus !== "unchanged";

  const borderColor = hasStructuralChange
    ? secondaryAccent
    : neutralBorderColor;

  // Body text stays neutral. The status accent reaches the border and the
  // status block, so the block needs the inverted foreground.
  const primaryText = isDark ? colors.white : colors.black;
  const invertedText = isDark ? colors.black : colors.white;

  const isImpactPresentation =
    newCllExperience && isImpacted && !hasStructuralChange;
  const neutralHoverBg = isDark ? colors.neutral[800] : colors.neutral[100];
  const neutralSelectedBg = isDark ? colors.neutral[700] : colors.neutral[200];
  const nodeBackgroundColor = isImpactPresentation
    ? backgroundColorChangeStatus
    : isFocused || isSelected
      ? neutralSelectedBg
      : isHovered
        ? neutralHoverBg
        : backgroundColorChangeStatus;
  const statusBlockColor = hasStructuralChange
    ? secondaryAccent
    : nodeBackgroundColor;
  const statusBlockText = hasStructuralChange ? invertedText : primaryText;

  // Text color logic
  const titleColor = primaryText;
  const iconColor = primaryText;

  // Filter for dimming
  const nodeFilter = (() => {
    if (newCllExperience) {
      return "none"; // Never dim in new CLL experience
    }
    if (selectMode === "action_result") {
      return hasAction ? "none" : DIM_FILTER;
    }
    return isHighlighted || isFocused || isSelected || isHovered
      ? "none"
      : DIM_FILTER;
  })();

  const handleCheckboxClick = (e: MouseEvent) => {
    if (selectMode === "action_result") return;
    e.stopPropagation();
    onSelect?.(id);
  };

  const handleContextMenuClick = (e: MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    onContextMenu?.(e, id);
  };

  const treatmentInputs = {
    newCllExperience,
    isWholeModelChanged,
    isWholeModelImpacted,
    isImpacted,
    changeCategory,
  };
  const wholeModelBadge = pickGraphBadge(treatmentInputs, isDark);

  // Shared with NodeView via getTitleRowTooltip — keep the hover text in
  // sync across the canvas card and the sidebar.
  const titleRowTooltip = getTitleRowTooltip(
    { name: label, resourceType, materialized },
    treatmentInputs,
  );

  // In the new CLL experience, the COLUMN / ADD graph badge and the
  // NodeView title chip + stripe carry the signal — suppress the text
  // label except for "unknown", which has no badge equivalent.
  const changeCategoryLabel =
    showChangeAnalysis &&
    changeCategory &&
    (!newCllExperience || changeCategory === "unknown")
      ? getChangeCategoryLabel(changeCategory)
      : null;

  return (
    <Box
      onClick={() => onNodeClick?.(id)}
      onDoubleClick={() => onNodeDoubleClick?.(id)}
      onMouseEnter={beginHover}
      onMouseLeave={scheduleHoverHide}
      sx={{
        display: "flex",
        flexDirection: "column",
        width: 300,
        cursor: selectMode === "selecting" ? "pointer" : "inherit",
        transition: "box-shadow 0.2s ease-in-out",
        padding: 0,
        filter: nodeFilter,
      }}
    >
      {/* Floating hover toolbar — actions appear above the card without
          displacing the descriptor + status icons inside it. */}
      <NodeToolbar
        isVisible={isHovered}
        position={Position.Right}
        offset={6}
        align="center"
      >
        <Box
          onMouseEnter={beginHover}
          onMouseLeave={scheduleHoverHide}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            // Invisible bridge to the left of the toolbar so the cursor can
            // land anywhere between the card edge and the toolbar without
            // losing hover. Intentionally wider than the NodeToolbar `offset`
            // (12px bridge vs 6px gap) — the extra buffer gives the user a
            // generous target to actually hit on the way from the card to
            // the kebab.
            "&::before": {
              content: '""',
              position: "absolute",
              top: 0,
              bottom: 0,
              right: "100%",
              width: "12px",
            },
            position: "relative",
            px: 0.75,
            py: 0.5,
            borderRadius: 1,
            backgroundColor: "background.paper",
            border: "1px solid",
            borderColor: "divider",
            boxShadow:
              "0 2px 6px rgb(0 0 0 / 0.15), 0 1px 2px rgb(0 0 0 / 0.1)",
          }}
        >
          {onContextMenu && (
            <Box
              data-testid="lineage-node-kebab"
              onClick={handleContextMenuClick}
              sx={{
                cursor: "pointer",
                color: "text.secondary",
                "&:hover": { color: "text.primary" },
              }}
            >
              <KebabIcon />
            </Box>
          )}
        </Box>
      </NodeToolbar>

      {/* Main node container */}
      <Box
        data-testid="lineage-node-card"
        sx={{
          display: "flex",
          borderColor,
          borderWidth,
          borderStyle: "solid",
          borderTopLeftRadius: 8,
          borderTopRightRadius: 8,
          borderBottomLeftRadius: showColumns ? 0 : 8,
          borderBottomRightRadius: showColumns ? 0 : 8,
          backgroundColor: nodeBackgroundColor,
          height: 60,
          position: "relative",
        }}
      >
        {/* Left status panel and mode-specific selection control */}
        <Box
          data-testid="lineage-node-status-block"
          sx={{
            display: "flex",
            bgcolor: statusBlockColor,
            color: statusBlockText,
            padding: isSelectionMode ? "8px" : "2px",
            borderRightWidth: borderWidth,
            borderRightStyle: "solid",
            borderColor,
            alignItems: "top",
            position: "relative",
            visibility: showContent ? "inherit" : "hidden",
          }}
        >
          {interactive && (
            <Checkbox
              checked={
                (selectMode === "selecting" && isSelected) ||
                (selectMode === "action_result" && !!hasAction)
              }
              onClick={handleCheckboxClick}
              onBlur={() => setIsSelectionFocused(false)}
              onFocus={() => setIsSelectionFocused(true)}
              disabled={selectMode === "action_result"}
              size="small"
              slotProps={{
                input: { "aria-label": `Select ${label}` },
              }}
              sx={{
                ...(selectMode === "normal" && {
                  backgroundColor: statusBlockColor,
                  borderRadius: 1,
                  left: 2,
                  opacity: isSelectionControlVisible ? 1 : 0,
                  pointerEvents: isSelectionControlVisible ? "auto" : "none",
                  position: "absolute",
                  top: "50%",
                  transform: "translateY(-50%)",
                  transition: "opacity 0.15s ease-in-out",
                  zIndex: 1,
                }),
                padding: 0,
                color: "inherit",
                "&.Mui-checked": { color: "inherit" },
              }}
            />
          )}
        </Box>

        {!showContent && hasStructuralChange && (
          <Box
            data-testid="compact-structural-change-indicator"
            sx={{
              alignItems: "center",
              display: "flex",
              inset: 0,
              justifyContent: "center",
              position: "absolute",
            }}
          >
            <StructuralChangeIndicator
              status={changeStatus}
              emphasis="secondary"
              size="sm"
            />
          </Box>
        )}

        {/* Content area */}
        <Box
          sx={{
            display: "flex",
            flex: "1 0 auto",
            mx: 0.5,
            width: 100,
            flexDirection: "column",
          }}
        >
          {/* Title row — single tooltip covers name + badge + status icons */}
          <Tooltip title={titleRowTooltip} placement="top">
            <Box
              sx={{
                display: "flex",
                width: "100%",
                textAlign: "left",
                fontWeight: 600,
                flex: 1,
                p: 0.5,
                gap: "5px",
                alignItems: "center",
                visibility: showContent ? "inherit" : "hidden",
              }}
            >
              <NodeTitle name={label} color={titleColor} />

              {wholeModelBadge && (
                <TreatmentChip
                  tokens={wholeModelBadge.tokens}
                  testId={wholeModelBadge.testId}
                  ariaLabel={wholeModelBadge.ariaLabel}
                >
                  {wholeModelBadge.text}
                </TreatmentChip>
              )}

              {/* Descriptor + status — always visible */}
              {ResourceIcon && (
                <Box sx={{ fontSize: 16, color: iconColor }}>
                  <ResourceIcon aria-hidden="true" />
                </Box>
              )}
              <StructuralChangeIndicator
                status={changeStatus}
                emphasis="secondary"
                size="sm"
              />
            </Box>
          </Tooltip>

          {/* Bottom row - action tags, change analysis, or runs aggregated */}
          <Box
            sx={{
              display: "flex",
              flex: "1 0 auto",
              mx: 0.5,
              flexDirection: "column",
              paddingBottom: 0.5,
              visibility: showContent ? "inherit" : "hidden",
            }}
          >
            <Stack
              direction="row"
              spacing={1}
              sx={{ alignItems: "center", minWidth: 0 }}
            >
              {actionTag ? (
                <>
                  <Box sx={{ flexGrow: 1 }} />
                  {actionTag}
                </>
              ) : (
                <>
                  {changeCategoryLabel && (
                    <Typography
                      sx={{
                        color: "text.secondary",
                        flex: "0 1 auto",
                        fontSize: "0.75rem",
                        fontWeight: 600,
                        height: 20,
                        margin: 0,
                        minWidth: 0,
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {changeCategoryLabel}
                    </Typography>
                  )}
                  {selectMode !== "action_result" && runsAggregatedTag && (
                    <Box sx={{ display: "flex", flex: 1, minWidth: 0 }}>
                      {runsAggregatedTag}
                    </Box>
                  )}
                </>
              )}
            </Stack>
          </Box>
        </Box>
      </Box>

      {/* Column container */}
      {showColumns && (
        <Box
          sx={{
            p: "10px 10px",
            borderColor,
            borderWidth,
            borderStyle: "solid",
            borderTopWidth: 0,
            borderBottomLeftRadius: 8,
            borderBottomRightRadius: 8,
          }}
        >
          <Box
            sx={{
              height: `${columnCount * columnHeight}px`,
              overflow: "auto",
            }}
          />
        </Box>
      )}

      {/* Handles */}
      {hasParents && (
        <Handle type="target" position={Position.Left} isConnectable={false} />
      )}
      {hasChildren && (
        <Handle type="source" position={Position.Right} isConnectable={false} />
      )}
    </Box>
  );
}

export const LineageNode = memo(LineageNodeComponent);
LineageNode.displayName = "LineageNode";
