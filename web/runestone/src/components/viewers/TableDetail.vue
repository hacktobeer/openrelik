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
import { computed } from 'vue'

import { X } from '@/components/icons'
import { escapeControls, hex2 } from '@/utils/bytes'
import type { TableRow } from '@/utils/table'

/**
 * One table row in full: every column's value, with nested JSON (JSONL)
 * pretty-printed. Values are shown as text only, and can be copied.
 */
const props = defineProps<{
  row: TableRow
  /** Its number in the file, from 1. */
  number: number
  columns: string[]
  cells: string[]
  /** Show a close button in the header (used in fullscreen where there is no side panel chrome). */
  closable?: boolean
}>()
const emit = defineEmits<{ close: [] }>()

const escapeDelAndC1 = (text: string) =>
  text.replace(/[\u007f-\u009f]/g, (ch) => `\\x${hex2(ch.charCodeAt(0))}`)

const fields = computed(() =>
  props.columns.map((name, index) => {
    const value =
      props.row.record && Object.hasOwn(props.row.record, name) ? props.row.record[name] : undefined
    const nested = value !== null && typeof value === 'object'
    return {
      name: escapeControls(name),
      text: nested
        ? escapeDelAndC1(JSON.stringify(value, null, 2))
        : escapeControls(props.cells[index] ?? ''),
      nested,
    }
  }),
)
</script>

<template>
  <div aria-label="Row details" class="text-body">
    <div
      class="sticky top-0 flex items-center border-b border-border bg-surface pl-3"
      :class="closable ? 'h-9 pr-2' : 'h-7 pr-1'"
    >
      <p class="micro-label">
        Row <span class="tabular ml-1">{{ number }}</span>
      </p>
      <button
        v-if="closable"
        type="button"
        class="ml-auto flex size-6 cursor-pointer items-center justify-center rounded-(--radius-check) text-ink-muted hover:bg-sunken hover:text-ink"
        aria-label="Close row details"
        v-tooltip="'Close'"
        @click="emit('close')"
      >
        <X :size="13" :stroke-width="1.5" />
      </button>
    </div>
    <p v-if="row.error" class="border-b border-border px-3 py-2 text-danger">
      Not valid JSON: {{ escapeControls(row.error) }}
    </p>
    <dl class="divide-y divide-border px-3">
      <div v-for="(field, index) in fields" :key="index" class="py-2">
        <dt class="micro-label truncate" v-overflow-tooltip>{{ field.name }}</dt>
        <dd class="mt-0.5">
          <span v-if="field.text === ''" class="text-ink-muted">–</span>
          <pre
            v-else-if="field.nested"
            v-copy-to-clipboard="field.text"
            class="tabular well cursor-pointer overflow-x-auto px-2 py-1 text-dense whitespace-pre text-ink hover:text-brand data-[copied=true]:text-success"
            >{{ field.text }}</pre>
          <span
            v-else
            v-copy-to-clipboard="field.text"
            class="tabular inline-block cursor-pointer break-all text-ink transition-colors hover:text-brand data-[copied=true]:text-success"
            >{{ field.text }}</span
          >
        </dd>
      </div>
    </dl>
  </div>
</template>
