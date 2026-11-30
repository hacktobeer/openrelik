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
import { computed, nextTick, onMounted, onUnmounted, ref, shallowRef, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import FolderPager from '@/components/folders/FolderPager.vue'
import FolderStatusBar from '@/components/folders/FolderStatusBar.vue'
import FolderTable, { type SortKey } from '@/components/folders/FolderTable.vue'
import FolderToolbar from '@/components/folders/FolderToolbar.vue'
import CaseRefPopover from '@/components/folders/CaseRefPopover.vue'
import ItemMenu from '@/components/folders/ItemMenu.vue'
import PanelResizeHandle from '@/components/base/PanelResizeHandle.vue'
import LoadState from '@/components/base/LoadState.vue'
import SlidePane from '@/components/base/SlidePane.vue'
import TaskInspector from '@/components/workflow/TaskInspector.vue'
import WorkflowPanel from '@/components/workflow/WorkflowPanel.vue'
import { useRowSelection } from '@/composables/useRowSelection'
import { lastRun, openAddToWorkflow, openRun, runError, type Anchor } from '@/composables/useRun'
import { awaitsOutputs, bytesOf, isEmptyFile, itemKey, typeOf } from '@/utils/item'
import { useItemsStore } from '@/stores/items'
import type { Item } from '@/types/item'
import { useRootPagesStore } from '@/stores/rootPages'
import { openShareDialog } from '@/composables/useShareDialog'
import { openWorkflowDialog } from '@/composables/useWorkflowDialog'
import { useAutoRefresh } from '@/composables/useAutoRefresh'
import { useDelayedFlag } from '@/composables/useDelayedFlag'
import { useFolderActions } from '@/composables/useFolderActions'
import { useFolderLoader } from '@/composables/useFolderLoader'
import { useItemActions } from '@/composables/useItemActions'
import { usePanelWidth } from '@/composables/usePanelWidth'
import { roleOf, useFolderPermissions } from '@/composables/useFolderPermissions'
import { flashTooltip } from '@/composables/useTooltip'
import { useFolderPrefetch } from '@/composables/useFolderPrefetch'
import { useDropZone } from '@/composables/useDropZone'
import { useUploadPanel } from '@/composables/useUploadPanel'
import { useUploadQueue } from '@/composables/useUploadQueue'
import { useRootPager } from '@/composables/useRootPager'
import { useWorkflowLoader } from '@/composables/useWorkflowLoader'
import {
  discardWorkflow,
  followWorkflow,
  loadWorkflow as ensureWorkflow,
  workflowActivity,
  type AddAt,
} from '@/composables/useWorkflow'
import { everyTask, findTask, isActive } from '@/utils/workflow'
import { useWorkflowsStore } from '@/stores/workflows'
import type { Task } from '@/types/workflow'
import { useModalStore } from '@/stores/modals'
import { useSettingsStore } from '@/stores/settings'
import { isTyping } from '@/utils/keyboard'

/**
 * The explorer: what is here, under a path bar that doubles as the prompt for
 * moving. What can be done to rows is on the rows (their menu) and, for a
 * selection, in the toolbar. A workflow folder adds its chart, and the task
 * picked in it opens in a side panel.
 */
const props = defineProps<{ id?: string }>()
const route = useRoute()
const router = useRouter()
const modalStore = useModalStore()
const itemsStore = useItemsStore()
const settingsStore = useSettingsStore()
const rootPagesStore = useRootPagesStore()
const workflowsStore = useWorkflowsStore()

const atRoot = computed(() => props.id === undefined)
/** The folder id from the route, or undefined at the root or for a malformed id. */
const folderId = computed(() =>
  props.id !== undefined && /^\d+$/.test(props.id) ? Number(props.id) : undefined,
)
const folder = computed(() =>
  folderId.value !== undefined ? itemsStore.findFolder(folderId.value) : undefined,
)
const crumbs = computed(() => (folder.value ? itemsStore.pathTo(folder.value) : []))

const filter = ref('')
const toolbar = ref<InstanceType<typeof FolderToolbar> | null>(null)
const table = ref<InstanceType<typeof FolderTable> | null>(null)
/** The task panel's width: dragged by its left edge, remembered, as on the file page. */
const inspectorPanel = usePanelWidth('openrelik.folder.inspectorWidth', { initial: 256, min: 220 })

/** Newest first, so what was just made (a folder, a workflow, an upload) is on top. */
const defaultSort = (): { key: SortKey; dir: 1 | -1 } =>
  atRoot.value ? { key: 'modified', dir: -1 } : { key: 'created', dir: -1 }
const sort = ref(defaultSort())
const { load, listingState, folderState } = useFolderLoader()
const prefetch = useFolderPrefetch()
/** The top level is paginated on the server; the page is in the URL. */
const pager = useRootPager(() => atRoot.value)
const uploads = useUploadQueue()
const uploadPanel = useUploadPanel()
const rootRef = computed(() => ({ page: pager.page.value, size: pager.size.value }))
const {
  error: actionError,
  clearError,
  pendingIn,
  savingIds,
  deletingKeys,
  confirmDeleteItems,
  mayRename,
  createFolder,
  renameFolder,
} = useFolderActions()

/** Load state of what the table lists: a top-level page or this folder's subfolders. */
const listing = computed(() =>
  atRoot.value ? listingState(undefined, rootRef.value) : listingState(folderId.value),
)
/** Either request answered "no such folder" (or the id is malformed). */
const notFound = computed(() => {
  if (atRoot.value || folder.value) return false
  if (folderId.value === undefined) return true
  return [folderState(folderId.value), listing.value].some((state) => state.errorStatus === 404)
})
/** The folder itself is still unknown (direct link): the path shows a placeholder. */
const pathPending = computed(() => !atRoot.value && !folder.value && !notFound.value)

watch(atRoot, () => {
  sort.value = defaultSort()
})

// New folders land first on page 1, so their placeholders only show there.
const pendingHere = computed(() =>
  atRoot.value && pager.page.value > 1 ? [] : pendingIn(folderId.value ?? null),
)

/** Files on their way into the folder on screen, shown above its rows. */
const uploadsHere = computed(() =>
  folderId.value === undefined ? [] : uploads.uploadsIn(folderId.value),
)
/** Why a drop was (partly) refused; cleared by the next drop or navigation. */
const dropRefusal = ref<string | null>(null)

/** An empty workflow folder takes no uploads and no new folders (`awaitsOutputs`). */
const awaitingOutputs = computed(
  () =>
    !!folder.value && awaitsOutputs(folder.value, itemsStore.childrenOf(folder.value.id).length),
)
const uploadBlocked = computed(() =>
  awaitingOutputs.value ? 'Uploads are off until the workflow has produced its outputs' : null,
)
const newFolderBlocked = computed(() =>
  awaitingOutputs.value ? 'New folders are off until the workflow has produced its outputs' : null,
)

/** Queues files for this folder; at the root there is no folder to put them in. */
function uploadFiles(files: File[]) {
  if (folderId.value === undefined) {
    dropRefusal.value = 'Files are uploaded into a folder — open one first.'
    return
  }
  if (uploadBlocked.value) {
    dropRefusal.value = `${uploadBlocked.value}.`
    return
  }
  uploads.enqueue(folderId.value, files)
}

/** The Upload button and `u`: a fresh pick clears what the last drop said. */
function pickedFiles(files: File[]) {
  dropRefusal.value = null
  uploadFiles(files)
}

/**
 * Dropped folders are recreated here and their files uploaded into them, so a
 * case folder can be dropped whole — at the top level too, where only loose
 * files have nowhere to go.
 */
const { isOver: isDropTarget, handlers: dropHandlers } = useDropZone(({ entries, files }) => {
  dropRefusal.value = null
  if (uploadBlocked.value) {
    dropRefusal.value = `${uploadBlocked.value}.`
    return
  }
  if (entries.length) {
    uploads.enqueueDrop(folderId.value ?? null, entries)
    return
  }
  // A browser that hands out no entries: plain files only.
  if (files.length) uploadFiles(files)
})

/** Loads what is on screen: a top-level page, or a folder and its subfolders. */
function loadHere(options: { force?: boolean; revalidate?: boolean } = {}) {
  if (atRoot.value) load(undefined, { ...rootRef.value, ...options })
  else if (folderId.value !== undefined) load(folderId.value, options)
}

// Load whatever the route points at. What was seen before shows at once, and
// the listing is always fetched again behind it: files land in folders
// without the app knowing (a task's outputs, another user's upload).
watch(
  () => (atRoot.value ? pager.key.value : `folder:${props.id}`),
  () => {
    clearError()
    dropRefusal.value = null
    loadHere({ revalidate: true })
    // After load(): a prefetch of the folder being opened is already joined by
    // the load, so cancelling only drops the ones for folders left behind.
    prefetch.cancel()
  },
  { immediate: true },
)

/** Refetch what is on screen, fresh or not (Shift+R, Retry). */
function refresh() {
  loadHere({ force: true })
  loadWorkflow(true)
}

// Coming back to the tab or the network: refresh what is stale or failed.
useAutoRefresh(({ force }) => loadHere({ force }))

// Rows: the current top-level page in the server's order (newest created
// first; it cannot be re-sorted across pages), or a folder's contents sorted here.
const listed = computed(() => {
  if (!atRoot.value && !folder.value) return []
  const needle = filter.value.trim().toLowerCase()
  if (atRoot.value) {
    return rootPagesStore
      .rootPageItems(pager.key.value)
      .filter((item) => !needle || item.name.toLowerCase().includes(needle))
  }
  const { key, dir } = sort.value
  const by: Record<SortKey, (a: Item, b: Item) => number> = {
    name: (a, b) => a.name.localeCompare(b.name),
    size: (a, b) =>
      a.kind === 'file' && b.kind === 'file'
        ? bytesOf(a) - bytesOf(b)
        : a.name.localeCompare(b.name),
    type: (a, b) => typeOf(a).localeCompare(typeOf(b)),
    owner: (a, b) => a.owner.localeCompare(b.owner) || a.name.localeCompare(b.name),
    modified: (a, b) => a.modified.localeCompare(b.modified),
    created: (a, b) =>
      (a.created ?? a.modified).localeCompare(b.created ?? b.modified) ||
      a.name.localeCompare(b.name),
  }
  return itemsStore
    .childrenOf(folder.value!.id)
    .filter((item) => !needle || item.name.toLowerCase().includes(needle))
    .sort((a, b) => (a.kind === b.kind ? 0 : a.kind === 'folder' ? -1 : 1) || by[key](a, b) * dir)
})

/**
 * Empty files folded away, unless the operator shows them or they are all
 * there is: a folder of nothing but empty files still lists them.
 */
const hiddenEmpty = computed(() => {
  if (settingsStore.settings.explorer.showEmptyFiles) return 0
  const empty = listed.value.filter(isEmptyFile).length
  return empty < listed.value.length ? empty : 0
})
const rows = computed(() =>
  hiddenEmpty.value ? listed.value.filter((row) => !isEmptyFile(row)) : listed.value,
)

// In-row "creating…"/"saving…" wait a moment, so fast saves never flash one.
// Loading and refreshing are shown by LoadState and the app-wide status bar.
const showPending = useDelayedFlag(
  () =>
    pendingHere.value.length > 0 ||
    savingIds.size > 0 ||
    deletingKeys.size > 0 ||
    uploadsHere.value.length > 0,
)

const totals = computed(() => ({
  dirs: rows.value.filter((row) => row.kind === 'folder').length,
  files: rows.value.filter((row) => row.kind === 'file').length,
  bytes: rows.value.reduce((sum, row) => sum + bytesOf(row), 0),
}))

function sortBy(key: SortKey) {
  sort.value =
    sort.value.key === key ? { key, dir: sort.value.dir === 1 ? -1 : 1 } : { key, dir: 1 }
}

// --- selection & cursor ---
const {
  cursor,
  selected,
  selectedBytes,
  allSelected,
  pick: rawPick,
  toggle,
  toggleAll,
  extendTo,
  dropAnchor,
  clearSelection,
} = useRowSelection(rows, itemKey, bytesOf)

const selectedItems = computed(() => rows.value.filter((row) => selected.value.has(itemKey(row))))

/** Shows or folds the empty files; the cursor stays on its row, and nothing hidden stays selected. */
function toggleEmptyFiles() {
  const row = rows.value[cursor.value]
  const here = row && itemKey(row)
  const explorer = settingsStore.settings.explorer
  explorer.showEmptyFiles = !explorer.showEmptyFiles
  if (!explorer.showEmptyFiles) {
    const kept = new Set(rows.value.map(itemKey))
    selected.value = new Set([...selected.value].filter((key) => kept.has(key)))
  }
  const at = rows.value.findIndex((candidate) => itemKey(candidate) === here)
  if (at >= 0) cursor.value = at
  else cursor.value = Math.min(cursor.value, Math.max(0, rows.value.length - 1))
}

// --- actions: the selection's in the toolbar, a row's in its menu ---

/** The row whose menu is open, and where. */
const menu = ref<{ item: Item; x: number; y: number } | null>(null)
/** The top-level folder whose case is being set, and where its sheet opens. */
const caseSheet = ref<{ item: Item; x: number; y: number } | null>(null)

/**
 * Roles for whatever an action may touch next: the selection, the open menu's
 * row and the cursor row (so its menu opens complete). A folder is judged by
 * its own role, a file by the folder it is in.
 */
useFolderPermissions(() => {
  const items = [...selectedItems.value, menu.value?.item, rows.value[cursor.value]]
  return [
    ...new Set(
      items
        .map((item) => (item?.kind === 'folder' ? item.id : item?.parent))
        .filter((id): id is number => id !== null && id !== undefined),
    ),
  ]
})

const { actionsFor } = useItemActions({
  folder: () => folder.value,
  open,
  rename: startRenameItem,
  remove: deleteItems,
  editCase: (item) => {
    const at = menu.value ?? { x: 200, y: 120 }
    caseSheet.value = { item, x: at.x, y: at.y }
  },
  copyId: (item) => {
    navigator.clipboard?.writeText(String(item.id)).then(
      () => {
        const button = table.value?.menuButton(item)
        if (button) flashTooltip(button, `Copied id ${item.id}`)
      },
      () => {},
    )
  },
})

const selectionActions = computed(() => actionsFor(selectedItems.value))
const menuActions = computed(() => (menu.value ? actionsFor([menu.value.item]) : []))
/** The menu's row is judged by a role not loaded yet: some actions are still to come. */
const menuPending = computed(() => {
  const item = menu.value?.item
  const roleId = item?.kind === 'folder' ? item.id : item?.parent
  return roleId !== null && roleId !== undefined && roleOf(roleId) === undefined
})

/** Opens a row's menu; asked again for the row whose menu is open (its `⋯`), closes it. */
function openMenu(item: Item, at: { x: number; y: number }) {
  menu.value = menu.value && itemKey(menu.value.item) === itemKey(item) ? null : { item, ...at }
}

// --- workflow & tasks ---
// The folder's workflow loads alongside its listing, and polls while it runs.
const { workflow, state: workflowState, load: loadWorkflow } = useWorkflowLoader(() => folder.value)
/** By id: polling replaces the tasks, and the inspector follows the new ones. */
const taskId = ref<string | null>(null)
const task = computed(() =>
  workflow.value && taskId.value ? (findTask(workflow.value, taskId.value) ?? null) : null,
)
watch(cursor, () => {
  taskId.value = null
  producerDismissed.value = false
})

/**
 * A workflow folder holds what its tasks produce, so an empty one does not
 * invite uploads: it says where the outputs will come from.
 */
const emptyNote = computed(() => {
  if (folder.value?.workflowId === undefined) return undefined
  return workflow.value?.draft === false
    ? 'No outputs yet.'
    : 'Outputs land here once the workflow runs.'
})

/** A folder row under the cursor or mouse is likely opened next: load its subfolders ahead. */
function prefetchRow(item: Item | null | undefined) {
  prefetch.schedule(item?.kind === 'folder' ? item.id : null)
}
watch(() => rows.value[cursor.value], prefetchRow)

/**
 * A workflow folder's icon in the listing shows how its workflow is doing,
 * so the listed workflows are loaded behind the listing (fresh ones cost no
 * request), and running ones are followed until they finish. Leaving the
 * folder cancels what is still loading.
 */
let listedWorkflows: AbortController | undefined
watch(
  [
    folderId,
    () =>
      rows.value
        .filter((row) => row.workflowId !== undefined)
        .map((row) => row.id)
        .join(),
  ],
  ([here], [before]) => {
    if (here !== before || !listedWorkflows) {
      listedWorkflows?.abort()
      listedWorkflows = new AbortController()
    }
    const { signal } = listedWorkflows
    for (const row of rows.value) {
      if (row.workflowId === undefined) continue
      ensureWorkflow(row.id, row.workflowId, { signal })
        .then(() => {
          const workflow = workflowsStore.workflowOf(row.id)
          if (workflow && isActive(workflow)) followWorkflow(row.id)
        })
        .catch(() => {})
    }
  },
  { immediate: true },
)
onUnmounted(() => listedWorkflows?.abort())

const produced = computed(() => new Set(task.value?.outputs ?? []))
const tracing = computed(() => produced.value.size > 0)

const producer = computed(() => {
  const row = rows.value[cursor.value]
  if (task.value || !workflow.value || row?.kind !== 'file') return undefined
  return everyTask(workflow.value).find((t) => t.outputs.includes(row.id))
})

/**
 * The producer lit in the workflow chart. A click on the chart's empty space
 * puts it out, like a selection, until the cursor moves to another row; the
 * inspector and status bar still say which task made the file.
 */
const producerDismissed = ref(false)
const litProducerId = computed(() =>
  producerDismissed.value ? null : (producer.value?.id ?? null),
)

/** A task picked in the chart, or none: a click on empty space also puts out the lit producer. */
const shownTask = shallowRef<Task | null>(null)
watch(
  task,
  (current) => {
    if (current) shownTask.value = current
  },
  { immediate: true },
)
watch(
  () => workflow.value?.id,
  () => {
    shownTask.value = task.value ?? null
  },
)

function selectTask(picked: Task | null) {
  taskId.value = picked?.id ?? null
  if (!picked) producerDismissed.value = true
}

function pick(index: number) {
  rawPick(index)
  taskId.value = null
}

function onRowClick(event: MouseEvent, index: number) {
  if (event.shiftKey) extendTo(index)
  else pick(index)
}

/** The cursor on the ".." row, back up to the parent. */
const UP = -1
const isWorkflowFolder = computed(() => folder.value?.workflowId !== undefined)
let cursorPlacedIn: string | undefined
let focusHandledFor: string | undefined

// A new location — another folder, or another top-level page: selection,
// filter, popovers, inline editors and task belong to the old one. Coming back
// up, the cursor lands on the folder just left.
watch([() => props.id, () => (atRoot.value ? pager.page.value : 0)], (_, [previous]) => {
  clearSelection()
  filter.value = ''
  taskId.value = null
  menu.value = null
  caseSheet.value = null
  table.value?.cancelCreateFolder()
  table.value?.cancelRename()
  cursorPlacedIn = undefined
  focusHandledFor = undefined
  const from = rows.value.findIndex((row) => row.kind === 'folder' && String(row.id) === previous)
  cursor.value = Math.max(0, from)
})

/**
 * A workflow folder opens with the cursor on "..", not on its first file:
 * a file under the cursor lights the task that made it, and a chart that
 * greets you with one task glowing reads as a selection nobody made. Once
 * per visit, and not over a cursor placed on purpose (a `focus` link, or the
 * subfolder just left).
 */
watch(
  [() => props.id, isWorkflowFolder],
  ([id, workflowFolder]) => {
    if (!workflowFolder || cursorPlacedIn === id) return
    cursorPlacedIn = id
    if (route.query.focus) return
    const row = rows.value[cursor.value]
    if (!row || row.kind === 'file') cursor.value = UP
  },
  { immediate: true },
)

// Only a file page links back here with a focus: the id is a file's.
// Applied once per visit as soon as the rows load (including cold links and reused views).
watch(
  [() => props.id, () => route.query.focus, rows, () => listing.value.status],
  ([id, focusParam, list, status]) => {
    if (typeof focusParam !== 'string' || !focusParam) return
    const visitKey = `${id ?? ''}:${focusParam}`
    if (focusHandledFor === visitKey) return
    const idx = list.findIndex((row) => row.kind === 'file' && String(row.id) === focusParam)
    if (idx >= 0) {
      cursor.value = idx
      focusHandledFor = visitKey
    } else if (status === 'success') {
      focusHandledFor = visitKey
    }
  },
  { immediate: true },
)

// --- runs ---
const runFiles = () => {
  const chosen = rows.value.filter((row) => row.kind === 'file' && selected.value.has(itemKey(row)))
  const here = rows.value[cursor.value]
  return chosen.length ? chosen : here?.kind === 'file' ? [here] : []
}

function runPicker() {
  if (folder.value) openRun(runFiles(), folder.value.id)
}

const workflowEditable = computed(
  () => !!workflow.value?.draft && !workflowActivity(workflow.value.id).running,
)

/** The inspector's add buttons: the picker, for this folder's draft. */
function openAdd(at: AddAt, anchor?: Anchor) {
  if (workflow.value && workflowEditable.value) openAddToWorkflow(workflow.value, at, anchor)
}

const runNotice = computed(() =>
  lastRun.value && lastRun.value.parentId === folder.value?.id ? lastRun.value : null,
)

// --- navigation ---
const parentPath = computed(() => {
  const parent = folder.value?.parent
  if (parent !== null && parent !== undefined) return `/folder/${parent}`
  // Up from a top-level folder: back to the page that lists it.
  const page = folder.value
    ? rootPagesStore.rootPageOf(folder.value.id, pager.size.value)
    : undefined
  return page && page > 1 ? `/?page=${page}` : '/'
})
const parentName = computed(() => {
  const parent = folder.value?.parent
  return parent === null || parent === undefined ? '/' : (itemsStore.findFolder(parent)?.name ?? '')
})

function goUp() {
  if (!atRoot.value) router.push(parentPath.value)
}

function open(item: Item | undefined) {
  if (!item) return
  router.push(
    item.kind === 'folder' ? `/folder/${item.id}` : `/folder/${item.parent}/file/${item.id}`,
  )
}

async function startCreateFolder() {
  if (!atRoot.value && !folder.value) return
  // `n` comes here too, past the toolbar's disabled button: say why, like a refused drop.
  if (newFolderBlocked.value) {
    dropRefusal.value = `${newFolderBlocked.value}.`
    return
  }
  // A new top-level folder is the newest: create it on page 1, where it will stay.
  if (atRoot.value && pager.page.value > 1) {
    await pager.goTo(1)
    await nextTick()
  }
  filter.value = ''
  table.value?.startCreateFolder()
}

async function handleCreateFolder(name: string) {
  if (!atRoot.value && folderId.value === undefined) return
  const parentId = atRoot.value ? null : folderId.value!
  const created = await createFolder(parentId, name)
  if (!created) return
  await nextTick()
  const idx = rows.value.findIndex((r) => itemKey(r) === itemKey(created))
  if (idx >= 0) cursor.value = idx
}

/** F2: the row under the cursor. The folder you are in is renamed from its parent. */
function startRenameCurrent() {
  const item = rows.value[cursor.value]
  if (item) table.value?.startRename(item)
}

/**
 * Asks for confirmation, then deletes folders with everything in them. Rows
 * stay dimmed until the server confirms. If the folder on screen is deleted,
 * the view moves up to its parent. Stale selections are dropped.
 */
async function deleteItems(items: Item[]) {
  const current = folder.value
  const upTo = parentPath.value
  const deleted = await confirmDeleteItems(items)
  if (!deleted.length) return

  const gone = new Set(deleted.map(itemKey))
  selected.value = new Set([...selected.value].filter((key) => !gone.has(key)))
  if (current && folderId.value === current.id && gone.has(itemKey(current))) router.push(upTo)
}

/** Discards the draft workflow this folder holds, with the folder, and moves up. */
async function discard() {
  const current = folder.value
  const upTo = parentPath.value
  if (current && (await discardWorkflow(current.id)) && folderId.value === current.id) {
    router.push(upTo)
  }
}

/** Delete / ⌘⌫: the selection, or the highlighted row. */
function deleteCurrent() {
  const row = rows.value[cursor.value]
  deleteItems(selectedItems.value.length ? selectedItems.value : row ? [row] : [])
}

function startRenameItem(item: Item) {
  const idx = rows.value.findIndex((r) => itemKey(r) === itemKey(item))
  if (idx >= 0) cursor.value = idx
  table.value?.startRename(item)
}

function handleRename(item: Item, name: string) {
  // Files are not loaded from the server yet, so they are still renamed locally.
  if (item.kind === 'file') itemsStore.renameItem(item, name)
  // Its workflow, if it holds one, takes the name too.
  else renameFolder(item.id, name)
}

// --- keyboard navigation ---
const KEYS: Record<string, () => void> = {
  // The keyboard's menu key: the cursor row's menu, at its button.
  ContextMenu: () => table.value?.openMenuFor(cursor.value),
  ArrowDown: () => {
    if (rows.value.length) cursor.value = Math.min(rows.value.length - 1, cursor.value + 1)
  },
  ArrowUp: () => (cursor.value = Math.max(atRoot.value ? 0 : UP, cursor.value - 1)),
  Home: () => (cursor.value = 0),
  End: () => (cursor.value = Math.max(0, rows.value.length - 1)),
  Enter: () => (cursor.value === UP ? goUp() : open(rows.value[cursor.value])),
  ArrowRight: () => (cursor.value === UP ? goUp() : open(rows.value[cursor.value])),
  ' ': () => {
    const row = rows.value[cursor.value]
    if (row) toggle(itemKey(row))
  },
  '/': () => table.value?.focusFilter(),
  n: startCreateFolder,
  r: runPicker,
  s: () => {
    const row = rows.value[cursor.value]
    if (row?.kind === 'folder') {
      openShareDialog(row)
    } else if (folder.value) {
      openShareDialog(folder.value)
    }
  },
  w: () => {
    const files = runFiles()
    if (folder.value && files.length) openWorkflowDialog(files, folder.value.id)
  },
  F2: startRenameCurrent,
  e: startRenameCurrent,
  u: () => toolbar?.value?.pickFiles(),
  PageDown: () => atRoot.value && pager.next(),
  PageUp: () => atRoot.value && pager.prev(),
  Delete: deleteCurrent,
  // Backspace deletes too: no browser navigates back on it any more, and the
  // confirmation catches a stray press.
  Backspace: deleteCurrent,
  R: refresh,
  Escape: () => {
    if (table.value?.isCreating) {
      table.value.cancelCreateFolder()
      return
    }
    if (table.value?.renamingKey) {
      table.value.cancelRename()
      return
    }
    if (caseSheet.value) {
      caseSheet.value = null
      return
    }
    if (menu.value) {
      menu.value = null
      return
    }
    if (taskId.value) {
      taskId.value = null
    } else {
      clearSelection()
    }
  },
}
/** Keys that move the cursor through the listing. */
const MOVES = new Set(['ArrowDown', 'ArrowUp', 'Home', 'End'])
KEYS.j = KEYS.ArrowDown!
KEYS.k = KEYS.ArrowUp!
KEYS.l = KEYS.Enter!

/** Blurs the path prompt if it currently has the caret. */
function leavePrompt() {
  const focused = document.activeElement
  if (focused instanceof HTMLElement && 'prompt' in focused.dataset) focused.blur()
}

function onKey(event: KeyboardEvent) {
  // If a modal dialog is currently open, let it handle its own input. A key it
  // already handled (the Esc that just closed it) must not act here as well.
  if (modalStore.hasActiveModal || event.defaultPrevented) return

  if (caseSheet.value || menu.value) {
    if (event.key === 'Escape') {
      if (caseSheet.value) caseSheet.value = null
      else menu.value = null
      event.preventDefault()
    }
    return
  }

  if (isTyping(event)) {
    if (event.target === table.value?.filterInput) {
      if (['Escape', 'Enter', 'ArrowDown'].includes(event.key)) {
        if (event.key === 'Escape') filter.value = ''
        table.value?.filterInput?.blur()
        event.preventDefault()
      }
    }
    return
  }

  if (event.altKey) return

  const control =
    event.target instanceof HTMLButtonElement || event.target instanceof HTMLAnchorElement
  if (control && (event.key === 'Enter' || event.key === ' ')) return

  if (event.metaKey || event.ctrlKey) {
    if (event.key === 'a') {
      toggleAll()
      event.preventDefault()
    } else if (event.key === 'Backspace') {
      // ⌘⌫, the Finder shortcut: Mac keyboards have no Delete key.
      deleteCurrent()
      event.preventDefault()
    } else if (event.key === 'Enter') {
      runPicker()
      event.preventDefault()
    }
    return
  }

  if (event.shiftKey && event.key === 'F10') {
    table.value?.openMenuFor(cursor.value)
    event.preventDefault()
    return
  }

  if (event.shiftKey) {
    const last = rows.value.length - 1
    const target: Record<string, number> = {
      ArrowDown: cursor.value + 1,
      J: cursor.value + 1,
      ArrowUp: cursor.value - 1,
      K: cursor.value - 1,
      Home: 0,
      End: last,
    }
    if (event.key in target) {
      // Selecting belongs to the listing: the prompt steps aside, so what is
      // typed next is a shortcut rather than text in a prompt nobody is using.
      leavePrompt()
      extendTo(target[event.key]!)
      event.preventDefault()
      return
    }
  }

  const action = KEYS[event.key]
  if (!action) return
  // Moving the cursor means working in the listing: the prompt steps aside,
  // as it does for selecting, so the next key is a shortcut, not text.
  if (MOVES.has(event.key)) leavePrompt()
  dropAnchor()
  action()
  event.preventDefault()
}

onMounted(() => {
  window.addEventListener('keydown', onKey)
})
onUnmounted(() => window.removeEventListener('keydown', onKey))
</script>

<template>
  <div v-if="notFound" class="h-full bg-surface px-4 py-6 text-ink-muted">
    No folder {{ id }}. <RouterLink to="/" class="text-brand hover:underline">Back home</RouterLink>
  </div>

  <section
    v-else
    class="explorer flex h-full min-h-[28rem] flex-col overflow-hidden bg-surface text-dense"
  >
    <!-- toolbar -->
    <FolderToolbar
      ref="toolbar"
      :crumbs="crumbs"
      :path-pending="pathPending"
      :at-root="atRoot"
      :selected-count="selectedItems.length"
      :selection-actions="selectionActions"
      :upload-blocked="uploadBlocked"
      :new-folder-blocked="newFolderBlocked"
      :may-rename="mayRename"
      @rename="renameFolder"
      @new-folder="startCreateFolder"
      @upload-files="pickedFiles"
      @clear-selection="clearSelection"
    />

    <!-- panes -->
    <div class="flex min-h-0 flex-1">
      <!-- The list, with page controls under it when the top level spans multiple pages. -->
      <div class="flex min-h-0 min-w-0 flex-1 flex-col">
        <FolderTable
          ref="table"
          class="min-h-0"
          :rows="rows"
          :sort="sort"
          :sortable="!atRoot"
          :cursor="cursor"
          :selected="selected"
          :all-selected="allSelected"
          :at-root="atRoot"
          :has-task="!!task"
          :produced="produced"
          :tracing="tracing"
          :parent-path="parentPath"
          :parent-name="parentName"
          v-model:filter="filter"
          :listing="listing"
          :pending-folders="pendingHere"
          :saving-ids="savingIds"
          :deleting-keys="deletingKeys"
          :may-rename="mayRename"
          :show-pending="showPending"
          :action-error="actionError ?? runError ?? uploads.error.value ?? dropRefusal"
          :empty-note="emptyNote"
          :uploads="uploadsHere"
          :is-drop-target="isDropTarget"
          :menu-row-key="menu ? itemKey(menu.item) : null"
          :hidden-empty="hiddenEmpty"
          :empty-shown="settingsStore.settings.explorer.showEmptyFiles"
          v-on="dropHandlers"
          @menu="openMenu"
          @toggle-empty="toggleEmptyFiles"
          @sort="sortBy"
          @toggle-all="toggleAll"
          @toggle="toggle"
          @row-click="onRowClick"
          @open="open"
          @pick="pick"
          @go-up="goUp"
          @create-folder="handleCreateFolder"
          @rename="handleRename"
          @retry="refresh"
          @new-folder="startCreateFolder"
          @upload="toolbar?.pickFiles()"
          @hover="prefetchRow"
          @show-queue="uploadPanel.open()"
          @cancel-upload="uploads.cancel"
          @retry-upload="uploads.retry"
          @dismiss-upload="uploads.dismiss"
        >
          <template #workflow>
            <WorkflowPanel
              v-if="workflow"
              :workflow="workflow"
              :selected-id="taskId"
              :producer-id="litProducerId"
              @select="selectTask"
              @discard="discard"
              @copied="router.push(`/folder/${$event}`)"
            />
            <LoadState
              v-else-if="folder?.workflowId !== undefined"
              class="border-b border-border"
              :state="workflowState"
              noun="workflow"
              :has-content="false"
              @retry="loadWorkflow(true)"
            />
          </template>
        </FolderTable>
        <FolderPager
          v-if="atRoot && pager.lastPage.value > 1"
          :page="pager.page.value"
          :last-page="pager.lastPage.value"
          :from="pager.from.value"
          :to="pager.to.value"
          :total="pager.total.value"
          :has-prev="pager.hasPrev.value"
          :has-next="pager.hasNext.value"
          @prev="pager.prev"
          @next="pager.next"
        />
      </div>

      <!-- the task picked in the workflow chart: one width, dragged by its left edge -->
      <SlidePane v-if="workflow" :open="Boolean(task)" edge="right" class="shrink-0 max-xl:hidden">
        <div
          class="relative flex min-h-0 flex-col border-l border-border"
          :style="{ width: `${inspectorPanel.width.value}px` }"
        >
          <PanelResizeHandle :panel="inspectorPanel" label="Resize the task panel" />
          <TaskInspector
            v-if="shownTask"
            :task="shownTask"
            :folder-id="workflow.folderId"
            :editable="workflowEditable"
            class="min-h-0 flex-1"
            @close="taskId = null"
            @add="openAdd"
          />
        </div>
      </SlidePane>
    </div>

    <ItemMenu
      v-if="menu"
      :key="itemKey(menu.item)"
      :item="menu.item"
      :actions="menuActions"
      :pending="menuPending"
      :x="menu.x"
      :y="menu.y"
      @close="menu = null"
    />
    <CaseRefPopover
      v-if="caseSheet"
      :key="caseSheet.item.id"
      :item="caseSheet.item"
      :x="caseSheet.x"
      :y="caseSheet.y"
      @close="caseSheet = null"
    />

    <!-- status bar -->
    <FolderStatusBar
      :rows-count="rows.length"
      :dirs-count="totals.dirs"
      :files-count="totals.files"
      :bytes-count="totals.bytes"
      :hidden-empty-count="hiddenEmpty"
      :run-notice="runNotice"
      :producer="producer"
      :highlighted-row-name="rows[cursor]?.name"
      :task="task"
      :tracing="tracing"
      :produced-count="produced.size"
      :selected-count="selectedItems.length"
      :selected-bytes="selectedBytes"
    />
  </section>
</template>
