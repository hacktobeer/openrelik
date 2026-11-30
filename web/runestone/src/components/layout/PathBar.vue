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
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'

import PopoverSurface from '@/components/base/PopoverSurface.vue'
import { Pencil } from '@/components/icons'
import BrandLink from '@/components/layout/BrandLink.vue'
import PromptResults from '@/components/prompt/PromptResults.vue'
import { canRename, roleOf } from '@/composables/useFolderPermissions'
import { consumePendingPromptFocus, registerPrompt, usePrompt } from '@/composables/usePrompt'
import { useItemsStore } from '@/stores/items'
import type { Item } from '@/types/item'
import { useModalStore } from '@/stores/modals'
import { useRootPagesStore } from '@/stores/rootPages'
import { useSettingsStore } from '@/stores/settings'
import { isCommandModifier, promptPassesThrough } from '@/utils/keyboard'

/**
 * Where you are, as a shell prompt: `/CLI Test Folder/evidence > ▯`.
 *
 * The path stays a row of links — every folder name goes there, and every `/`
 * opens the list of folders inside the segment to its left, the one you came
 * through marked. After the `>` you can click or press `g` / `⌘K` to type:
 * typing searches every folder and finds a case by its reference, Tab
 * completes, Enter goes. Navigating to a folder from the prompt keeps it
 * focused with an empty line so you can keep walking with `cd`; arriving any
 * other way leaves the prompt unfocused so the workspace stays calm and
 * single-letter listing shortcuts work right away.
 */
const props = defineProps<{
  path: Item[]
  /** The path is not known yet (a folder opened by link is loading). */
  pending?: boolean
  /**
   * The folder you are in can be renamed from its name here; asked before the
   * name turns into a field. Left out where the last segment is not the page's
   * own folder (a file page, metrics).
   */
  mayRename?: (item: Item) => Promise<boolean>
}>()
const emit = defineEmits<{
  rename: [id: number, name: string]
}>()
const route = useRoute()

const itemsStore = useItemsStore()
const modalStore = useModalStore()
const rootPagesStore = useRootPagesStore()

// --- the prompt -----------------------------------------------------------------

const input = ref<HTMLInputElement | null>(null)
const focused = ref(false)
const { line, index, query, isRm, cwdPath, scopePath, results, serverSearch, go, handleKey } =
  usePrompt(() => {}, { keepFocusOnNavigate: true })

const dropdown = computed(() => focused.value && line.value.trim() !== '')

/**
 * While the prompt is focused with an empty line (for instance after walking
 * into a folder with `cd`), listing keys — move, range-select, open — still
 * pass straight through. Once something is typed, every key is the prompt's.
 *
 * Backspace is never passed on: it only ever edits the line, so one press too
 * many does nothing instead of leaving the folder. Going up is `cd ..`, or a
 * click on the path. Esc clears the line, then leaves the prompt — never the
 * page: on a file page the next Esc, the page's own, goes back to the folder.
 */
function onInputKey(event: KeyboardEvent) {
  if (promptPassesThrough(event, line.value)) return
  // Global command shortcuts (⌘,, ⌘K) must still reach the window handler.
  if (isCommandModifier(event) && (event.key === ',' || event.key.toLowerCase() === 'k')) return
  event.stopPropagation()
  if (handleKey(event)) return
  if (event.key === 'Escape') {
    // The first Esc clears the line; the second leaves the prompt.
    if (line.value) line.value = ''
    else input.value?.blur()
    event.preventDefault()
  }
}

const focusPrompt = () => input.value?.focus({ preventScroll: true })
let isUnmounted = false

/**
 * Only focus on arrival when the navigation came from the inline prompt (to
 * keep walking folders with `cd`). File pages keep their own keys, and modals
 * keep their focus.
 */
function applyPendingFocus() {
  if (!consumePendingPromptFocus(route.path)) return false
  if (route.name === 'file' || modalStore.hasActiveModal) return false
  focusPrompt()
  return true
}

