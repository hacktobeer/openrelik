<!--
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->
<script setup lang="ts">
import {
  ChevronsDownUp,
  ChevronsUpDown,
  File,
  Files,
  Maximize,
  Merge,
  Minus,
  Plus,
  X,
} from '@/components/icons'
import { computed, nextTick, onMounted, onUnmounted, ref, useId, watch } from 'vue'
import { RouterLink } from 'vue-router'

import Button from '@/components/base/Button.vue'
import TaskStatusIcon from '@/components/workflow/TaskStatusIcon.vue'

import { useItemsStore } from '@/stores/items'
import { useModalStore } from '@/stores/modals'
import { isEmptyFile } from '@/utils/item'
import { foldable, useGroupStacks } from '@/composables/useGroupStacks'
import { FONT_SCALE, useSettings } from '@/composables/useSettings'
import { anchorOf, type Anchor } from '@/composables/useRun'
import type { AddAt } from '@/composables/useWorkflow'
import type { TooltipOptions } from '@/composables/useTooltip'
import {
  buildGraphEdges,
  buildGraphGhosts,
  buildGroupBesides,
  buildGroupBoxes,
  buildStackSummary,
  buildStackToggles,
  computeGraphLayout,
  GROUP_PAD,
  isBoxedGroup,
  NODE_H,
  NODE_W,
  nodeOutPoint,
  nodeX,
  nodeY,
  PAD,
  ROW_GAP,
  groupPadOf,
  statusOfNode,
  taskNeedsText,
  type GraphGroupNode,
  type GraphNode,
  type StackSummary,
} from '@/components/workflow/graphLayout'
import { everyGroup, groupOf, mergeProblem, STATUS_LABEL, unchainable } from '@/utils/workflow'
import type { Task, TaskGroup, TaskStatus, Workflow, WorkflowInput } from '@/types/workflow'
import { count, formatDuration, formatSize } from '@/utils/format'
import { isTyping } from '@/utils/keyboard'
import { revealIn } from '@/utils/scroll'

/**
 * The same workflow as a flowchart, left to right: input, then each task one
 * column after the task it waits on. What runs on a node's output is a list
 * of groups; a group's tasks are stacked together, and a group of two or
 * more gets a dashed box, as in the original editor.
 *
 * Each column is packed on its own: it keeps the next free height, and a
 * group goes level with the middle of its parent when the column has room
 * there, or below what is already in it. So the chart is as tall as its
 * busiest column, boxes never overlap, and a node never moves once placed —
 * adding a task only pushes things below it. It needs no graph library. A
 * group's join goes one column past the deepest of its tasks, level with
 * their middle when there is room, with an edge from the last task of each
 * line.
 *
 * A group's tasks with nothing after them can be folded into one stacked card
 * with their progress, next to the tasks that do have workers after them;
 * groups with many start that way (see `useGroupStacks`). A stack opens by a click, or by one of its tasks being
 * selected or lit, and every group can be stacked or opened at once from the
 * workflow's header. It keeps its box either way,
 * with a toggle on the box's corner to stack or show its tasks at any time;
 * a stacked card shows the selection.
 *
 * Several input files get a box too, and start stacked into one card; the
 * toggle on its corner shows each file.
 *
 * In a draft every node has a + on its right edge (a new group on its
 * output), the last task of each group a + on its bottom edge (one more in
 * that group), and a free group a "+ after all" button where its join goes.
 */
const props = defineProps<{
  workflow: Workflow
  selectedId: string | null
  /** Lit, not selected: the task behind the file highlighted in the listing. */
  producerId?: string | null
  /** Cap the viewport's height and scroll inside it. */
  capped: boolean
  /** Fill the parent's height (full screen), and start fitted to it. */
  fill?: boolean
  /** A draft: nodes offer buttons to add and remove workers. */
  editable?: boolean
}>()
const emit = defineEmits<{
  /** A task, or null to clear the selection (a click on empty canvas). */
  select: [task: Task | null]
  /** Add a worker: after a task or the inputs, beside a task, or after all of a group. */
  add: [at: AddAt, anchor?: Anchor]
  /** Remove this task, and the tasks after it, from the draft. */
  remove: [taskId: string]
  /** Move these tasks out of their group into a new one; `join`: then add a worker after them. */
  split: [taskIds: string[]]
  /** Merge these sibling groups into one. */
  merge: [groupIds: string[]]
}>()

const itemsStore = useItemsStore()
const modalStore = useModalStore()
/** Outputs with no bytes, among those loaded: a worker that found nothing, said quietly. */
const emptyOutputs = (task: Task) =>
  task.outputs.filter((id) => {
    const item = itemsStore.findFile(id)
    return item && isEmptyFile(item)
  }).length
/** A node's second line: status unless it succeeded, time taken, "16 out (15 empty)". */
function nodeFacts(task: Task): string {
  const facts = task.status === 'success' ? [] : [STATUS_LABEL[task.status]]
  if (task.duration !== undefined) facts.push(formatDuration(task.duration))
  if (task.outputs.length) {
    const empty = emptyOutputs(task)
    facts.push(`${task.outputs.length} out${empty ? ` (${empty} empty)` : ''}`)
  }
  return facts.join(' · ')
}

/** The node under the pointer: a draft shows its remove button while it is. */
const hovered = ref<string | null>(null)

const {
  isStacked: stacked,
  openStack,
  closeStack,
  inputsStacked,
  setInputsStacked,
} = useGroupStacks()

