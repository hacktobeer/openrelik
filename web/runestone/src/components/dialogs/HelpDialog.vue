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
import { X } from '@/components/icons'
import { onMounted, onUnmounted } from 'vue'

import KeyHint from '@/components/base/KeyHint.vue'
import ModalSheet from '@/components/base/ModalSheet.vue'
import { useHelp } from '@/composables/useHelp'
import { useModalStore } from '@/stores/modals'

/**
 * Every keyboard shortcut, on one sheet, grouped by where it works.
 *
 * `?` opens it from anywhere that is not mid-typing — including the prompt
 * while its line is empty. `?` or Esc closes it; nothing reaches the page
 * behind while it is open.
 */
const modalStore = useModalStore()
const { helpOpen, close } = useHelp()

function onKey(event: KeyboardEvent) {
  if (
    modalStore.activeModal === 'help' &&
    event.key === '?' &&
    !event.metaKey &&
    !event.ctrlKey &&
    !event.altKey
  ) {
    close()
    event.preventDefault()
    event.stopPropagation()
    event.stopImmediatePropagation()
  }
}
onMounted(() => window.addEventListener('keydown', onKey))
onUnmounted(() => window.removeEventListener('keydown', onKey))

interface Shortcut {
  keys: string[]
  does: string
}

const GROUPS: { title: string; note?: string; shortcuts: Shortcut[] }[] = [
  {
    title: 'Anywhere',
    shortcuts: [
      { keys: ['g', '⌘K'], does: 'Prompt: focus path prompt or open prompt' },
      { keys: ['⌘,'], does: 'Settings' },
      { keys: ['click your name'], does: 'Account: API keys, sign out' },
      { keys: ['?'], does: 'This help' },
    ],
  },
  {
    title: 'Prompt',
    note: 'Focus with g, ⌘K, or a click. Typing searches below the current folder; from the top it also searches the server.',
    shortcuts: [
      { keys: ['/…'], does: 'Search from the top instead' },
      { keys: ['../…'], does: 'Search from the folder above' },
      { keys: ['↑', '↓'], does: 'Pick a result (also ^N ^P)' },
      { keys: ['tab'], does: 'Complete the line to the picked result' },
      { keys: ['⏎'], does: 'Go there' },
      { keys: ['cd ..'], does: 'Up one folder' },
      { keys: ['mkdir …'], does: 'Create a folder here' },
      { keys: ['rm …'], does: 'Delete a folder here (asks first)' },
      { keys: ['^U'], does: 'Clear the line' },
      { keys: ['esc'], does: 'Clear the line, then leave the prompt' },
    ],
  },
  {
    title: 'Listing',
    shortcuts: [
      { keys: ['↑', '↓'], does: 'Move (also j k)' },
      { keys: ['home', 'end'], does: 'First, last' },
      { keys: ['pgup', 'pgdn'], does: 'Previous, next page (top level)' },
      { keys: ['⏎', '→'], does: 'Open folder or file (also l)' },
      { keys: ['..'], does: 'First row: ⏎ on it goes up one folder' },
      { keys: ['space'], does: 'Select' },
      { keys: ['⇧↑', '⇧↓'], does: 'Extend the selection (also ⇧click)' },
      { keys: ['⌘A'], does: 'Select all' },
      { keys: ['⌘⏎', 'r'], does: 'Run a worker on the highlighted or selected files' },
      { keys: ['w'], does: 'Create a workflow on the highlighted or selected files' },
      { keys: ['⇧F10', '≣'], does: 'Actions for the highlighted row (also right-click, or ⋯)' },
      { keys: ['/'], does: 'Filter this folder' },
      { keys: ['⇧R'], does: 'Refresh this folder from the server' },
      { keys: ['n'], does: 'Create a new folder' },
      { keys: ['u'], does: 'Upload files here (or drop them on the listing)' },
      { keys: ['s'], does: 'Share this folder' },
      { keys: ['F2', 'e'], does: 'Rename highlighted folder or file' },
      { keys: ['del', '⌫', '⌘⌫'], does: 'Delete the selected or highlighted items' },
      { keys: ['esc'], does: 'Clear the selection, or close a task' },
      { keys: ['f'], does: 'Full-screen flowchart, in a workflow folder' },
      { keys: ['a'], does: 'Add a worker to a draft workflow, after the selected task' },
      { keys: ['⇧⏎'], does: 'Run a draft workflow' },
      { keys: ['del', '⌫'], does: 'Remove the selected task from a draft workflow' },
      { keys: ['⌘Z'], does: 'Undo the last removal, split or merge in a draft workflow' },
      {
        keys: ['⌘click', '⇧click'],
        does: 'In a draft flowchart: select more tasks of a group to split them out, or more groups (click their box) to merge them',
      },
    ],
  },
  {
    title: 'File',
    shortcuts: [
      { keys: ['d'], does: 'Download the file' },
      { keys: ['i'], does: 'Show or hide the side panel (Details, Inspector, Comments)' },
      { keys: ['c'], does: 'Add a comment on the current selection or mark' },
      { keys: ['w'], does: 'Create a workflow on the file' },
      { keys: ['esc', 'cd .'], does: 'Back to the folder' },
    ],
  },
  {
    title: 'Table view',
    shortcuts: [
      { keys: ['↑', '↓'], does: 'Move through rows; the row shows in full on the right' },
      { keys: ['/'], does: 'Filter rows: text in any cell, or column:value' },
      { keys: ['⌘C'], does: 'Copy the row (tab-separated, or the JSON line)' },
      { keys: ['f'], does: 'Full screen, and back (esc)' },
      {
        keys: ['esc'],
        does: 'Clear the row selection, then the marked rows, then leave full screen',
      },
    ],
  },
  {
    title: 'Text view',
    shortcuts: [
      { keys: ['⌘F', '/'], does: 'Find: text, or a regular expression (.*)' },
      { keys: ['⏎', '⇧⏎'], does: 'Next, previous hit (⌘G, ⇧⌘G anywhere on the page)' },
      { keys: [':'], does: 'Go to a line, or a range as 12-40' },
      { keys: ['m'], does: 'Copy a link to the selected text' },
      { keys: ['⇧click'], does: 'Extend marked text to the click' },
      { keys: ['⌘↑', '⌘↓'], does: 'Start, end of what is read' },
      { keys: ['esc'], does: 'Clear the marked lines' },
    ],
  },
  {
    title: 'Rendered markdown',
    shortcuts: [
      { keys: ['m'], does: 'Copy a link to the marked lines (select to mark)' },
      { keys: ['esc'], does: 'Clear the selection, then the marked lines' },
    ],
  },
  {
    title: 'Hex view',
    shortcuts: [
      { keys: ['←', '→', '↑', '↓'], does: 'Move the cursor a byte or a row (⇧ selects)' },
      { keys: ['⌘↑', '⌘↓'], does: 'Start, end of the file' },
      { keys: ['o'], does: 'Go to an offset (0x1f0, or decimal), or mark a range (0x1f0-0x2a0)' },
      { keys: ['[', ']'], does: 'Back, forward through jumps' },
      { keys: ['⌘C', '⇧⌘C'], does: 'Copy the selection as hex, as text' },
      { keys: ['m'], does: 'Copy a link to the selected bytes' },
      { keys: ['esc'], does: 'Clear the selection, then the marked bytes' },
    ],
  },
  {
    title: 'Full-screen flowchart',
    shortcuts: [
      { keys: ['esc'], does: 'Close the task, then exit' },
      { keys: ['f'], does: 'Exit' },
    ],
  },
]
</script>