let unregister = () => {}
onMounted(() => {
  unregister = registerPrompt(focusPrompt)
  applyPendingFocus()
})
// Keep focus across folder navigations initiated from the prompt; blur on
// navigations from elsewhere. Query-only changes (e.g. root paging) leave
// focus where the operator put it.
watch(
  () => route.path,
  async () => {
    await nextTick()
    if (isUnmounted) return
    if (!applyPendingFocus() && document.activeElement === input.value) {
      input.value?.blur()
    }
  },
)
onUnmounted(() => {
  isUnmounted = true
  unregister()
})

// --- renaming the folder you are in ---------------------------------------------

/** The current folder, when its name offers a rename: not where the role says no. */
const renamable = computed(() => {
  const last = props.path.at(-1)
  if (!props.mayRename || last?.kind !== 'folder') return undefined
  const role = roleOf(last.id)
  return role === undefined || canRename(role) ? last : undefined
})
const renaming = ref(false)
const checkingRename = ref(false)
const newName = ref('')
const nameInput = ref<HTMLInputElement | null>(null)
// Inside the path's v-for, a plain ref would collect an array.
const setNameInput = (el: unknown) => (nameInput.value = el as HTMLInputElement | null)

async function startRename() {
  const folder = renamable.value
  if (!folder || checkingRename.value) return
  const folderId = folder.id
  const pathSnapshot = route.fullPath
  checkingRename.value = true
  try {
    if (!(await props.mayRename!(folder))) return
  } finally {
    checkingRename.value = false
  }
  if (props.path.at(-1)?.id !== folderId || route.fullPath !== pathSnapshot) {
    return
  }
  newName.value = folder.name
  renaming.value = true
  await nextTick()
  nameInput.value?.focus()
  nameInput.value?.select()
}

/** Enter or leaving the field saves; an empty or unchanged name keeps the old one. */
function commitRename() {
  if (!renaming.value) return
  renaming.value = false
  const folder = props.path.at(-1)
  const name = newName.value.trim()
  if (folder && name && name !== folder.name) emit('rename', folder.id, name)
}

function onNameKey(event: KeyboardEvent) {
  // The listing's keys stay out of the field.
  event.stopPropagation()
  if (event.key === 'Enter') commitRename()
  else if (event.key === 'Escape') renaming.value = false
  else return
  event.preventDefault()
}

watch(
  () => route.fullPath,
  () => (renaming.value = false),
)

// --- separator menus ------------------------------------------------------------

/** Which separator is open: -1 is the root's, `i` the one after `path[i]`. */
const openAt = ref<number | null>(null)
const bar = ref<HTMLElement | null>(null)

/** The folder whose contents separator `at` lists. */
const folderOf = (at: number): number | null => (at < 0 ? null : props.path[at]!.id)
/**
 * One slot per segment: -1 holds the first segment, `i` the separator after
 * `path[i]` and the segment that follows it. The root icon stands in for `/`,
 * so slot -1 draws no `/` of its own.
 */
const separators = computed(() => [-1, ...props.path.slice(0, -1).map((_, i) => i)])

const settingsStore = useSettingsStore()
/** Folders behind a separator; for the root, the top-level pages loaded so far. */
const entries = computed(() => {
  if (openAt.value === null) return []
  const parent = folderOf(openAt.value)
  return parent === null
    ? rootPagesStore.rootListedItems(settingsStore.settings.explorer.pageSize)
    : itemsStore.subfoldersOf(parent)
})
/** The entry that is on the current path, if any. */
const onPath = computed(() => (openAt.value === null ? undefined : props.path[openAt.value + 1]))

async function toggle(at: number) {
  openAt.value = openAt.value === at ? null : at
  if (openAt.value === null) return
  await nextTick()
  if (openAt.value !== at) return
  const items = menuItems()
  const current = items.findIndex((el) => el.dataset.current === 'true')
  items[Math.max(0, current)]?.focus()
}