/**
 * More than one input file: they get a box, like a group, and start stacked
 * into one card; opened, each file is a node of its own.
 */
const manyInputs = computed(() => props.workflow.inputs.length > 1)
const inputsOpen = computed(() => manyInputs.value && !inputsStacked(props.workflow.id))
/** The input nodes' height, top to bottom: every file when open, else one node. */
const inputSpan = computed(() => {
  const rows = inputsOpen.value ? props.workflow.inputs.length : 1
  return rows * NODE_H + (rows - 1) * ROW_GAP
})
const inputPad = computed(() => (manyInputs.value ? GROUP_PAD : 0))

/**
 * A task selected or lit inside a stack (from the tree, the listing) opens
 * it once, so the task can be seen. It stays open like any other opened
 * stack, and can be stacked again while the task is still selected: the card
 * then shows the selection.
 */
watch(
  () => [props.selectedId, props.producerId],
  (ids) => {
    for (const { group } of everyGroup(props.workflow)) {
      if (stacked(group) && foldable(group).some((task) => ids.includes(task.id))) {
        openStack(group.id)
      }
    }
  },
  { immediate: true },
)

/** A stack holding the selected task, or the one behind the highlighted file. */
const holds = (group: TaskGroup, id: string | null | undefined) =>
  !!id && group.tasks.some((task) => task.id === id)

/** A card's tooltip: which tasks it holds, by name, and how to see them. */
function stackTip(stack: TaskGroup): TooltipOptions {
  const names = stack.tasks.map((task) => task.name)
  const shown = names.length > 4 ? [...names.slice(0, 4), `${names.length - 4} more`] : names
  return { text: shown.join(', '), detail: 'Click to show them' }
}

const arrowId = useId()
const statusOf = statusOfNode
const needs = taskNeedsText

const layout = computed(() =>
  computeGraphLayout(props.workflow, {
    editable: !!props.editable,
    isStacked: stacked,
    inputSpan: inputSpan.value,
    inputPad: inputPad.value,
  }),
)

const stackSummaries = computed(() => {
  const map = new Map<string, StackSummary>()
  for (const node of layout.value.nodes) {
    if (node.stack) map.set(node.stack.id, buildStackSummary(node.stack, props.workflow.draft))
  }
  return map
})
const stackSummary = (group: TaskGroup): StackSummary =>
  stackSummaries.value.get(group.id) ?? buildStackSummary(group, props.workflow.draft)

/** A click on empty canvas, not on a node or a control, clears the selection. */
function clickCanvas(event: MouseEvent) {
  if (event.target instanceof Element && event.target.closest('button, a, input')) return
  letGo()
  if (props.selectedId || props.producerId) emit('select', null)
}

// --- picking tasks (to split) and groups (to merge) ---------------------------

/** ⌘, Ctrl or Shift held: a click picks rather than selects. */
const picking = (event: MouseEvent) => event.metaKey || event.ctrlKey || event.shiftKey

/**
 * Tasks picked with ⌘/Ctrl/Shift-click in a draft, all from one group: they
 * can be split out into a group of their own, to give them a join of their
 * own. A task already selected joins the pick; a plain click starts over.
 */
const picked = ref<string[]>([])

/**
 * Groups picked with ⌘/Ctrl/Shift-click on their box (or on a lone task, or a
 * stacked card), all under one parent: they can be merged into one. Picking
 * tasks and picking groups replace each other.
 */
const pickedGroups = ref<string[]>([])

const parentIdOf = (groupId: string) =>
  everyGroup(props.workflow).find(({ group }) => group.id === groupId)?.parent?.id ?? null

function pickGroup(groupId: string) {
  // Groups under another parent get another input: picking one starts over.
  const parent = parentIdOf(groupId)
  const siblings = pickedGroups.value.filter((id) => parentIdOf(id) === parent)
  pickedGroups.value = siblings.includes(groupId)
    ? siblings.filter((id) => id !== groupId)
    : [...siblings, groupId]
  picked.value = []
  if (props.selectedId) emit('select', null)
}

function letGo() {
  picked.value = []
  pickedGroups.value = []
}

function clearPicks(): boolean {
  if (!picked.value.length && !pickedGroups.value.length) return false
  letGo()
  return true
}
defineExpose({ clearPicks })

watch(
  () => props.workflow.id,
  () => {
    letGo()
    hovered.value = null
  },
)

watch(
  () => [props.workflow, props.editable] as const,
  ([workflow, editable]) => {
    if (!editable) {
      letGo()
      hovered.value = null
      return
    }
    const groups = everyGroup(workflow)
    const liveTasks = new Set(groups.flatMap(({ group }) => group.tasks.map((t) => t.id)))
    const boxedTasks = new Set(
      groups
        .filter(({ group }) => group.tasks.length > 1)
        .flatMap(({ group }) => group.tasks.map((t) => t.id)),
    )
    const liveGroups = new Set(groups.map(({ group }) => group.id))
    picked.value = picked.value.filter((id) => boxedTasks.has(id))
    pickedGroups.value = pickedGroups.value.filter((id) => liveGroups.has(id))
    if (
      hovered.value &&
      !liveTasks.has(hovered.value) &&
      !layout.value.nodes.some((n) => n.key === hovered.value)
    ) {
      hovered.value = null
    }
  },
)