<template>
  <ModalSheet
    :open="helpOpen"
    size="xl"
    max-height-class="max-h-[84vh]"
    aria-labelledby="help-title"
    tabindex="-1"
    @close="close"
  >
    <div class="flex h-10 shrink-0 items-center gap-2 border-b border-border bg-sunken pr-2 pl-4">
      <h2 id="help-title" class="card-title">Keyboard shortcuts</h2>
      <button
        type="button"
        class="ml-auto flex size-6 cursor-pointer items-center justify-center rounded-(--radius-control) text-ink-muted hover:bg-surface hover:text-ink"
        aria-label="Close help"
        v-tooltip="'Close'"
        @click="close"
      >
        <X :size="14" :stroke-width="1.5" />
      </button>
    </div>

    <div
      v-autofocus
      tabindex="-1"
      class="min-h-0 flex-1 columns-2 gap-6 overflow-y-auto px-4 py-3 outline-none max-md:columns-1"
    >
      <section
        v-for="group in GROUPS"
        :key="group.title"
        class="mb-4 break-inside-avoid"
        :aria-labelledby="`help-${group.title}`"
      >
        <p :id="`help-${group.title}`" class="micro-label pb-1">{{ group.title }}</p>
        <p v-if="group.note" class="pb-1.5 text-badge text-ink-muted">{{ group.note }}</p>
        <dl class="divide-y divide-border">
          <div
            v-for="shortcut in group.shortcuts"
            :key="shortcut.does"
            class="flex items-baseline gap-3 py-1.5"
          >
            <dt class="flex w-24 shrink-0 flex-wrap gap-1">
              <kbd
                v-for="key in shortcut.keys"
                :key="key"
                class="rounded-(--radius-check) border border-border-strong bg-sunken px-1 font-sans text-badge leading-4 whitespace-nowrap text-ink"
                >{{ key }}</kbd
              >
            </dt>
            <dd class="text-ink-secondary">{{ shortcut.does }}</dd>
          </div>
        </dl>
      </section>
    </div>

    <div
      class="flex h-7 shrink-0 items-center gap-3 border-t border-border bg-sunken px-4 text-badge text-ink-muted"
    >
      <span>⌘ is Ctrl on Windows and Linux</span>
      <span class="ml-auto flex items-center gap-3">
        <KeyHint keys="?" label="close" />
        <KeyHint keys="esc" label="close" />
      </span>
    </div>
  </ModalSheet>
</template>