const menuItems = () => [...(bar.value?.querySelectorAll<HTMLElement>('[data-menu-item]') ?? [])]

/** ↑↓ / j k move, Enter follows, Esc closes. Stopped here, so the listing
 *  behind never moves along with the menu. */
function onMenuKey(event: KeyboardEvent) {
  event.stopPropagation()
  if (event.key === 'Enter' || event.key === 'Tab') return
  const items = menuItems()
  const at = items.indexOf(document.activeElement as HTMLElement)
  const step = ({ ArrowDown: 1, j: 1, ArrowUp: -1, k: -1 } as Record<string, number>)[event.key]
  if (step !== undefined) {
    items[Math.max(0, Math.min(items.length - 1, at + step))]?.focus()
  } else if (event.key === 'Escape') {
    const separator = bar.value?.querySelector<HTMLElement>(`[data-separator="${openAt.value}"]`)
    openAt.value = null
    separator?.focus()
  } else {
    return
  }
  event.preventDefault()
}

watch(
  () => route.fullPath,
  () => (openAt.value = null),
)

/** A click on the bar's bare background lands on the prompt, as in a terminal. */
function onBarClick(event: MouseEvent) {
  if (event.target === bar.value) input.value?.focus()
}
</script>

<template>
  <div
    ref="bar"
    class="relative flex h-7 min-w-0 flex-1 cursor-text items-center pr-1"
    @click="onBarClick"
  >
    <!-- the path: links, and a menu behind every slash -->
    <div class="flex max-w-[65%] min-w-0 shrink items-center">
      <BrandLink class="mr-2.5" />
      <span
        v-if="pending && !path.length"
        class="text-ink-muted"
        aria-label="Loading folder path"
        v-tooltip="'Loading folder path'"
        >…</span
      >

      <template v-for="at in separators" :key="at">
        <span
          v-if="at >= 0"
          class="relative shrink-0"
          v-click-outside="() => (openAt === at ? (openAt = null) : undefined)"
        >
          <button
            type="button"
            :data-separator="at"
            class="cursor-pointer rounded-(--radius-check) px-1 text-ink-muted hover:bg-surface hover:text-brand"
            :class="{ 'bg-surface text-brand': openAt === at }"
            :aria-label="`Folders in ${path[at]!.name}`"
            v-tooltip="'Folders at this level'"
            aria-haspopup="menu"
            :aria-expanded="openAt === at"
            @click="toggle(at)"
          >
            /
          </button>

          <PopoverSurface
            v-if="openAt === at"
            class="absolute top-full left-0 z-(--z-popover) mt-1.5 max-h-72 min-w-56 overflow-y-auto py-1 text-dense"
            role="menu"
            @keydown="onMenuKey"
          >
            <p class="px-3 pb-1 text-badge text-ink-muted">folders in {{ `${path[at]!.name}/` }}</p>
            <RouterLink
              v-for="entry in entries"
              :key="entry.id"
              :to="`/folder/${entry.id}`"
              role="menuitem"
              data-menu-item
              :data-current="entry.id === onPath?.id"
              class="flex h-6 items-center gap-2 px-3 whitespace-nowrap outline-none hover:bg-sunken focus:bg-brand-selected"
              @click="openAt = null"
            >
              <span class="w-2 shrink-0 text-brand">{{ entry.id === onPath?.id ? '›' : '' }}</span>
              <span class="text-brand" :class="{ 'font-semibold': entry.id === onPath?.id }"
                >{{ entry.name }}/</span
              >
              <span class="tabular ml-auto pl-4 text-badge text-ink-muted">{{
                entry.workflowId !== undefined ? 'workflow' : itemsStore.childrenOf(entry.id).length
              }}</span>
            </RouterLink>
            <p v-if="!entries.length" class="px-3 py-1 text-ink-muted">(no subfolders)</p>
          </PopoverSurface>
        </span>

        <template v-if="at + 1 < path.length">
          <template v-if="at + 1 === path.length - 1">
            <!-- The folder you are in: its name is where it is renamed. -->
            <input
              v-if="renaming"
              :ref="setNameInput"
              v-model="newName"
              type="text"
              spellcheck="false"
              :size="Math.max(8, newName.length + 1)"
              class="h-6 max-w-full min-w-0 rounded-(--radius-check) border border-brand bg-surface px-1.5 font-medium text-ink outline-none"
              :aria-label="`Rename ${path[at + 1]!.name}`"
              @keydown="onNameKey"
              @blur="commitRename"
            />
            <button
              v-else-if="renamable"
              type="button"
              class="group/name relative flex min-w-0 cursor-pointer items-center overflow-hidden rounded-(--radius-check) px-0.5 font-medium text-ink hover:bg-sunken focus-visible:bg-sunken"
              :aria-label="`Rename ${path[at + 1]!.name}`"
              v-tooltip="'Rename'"
              @click="startRename"
            >
              <span class="truncate">{{ path[at + 1]!.name }}</span>
              <span
                aria-hidden="true"
                class="pointer-events-none absolute inset-y-0 right-0 flex items-center bg-linear-to-l from-sunken from-60% to-transparent pr-0.5 pl-2.5 text-ink-muted opacity-0 group-hover/name:opacity-100 group-focus-visible/name:opacity-100"
              >
                <Pencil :size="11" :stroke-width="1.5" />
              </span>
            </button>
            <span v-else class="truncate font-medium text-ink">{{ path[at + 1]!.name }}</span>
          </template>
          <RouterLink
            v-else
            :to="`/folder/${path[at + 1]!.id}`"
            class="truncate text-ink-secondary hover:text-brand"
            >{{ path[at + 1]!.name }}</RouterLink
          >
          <!-- Inside a case, which one stays in view at any depth; a click copies it. -->
          <span
            v-if="at === -1 && path[0]!.caseRef"
            v-copy-to-clipboard="{
              text: path[0]!.caseRef,
              hint: `Case ${path[0]!.caseRef} (click to copy)`,
            }"
            class="badge tabular ml-1.5 shrink-0 cursor-pointer border-border-strong bg-sunken text-ink-secondary hover:text-ink data-[copied=true]:text-success"
            >{{ path[0]!.caseRef }}</span
          >
        </template>
      </template>
    </div>

    <!-- the prompt -->
    <span
      class="shrink-0 pr-1.5 text-ink-muted"
      :class="{ 'pl-2': path.length || pending }"
      aria-hidden="true"
      >&gt;</span
    >
    <div class="relative flex h-full min-w-24 flex-1 items-center">
      <input
        ref="input"
        v-model="line"
        type="text"
        role="combobox"
        data-prompt
        spellcheck="false"
        autocomplete="off"
        aria-label="Find a folder or file"
        aria-controls="prompt-results"
        :aria-expanded="dropdown"
        :aria-activedescendant="dropdown && results.length ? `prompt-${index}` : undefined"
        class="h-full w-full min-w-0 bg-transparent text-ink caret-ink outline-none placeholder:text-ink-muted"
        placeholder="cd, or type to find…"
        @focus="focused = true"
        @blur="focused = false"
        @keydown="onInputKey"
      />
    </div>

    <!-- what the prompt would print -->
    <PopoverSurface
      v-if="dropdown"
      class="absolute top-full right-0 left-0 z-(--z-popover) mt-1.5 flex max-h-[60vh] flex-col overflow-hidden"
    >
      <PromptResults
        class="min-h-0 flex-1"
        :results="results"
        :index="index"
        :query="query"
        :mode="isRm ? 'rm' : 'search'"
        :cwd-path="cwdPath"
        :scope-path="scopePath"
        :server-search="serverSearch"
        @go="go"
        @hover="index = $event"
      />
    </PopoverSurface>
  </div>
</template>