function clickTask(event: MouseEvent, task: Task) {
  const placed = groupOf(props.workflow, task.id)
  const member = placed && placed.group.join?.id !== task.id
  if (!props.editable || !member || !picking(event)) {
    letGo()
    emit('select', task)
    return
  }
  // A lone task is its group: picking it picks the group, to merge it into another.
  if (placed.group.tasks.length === 1) return pickGroup(placed.group.id)
  const inGroup = (id: string) => placed.group.tasks.some((t) => t.id === id)
  let next = picked.value.filter(inGroup)
  if (!next.length && props.selectedId && inGroup(props.selectedId)) next = [props.selectedId]
  picked.value = next.includes(task.id) ? next.filter((id) => id !== task.id) : [...next, task.id]
  pickedGroups.value = []
  if (props.selectedId) emit('select', null)
}

/**
 * A click on a box's padding selects its group, on its own; with ⌘/⇧ it adds
 * the group to (or takes it from) those selected, to merge them.
 */
function clickBox(event: MouseEvent, groupId: string) {
  if (!props.editable) return
  event.stopPropagation()
  if (picking(event)) return pickGroup(groupId)
  picked.value = []
  pickedGroups.value = [groupId]
  if (props.selectedId) emit('select', null)
}

/** A stacked card opens on click, and is picked as its group on ⌘/⇧-click. */
function clickStack(event: MouseEvent, groupId: string) {
  if (props.editable && picking(event)) pickGroup(groupId)
  else openStack(groupId)
}

/** Lone tasks whose group is picked: drawn picked, like a picked box. */
const pickedLone = computed(
  () =>
    new Set(
      layout.value.groups
        .filter((placed) => !isBoxedGroup(placed) && pickedGroups.value.includes(placed.group.id))
        .flatMap(({ group }) => group.tasks.map((task) => task.id)),
    ),
)
const isPicked = (taskId: string) => picked.value.includes(taskId) || pickedLone.value.has(taskId)

/** Where an offer opens: under a group's box, or its lone task. */
const under = (placed: GraphGroupNode) => ({
  left: nodeX(placed.members[0]!) - groupPadOf(placed),
  top: nodeY(placed.members.at(-1)!) + NODE_H + groupPadOf(placed) + 12,
})

/** What the picked tasks can become, and where the offer shows: under their group's box. */
const splitOffer = computed(() => {
  if (!props.editable || !picked.value.length) return null
  const placed = layout.value.groups.find(({ group }) =>
    group.tasks.some((task) => task.id === picked.value[0]),
  )
  if (!placed || !isBoxedGroup(placed)) return null
  const tasks = placed.group.tasks.filter((task) => picked.value.includes(task.id))
  return {
    count: tasks.length,
    // Splitting out every task would only move the whole group.
    whole: tasks.length >= placed.group.tasks.length,
    ...under(placed),
  }
})

/** Whether the picked groups can merge, and where the offer shows: under the lowest of them. */
const mergeOffer = computed(() => {
  // One selected group needs no offer: its outline says it is selected, and
  // an offer under it would cover the group below, the next one to click.
  if (!props.editable || pickedGroups.value.length < 2) return null
  const placed = layout.value.groups.filter(({ group }) => pickedGroups.value.includes(group.id))
  if (placed.length < 2) return null
  const lowest = placed.reduce((low, next) =>
    nodeY(next.members.at(-1)!) > nodeY(low.members.at(-1)!) ? next : low,
  )
  return {
    count: placed.length,
    problem: mergeProblem(placed.map(({ group }) => group)),
    ...under(lowest),
  }
})

/** The canvas grows to hold an offer when it opens under the lowest group. */
const OFFER_H = 36
/** A refused merge explains why, over two lines. */
const REFUSAL_H = 52
const canvasHeight = computed(() => {
  const offer = splitOffer.value ?? mergeOffer.value
  if (!offer) return layout.value.height
  const height = mergeOffer.value?.problem ? REFUSAL_H : OFFER_H
  return Math.max(layout.value.height, offer.top + height + PAD)
})

function split() {
  const ids = [...picked.value]
  letGo()
  emit('split', ids)
}

function merge() {
  const ids = [...pickedGroups.value]
  letGo()
  emit('merge', ids)
}

/** Esc lets go of what is picked first, when no modal sits above the canvas. */
function onKey(event: KeyboardEvent) {
  if (modalStore.hasActiveModal) return
  if (event.key !== 'Escape' || isTyping(event) || event.target instanceof HTMLSelectElement) return
  if (!picked.value.length && !pickedGroups.value.length) return
  // Collapsed, the chart stays mounted but out of sight: Esc is not its to take.
  const visible =
    viewport.value?.checkVisibility?.({ visibilityProperty: true }) ??
    !viewport.value?.closest('[inert]')
  if (!visible) return
  letGo()
  event.preventDefault()
  event.stopImmediatePropagation()
}
onMounted(() => window.addEventListener('keydown', onKey, { capture: true }))
onUnmounted(() => window.removeEventListener('keydown', onKey, { capture: true }))

const x = nodeX
const y = nodeY
const outOf = (node: GraphNode) => nodeOutPoint(node, inputSpan.value, inputPad.value)

const edges = computed(() => buildGraphEdges(layout.value, inputSpan.value, inputPad.value))

/** Tasks without a right-edge +: members of a group a join waits for. */
const blocked = computed(() => unchainable(props.workflow))

/** Every group that can be stacked gets a toggle on its box's corner: stack it, or show its tasks. */
const toggles = computed(() => buildStackToggles(layout.value, stacked))

/** A dashed box around every group of two or more, and every stack. */
const boxes = computed(() => buildGroupBoxes(layout.value))

/** The box around several input files, and what its toggle does. */
const inputsBox = computed(() => {
  const root = layout.value.nodes[0]
  if (!manyInputs.value || !root) return null
  const files = count(props.workflow.inputs.length, 'input file')
  return {
    left: x(root) - GROUP_PAD,
    top: y(root) - GROUP_PAD,
    width: NODE_W + GROUP_PAD * 2,
    height: inputSpan.value + GROUP_PAD * 2,
    label: inputsOpen.value ? `Stack the ${files}` : `Show all ${files}`,
  }
})

const ghosts = computed(() => buildGraphGhosts(layout.value, inputSpan.value, inputPad.value))

const besides = computed(() => buildGroupBesides(layout.value))

// --- zoom -------------------------------------------------------------------

const MIN = 0.3
const MAX = 1.5
const settings = useSettings()
const fontScale = computed(() => FONT_SCALE[settings.value.appearance.fontSize])
const scale = ref(1)
const renderScale = computed(() => scale.value * fontScale.value)
const viewport = ref<HTMLElement | null>(null)
const clamp = (value: number) => Math.min(MAX, Math.max(MIN, value))

function zoom(step: number) {
  scale.value = clamp(Math.round((scale.value + step) * 10) / 10)
}
/** Everything in view at once — never enlarged past 100%. */
function fit() {
  const el = viewport.value
  if (!el || el.clientWidth <= 0 || ((props.capped || props.fill) && el.clientHeight <= 0)) return
  const byWidth = el.clientWidth / (layout.value.width * fontScale.value)
  const byHeight =
    props.capped || props.fill
      ? el.clientHeight / (layout.value.height * fontScale.value)
      : Infinity
  scale.value = clamp(Math.min(1, byWidth, byHeight))
}

/** Bring the lit producer into view when the capped canvas has it off-screen. */
watch(
  () => props.producerId,
  async (id) => {
    if (!id) return
    await nextTick()
    if (props.producerId !== id || !viewport.value) return
    const node = Array.from(viewport.value.querySelectorAll<HTMLElement>('[data-task]')).find(
      (el) => el.dataset.task === id,
    )
    if (node) revealIn(viewport.value, node)
  },
)

onMounted(async () => {
  if (!props.fill) return
  await nextTick()
  fit()
})

const input = computed(() => props.workflow.inputs[0])
/** An input's page, only when its parent folder is known; null keeps the node non-navigable. */
const inputLinks = computed(
  () =>
    new Map(
      props.workflow.inputs.map((file) => {
        const parent =
          itemsStore.findFile(file.id)?.parent ??
          itemsStore.findFolder(props.workflow.folderId)?.parent
        return [
          file.id,
          parent !== null && parent !== undefined ? `/folder/${parent}/file/${file.id}` : null,
        ] as const
      }),
    ),
)
const sizeOf = (file: WorkflowInput) => itemsStore.findFile(file.id)?.size ?? 0
const inputBytes = computed(() =>
  props.workflow.inputs.reduce((sum, file) => sum + sizeOf(file), 0),
)
/** The stacked inputs' tooltip: which files, by name, and how to see them. */
const inputsTip = computed((): TooltipOptions => {
  const names = props.workflow.inputs.map((file) => file.name)
  const shown = names.length > 4 ? [...names.slice(0, 4), `${names.length - 4} more`] : names
  return { text: shown.join(', '), detail: 'Click to show them' }
})

const ARROW_MARKERS = [
  { key: 'brand', fill: 'fill-brand' },
  { key: 'danger', fill: 'fill-danger' },
  { key: 'muted', fill: 'fill-ink-muted' },
] as const

function arrowFor(status: TaskStatus): string {
  if (props.workflow.draft) return `${arrowId}-muted`
  if (status === 'running') return `${arrowId}-brand`
  if (status === 'failed') return `${arrowId}-danger`
  return `${arrowId}-muted`
}

const EDGE: Record<TaskStatus, string> = {
  success: 'stroke-ink-muted/60',
  running: 'edge-flow stroke-brand',
  pending: 'stroke-ink-muted/40 [stroke-dasharray:3_3]',
  failed: 'stroke-danger/60',
  // Solid: dashes mean a task is still to come, and this one is not.
  skipped: 'stroke-ink-muted/30',
}
/** A draft's edges: nothing is queued yet, so none is dashed as pending. */
const DRAFT_EDGE = 'stroke-ink-muted/60'
/**
 * A node's frame, when nothing selects it. Status is said by the icon and the
 * edges; only a failure, the one state that asks for attention, tints the frame.
 */
const FRAME: Record<TaskStatus, string> = {
  success: 'border-border-strong',
  running: 'border-border-strong',
  pending: 'border-border-strong',
  failed: 'border-danger/50',
  skipped: 'border-border',
}
</script>

<template>
  <div class="relative" :class="{ 'h-full': fill }">
    <div
      ref="viewport"
      @click="clickCanvas"
      class="flex overflow-auto bg-canvas bg-[radial-gradient(color-mix(in_oklab,var(--color-border)_45%,transparent)_1px,transparent_1px)] bg-size-[14px_14px] bg-local"
      :class="fill ? 'h-full' : ['min-h-32', { 'max-h-[70vh]': capped }]"
    >
      <!-- A small chart sits centred in the room it has (in the panel, only
           vertically: it reads from the left); auto margins fall to zero once
           it overflows, so scrolling still starts at the top-left. -->
      <div
        class="shrink-0"
        :class="fill ? 'm-auto' : 'my-auto'"
        :style="{
          width: `${layout.width * renderScale}px`,
          height: `${canvasHeight * renderScale}px`,
        }"
      >
        <div
          class="relative origin-top-left text-[12px]"
          :style="{
            width: `${layout.width}px`,
            height: `${canvasHeight}px`,
            transform: `scale(${renderScale})`,
          }"
        >
          <!-- several input files: a solid, warm box (a group's is dashed and grey:
               only groups can be picked and merged), labelled, with the same
               corner toggle as a group -->
          <template v-if="inputsBox">
            <div
              class="absolute rounded-(--radius-card) border border-warning/30 bg-warning-tint/45"
              :style="{
                left: `${inputsBox.left}px`,
                top: `${inputsBox.top}px`,
                width: `${inputsBox.width}px`,
                height: `${inputsBox.height}px`,
              }"
            />
            <span
              class="micro-label absolute text-[12px] leading-none"
              :style="{ left: `${inputsBox.left + 2}px`, top: `${inputsBox.top - 15}px` }"
              >Input</span
            >
            <button
              type="button"
              class="absolute z-[1] flex size-[16px] cursor-pointer items-center justify-center rounded-(--radius-check) border border-border-strong bg-surface text-ink-muted hover:bg-sunken hover:text-ink"
              :style="{
                left: `${inputsBox.left + inputsBox.width - 8}px`,
                top: `${inputsBox.top - 8}px`,
              }"
              :aria-label="inputsBox.label"
              :aria-expanded="inputsOpen"
              v-tooltip="inputsOpen ? 'Stack the input files' : 'Show all input files'"
              @click.stop="setInputsStacked(workflow.id, inputsOpen)"
            >
              <component
                :is="inputsOpen ? ChevronsDownUp : ChevronsUpDown"
                :size="11"
                :stroke-width="2"
              />
            </button>
          </template>

          <!-- parallel groups: tinted with the ink colour, so a box is a shade darker
               than the canvas in light mode and a shade lighter in dark mode -->
          <div
            v-for="group in boxes"
            :key="group.key"
            class="absolute rounded-(--radius-card) border border-dashed"
            :class="
              pickedGroups.includes(group.key)
                ? 'border-brand bg-brand-tint/60'
                : 'border-ink-muted/45 bg-ink/5'
            "
            v-tooltip="
              editable
                ? { text: 'Select this group', detail: '⌘-click more groups to merge them' }
                : ''
            "
            @click="clickBox($event, group.key)"
            :style="{
              left: `${group.left}px`,
              top: `${group.top}px`,
              width: `${group.width}px`,
              height: `${group.height}px`,
            }"
          />

          <!-- edges -->
          <svg
            class="pointer-events-none absolute inset-0"
            :width="layout.width"
            :height="canvasHeight"
            aria-hidden="true"
          >
            <defs>
              <marker
                v-for="marker in ARROW_MARKERS"
                :key="marker.key"
                :id="`${arrowId}-${marker.key}`"
                viewBox="0 0 6 6"
                refX="5"
                refY="3"
                markerWidth="6"
                markerHeight="6"
                orient="auto"
              >
                <path d="M0,0 L6,3 L0,6 Z" :class="marker.fill" />
              </marker>
            </defs>
            <path
              v-for="edge in edges"
              :key="edge.key"
              :d="edge.d"
              fill="none"
              stroke-width="1.25"
              :marker-end="`url(#${arrowFor(edge.status)})`"
              :class="workflow.draft ? DRAFT_EDGE : EDGE[edge.status]"
            />
            <path
              v-for="ghost in ghosts"
              :key="ghost.key"
              :d="ghost.link"
              fill="none"
              stroke-width="1.25"
              class="stroke-border-strong [stroke-dasharray:3_3]"
            />
          </svg>

          <!-- nodes -->
          <template v-for="node in layout.nodes" :key="node.key">
            <template v-if="node.key === 'input' && input">
              <!-- one input file: a node that opens it when its parent folder is known -->
              <component
                v-if="!manyInputs"
                :is="inputLinks.get(input.id) ? RouterLink : 'div'"
                v-bind="inputLinks.get(input.id) ? { to: inputLinks.get(input.id)! } : {}"
                class="absolute flex flex-col justify-center gap-[2px] rounded-(--radius-card) border border-border-strong bg-surface px-[10px]"
                :class="inputLinks.get(input.id) ? 'hover:border-brand' : 'cursor-default'"
                :style="{
                  left: `${x(node)}px`,
                  top: `${y(node)}px`,
                  width: `${NODE_W}px`,
                  height: `${NODE_H}px`,
                }"
              >
                <span class="flex min-w-0 items-center gap-[6px] text-ink">
                  <File :size="12" :stroke-width="1.5" class="shrink-0 text-ink-muted" />
                  <span class="truncate text-[11px]">{{ input.name }}</span>
                </span>
                <span class="tabular truncate text-[11px] text-ink-muted">
                  input<template v-if="inputBytes"> · {{ formatSize(inputBytes) }}</template>
                </span>
              </component>

              <!-- several, opened: a node for each file -->
              <template v-else-if="inputsOpen">
                <component
                  v-for="(file, row) in workflow.inputs"
                  :key="file.id"
                  :is="inputLinks.get(file.id) ? RouterLink : 'div'"
                  v-bind="inputLinks.get(file.id) ? { to: inputLinks.get(file.id)! } : {}"
                  class="absolute flex flex-col justify-center gap-[2px] rounded-(--radius-card) border border-border-strong bg-surface px-[10px]"
                  :class="inputLinks.get(file.id) ? 'hover:border-brand' : 'cursor-default'"
                  :style="{
                    left: `${x(node)}px`,
                    top: `${y(node) + row * (NODE_H + ROW_GAP)}px`,
                    width: `${NODE_W}px`,
                    height: `${NODE_H}px`,
                  }"
                >
                  <span class="flex min-w-0 items-center gap-[6px] text-ink">
                    <File :size="12" :stroke-width="1.5" class="shrink-0 text-ink-muted" />
                    <span class="truncate text-[11px]">{{ file.name }}</span>
                  </span>
                  <span v-if="sizeOf(file)" class="tabular truncate text-[11px] text-ink-muted">
                    {{ formatSize(sizeOf(file)) }}
                  </span>
                </component>
              </template>

              <!-- several, stacked: one card; opens on click -->
              <div
                v-else
                class="absolute"
                :style="{
                  left: `${x(node)}px`,
                  top: `${y(node)}px`,
                  width: `${NODE_W}px`,
                  height: `${NODE_H}px`,
                }"
              >
                <span
                  class="absolute inset-0 translate-x-[6px] translate-y-[6px] rounded-(--radius-card) border border-border-strong bg-surface"
                  aria-hidden="true"
                />
                <span
                  class="absolute inset-0 translate-x-[3px] translate-y-[3px] rounded-(--radius-card) border border-border-strong bg-surface"
                  aria-hidden="true"
                />
                <button
                  type="button"
                  class="relative flex h-full w-full cursor-pointer flex-col justify-center gap-[2px] rounded-(--radius-card) border border-border-strong bg-surface px-[10px] text-left hover:bg-sunken"
                  :aria-label="`${count(workflow.inputs.length, 'input file')}. Show them`"
                  v-tooltip="inputsTip"
                  @click="setInputsStacked(workflow.id, false)"
                >
                  <span class="flex min-w-0 items-center gap-[6px] text-ink">
                    <Files :size="12" :stroke-width="1.5" class="shrink-0 text-ink-muted" />
                    <span class="tabular truncate text-[11px]">{{
                      count(workflow.inputs.length, 'file')
                    }}</span>
                  </span>
                  <span v-if="inputBytes" class="tabular truncate text-[11px] text-ink-muted">
                    {{ formatSize(inputBytes) }}
                  </span>
                </button>
              </div>
            </template>

            <button
              v-else-if="node.task"
              type="button"
              class="absolute flex cursor-pointer flex-col justify-center gap-[2px] rounded-(--radius-card) border px-[10px] text-left transition-colors duration-120 ease-(--ease-standard)"
              :class="[
                // One background per state, never two: a base bg-surface would
                // fight these on stylesheet order and win.
                node.task.id === selectedId || isPicked(node.task.id)
                  ? 'border-brand bg-brand-selected'
                  : node.task.id === producerId
                    ? 'border-brand bg-brand-tint ring-2 ring-brand/40'
                    : [FRAME[node.task.status], 'bg-surface hover:bg-sunken'],
                node.task.status === 'pending' && !workflow.draft ? 'border-dashed' : '',
              ]"
              :style="{
                left: `${x(node)}px`,
                top: `${y(node)}px`,
                width: `${NODE_W}px`,
                height: `${NODE_H}px`,
              }"
              :data-task="node.task.id"
              :aria-pressed="node.task.id === selectedId || isPicked(node.task.id)"
              @click="clickTask($event, node.task)"
              @pointerenter="hovered = node.task.id"
              @pointerleave="hovered = null"
            >
              <span class="flex min-w-0 items-center gap-[6px]">
                <TaskStatusIcon v-if="!workflow.draft" :status="node.task.status" />
                <span
                  class="truncate text-[11px] font-medium"
                  :class="
                    node.task.status === 'skipped'
                      ? 'text-ink-muted'
                      : node.task.status === 'pending' && !workflow.draft
                        ? 'text-ink-secondary'
                        : 'text-ink'
                  "
                  >{{ node.task.name }}</span
                >
                <Merge
                  v-if="node.waitsFor"
                  :size="11"
                  :stroke-width="1.5"
                  class="ml-auto shrink-0 text-ink-muted"
                  :aria-label="`waits for ${node.waitsFor} lines`"
                  v-tooltip="'Runs once all lines before it have finished'"
                />
              </span>
              <!-- a draft's task has no status: only what it still needs, if anything -->
              <span
                v-if="workflow.draft && needs(node.task)"
                class="truncate text-[11px] text-warning"
                >{{ needs(node.task) }}</span
              >
              <!-- Success goes unsaid (the check says it), so the output counts fit. -->
              <span v-else-if="!workflow.draft" class="tabular truncate text-[11px] text-ink-muted">
                {{ nodeFacts(node.task) }}
              </span>
            </button>

            <!-- a large group, stacked: one card; opens on click -->
            <div
              v-else-if="node.stack"
              class="absolute"
              :style="{
                left: `${x(node)}px`,
                top: `${y(node)}px`,
                width: `${NODE_W}px`,
                height: `${NODE_H}px`,
              }"
              @pointerenter="hovered = node.key"
              @pointerleave="hovered = null"
            >
              <!-- the cards behind, offset: reads as "several" at a glance -->
              <span
                class="absolute inset-0 translate-x-[6px] translate-y-[6px] rounded-(--radius-card) border border-border-strong bg-surface"
                aria-hidden="true"
              />
              <span
                class="absolute inset-0 translate-x-[3px] translate-y-[3px] rounded-(--radius-card) border border-border-strong bg-surface"
                aria-hidden="true"
              />
              <button
                type="button"
                class="relative flex h-full w-full cursor-pointer flex-col justify-center gap-[2px] overflow-hidden rounded-(--radius-card) border px-[10px] text-left"
                :class="[
                  // One background per state, as on task nodes.
                  holds(node.stack, selectedId)
                    ? 'border-brand bg-brand-selected'
                    : holds(node.stack, producerId)
                      ? 'border-brand bg-brand-tint ring-2 ring-brand/40'
                      : [FRAME[statusOf(node)], 'bg-surface hover:bg-sunken'],
                ]"
                :aria-label="`${stackSummary(node.stack).name} ${stackSummary(node.stack).times}: ${stackSummary(node.stack).line}. Show all ${node.stack.tasks.length}`"
                v-tooltip="stackTip(node.stack)"
                @click="clickStack($event, node.stack.id)"
              >
                <span class="flex min-w-0 items-center gap-[6px]">
                  <TaskStatusIcon v-if="!workflow.draft" :status="statusOf(node)" />
                  <span class="truncate text-[11px] font-medium text-ink">{{
                    stackSummary(node.stack).name
                  }}</span>
                  <span class="tabular shrink-0 text-[11px] text-ink-muted">{{
                    stackSummary(node.stack).times
                  }}</span>
                </span>
                <span
                  v-if="stackSummary(node.stack).line"
                  class="tabular truncate text-[11px]"
                  :class="workflow.draft ? 'text-warning' : 'text-ink-muted'"
                  >{{ stackSummary(node.stack).line }}</span
                >
              </button>
            </div>

            <!-- remove it from the draft: shown while hovered, focused or selected -->
            <button
              v-if="editable && node.task"
              type="button"
              class="absolute flex size-[16px] cursor-pointer items-center justify-center rounded-(--radius-check) border border-danger/60 bg-surface text-danger transition-opacity duration-120 hover:bg-danger-tint focus-visible:opacity-100"
              :class="
                hovered === node.task.id || selectedId === node.task.id
                  ? 'opacity-100'
                  : 'opacity-0'
              "
              :style="{ left: `${x(node) + NODE_W - 8}px`, top: `${y(node) - 8}px` }"
              :aria-label="`Remove ${node.task.name}`"
              v-tooltip="'Remove task'"
              @pointerenter="hovered = node.task.id"
              @pointerleave="hovered = null"
              @click.stop="emit('remove', node.task.id)"
            >
              <X :size="10" :stroke-width="2" />
            </button>

            <!-- add a worker on this node's output -->
            <button
              v-if="
                editable &&
                !(node.task && blocked.has(node.task.id)) &&
                (node.task || (node.key === 'input' && input))
              "
              type="button"
              class="absolute flex size-[16px] cursor-pointer items-center justify-center rounded-(--radius-check) border border-brand/50 bg-surface text-brand hover:bg-brand-tint"
              :style="{
                left: `${outOf(node).x - 8}px`,
                top: `${outOf(node).y - 8}px`,
              }"
              :aria-label="`Add worker after ${node.task?.name ?? 'the inputs'}`"
              v-tooltip="
                node.groups.length ? 'Add worker after, in a new group' : 'Add worker after'
              "
              @click.stop="emit('add', { after: node.task?.id ?? null }, anchorOf($event))"
            >
              <Plus :size="11" :stroke-width="2" />
            </button>
          </template>

          <!-- a stackable group: stack or show its tasks, from the box's corner -->
          <button
            v-for="toggle in toggles"
            :key="toggle.key"
            type="button"
            class="absolute flex size-[16px] cursor-pointer items-center justify-center rounded-(--radius-check) border border-border-strong bg-surface text-ink-muted hover:bg-sunken hover:text-ink"
            :style="{ left: `${toggle.left}px`, top: `${toggle.top}px` }"
            :aria-label="
              toggle.open ? 'Stack the tasks in this group' : 'Show all tasks in this group'
            "
            :aria-expanded="toggle.open"
            v-tooltip="
              toggle.open ? 'Stack the tasks in this group' : 'Show all tasks in this group'
            "
            @click.stop="toggle.open ? closeStack(toggle.groupId) : openStack(toggle.groupId)"
          >
            <component
              :is="toggle.open ? ChevronsDownUp : ChevronsUpDown"
              :size="11"
              :stroke-width="2"
            />
          </button>

          <!-- tasks picked with ⌘/⇧-click: split them into a group of their own -->
          <div
            v-if="splitOffer"
            class="absolute z-10 flex items-center gap-[8px] rounded-(--radius-card) border border-border-strong bg-surface px-[8px] py-[6px] text-[11px] whitespace-nowrap"
            :style="{ left: `${splitOffer.left}px`, top: `${splitOffer.top}px` }"
            role="group"
            aria-label="Picked tasks"
            @click.stop
          >
            <span class="tabular text-ink-secondary"
              >{{ count(splitOffer.count, 'task') }} selected</span
            >
            <span v-if="splitOffer.whole" class="text-ink-muted"
              >— the whole group; leave one out</span
            >
            <Button
              v-else
              size="row"
              tooltip="Move them into a new group of their own: they still run on the same input"
              @click="split"
            >
              Split into new group
            </Button>
          </div>

          <!-- groups picked with ⌘/⇧-click on their boxes: merge them into one -->
          <div
            v-if="mergeOffer"
            class="absolute z-10 flex w-max max-w-[640px] items-center gap-[8px] rounded-(--radius-card) border px-[8px] py-[6px] text-[11px]"
            :class="
              mergeOffer.problem
                ? 'border-danger/60 bg-danger-tint text-danger'
                : 'border-border-strong bg-surface'
            "
            :style="{ left: `${mergeOffer.left}px`, top: `${mergeOffer.top}px` }"
            role="group"
            aria-label="Picked groups"
            @click.stop
          >
            <span
              v-if="!mergeOffer.problem"
              class="tabular shrink-0 whitespace-nowrap text-ink-secondary"
            >
              {{ count(mergeOffer.count, 'group') }} selected
            </span>
            <!-- Refused: only why, so there is nothing to click that would not work. -->
            <span v-if="mergeOffer.problem" class="min-w-0 text-danger">{{
              mergeOffer.problem
            }}</span>
            <Button
              v-else
              size="row"
              class="shrink-0 whitespace-nowrap"
              tooltip="Merge them into the upper group: they still run on the same input"
              @click="merge"
            >
              Merge groups
            </Button>
          </div>

          <!-- one more in a group: shown while one of its tasks is hovered or selected -->
          <template v-if="editable">
            <button
              v-for="beside in besides"
              :key="beside.key"
              type="button"
              class="absolute flex size-[16px] cursor-pointer items-center justify-center rounded-(--radius-check) border border-brand/50 bg-surface text-brand transition-opacity duration-120 hover:bg-brand-tint focus-visible:opacity-100"
              :class="
                beside.ids.includes(hovered ?? '') || beside.ids.includes(selectedId ?? '')
                  ? 'opacity-100'
                  : 'opacity-0'
              "
              :style="{ left: `${beside.left}px`, top: `${beside.top}px` }"
              :aria-label="`Add worker beside ${beside.after.name}`"
              v-tooltip="{
                text: 'Add worker beside',
                detail: 'In parallel, on the same input',
              }"
              @pointerenter="hovered = beside.after.id"
              @pointerleave="hovered = null"
              @click.stop="emit('add', { beside: beside.after.id }, anchorOf($event))"
            >
              <Plus :size="11" :stroke-width="2" />
            </button>
          </template>

          <!-- a draft's "after all": adds a worker that waits for every parallel line -->
          <button
            v-for="ghost in ghosts"
            :key="ghost.key"
            type="button"
            class="absolute flex cursor-pointer items-center justify-center gap-[6px] rounded-(--radius-card) border border-dashed border-border-strong bg-surface/70 text-[11px] text-ink-muted hover:border-brand hover:bg-brand-tint hover:text-brand"
            :style="{
              left: `${ghost.left}px`,
              top: `${ghost.top}px`,
              width: `${NODE_W}px`,
              height: `${NODE_H}px`,
            }"
            :aria-label="`Add worker after all ${ghost.count} ${ghost.what}`"
            v-tooltip="{
              text: 'Add worker after all of them',
              detail: 'Runs once they have finished, on all their outputs',
            }"
            @click.stop="emit('add', ghost.at, anchorOf($event))"
          >
            <Plus :size="13" :stroke-width="1.5" class="shrink-0" />
            after all {{ ghost.count }}
          </button>
        </div>
      </div>
    </div>

    <!-- zoom -->
    <div
      class="absolute right-2 bottom-2 flex items-center gap-0.5 rounded-(--radius-control) border border-border bg-surface p-0.5"
      role="group"
      aria-label="Zoom"
    >
      <button
        type="button"
        class="flex size-5 cursor-pointer items-center justify-center rounded-(--radius-check) text-ink-muted hover:bg-sunken hover:text-ink disabled:opacity-40"
        :disabled="scale <= MIN"
        aria-label="Zoom out"
        v-tooltip="'Zoom out'"
        @click="zoom(-0.1)"
      >
        <Minus :size="12" :stroke-width="1.5" />
      </button>
      <button
        type="button"
        class="tabular w-10 cursor-pointer text-center text-badge text-ink-secondary hover:text-ink"
        aria-label="Reset zoom to 100%"
        v-tooltip="'Reset to 100%'"
        @click="scale = 1"
      >
        {{ Math.round(scale * 100) }}%
      </button>
      <button
        type="button"
        class="flex size-5 cursor-pointer items-center justify-center rounded-(--radius-check) text-ink-muted hover:bg-sunken hover:text-ink disabled:opacity-40"
        :disabled="scale >= MAX"
        aria-label="Zoom in"
        v-tooltip="'Zoom in'"
        @click="zoom(0.1)"
      >
        <Plus :size="12" :stroke-width="1.5" />
      </button>
      <span class="mx-0.5 h-3.5 w-px bg-border" aria-hidden="true" />
      <button
        type="button"
        class="flex size-5 cursor-pointer items-center justify-center rounded-(--radius-check) text-ink-muted hover:bg-sunken hover:text-ink"
        aria-label="Fit to view"
        v-tooltip="'Fit to view'"
        @click="fit"
      >
        <Maximize :size="12" :stroke-width="1.5" />
      </button>
    </div>
  </div>
</template>

<style scoped>
/* Marching ants on the edge into a running task. Stills under reduced motion
   with everything else, through the global rule in main.css. */
.edge-flow {
  stroke-dasharray: 4 4;
  animation: flow 0.8s linear infinite;
}
@keyframes flow {
  to {
    stroke-dashoffset: -8;
  }
}
</style>
